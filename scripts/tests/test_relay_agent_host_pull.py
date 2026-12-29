"""relay_agent_host_pull: a Proxmox host converges itself from a SIGNED release tag (relay VM-per-agent
provider, host tier).

Offline: no host, no Proxmox, no network, and no Ansible but in `RealAnsible`. Every test builds a throwaway local git repository (the
"mirror") and a throwaway P-256 key with openssl, and runs the real wrapper
(ansible/roles/relay_agent_host_pull/files/relay-agent-host-pull.py) against a scratch directory that stands
for `/`. `ansible-playbook`, the outer filter tool and `nft` are stand-ins that write what they were called with
to one ordered log; a test aborts unless the stand-in `ansible-playbook` is the first one on PATH. The host's
node_exporter is a function that serves the scratch textfile directory.

Pinned here:

  * a correctly signed newest tag is accepted, checked out at exactly its commit, and the playbook gets exactly
    the expected argv; refused are a bad signature, a tag that does not match the pattern, a tag whose commit
    is not on main, a manifest that names another commit, an equal or lower sequence, a missing or writable
    pinned key, a pinned key that is not the one the repository's main pins, a lightweight signature tag, and a
    commit that does not descend from the applied one; when verification fails nothing runs and nothing on the
    host changes;
  * the network protocol: notice first and nothing else, no network-changing run before the interval, the
    dead-man timer armed before the converge that loads, cancelled only on green, never on red, and a red
    release is not tried again; the same for a release whose host moved under it, and a change that was cut off is finished;
  * after a power cut: a damaged clone is fetched again, a damaged record is written again from its copy, and with no good
    copy nothing runs;
  * the notice is the metric of the alert HostNetworkChange, before and after each change, with one change id; no
    change without a notice that this host's own exporter serves;
  * the difference of every file, and the nftables rule set before and after, are in the log;
  * the health check, the metrics file, the manifest contract of scripts/relay_agent_host_release.py;
  * the role, the playbook, the units and the host_vars: nothing writes the pinned key, the pattern or the
    mirror URL;
  * a release with a file that Ansible runs or reads only because of where it lies is refused by name before Ansible
    starts, and with a real ansible-core: that these are all the places it takes such a file from.

    python3 -m unittest scripts.tests.test_relay_agent_host_pull -v
"""
import base64
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "ansible/roles/relay_agent_host_pull"
SCRIPT = ROLE / "files/relay-agent-host-pull.py"
LIBRARY = ROOT / "scripts/relay_agent_host_release.py"
PLAYBOOK = ROOT / "ansible/relay-agent-host.yml"
RUNBOOK = ROOT / "docs/runbooks/relay-agent-host-pull.md"
WORKFLOW = ROOT / ".gitea/workflows/relay-agent-host-tier.yaml"


def load(name, path):
    """A script loaded as a module, with no bytecode written beside it."""
    bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = bytecode
    return module


pull = load("relay_agent_host_pull", SCRIPT)
release = load("relay_agent_host_release", LIBRARY)

# Test-only values. The real pattern and URL are bootstrap inputs (kubernetes/infra/relay-agent-identity).
PATTERN = r"^test-host-v([0-9]+)$"
HOST = "ai-node3"
POSIX = os.name == "posix" and all(shutil.which(name) for name in ("git", "openssl", "sh", "python3"))

STUB_PLAYBOOK = r'''#!/usr/bin/env python3
import json, os, shutil, sys
argv = sys.argv[1:]
vars_file = argv[argv.index("-e") + 1][1:]
values = json.load(open(vars_file))
phase = values["relay_agent_host_phase"]
head = open(".git/HEAD").read().strip()
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps({"tool": "ansible-playbook", "argv": argv, "cwd": os.getcwd(), "vars": values,
                          "phase": phase, "head": head}) + "\n")
if phase == "plan" and os.path.exists(os.environ["STUB_PLAN"]):
    shutil.copy(os.environ["STUB_PLAN"], values["relay_agent_host_plan_file"])
if phase == "stage" and os.environ.get("STUB_STAGE_INSTALLS"):
    source, target = os.environ["STUB_STAGE_INSTALLS"].split("=", 1)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.copy(source, target)
    os.chmod(target, 0o755)
if phase == "converge" and os.environ.get("STUB_CONVERGE_LOADS"):
    with open(os.environ["STUB_RULES"], "a") as rules:
        rules.write(os.environ["STUB_CONVERGE_LOADS"])
codes = json.load(open(os.environ["STUB_CODES"]))
queue = codes.get(phase, [])
code = queue.pop(0) if queue else 0
if phase == "converge" and code == 0 and json.load(open(os.environ["STUB_PLAN"]))["outer_filter_state"] == "present":
    # What the outer filter role does: it loads when a table is not in the kernel or the file differs, and only with the timer
    # armed; and it does not enable the unit at boot while the timer is armed.
    wanted, installed = open(os.environ["STUB_TABLE"]).read(), os.environ["STUB_INSTALLED"]
    gone = [name for name in codes if name.split(":")[0] == "nft" and codes[name] == 1]
    load = bool(gone) or not os.path.exists(installed) or open(installed).read() != wanted
    if load != bool(codes.get("armed")):
        code = 2
    elif load:
        os.makedirs(os.path.dirname(installed), exist_ok=True)
        with open(installed, "w") as table:
            table.write(wanted)
        codes = {**{name: value for name, value in codes.items() if name not in gone}, "nft": 0}
    if codes.pop("gone_after_converge", False):
        codes["nft"] = 1
json.dump(codes, open(os.environ["STUB_CODES"], "w"))
sys.exit(code)
'''

STUB_TOOL = r'''#!/usr/bin/env python3
import json, os, sys
name = os.path.basename(sys.argv[0])
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps({"tool": name, "argv": sys.argv[1:]}) + "\n")
codes = json.load(open(os.environ["STUB_CODES"]))
if name == "nft" and sys.argv[1:] == ["--stateless", "list", "ruleset"]:
    queue = codes.get("ruleset", [])
    code = queue.pop(0) if queue else 0
    json.dump(codes, open(os.environ["STUB_CODES"], "w"))
    print(open(os.environ["STUB_RULES"]).read(), end="")
    sys.exit(code)
code = codes.get(name + ":" + " ".join(sys.argv[1:]), codes.get(name, 0))
if code == 0 and sys.argv[1:] in (["deadman", "arm"], ["deadman", "cancel"]):
    codes["armed"] = sys.argv[2] == "arm"
    json.dump(codes, open(os.environ["STUB_CODES"], "w"))
if name == "nft" and code:  # exit status 1 whatever is wrong; a text in place of the number is another error than "absent"
    print(code if isinstance(code, str) else "Error: No such file or directory", file=sys.stderr)
    code = 1
sys.exit(code)
'''


def sh(*argv, cwd=None, stdin=None):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    done = subprocess.run(list(argv), cwd=cwd, env=env, input=stdin, capture_output=True, check=False)
    if done.returncode != 0:
        raise AssertionError(f"{argv}: exit {done.returncode}: {done.stderr.decode(errors='replace')}")
    return done.stdout


@unittest.skipUnless(POSIX, "needs a POSIX system with git, openssl, sh and python3")
class Scratch(unittest.TestCase):
    """A mirror, a key, a scratch root and the stand-ins."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="relay-agent-host-pull-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "root"
        etc = self.root / "etc/relay-agent-host"
        etc.mkdir(parents=True)
        self.key = self.tmp / "release.key"
        sh("openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(self.key))
        sh("openssl", "ec", "-in", str(self.key), "-pubout", "-out", str(etc / "release.pub"))
        os.chmod(etc / "release.pub", 0o644)
        self.other_key = self.tmp / "other.key"
        sh("openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(self.other_key))
        library = self.root / "usr/local/lib/relay-agent-host"
        library.mkdir(parents=True)
        shutil.copy(LIBRARY, library / "relay_agent_host_release.py")
        os.chmod(library / "relay_agent_host_release.py", 0o644)

        self.origin = self.tmp / "origin"
        self.origin.mkdir()
        sh("git", "init", "--quiet", "-b", "main", str(self.origin))
        (self.origin / "inventory").mkdir()
        (self.origin / "inventory/hosts.yml").write_text("all: {}\n", encoding="utf-8")
        (self.origin / "ansible").mkdir()
        (self.origin / "ansible/relay-agent-host.yml").write_text("[]\n", encoding="utf-8")
        self.committed_key = self.origin / pull.KEY_IN_REPOSITORY
        self.committed_key.parent.mkdir(parents=True)
        shutil.copy(etc / "release.pub", self.committed_key)
        self.table = self.origin / pull.OUTER_TABLE_IN_CHECKOUT
        self.table.parent.mkdir(parents=True)
        self.table.write_text("table inet relay_agent_outer {}\n", encoding="utf-8")
        self.first = self.commit("first")
        (etc / "source.json").write_text(json.dumps({"mirror_url": str(self.origin), "tag_pattern": PATTERN}),
                                         encoding="utf-8")
        os.chmod(etc / "source.json", 0o644)

        self.stubs = self.tmp / "stubs"
        self.stubs.mkdir()
        for name, body in (("ansible-playbook", STUB_PLAYBOOK), ("nft", STUB_TOOL), ("sync", STUB_TOOL),
                           ("relay-agent-outer-filter", STUB_TOOL)):
            (self.stubs / name).write_text(body, encoding="utf-8")
            os.chmod(self.stubs / name, 0o755)
        self.log_file, self.codes_file, self.plan_file = (self.tmp / "log", self.tmp / "codes", self.tmp / "plan")
        self.log_file.write_text("", encoding="utf-8")
        self.rules_file = self.tmp / "rules"
        self.rules_file.write_text("table ip filter {\n\tchain FORWARD {\n\t}\n}\n", encoding="utf-8")
        self.set_codes(nft=1)
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update({"PATH": f"{self.stubs.as_posix()}:{os.environ['PATH']}", "STUB_LOG": str(self.log_file),
                           "STUB_CODES": str(self.codes_file), "STUB_PLAN": str(self.plan_file),
                           "STUB_RULES": str(self.rules_file), "STUB_TABLE": pull.OUTER_TABLE_IN_CHECKOUT,
                           "STUB_INSTALLED": str(pull.Paths(self.root, True).outer_installed)})
        for name in ("STUB_STAGE_INSTALLS", "STUB_CONVERGE_LOADS"):
            os.environ.pop(name, None)
        # The guard of this file: no run may ever reach a real ansible-playbook.
        if shutil.which("ansible-playbook") != (self.stubs / "ansible-playbook").as_posix():
            raise AssertionError("the stand-in ansible-playbook is not first on PATH; refusing to run")

        self.clock = [1_800_000_000.0]
        self.green = True
        self.out = io.StringIO()
        self.paths = pull.Paths(self.root, True)
        self.paths.textfile_dir.mkdir(parents=True)
        self.paths.interfaces.parent.mkdir()
        self.paths.interfaces.write_text("auto vmbr0\n", encoding="utf-8")
        self.exporter = True
        self.ctx = pull.Context(self.paths, now=lambda: self.clock[0], sleep=lambda seconds: None, hostname=HOST,
                                health=self.fake_health, scrape=self.fake_scrape, out=self.out)
        self.tool = self.stubs / "relay-agent-outer-filter"
        self.write_plan()

    # ---- helpers ----
    def fake_health(self, ctx, interfaces_before=None, once=False):
        with self.log_file.open("a") as log:
            log.write(json.dumps({"tool": "health"}) + "\n")
        return self.green, [("stand_in", self.green, "the test's answer")]

    def fake_scrape(self):
        """The textfile directory as node_exporter serves it: every *.prom file, each value as a float."""
        if not self.exporter:
            return ""
        out = ["go_goroutines 8"]
        for path in sorted(self.paths.textfile_dir.glob("*.prom")):
            for line in path.read_text(encoding="utf-8").splitlines():
                name, _, value = line.rpartition(" ")
                out.append(line if line.startswith("#") else f"{name} {float(value):e}")
        return "\n".join(out) + "\n"

    def change(self):
        """The one series of the alert HostNetworkChange: ({label: value}, value), or None."""
        path = self.paths.textfile_dir / "relay_agent_host_network_change.prom"
        if not path.exists():
            return None
        (line,) = [text for text in path.read_text(encoding="utf-8").splitlines() if not text.startswith("#")]
        name, labels, value = re.fullmatch(r"(\w+)\{(.*)\} (\d+)", line).groups()
        self.assertEqual("relay_agent_host_network_change_timestamp_seconds", name)
        return dict(re.findall(r'(\w+)="([^"]*)"', labels)), int(value)

    def host_files(self):
        """{path: bytes} of everything of the host but the mirror's clone, the lock and the run's own result metric."""
        out = {}
        for path in sorted(self.root.rglob("*")):
            name = path.relative_to(self.root).as_posix()
            if path.is_file() and not name.startswith(("var/lib/relay-agent-host/repo/", "run/relay-agent-host/")) and (
                    name not in ("var/lib/relay-agent-host/lock",
                                 "var/lib/prometheus/node-exporter/relay_agent_host_pull.prom")):
                out[name] = path.read_bytes()
        return out

    def set_codes(self, **codes):
        """The exit statuses of the stand-ins. `nft` = 1: the tables are not in the kernel. A converge that loads them sets 0."""
        self.codes_file.write_text(json.dumps(codes), encoding="utf-8")

    def write_plan(self, **changes):
        plan = {"network_sha256": "0" * 64, "network_idle": True, "outer_filter_state": "off", "stage": False,
                "outer_filter_tool_path": str(self.stubs / "relay-agent-outer-filter"), "notice_minutes": 10}
        plan.update(changes)
        self.plan_file.write_text(json.dumps(plan), encoding="utf-8")

    def network_plan(self, **changes):
        values = {"network_sha256": "a" * 64, "network_idle": False, "outer_filter_state": "present", "stage": True}
        values.update(changes)
        self.write_plan(**values)

    def commit(self, text, branch=None):
        if branch:
            sh("git", "checkout", "--quiet", "-B", branch, cwd=self.origin)
        (self.origin / "note.txt").write_text(text + "\n", encoding="utf-8")
        sh("git", "add", "-A", cwd=self.origin)
        sh("git", "commit", "--quiet", "-m", text, cwd=self.origin)
        commit = sh("git", "rev-parse", "HEAD", cwd=self.origin).decode().strip()
        if branch:
            sh("git", "checkout", "--quiet", "main", cwd=self.origin)
        return commit

    def release(self, tag, commit, key=None, claim=None, annotated=True):
        """Tag `commit` as `tag` and push its signature tag, as the release workflow does."""
        sh("git", "tag", tag, commit, cwd=self.origin)
        tree = sh("git", "rev-parse", f"{commit}^{{tree}}", cwd=self.origin).decode().strip()
        sequence = release.sequence_of(tag, PATTERN) or 1
        document = release.manifest(tag, commit, tree, sequence)
        document.update(claim or {})
        signature = sh("openssl", "dgst", "-sha256", "-sign", str(key or self.key), stdin=release.canonical(document))
        message = self.tmp / "message"
        message.write_text(release.encode_signature_message(document, base64.b64encode(signature).decode()),
                           encoding="utf-8")
        if annotated:
            sh("git", "tag", "-a", "--cleanup=verbatim", "-F", str(message), release.signature_tag(tag), commit,
               cwd=self.origin)
        else:
            sh("git", "tag", release.signature_tag(tag), commit, cwd=self.origin)

    def run_pull(self):
        return pull.cmd_run(self.ctx)

    def calls(self):
        return [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]

    def names(self):
        out = []
        for call in self.calls():
            if call["tool"] == "ansible-playbook":
                out.append(call["phase"])
            elif call["tool"] == "relay-agent-outer-filter":
                out.append(" ".join(call["argv"]))
            elif call["tool"] not in ("nft", "sync"):
                out.append(call["tool"])
        return out

    def applied(self):
        return json.loads(self.paths.applied.read_text(encoding="utf-8")) if self.paths.applied.exists() else None

    def state(self):
        return json.loads(self.paths.state.read_text(encoding="utf-8")) if self.paths.state.exists() else {}


class Verification(Scratch):
    def test_the_newest_correctly_signed_tag_is_applied_with_exactly_the_expected_argv(self):
        second = self.commit("second")
        self.release("test-host-v1", self.first)
        self.release("test-host-v2", second)
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(["plan", "converge"], self.names())
        vars_file = self.paths.run_dir / "run-vars.json"
        plays = [call for call in self.calls() if call["tool"] == "ansible-playbook"]
        for call, phase in zip(plays, ("plan", "converge"), strict=True):
            self.assertEqual(["--diff", "-i", "inventory/hosts.yml", "-l", HOST, "-c", "local", "-e", f"@{vars_file}",
                              "ansible/relay-agent-host.yml"], call["argv"])
            self.assertEqual(str(self.paths.repo), call["cwd"])
            self.assertEqual(second, call["head"])  # detached, at exactly the tag's commit
            self.assertEqual({"relay_agent_host_phase": phase,
                              "relay_agent_host_plan_file": str(self.paths.run_dir / "plan.json"),
                              "relay_agent_host_release": {"tag": "test-host-v2", "commit": second, "sequence": 2}},
                             call["vars"])
        applied = self.applied()
        self.assertEqual((2, "test-host-v2", second), (applied["sequence"], applied["tag"], applied["commit"]))
        self.assertEqual(0o700, self.paths.repo.stat().st_mode & 0o777)
        self.assertEqual(0o700, self.paths.state_dir.stat().st_mode & 0o777)
        # the same tag is never applied twice
        self.log_file.write_text("", encoding="utf-8")
        self.assertEqual(0, self.run_pull())
        self.assertEqual([], self.names())
        self.assertIn("current", self.out.getvalue())

    def refused(self, result="refused", code=1):
        before = self.host_files()
        self.assertEqual(code, self.run_pull(), self.out.getvalue())
        self.assertEqual([], self.calls(), "nothing may run when no tag verifies")
        self.assertIsNone(self.applied())
        self.assertEqual(before, self.host_files(), "a failed verify changes nothing on the host")
        self.assertIsNone(self.change(), "and announces nothing")
        self.assertIn(f"result {result}", self.out.getvalue())

    def test_a_bad_signature_is_refused(self):
        self.release("test-host-v1", self.first, key=self.other_key)
        self.refused()
        self.assertIn("does not verify against the pinned key", self.out.getvalue())

    def test_a_pinned_key_that_the_repository_does_not_pin_is_refused(self):
        """The signature verifies under the host's key in both cases; the repository is what says which key that is."""
        self.release("test-host-v1", self.first)
        sh("openssl", "ec", "-in", str(self.other_key), "-pubout", "-out", str(self.committed_key))
        self.commit("the repository pins another key")
        self.refused()
        self.assertIn("is not the one main pins at docs/keys/relay-agent-host-release.pub", self.out.getvalue())
        self.committed_key.unlink()
        self.commit("the repository pins no key")
        self.refused()

    def test_the_key_is_the_one_the_workflow_verifies_with_and_the_bootstrap_pins(self):
        self.assertEqual("docs/keys/relay-agent-host-release.pub", pull.KEY_IN_REPOSITORY)
        for path in (".gitea/workflows/relay-agent-host-release.yaml", "scripts/relay-agent-owner-bootstrap.sh",
                     "scripts/relay_agent_plan_review.py"):
            self.assertIn(pull.KEY_IN_REPOSITORY, (ROOT / path).read_text(encoding="utf-8"), path)

    def test_a_release_that_fails_to_verify_changes_nothing_on_a_host_that_runs_one(self):
        self.release("test-host-v1", self.first)
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.log_file.write_text("", encoding="utf-8")
        before = self.host_files()
        self.assertIn("var/lib/relay-agent-host/applied.json", before)
        side = self.commit("side", branch="side")
        for number, (commit, key) in enumerate(((self.first, self.other_key), (side, self.key)), start=2):
            self.release(f"test-host-v{number}", commit, key=key)
            self.assertEqual(1, self.run_pull(), self.out.getvalue())
            self.assertEqual(before, self.host_files())
            self.assertEqual([], self.calls())
        self.assertIn('relay_agent_host_pull_last_result{result="refused"} 1\n',
                      (self.paths.textfile_dir / "relay_agent_host_pull.prom").read_text(encoding="utf-8"))

    def test_a_tag_that_does_not_match_the_pattern_is_not_a_candidate(self):
        for tag in ("other-v9", "test-host-v09", "test-host-v3x", "xtest-host-v3"):
            self.release(tag, self.first)
        self.refused(result="current", code=0)

    def test_a_commit_that_is_not_on_main_is_refused(self):
        side = self.commit("side", branch="side")
        self.release("test-host-v1", side)
        self.refused()
        self.assertIn("not on the mirror's main", self.out.getvalue())

    def test_a_manifest_that_names_another_commit_is_refused(self):
        second = self.commit("second")
        # Correctly signed by the release key, but over a manifest for another commit than the tag points at.
        self.release("test-host-v1", self.first, claim={"commit": second})
        self.refused()
        self.assertIn("names another commit", self.out.getvalue())

    def test_a_manifest_with_another_sequence_or_tag_is_refused(self):
        self.release("test-host-v1", self.first, claim={"sequence": 7})
        self.refused()
        self.assertIn("names another sequence", self.out.getvalue())

    def test_an_equal_or_lower_sequence_is_refused(self):
        second = self.commit("second")
        self.release("test-host-v1", self.first)
        self.release("test-host-v2", second)
        for applied in (2, 3):
            pull.write_json(self.paths.applied, {"sequence": applied})
            self.assertEqual(0, self.run_pull(), self.out.getvalue())
            self.assertEqual([], self.calls())
            self.assertEqual({"sequence": applied}, self.applied())
        lib = pull.load_release_library(self.paths)
        pull.fetch(self.ctx, str(self.origin))
        for applied, tag, sequence in ((2, "test-host-v2", 2), (2, "test-host-v1", 1)):
            with self.assertRaisesRegex(pull.Refused, "no downgrade"):
                pull.verify(self.ctx, lib, tag, sequence, {"sequence": applied})

    def test_a_file_that_ansible_would_run_because_of_where_it_lies_is_refused_by_name(self):
        """No play names it and no change of the play shows it, and it would run as root (RealAnsible below measures it)."""
        for number, name in enumerate(("ansible/callback_plugins/x.py", "ansible/library/setup.py", "ansible.cfg",
                                       f"ansible/host_vars/{HOST}/x.yml", "inventory/group_vars/pve_nodes.yml"), start=1):
            with self.subTest(name):
                path = self.origin / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("", encoding="utf-8")
                self.release(f"test-host-v{number}", self.commit(f"with {name}"))
                self.refused()
                self.assertIn(f"files that Ansible loads because of where they lie: {name}\n", self.out.getvalue())
                path.unlink()
        self.release("test-host-v9", self.commit("without them"))
        self.assertEqual(0, self.run_pull(), self.out.getvalue())

    def test_a_missing_pinned_key_refuses_before_anything_is_fetched(self):
        self.release("test-host-v1", self.first)
        self.paths.public_key.unlink()
        self.refused(result="refused_no_key")
        self.assertFalse(self.paths.repo.exists())

    def test_a_pinned_key_others_can_write_is_refused(self):
        self.release("test-host-v1", self.first)
        os.chmod(self.paths.public_key, 0o664)
        self.refused(result="refused_no_key")

    def test_a_lightweight_or_missing_signature_tag_is_refused(self):
        self.release("test-host-v1", self.first, annotated=False)
        sh("git", "tag", "test-host-v2", self.first, cwd=self.origin)  # no signature tag at all
        self.refused()
        self.assertIn("REFUSED test-host-v2: it has no signature tag", self.out.getvalue())
        self.assertIn("REFUSED test-host-v1: the signature tag is not an annotated tag", self.out.getvalue())

    def test_an_older_valid_tag_is_taken_when_the_newest_does_not_verify(self):
        second = self.commit("second")
        self.release("test-host-v1", self.first)
        self.release("test-host-v2", second, key=self.other_key)
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(1, self.applied()["sequence"])
        self.assertIn("REFUSED test-host-v2", self.out.getvalue())

    def test_a_commit_that_does_not_descend_from_the_applied_one_is_refused(self):
        second = self.commit("second")
        self.release("test-host-v1", second)
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.log_file.write_text("", encoding="utf-8")
        self.release("test-host-v2", self.first)  # on main, signed, higher sequence, but an older commit
        self.assertEqual(1, self.run_pull())
        self.assertEqual([], self.calls())
        self.assertEqual(1, self.applied()["sequence"])
        self.assertIn("does not descend from the applied commit", self.out.getvalue())

    def test_an_unreadable_applied_record_refuses(self):
        self.release("test-host-v1", self.first)
        self.paths.state_dir.mkdir(parents=True)
        self.paths.applied.write_text("{not json", encoding="utf-8")
        self.assertEqual(1, self.run_pull())
        self.assertEqual([], self.calls())

    def test_a_failed_converge_records_nothing_and_is_tried_again(self):
        self.release("test-host-v1", self.first)
        self.set_codes(nft=1, converge=[2])
        self.assertEqual(1, self.run_pull())
        self.assertIsNone(self.applied())
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(1, self.applied()["sequence"])

    def test_a_failed_plan_phase_runs_nothing_else(self):
        self.release("test-host-v1", self.first)
        self.set_codes(nft=1, plan=[4])
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan"], self.names())

    def test_a_plan_the_playbook_did_not_write_is_refused(self):
        self.release("test-host-v1", self.first)
        self.plan_file.unlink()
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan"], self.names())

    def test_the_metrics_file(self):
        self.release("test-host-v4", self.first)
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        text = (self.paths.textfile_dir / "relay_agent_host_pull.prom").read_text(encoding="utf-8")
        self.assertIn("relay_agent_host_pull_applied_sequence 4\n", text)
        self.assertIn('relay_agent_host_pull_last_result{result="applied"} 1\n', text)
        self.assertIn('relay_agent_host_pull_last_result{result="refused"} 0\n', text)
        # The alert RelayAgentHostPullNotCurrent reads the results `applied` and `current` and the time of the run.
        self.assertIn('relay_agent_host_pull_last_result{result="current"} 0\n', text)
        self.assertRegex(text, r"(?m)^relay_agent_host_pull_last_run_timestamp_seconds \d+$")
        self.assertIn("relay_agent_host_pull_sdn_guard_state 0\n", text)


class NetworkProtocol(Scratch):
    def setUp(self):
        super().setUp()
        self.release("test-host-v1", self.first)
        self.network_plan()

    # Ten minutes, and the three that an alert may take to be delivered.
    WAIT = 780
    CHANGE = "ai-node3-v1-20270115T0800Z"

    def test_notice_first_then_wait_then_arm_load_check_cancel_enable(self):
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(["plan"], self.names(), "the first run raises the notice and does nothing else")
        self.assertEqual(({"change_id": self.CHANGE, "phase": "before"}, 1_800_000_000 + self.WAIT), self.change())
        self.assertIsNone(self.applied())

        for seconds in (60, 599, 600, self.WAIT - 1):
            self.log_file.write_text("", encoding="utf-8")
            self.clock[0] = 1_800_000_000.0 + seconds
            self.assertEqual(0, self.run_pull())
            self.assertEqual(["plan"], self.names(), f"no network-changing run {seconds} s after the notice")
            self.assertEqual("before", self.change()[0]["phase"])
            self.assertIsNone(self.applied())

        self.log_file.write_text("", encoding="utf-8")
        self.clock[0] = 1_800_000_000.0 + self.WAIT
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(["plan", "stage", "deadman arm", "converge", "health", "deadman cancel", "converge", "record"], self.names())
        self.assertEqual(1, self.applied()["sequence"])
        self.assertEqual("a" * 64, self.applied()["network_sha256"])
        self.assertNotIn("notice", self.state())
        self.assertEqual(({"change_id": self.CHANGE, "phase": "after", "outcome": "applied"},
                          1_800_000_000 + self.WAIT), self.change())

    def test_the_journal_says_that_no_vm_may_start_while_the_table_is_on_trial(self):
        """Between the two converges the deadline stop does not know the new table yet, and on a first load it is not there."""
        self.notified()
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        text = self.out.getvalue()
        order = [text.index(needle) for needle in (
            "THE TABLE IS ON TRIAL: no agent VM may start on this host", "the dead-man timer is cancelled",
            "the trial is over: the table is loaded at every boot and the deadline stop watches it", "APPLIED ")]
        self.assertEqual(sorted(order), order, text)

    def test_a_second_converge_that_fails_says_that_the_host_is_not_ready(self):
        self.notified()
        self.set_codes(nft=1, converge=[0, 2])
        self.assertEqual(1, self.run_pull())
        self.assertIn("the second converge failed: the table is loaded and not enabled at boot, and the deadline stop does not "
                      "watch it. No agent VM may start on this host", self.out.getvalue())
        self.assertIsNone(self.applied())
        self.assertNotIn("blocked", self.state(), "the next run goes on where this one stopped")

    def test_a_reading_of_the_other_rules_that_fails_is_said_and_undoes_nothing(self):
        self.notified()
        self.set_codes(nft=1, **{"relay-agent-outer-filter:record": 2})
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual("record", self.names()[-1])
        self.assertEqual(1, self.applied()["sequence"])
        self.assertIn("no new reading of the host's other rules (exit 2)", self.out.getvalue())

    def test_the_notice_waits_ten_minutes_after_the_alert_can_be_delivered(self):
        """The lead is what the estate's own files say an alert takes, at least."""
        monitoring = ROOT / "kubernetes/apps/infrastructure/monitoring"
        monitors = yaml.safe_load_all((monitoring / "proxmox-node.yaml").read_text(encoding="utf-8"))
        (interval,) = [row["interval"] for doc in monitors if doc["kind"] == "ServiceMonitor"
                       for row in doc["spec"]["endpoints"]]
        stack = yaml.safe_load((monitoring / "kube-prometheus-stack.yaml").read_text(encoding="utf-8"))["spec"]["values"]
        # The chart's default, which nobody here overrides.
        self.assertNotIn("evaluationInterval", json.dumps(stack["prometheus"]))
        route = stack["alertmanager"]["config"]["route"]
        (own,) = [row for row in route["routes"] if any("HostNetworkChange" in m for m in row["matchers"])]
        waits = [interval, "30s", own.get("group_wait", route["group_wait"])]
        self.assertEqual(["30s"] * 3, waits)
        self.assertGreaterEqual(pull.ALERT_LEAD_S, sum(int(text.removesuffix("s")) for text in waits))
        self.assertEqual(10, pull.MIN_NOTICE_MINUTES)

    def test_a_timer_run_always_falls_into_the_window_of_a_notice(self):
        """The longest interval the role allows, with the longest notice: the notice is not too old by then."""
        self.network_plan(notice_minutes=120)
        self.assertEqual(0, self.run_pull())
        first = self.change()[0]["change_id"]
        self.clock[0] += 120 * 60 + pull.ALERT_LEAD_S + 480 + 120
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual({"change_id": first, "phase": "after", "outcome": "applied"}, self.change()[0])

    def test_no_change_when_the_hosts_exporter_does_not_serve_the_notice(self):
        self.exporter = False
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan"], self.names())
        self.assertIn("is not served by this host's node_exporter", self.out.getvalue())
        self.assertNotIn("notice", self.state(), "the ten minutes did not start")
        self.assertIsNone(self.change())
        self.clock[0] += 3600
        self.assertEqual(1, self.run_pull())
        self.assertNotIn("converge", self.names())
        # ... and it starts over when the exporter is back.
        self.exporter = True
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual("before", self.change()[0]["phase"])
        # An exporter that goes away afterwards holds the change too.
        self.exporter = False
        self.clock[0] += self.WAIT
        self.log_file.write_text("", encoding="utf-8")
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan"], self.names())
        self.assertIsNone(self.applied())

    def test_a_disk_that_no_guest_names_is_counted_and_nothing_is_deleted(self):
        metric = self.paths.textfile_dir / "relay_agent_host_pull.prom"

        def count(lvs=""):
            (self.stubs / "lvs").write_text(f"#!/bin/sh\necho \"lvs $*\" >> {self.tmp / 'lvs.log'}\n{lvs}\n", encoding="utf-8")
            os.chmod(self.stubs / "lvs", 0o755)
            pull.write_metrics(self.ctx, "current")
            found = re.search(r"(?m)^relay_agent_host_pull_orphan_volumes (\S+)$", metric.read_text(encoding="utf-8"))
            return found and int(found[1])

        self.assertIsNone(count("exit 5"), "a host without the store has no such series, and is not asked")
        self.assertFalse((self.tmp / "lvs.log").exists())
        self.paths.store.write_text('{"vg": "relayagent", "lower": 9100, "upper": 9199}', encoding="utf-8")
        self.assertEqual(count("true"), -1, "without the guests' files every disk would look like an orphan")
        for node, vmid, text in (("ai-node3", 9101, "scsi0: relay-agent-vm:vm-9101-disk-0,size=8G\n"),
                                 ("ai-node1", 9102, "[snap]\nunused0: relay-agent-vm:vm-9102-disk-1\n"),
                                 ("ai-node3", 9110, "scsi0: relay-agent-vm:vm-9110-disk-10,size=8G\n")):
            path = self.paths.guests / node / "qemu-server" / f"{vmid}.conf"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        volumes = "vmdisks image vm-9101-disk-0 vm-9102-disk-1 vm-9110-disk-10"
        self.assertEqual(count(f"printf '  %s\\n' {volumes} vm-9200-disk-0 base-9300-disk-0"), 0, "another band is not ours")
        self.assertEqual(count(f"printf '  %s\\n' {volumes} vm-9110-disk-1 vm-9150-cloudinit"), 2)
        self.assertIn("(nothing is deleted): vm-9110-disk-1 vm-9150-cloudinit", self.out.getvalue())
        self.assertEqual(count("exit 5"), -1)
        self.assertEqual({"lvs --noheadings --options lv_name relayagent"},
                         set((self.tmp / "lvs.log").read_text(encoding="utf-8").splitlines()))

    def test_no_change_when_the_notice_cannot_be_written(self):
        self.paths.textfile_dir.rmdir()
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan"], self.names())
        self.assertIn("the notice could not be written", self.out.getvalue())
        self.assertNotIn("notice", self.state())

    def test_the_rule_sets_before_and_after_and_their_difference_are_logged(self):
        self.notified()
        os.environ["STUB_CONVERGE_LOADS"] = "table inet relay_agent_outer {\n}\n"
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        text = self.out.getvalue()
        order = [text.index(needle) for needle in (
            f"RULE SET before {self.CHANGE}: 4 lines, sha256 ", "before| table ip filter {",
            "dead-man timer is armed", f"RULE SET after {self.CHANGE}: 6 lines, sha256 ", "after| table ip filter {",
            "after| table inet relay_agent_outer {", f"RULE SET DIFFERENCE {self.CHANGE}: ",
            "diff| +table inet relay_agent_outer {", f"REPORT {self.CHANGE}: alert HostNetworkChange, phase after, applied")]
        self.assertEqual(sorted(order), order, text)
        # Read before anything is armed or loaded, and with no counter in it, or every line would differ.
        calls = [" ".join([call["tool"], *call.get("argv", [])]) for call in self.calls()]
        listing = "nft --stateless list ruleset"
        self.assertEqual(2, calls.count(listing))
        self.assertLess(calls.index(listing), calls.index("relay-agent-outer-filter deadman arm"))
        # What the playbook changes in files is its own --diff output, in the same journal.
        self.assertTrue(all("--diff" in call["argv"] for call in self.calls() if call["tool"] == "ansible-playbook"))

    def test_no_change_without_the_rule_set_before_and_red_without_the_one_after(self):
        self.notified()
        self.set_codes(nft=1, ruleset=[1])
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan"], self.names())
        self.assertIn("nothing was changed", self.out.getvalue())
        self.assertNotIn("blocked", self.state())
        self.log_file.write_text("", encoding="utf-8")
        self.set_codes(nft=1, ruleset=[0, 1])
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan", "stage", "deadman arm", "converge"], self.names(), "the timer is left to fire")
        self.assertIn("cannot be read", self.state()["blocked"]["reason"])
        self.assertEqual("failed", self.change()[0]["outcome"])

    def test_no_change_when_the_interfaces_file_cannot_be_read_before(self):
        """Without that reading the health check would leave "interfaces unchanged" out, and could still be green."""
        self.notified()
        text = self.paths.interfaces.read_text(encoding="utf-8")
        self.paths.interfaces.unlink()
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan"], self.names(), "nothing is staged, armed or converged")
        self.assertIn("etc/network/interfaces cannot be read", self.out.getvalue())
        self.assertNotIn("blocked", self.state(), "the next run tries again")
        self.paths.interfaces.write_text(text, encoding="utf-8")
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(1, self.applied()["sequence"])

    def test_an_announced_change_that_will_not_run_is_reported_as_withdrawn(self):
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual("before", self.change()[0]["phase"])
        # The tag is gone from the mirror before its time.
        sh("git", "tag", "-d", "test-host-v1", cwd=self.origin)
        self.clock[0] += 300
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual({"change_id": self.CHANGE, "phase": "after", "outcome": "withdrawn"}, self.change()[0])
        self.assertNotIn("notice", self.state())
        self.assertIsNone(self.applied())
        # A newer release that changes no network takes the place of an announced one.
        self.release("test-host-v2", self.first)
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual("before", self.change()[0]["phase"])
        self.release("test-host-v3", self.first)
        self.write_plan()
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(("after", "withdrawn"), (self.change()[0]["phase"], self.change()[0]["outcome"]))
        self.assertTrue(self.change()[0]["change_id"].startswith("ai-node3-v2-"))
        self.assertEqual(3, self.applied()["sequence"])

    def test_a_damaged_clone_costs_a_run_and_not_the_notice(self):
        self.notified()
        real = self.ctx.runner

        def runner(argv, **options):
            if argv[-3:-1] == ["cat-file", "tag"]:
                (self.paths.repo / ".git/index.lock").write_bytes(b"")
                return pull.Result(128, "", "error: the object file is empty")
            return real(argv, **options)

        self.ctx.runner = runner
        self.assertEqual(1, self.run_pull())
        self.assertEqual([], self.names())
        self.assertIn("THE CLONE IS DAMAGED: it holds .git/index.lock", self.out.getvalue())
        self.assertFalse(self.paths.repo.exists())
        self.assertEqual("before", self.change()[0]["phase"])
        self.ctx.runner = real
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual({"change_id": self.CHANGE, "phase": "after", "outcome": "applied"}, self.change()[0])

    def test_a_release_cannot_shorten_the_notice_below_ten_minutes(self):
        self.network_plan(notice_minutes=1)
        self.assertEqual(0, self.run_pull())
        self.clock[0] += self.WAIT - 1
        self.log_file.write_text("", encoding="utf-8")
        self.assertEqual(0, self.run_pull())
        self.assertEqual(["plan"], self.names())

    def notified(self):
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.clock[0] += self.WAIT + 1
        self.log_file.write_text("", encoding="utf-8")

    def test_a_table_that_is_away_does_not_hide_that_another_cannot_be_read(self):
        """The role asks for every table and fails at that one. Under an armed timer that is a red network step, and it needs a newer
        tag. Asked here first it costs one run."""
        self.notified()
        announced, notice = self.change(), self.state()["notice"]
        for index, (family, name) in enumerate(pull.OUTER_TABLES):
            for others in {0, 1}:
                with self.subTest(family, others=others):
                    self.log_file.write_text("", encoding="utf-8")
                    self.set_codes(nft=others, **{f"nft:list table {family} {name}": "Error: cache initialization failed"})
                    self.assertEqual(1, self.run_pull())
                    self.assertEqual(["plan"], self.names(), "nothing is staged, armed or loaded")
                    self.assertIn(f"whether the table {family} {name} is loaded cannot be read", self.out.getvalue())
                    self.assertEqual((announced, {"notice": notice}), (self.change(), self.state()))
        self.set_codes(nft=1)
        self.log_file.write_text("", encoding="utf-8")
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(["plan", "stage", "deadman arm", "converge", "health", "deadman cancel", "converge", "record"], self.names())
        self.assertEqual({**announced[0], "phase": "after", "outcome": "applied"}, self.change()[0])

    def test_a_run_that_was_killed_while_the_timer_was_armed_is_never_taken_for_applied(self):
        """Its table is in the kernel, so the next run would load nothing, find all green and record the release. Then the
        timer fires and takes the table away."""
        self.notified()

        def killed(*_args, **_kwargs):
            raise KeyboardInterrupt

        self.ctx.health = killed
        with self.assertRaises(KeyboardInterrupt):
            self.run_pull()
        self.assertEqual(["plan", "stage", "deadman arm", "converge"], self.names())
        self.ctx.health = self.fake_health
        self.set_codes(nft=0)
        self.log_file.write_text("", encoding="utf-8")
        self.assertEqual(1, self.run_pull())
        self.assertEqual([], self.names(), "nothing is converged and the timer is left to fire")
        self.assertIsNone(self.applied())
        self.assertEqual({"change_id": self.CHANGE, "phase": "after", "outcome": "failed"}, self.change()[0])
        self.assertEqual(1, self.run_pull())
        self.assertIn("result blocked", self.out.getvalue())
        self.assertNotIn("loading", self.state())

    def test_red_health_does_not_cancel_and_the_release_is_not_tried_again(self):
        self.notified()
        self.green = False
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan", "stage", "deadman arm", "converge", "health"], self.names())
        self.assertNotIn("deadman cancel", self.names())
        self.assertIsNone(self.applied(), "last-good stays as it was")
        self.assertEqual(1, self.state()["blocked"]["sequence"])
        self.assertEqual({"change_id": self.CHANGE, "phase": "after", "outcome": "failed"}, self.change()[0])
        self.green = True
        self.log_file.write_text("", encoding="utf-8")
        self.assertEqual(1, self.run_pull())
        self.assertEqual([], self.names(), "a red release is not tried again")
        self.assertIn("result blocked", self.out.getvalue())
        self.assertNotIn("RULE SET left", self.out.getvalue(), "the timer may not have fired yet")
        # Once the timer has surely fired, what the host is left with is logged, one time.
        for _ in range(2):
            self.clock[0] += pull.UNDONE_AFTER_S
            self.assertEqual(1, self.run_pull())
        self.assertEqual(1, self.out.getvalue().count("RULE SET left test-host-v1: 4 lines"))
        self.assertGreater(pull.UNDONE_AFTER_S, 600)
        # a newer tag is tried, with a notice of its own
        self.log_file.write_text("", encoding="utf-8")
        self.release("test-host-v2", self.first)
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(["plan"], self.names())
        self.assertEqual("before", self.change()[0]["phase"])
        self.assertTrue(self.change()[0]["change_id"].startswith("ai-node3-v2-"))

    def test_a_failed_converge_under_the_timer_does_not_cancel(self):
        self.notified()
        self.set_codes(nft=1, converge=[2])
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan", "stage", "deadman arm", "converge"], self.names())
        self.assertIsNone(self.applied())
        self.assertIn("blocked", self.state())
        self.assertIn(f"RULE SET after {self.CHANGE}", self.out.getvalue(), "also after a converge that failed")
        self.assertEqual("failed", self.change()[0]["outcome"])

    def test_no_converge_when_the_timer_cannot_be_armed(self):
        self.notified()
        self.set_codes(nft=1, **{"relay-agent-outer-filter:deadman arm": 1})
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan", "stage", "deadman arm"], self.names())
        self.assertNotIn("blocked", self.state())

    def test_a_cancel_that_is_not_good_blocks_the_release(self):
        """1: a table is away or another rule moved. 3: no timer is armed any more, so nobody has judged them."""
        for sequence, code in ((1, 1), (2, 3)):
            with self.subTest(code):
                if sequence == 2:
                    self.release("test-host-v2", self.first)
                self.set_codes(nft=1)
                self.notified()
                self.set_codes(nft=1, **{"relay-agent-outer-filter:deadman cancel": code})
                self.assertEqual(1, self.run_pull())
                self.assertEqual(["plan", "stage", "deadman arm", "converge", "health", "deadman cancel"], self.names())
                self.assertIsNone(self.applied())
                self.assertEqual(sequence, self.state()["blocked"]["sequence"])
                self.assertIn("result network_red, exit 1\n", self.out.getvalue()[-60:])

    def test_a_stale_notice_is_raised_again_as_another_change(self):
        self.assertEqual(0, self.run_pull())
        self.clock[0] += 61 * 60
        self.log_file.write_text("", encoding="utf-8")
        self.assertEqual(0, self.run_pull())
        self.assertEqual(["plan"], self.names())
        self.assertEqual(({"change_id": "ai-node3-v1-20270115T0901Z", "phase": "before"},
                          1_800_000_000 + 61 * 60 + self.WAIT), self.change())

    def test_what_comes_from_outside_is_here_before_the_timer_counts(self):
        """A package mirror that is slow or away costs a run, never minutes of the trial."""
        self.notified()
        self.set_codes(nft=1, stage=[2])
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan", "stage"], self.names(), "nothing is armed and nothing is loaded")
        self.assertNotIn("blocked", self.state())
        self.assertIn("nothing was armed and nothing was loaded; the next run tries again", self.out.getvalue())
        self.log_file.write_text("", encoding="utf-8")
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertLess(self.names().index("stage"), self.names().index("deadman arm"))
        self.assertEqual(1, self.names().count("stage"), "the second converge needs nothing more")

    def test_a_host_that_never_had_the_tool_is_staged_before_arming(self):
        tool = self.root / "usr/local/sbin/relay-agent-outer-filter"
        self.network_plan(outer_filter_tool_path=str(tool))
        os.environ["STUB_STAGE_INSTALLS"] = f"{self.tool}={tool}"
        self.notified()
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(["plan", "stage", "deadman arm", "converge", "health", "deadman cancel", "converge", "record"],
                         self.names())

    def equal_file(self):
        """The file of the outer filter that is installed on the host is the one of the release."""
        self.release("test-host-v2", self.commit("second"))
        self.paths.outer_installed.parent.mkdir(parents=True)
        shutil.copy(self.table, self.paths.outer_installed)

    def test_a_table_that_is_loaded_and_equal_needs_no_timer(self):
        # dnsmasq or the SDN guard changes; the table is in the kernel and equal to the release's file.
        self.equal_file()
        self.set_codes(nft=0)
        self.notified()
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(["plan", "stage", "converge", "health", "record"], self.names())
        self.assertEqual(2, self.applied()["sequence"])

    def test_one_table_that_is_gone_is_a_load_under_the_timer(self):
        """The role loads the file again then, and refuses to without an armed timer: both have to say the same."""
        rendered = (ROOT / pull.OUTER_TABLE_IN_CHECKOUT).read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(?m)^table (\w+) (\w+) \{$", rendered), [tuple(name) for name in pull.OUTER_TABLES])
        self.equal_file()
        self.assertEqual(0, self.run_pull(), self.out.getvalue())  # the notice; the release's files are on the host
        for family, name in pull.OUTER_TABLES:
            with self.subTest(family):
                self.set_codes(nft=0)
                self.assertFalse(pull.outer_needs_load(self.ctx))
                self.set_codes(nft=0, **{f"nft:list table {family} {name}": 1})
                self.assertTrue(pull.outer_needs_load(self.ctx))

    def test_a_table_that_cannot_be_read_is_not_taken_for_one_that_is_gone(self):
        self.equal_file()
        self.set_codes(nft=0)
        self.notified()
        for family, name in pull.OUTER_TABLES:
            with self.subTest(family):
                self.log_file.write_text("", encoding="utf-8")
                self.set_codes(nft=0, **{f"nft:list table {family} {name}": "Error: cache initialization failed"})
                self.assertEqual(1, self.run_pull())
                self.assertEqual(["plan"], self.names(), "nothing is armed, loaded or converged")
                self.assertIn(f"whether the table {family} {name} is loaded cannot be read", self.out.getvalue())
                self.assertNotIn("blocked", self.state(), "the next run tries again")
        # nft itself is not there: the same three words, and no answer either.
        missing = pull.Context(self.paths, hostname=HOST, out=self.out)
        missing.tool = lambda name: str(self.tmp / "no-such-program")
        with self.assertRaises(pull.Stop):
            pull.outer_needs_load(missing)

    def test_an_idle_network_needs_no_notice(self):
        self.write_plan()
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(["plan", "converge"], self.names())
        self.assertIsNone(self.change())
        self.assertIn("RULE SET DIFFERENCE test-host-v1: none", self.out.getvalue(), "read and compared all the same")

    def test_the_same_network_inputs_in_a_later_release_need_no_notice(self):
        self.notified()
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.release("test-host-v2", self.first)
        self.log_file.write_text("", encoding="utf-8")
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(["plan", "stage", "converge", "record"], self.names())
        self.assertEqual(2, self.applied()["sequence"])


class LiveInputs(Scratch):
    """Step 8: the applied release is converged again when the host moved under it, without a new tag."""

    VNET = "tstvnet1"  # a test-only name; the real one is this host's row of vnets.yaml

    def setUp(self):
        super().setUp()
        self.release("test-host-v1", self.first)

    def bridge(self):
        (self.root / "sys/class/net" / self.VNET / "bridge").mkdir(parents=True)

    def later(self, seconds):
        self.log_file.write_text("", encoding="utf-8")
        self.clock[0] += seconds
        return self.run_pull()

    def apply_network_release(self, **plan):
        self.network_plan(network_inputs={"vnet": self.VNET}, **plan)
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.assertEqual(0, self.later(780), self.out.getvalue())
        self.assertEqual(1, self.applied()["sequence"], self.out.getvalue())

    def test_the_applied_record_carries_the_live_reading_taken_after_the_converge(self):
        self.apply_network_release()
        live = self.applied()["live"]
        self.assertEqual({"vnet": self.VNET, "outer_filter_state": "present"}, live["watch"])
        self.assertEqual({"vnet_bridge": False, "outer_table_loaded": True}, live["reading"])
        self.assertEqual(pull.live_sha256(live["reading"]), live["sha256"])

    def test_a_release_without_its_tables_in_the_kernel_is_not_recorded(self):
        """As a record that would be the normal state from then on: no later run would find a difference."""
        self.apply_network_release()
        self.release("test-host-v2", self.first)
        self.set_codes(nft=0, gone_after_converge=True)
        self.assertEqual(1, self.later(3600))
        self.assertEqual(["plan", "stage", "converge"], self.names())
        self.assertIn("the tables of the outer filter are not in the kernel; nothing is recorded as applied", self.out.getvalue())
        self.assertEqual(1, self.applied()["sequence"])
        # The next run finds them gone, and loads them as every load: announced, and under the timer.
        self.assertEqual(0, self.later(300), self.out.getvalue())
        self.set_codes(nft=1)
        self.assertEqual(0, self.later(780), self.out.getvalue())
        self.assertIn("deadman arm", self.names())
        self.assertEqual((2, True), (self.applied()["sequence"], self.applied()["live"]["reading"]["outer_table_loaded"]))

    def test_the_end_of_an_announced_change_looks_at_the_tables_too(self):
        self.apply_network_release()
        self.bridge()
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        before = self.applied()
        self.set_codes(nft=0, gone_after_converge=True)
        self.assertEqual(1, self.later(780))
        self.assertEqual(["plan", "stage", "converge", "health"], self.names())
        self.assertEqual(before, self.applied())
        self.assertEqual("before", self.change()[0]["phase"], "and it is not reported as applied")

    def test_a_newer_release_on_a_host_whose_table_is_gone_loads_it_as_an_announced_change(self):
        """It has the inputs of the applied one, so nothing but the look at the host says that its converge has to load."""
        self.apply_network_release()
        self.release("test-host-v2", self.first)
        self.set_codes(nft=1)
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual(["plan"], self.names())
        self.assertEqual("before", self.change()[0]["phase"])
        self.assertTrue(self.change()[0]["change_id"].startswith("ai-node3-v2-"))
        self.assertIn("test-host-v2 has the network inputs of test-host-v1, and this host is not as that one left it", self.out.getvalue())
        self.assertEqual(0, self.later(780), self.out.getvalue())
        self.assertEqual(["plan", "stage", "deadman arm", "converge", "health", "deadman cancel", "converge", "record"], self.names())
        self.assertEqual(2, self.applied()["sequence"])

    def test_a_newer_release_on_a_host_with_a_new_bridge_is_an_announced_change(self):
        self.apply_network_release()
        self.release("test-host-v2", self.first)
        self.bridge()
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual(["plan"], self.names())
        self.assertEqual("before", self.change()[0]["phase"])
        self.assertEqual(0, self.later(780), self.out.getvalue())
        self.assertEqual(["plan", "stage", "converge", "health", "record"], self.names())
        self.assertEqual((2, True), (self.applied()["sequence"], self.applied()["live"]["reading"]["vnet_bridge"]))

    def test_a_newer_release_on_a_host_whose_table_file_is_damaged_is_an_announced_change(self):
        """The tables are in the kernel as recorded. The role loads all the same, because the file differs."""
        self.apply_network_release()
        self.paths.outer_installed.write_text("", encoding="utf-8")
        self.release("test-host-v2", self.first)
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual(["plan"], self.names())
        self.assertTrue(self.change()[0]["change_id"].startswith("ai-node3-v2-"))
        self.assertEqual(0, self.later(780), self.out.getvalue())
        self.assertEqual(["plan", "stage", "deadman arm", "converge", "health", "deadman cancel", "converge", "record"], self.names())
        self.assertEqual(2, self.applied()["sequence"])

    def test_a_newer_release_that_finds_a_repair_half_done_is_an_announced_change(self):
        """The table is loaded and equal, and nobody has said yet that the host is ready."""
        self.apply_network_release()
        self.set_codes(nft=1, converge=[0, 2])
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual(1, self.later(780))
        self.release("test-host-v2", self.first)
        self.assertEqual(0, self.later(300), self.out.getvalue())
        self.assertEqual(["plan"], self.names())
        self.assertEqual("before", self.change()[0]["phase"])
        self.assertTrue(self.change()[0]["change_id"].startswith("ai-node3-v2-"))
        self.assertEqual(0, self.later(780), self.out.getvalue())
        self.assertEqual(["plan", "stage", "converge", "health", "record"], self.names())
        self.assertEqual((2, "applied", {}), (self.applied()["sequence"], self.change()[0]["outcome"], self.state()))

    def test_a_repair_whose_second_converge_failed_is_finished_under_the_same_notice(self):
        """The table is in the kernel again and the record names this release, so nothing else shows that something is left."""
        self.apply_network_release()
        self.set_codes(nft=1, converge=[0, 2])
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        announced = self.change()[0]["change_id"]
        self.assertEqual(1, self.later(780))
        self.assertEqual("converge", self.names()[-1])
        self.assertIn("the second converge failed", self.out.getvalue())
        self.assertEqual("test-host-v1", self.state()["unfinished"]["tag"])
        self.assertEqual(0, self.later(300), self.out.getvalue())
        self.assertIn("NOT FINISHED: test-host-v1, its table is loaded, and the converge after the trial is not through",
                      self.out.getvalue())
        self.assertEqual(["plan", "stage", "converge", "health", "record"], self.names())
        self.assertEqual({"change_id": announced, "phase": "after", "outcome": "applied"}, self.change()[0])
        self.assertEqual({}, self.state())
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual([], self.names(), "and it is done")

    def test_a_read_that_fails_after_the_cancel_costs_no_second_notice(self):
        """Whichever of them it is: the table is loaded and proven, and the next run ends the change that was announced."""
        self.apply_network_release()
        real, failed = self.ctx.runner, 0
        for nth in range(1, 8):
            self.set_codes(nft=1)
            self.assertEqual(0, self.later(3600), self.out.getvalue())
            self.assertEqual("before", self.change()[0]["phase"])
            announced, asked = self.change()[0]["change_id"], []

            def runner(argv, nth=nth, asked=asked, **options):
                if asked and list(argv[1:3]) == ["list", "table"]:
                    asked.append(argv)
                    if len(asked) == nth + 1:
                        return pull.Result(1, "", "Error: cache initialization failed")
                if list(argv[1:]) == ["deadman", "cancel"]:
                    asked.append(argv)
                return real(argv, **options)

            self.ctx.runner = runner
            code = self.later(780)
            self.ctx.runner = real
            if code:
                failed += 1
                with self.subTest(f"reading {nth} after the cancel"):
                    self.assertEqual(0, self.later(300), self.out.getvalue())
                    self.assertEqual(["plan", "stage", "converge", "health", "record"], self.names())
                    self.assertEqual({"change_id": announced, "phase": "after", "outcome": "applied"}, self.change()[0])
            self.later(780)  # so that what a wrong run left does not reach the next round
        self.assertEqual(len(pull.OUTER_TABLES), failed, "only the look before the record is left")
        self.assertEqual({}, self.state())

    def test_a_repair_that_a_power_cut_ended_before_the_second_converge_is_finished(self):
        self.apply_network_release()
        self.set_codes(nft=1)
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        real, seen = self.ctx.runner, []

        def cut(argv, **options):
            seen.append(argv)
            if len([True for call in seen if call[0].endswith("ansible-playbook")]) == 4:  # plan, stage, converge, and this one
                raise KeyboardInterrupt
            return real(argv, **options)

        self.ctx.runner = cut
        with self.assertRaises(KeyboardInterrupt):
            self.later(780)
        self.assertEqual("deadman cancel", self.names()[-1])
        self.ctx.runner = real
        # The unit was not enabled at boot yet: the tables are gone again, which is another change than the announced one.
        self.set_codes(nft=1)
        self.assertEqual(0, self.later(300), self.out.getvalue())
        self.assertEqual(["plan"], self.names())
        self.assertEqual(0, self.later(780), self.out.getvalue())
        self.assertEqual(["plan", "stage", "deadman arm", "converge", "health", "deadman cancel", "converge", "record"], self.names())
        self.assertEqual({}, self.state())

    def says_blocked(self):
        """The applied release ended red and the tables are in the kernel as recorded: that alone makes no host current."""
        self.set_codes(nft=0)
        for _ in range(3):
            self.assertEqual(1, self.later(300))
            self.assertEqual([], self.names())
            self.assertIn("result blocked, exit 1\n", self.out.getvalue()[-60:])
        self.assertEqual("failed", self.change()[0]["outcome"])
        # A newer tag ends it, with a notice of its own.
        self.release("test-host-v2", self.first)
        self.assertEqual(0, self.later(300), self.out.getvalue())
        self.assertEqual(["plan"], self.names())
        self.assertEqual(0, self.later(780), self.out.getvalue())
        self.assertEqual((2, "applied", {}), (self.applied()["sequence"], self.change()[0]["outcome"], self.state()))

    def test_a_repair_whose_second_converge_failed_twice_is_blocked_and_not_current(self):
        self.apply_network_release()
        self.set_codes(nft=1, converge=[0, 2, 2])
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual(1, self.later(780))
        self.assertEqual(1, self.later(300))
        self.assertIn("result network_red", self.out.getvalue())
        self.says_blocked()

    def test_a_repair_that_is_killed_right_after_the_cancel_is_blocked_and_not_current(self):
        self.apply_network_release()
        self.set_codes(nft=1)
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        real = self.ctx.runner

        def cut(argv, **options):
            done = real(argv, **options)
            if list(argv[1:]) == ["deadman", "cancel"]:
                raise KeyboardInterrupt
            return done

        self.ctx.runner = cut
        with self.assertRaises(KeyboardInterrupt):
            self.later(780)
        self.ctx.runner = real
        self.assertEqual(1, self.later(300))
        self.assertIn("cut off before the dead-man timer was cancelled", self.out.getvalue())
        self.says_blocked()

    def test_a_change_under_way_is_not_called_withdrawn_while_a_newer_tag_waits_for_its_signature(self):
        self.apply_network_release()
        self.set_codes(nft=1, converge=[0, 2])
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        announced = self.change()[0]["change_id"]
        self.assertEqual(1, self.later(780))
        sh("git", "tag", "test-host-v2", self.first, cwd=self.origin)
        self.assertEqual(1, self.later(300))
        self.assertIn("result refused", self.out.getvalue())
        self.assertEqual({"change_id": announced, "phase": "before"}, self.change()[0], "its table is loaded")
        sh("git", "tag", "-d", "test-host-v2", cwd=self.origin)
        self.assertEqual(0, self.later(300), self.out.getvalue())
        self.assertEqual({"change_id": announced, "phase": "after", "outcome": "applied"}, self.change()[0])

    def test_the_end_of_a_change_is_reported_by_the_next_run_when_a_cut_kept_it_back(self):
        """The alert of phase `before` has no end of its own: it fires until the metric says something else."""
        self.network_plan(network_inputs={"vnet": self.VNET})
        real = pull.announce

        def cut(outcome, after=False):
            def announce(ctx, change_id, phase, value, said=None):
                if after:
                    real(ctx, change_id, phase, value, said)
                if said == outcome:
                    raise KeyboardInterrupt
                real(ctx, change_id, phase, value, said)

            return mock.patch.object(pull, "announce", announce)

        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        with cut("applied"), self.assertRaises(KeyboardInterrupt):
            self.later(780)
        self.assertEqual(1, self.applied()["sequence"])
        announced = self.change()[0]
        self.assertEqual("before", announced["phase"])
        self.assertEqual(0, self.later(300), self.out.getvalue())
        self.assertEqual({**announced, "phase": "after", "outcome": "applied"}, self.change()[0])
        self.assertEqual([], self.names())
        # Announced, and cut off before the state says so. Then the host is as recorded again: nothing was changed.
        self.set_codes(nft=1)
        with cut(None, after=True), self.assertRaises(KeyboardInterrupt):
            self.later(3600)
        self.set_codes(nft=0)
        announced = self.change()[0]
        self.assertEqual("before", announced["phase"])
        self.assertEqual(0, self.later(300), self.out.getvalue())
        self.assertEqual({**announced, "phase": "after", "outcome": "withdrawn"}, self.change()[0])
        # A red one.
        self.set_codes(nft=1)
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        announced = self.change()[0]
        self.green = False
        with cut("failed"), self.assertRaises(KeyboardInterrupt):
            self.later(780)
        self.assertEqual("before", self.change()[0]["phase"])
        self.assertEqual(1, self.later(300))
        self.assertEqual({**announced, "phase": "after", "outcome": "failed"}, self.change()[0])
        # A red one that is cut off again, and a newer release with another change before the next run. That one announces it, and
        # its notice takes the place of the first, which gets no report of its own. The runbook says so, and where its end is.
        self.set_codes(nft=0)
        notices = []
        for number in (2, 3):
            self.release(f"test-host-v{number}", self.first)
            self.network_plan(network_sha256=str(number) * 64, network_inputs={"vnet": self.VNET})
            self.assertEqual(0, self.later(300), self.out.getvalue())
            notices.append(self.change()[0]["change_id"])
            if number == 2:
                with cut("failed"), self.assertRaises(KeyboardInterrupt):
                    self.later(780)
        self.assertEqual({"change_id": notices[1], "phase": "before"}, self.change()[0])
        text = self.out.getvalue()
        self.assertNotIn(f"REPORT {notices[0]}", text)
        between = text.split(f"NOTICE {notices[0]}")[1].split(f"NOTICE {notices[1]}")[0]
        self.assertIn("NETWORK STEP FAILED for test-host-v2", between)
        self.assertIn("**A notice that another one replaces ends without a report of its own:**",
                      " ".join(RUNBOOK.read_text(encoding="utf-8").split()))

    def test_a_change_of_the_network_whose_files_cannot_be_flushed_is_finished_by_the_next_run(self):
        """It is on the host and not in the record, so the next run ends it under the same notice and touches the network no more."""
        self.network_plan(network_inputs={"vnet": self.VNET})
        loads = ["deadman arm", "converge", "health", "deadman cancel", "converge"]
        for what, table, prepare, ran in (("a new release", 1, dict, loads), ("the applied one, for its table", 1, dict, loads),
                                          ("the applied one, for a bridge", 0, self.bridge, ["converge", "health"])):
            with self.subTest(what):
                prepare()
                self.set_codes(nft=table)
                recorded = self.applied()
                self.assertEqual(0, self.later(3600), self.out.getvalue())
                announced = self.change()[0]
                self.assertEqual("before", announced["phase"])
                self.set_codes(nft=table, sync=1)
                self.assertEqual(1, self.later(780))
                self.assertEqual(["plan", "stage", *ran], self.names(), "no new reading of the other rules either")
                self.assertIn("result failed, exit 1\n", self.out.getvalue()[-60:])
                self.assertEqual((recorded, announced), (self.applied(), self.change()[0]))
                self.assertEqual({"notice", "unfinished"}, set(self.state()))
                self.set_codes(nft=0)  # the table of that run is in the kernel
                self.assertEqual(0, self.later(300), self.out.getvalue())
                self.assertEqual(["plan", "stage", "converge", "health", "record"], self.names(), "no timer, and nothing is loaded")
                self.assertEqual({**announced, "phase": "after", "outcome": "applied"}, self.change()[0])
                self.assertEqual((1, {}), (self.applied()["sequence"], self.state()))

    def test_a_change_that_is_not_recorded_is_neither_called_withdrawn_nor_taken_back_without_a_notice(self):
        """No table is loaded in either, so no timer and no trial says that something of it is on the host."""
        self.apply_network_release()
        self.bridge()
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        announced = self.change()[0]
        self.set_codes(nft=0, sync=1)
        self.assertEqual(1, self.later(780))
        sh("git", "tag", "test-host-v2", self.first, cwd=self.origin)  # nobody has signed it yet
        self.assertEqual(1, self.later(300))
        self.assertIn("result refused, exit 1\n", self.out.getvalue()[-60:])
        self.assertEqual(announced, self.change()[0])
        sh("git", "tag", "-d", "test-host-v2", cwd=self.origin)
        self.set_codes(nft=0)
        self.assertEqual(0, self.later(300), self.out.getvalue())
        # Release 2 has other inputs, and release 3 those of the record again.
        self.release("test-host-v2", self.first)
        self.network_plan(network_sha256="b" * 64, network_inputs={"vnet": self.VNET})
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.set_codes(nft=0, sync=1)
        self.assertEqual(1, self.later(780))
        self.assertEqual(["plan", "stage", "converge", "health"], self.names())
        self.release("test-host-v3", self.first)
        self.network_plan(network_inputs={"vnet": self.VNET})
        self.set_codes(nft=0)
        self.assertEqual(0, self.later(300), self.out.getvalue())
        self.assertEqual(["plan"], self.names())
        self.assertEqual("before", self.change()[0]["phase"])
        self.assertTrue(self.change()[0]["change_id"].startswith("ai-node3-v3-"))

    def test_the_release_after_a_half_made_change_is_announced_whatever_it_wants(self):
        """The change loads no table, so no timer says that a part of it is on the host. The next release has the inputs of the
        record, and with every switch off it leaves that part where it is."""
        def killed(*_args, **_kwargs):
            raise KeyboardInterrupt

        number = 1
        for what, recorded in (("nothing", self.write_plan), ("the network as recorded", lambda: self.network_plan(outer_filter_state="off"))):
            for how in ("killed in its health check", "not flushed"):
                with self.subTest(how, next_release_wants=what):
                    if number > 1:
                        self.release(f"test-host-v{number}", self.first)
                    recorded()
                    self.assertEqual([0, 0], [self.later(780), self.later(780)], self.out.getvalue())
                    self.assertEqual((number, {}), (self.applied()["sequence"], self.state()))
                    self.release(f"test-host-v{number + 1}", self.first)
                    self.network_plan(outer_filter_state="off", network_sha256="b" * 64)
                    self.assertEqual(0, self.later(3600), self.out.getvalue())
                    if how == "not flushed":
                        self.set_codes(sync=1)
                        self.assertEqual(1, self.later(780))
                        self.set_codes()
                    else:
                        with mock.patch.object(self.ctx, "health", killed), self.assertRaises(KeyboardInterrupt):
                            self.later(780)
                    self.assertEqual(f"test-host-v{number + 1}", self.state()["unfinished"]["tag"])
                    self.release(f"test-host-v{number + 2}", self.first)
                    recorded()
                    self.assertEqual(0, self.later(300), self.out.getvalue())
                    self.assertEqual(["plan"], self.names())
                    self.assertEqual("before", self.change()[0]["phase"])
                    self.assertTrue(self.change()[0]["change_id"].startswith(f"ai-node3-v{number + 2}-"))
                    self.assertEqual(0, self.later(780), self.out.getvalue())
                    self.assertEqual((number + 2, "applied", {}), (self.applied()["sequence"], self.change()[0]["outcome"], self.state()))
                    number += 3

    def test_a_first_release_that_is_half_made_and_gone_ended_red_and_is_not_withdrawn(self):
        """There is no applied release that the host could go back to, so nothing runs any more."""
        self.network_plan(outer_filter_state="off")
        for number, outcome in ((1, "failed"), (2, "withdrawn")):
            with self.subTest(outcome):
                if number == 2:
                    self.release("test-host-v2", self.first)
                self.assertEqual(0, self.later(3600), self.out.getvalue())
                announced = self.change()[0]
                self.assertTrue(announced["change_id"].startswith(f"ai-node3-v{number}-"))
                if number == 1:
                    self.set_codes(sync=1)
                    self.assertEqual(1, self.later(780))
                    self.set_codes()
                sh("git", "tag", "-d", f"test-host-v{number}", cwd=self.origin)
                self.assertEqual(0, self.later(300), self.out.getvalue())
                self.assertEqual({**announced, "phase": "after", "outcome": outcome}, self.change()[0])
                self.assertIsNone(self.applied())

    def test_a_damaged_state_file_converges_the_applied_release_again(self):
        """It can have held a red change or one that was cut off, so the host is not taken for finished."""
        self.apply_network_release()
        for text in ("", "{", "[1]"):
            with self.subTest(text):
                self.paths.state.write_text(text, encoding="utf-8")
                self.assertEqual(0, self.later(3600), self.out.getvalue())
                self.assertEqual(["plan"], self.names())
                self.assertEqual("before", self.change()[0]["phase"])
                self.assertIn("NOT FINISHED: an earlier run, state.json was damaged. Converging test-host-v1 again.", self.out.getvalue())
                self.assertEqual(0, self.later(780), self.out.getvalue())
                self.assertEqual(["plan", "stage", "converge", "health", "record"], self.names())
                self.assertEqual("applied", self.change()[0]["outcome"])
                self.assertEqual({}, self.state())
                self.assertEqual(0, self.later(3600), self.out.getvalue())
                self.assertEqual([], self.names())

    def test_a_damaged_state_file_of_an_idle_host_costs_one_converge(self):
        self.write_plan()
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.paths.state.write_text("", encoding="utf-8")
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual(["plan", "converge"], self.names())
        self.assertIsNone(self.change())
        self.assertEqual({}, self.state())

    def test_nothing_newer_and_nothing_moved_runs_nothing(self):
        self.apply_network_release()
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual([], self.names(), "no plan phase, no converge, no notice")
        self.assertIn("result current", self.out.getvalue())

    def test_a_bridge_that_appears_after_the_release_converges_it_again_behind_a_notice(self):
        # The SDN apply comes after the first host release: the bridge did not exist when it was applied.
        self.set_codes(nft=0)  # the table is loaded and (below) equal: only the bridge moves
        self.paths.outer_installed.parent.mkdir(parents=True)
        self.apply_network_release(outer_filter_state="off")
        before = self.applied()
        self.bridge()
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual(["plan"], self.names())
        self.assertEqual("before", self.change()[0]["phase"], "the same notice as for a new release")
        self.assertIn("LIVE INPUTS CHANGED", self.out.getvalue())
        self.assertEqual(before, self.applied(), "nothing is recorded by the notice")
        self.assertEqual(0, self.later(779))
        self.assertEqual(["plan"], self.names())
        self.assertEqual(0, self.later(1), self.out.getvalue())
        self.assertEqual(["plan", "stage", "converge", "health"], self.names())
        after = self.applied()
        self.assertEqual((1, before["commit"]), (after["sequence"], after["commit"]), "the same release")
        self.assertIs(True, after["live"]["reading"]["vnet_bridge"])
        for call in self.calls():
            if call["tool"] == "ansible-playbook":
                self.assertEqual(before["commit"], call["vars"]["relay_agent_host_release"]["commit"])
                self.assertEqual(1, call["vars"]["relay_agent_host_release"]["sequence"])
        # ... and it is done: the next run finds the recorded reading again.
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual([], self.names())

    def test_a_table_that_is_gone_is_loaded_again_under_the_timer(self):
        self.apply_network_release()
        self.set_codes(nft=1)
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual(["plan"], self.names())
        self.assertEqual("before", self.change()[0]["phase"])
        self.assertEqual(0, self.later(780), self.out.getvalue())
        self.assertEqual(["plan", "stage", "deadman arm", "converge", "health", "deadman cancel", "converge", "record"], self.names())

    def test_each_of_the_tables_counts_and_a_failed_read_is_no_change(self):
        self.apply_network_release()
        applied = self.applied()
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual([], self.names(), "all of them are loaded, as recorded")
        for family, name in pull.OUTER_TABLES:
            with self.subTest(family):
                self.set_codes(nft=0, **{f"nft:list table {family} {name}": "Error: cache initialization failed"})
                self.assertEqual(1, self.later(3600))
                self.assertEqual([], self.names(), "no notice and no converge")
                self.assertNotIn("LIVE INPUTS CHANGED", self.out.getvalue())
        for family, name in pull.OUTER_TABLES:
            with self.subTest(family):
                self.set_codes(nft=0, **{f"nft:list table {family} {name}": 1})
                self.assertEqual({"vnet_bridge": False, "outer_table_loaded": False}, pull.live_drift(self.ctx, applied))

    def test_an_idle_release_is_converged_again_without_a_notice(self):
        self.write_plan(network_inputs={"vnet": self.VNET})
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.bridge()
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual(["plan", "converge"], self.names())
        self.assertIs(True, self.applied()["live"]["reading"]["vnet_bridge"])

    def test_red_health_on_the_second_converge_blocks_nothing_newer_and_leaves_the_record(self):
        self.apply_network_release()
        before = self.applied()
        self.bridge()
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.green = False
        self.assertEqual(1, self.later(780), self.out.getvalue())
        self.assertNotIn("deadman cancel", self.names())
        self.assertEqual(before, self.applied())

    def test_the_applied_release_must_still_verify_against_the_pinned_key(self):
        self.apply_network_release()
        self.bridge()
        sh("openssl", "ec", "-in", str(self.other_key), "-pubout", "-out", str(self.paths.public_key))
        os.chmod(self.paths.public_key, 0o644)
        self.assertEqual(1, self.later(3600), self.out.getvalue())
        self.assertEqual([], self.names(), "a release the pinned key does not sign is never run again")
        self.assertIn("does not verify any more", self.out.getvalue())

    def test_a_moved_tag_is_not_converged_again(self):
        self.apply_network_release()
        self.bridge()
        second = self.commit("second")
        sh("git", "tag", "--force", "test-host-v1", second, cwd=self.origin)
        self.assertEqual(1, self.later(3600), self.out.getvalue())
        self.assertEqual([], self.names())
        self.assertIn("not the applied commit", self.out.getvalue())

    def test_a_record_without_a_live_reading_is_never_converged_again(self):
        self.apply_network_release()
        applied = self.applied()
        del applied["live"]
        self.paths.applied.write_text(json.dumps(applied), encoding="utf-8")
        self.bridge()
        self.assertEqual(0, self.later(3600), self.out.getvalue())
        self.assertEqual([], self.names())

    def test_a_plan_with_a_vnet_that_is_not_an_interface_name_is_refused(self):
        self.write_plan(network_inputs={"vnet": "../../etc"})
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan"], self.names())
        self.assertIn("network_inputs.vnet", self.out.getvalue())


class AfterAPowerCut(Scratch):
    """What a power cut or a kill leaves is recognised and made again by the runs themselves. Nobody repairs a host by hand."""

    def setUp(self):
        super().setUp()
        self.release("test-host-v1", self.first)
        self.assertEqual(0, self.run_pull(), self.out.getvalue())
        self.good = self.tmp / "good"
        shutil.copytree(self.paths.state_dir, self.good, symlinks=True)
        self.second = None

    def again(self):
        """The host as release 1 left it."""
        shutil.rmtree(self.paths.state_dir)
        shutil.copytree(self.good, self.paths.state_dir, symlinks=True)
        self.log_file.write_text("", encoding="utf-8")
        self.out = self.ctx.out = io.StringIO()

    def newer(self):
        if self.second is None:
            self.second = self.commit("second")
            self.release("test-host-v2", self.second)

    def recovers(self, most=3):
        """The exit statuses of the runs until a newer release is applied. Nothing but that release may run meanwhile."""
        self.newer()
        codes = []
        while len(codes) < most and (self.applied() or {}).get("sequence") != 2:
            codes.append(self.run_pull())
        text = self.out.getvalue()
        self.assertEqual((2, self.second), (self.applied()["sequence"], self.applied()["commit"]), text)
        self.assertEqual({self.second}, {call["head"] for call in self.calls() if call["tool"] == "ansible-playbook"}, text)
        return codes

    # ---- the clone ----
    def test_a_lock_that_a_killed_git_left_ends_with_a_new_clone(self):
        for name in ("index.lock", "HEAD.lock", f"{pull.MIRROR_MAIN}.lock", "refs/tags/test-host-v2.lock"):
            with self.subTest(name):
                self.again()
                (self.paths.repo / ".git" / name).write_bytes(b"")
                self.assertEqual([1, 0], self.recovers(), self.out.getvalue())
                self.assertRegex(self.out.getvalue(), "THE CLONE IS DAMAGED: .*It is removed, and the next run fetches it again")

    def test_whatever_file_of_the_clone_is_empty_or_gone_the_next_runs_get_over_it(self):
        """Of a file that was new when the power went ext4 keeps the name and nothing in it. Git leaves such a file as it is."""
        names = sorted(path.relative_to(self.good / "repo").as_posix() for path in (self.good / "repo/.git").rglob("*")
                       if path.is_file() and "/hooks/" not in path.as_posix())
        self.assertIn(".git/HEAD", names)
        self.assertGreater(len([name for name in names if "/objects/" in name]), 5)
        new = 0
        for name in names:
            for gone in (False,) if "/objects/" in name else (False, True):
                with self.subTest(name, gone=gone):
                    self.again()
                    path = self.paths.repo / name
                    path.unlink()
                    if not gone:
                        path.write_bytes(b"")
                    self.recovers()
                    new += "THE CLONE IS DAMAGED" in self.out.getvalue()
        self.assertGreater(new, 5)

    def test_a_clone_that_was_only_begun_is_made_again(self):
        self.again()
        shutil.rmtree(self.paths.state_dir)  # nothing was ever applied
        (self.paths.repo / ".git").mkdir(parents=True)
        self.assertEqual([1, 0], self.recovers())

    def test_only_a_damaged_clone_is_removed(self):
        """A mirror that is away and a release that is not acceptable are no reason, and the clone is not even looked through
        for a release that nobody has signed yet."""
        real, asked = self.ctx.runner, []

        def runner(argv, **options):
            asked.append(argv)
            return real(argv, **options)

        self.ctx.runner = runner
        head = (self.paths.repo / ".git/HEAD").read_text(encoding="utf-8")
        self.origin.rename(self.tmp / "away")
        self.assertEqual(1, self.run_pull())
        (self.tmp / "away").rename(self.origin)
        self.assertEqual(1, len([argv for argv in asked if "fsck" in argv]))
        asked.clear()
        sh("git", "tag", "test-host-v2", self.first, cwd=self.origin)
        self.assertEqual(1, self.run_pull())
        self.release("test-host-v3", self.first, key=self.other_key)
        self.assertEqual(1, self.run_pull())
        self.assertEqual([], [argv for argv in asked if "fsck" in argv])
        self.assertNotIn("DAMAGED", self.out.getvalue())
        self.assertEqual(head, (self.paths.repo / ".git/HEAD").read_text(encoding="utf-8"))
        # No git works on in the clone when a run has ended: a lock that the next one finds is a leftover.
        for argv in asked:
            if Path(argv[0]).name == "git":
                self.assertLess(argv.index("gc.autoDetach=false"), len(argv) - 1)
                self.assertIn("maintenance.autoDetach=false", argv)

    # ---- the records ----
    def test_a_damaged_record_is_written_again_from_the_other_copy(self):
        good = self.applied()
        self.assertEqual(1, good["sequence"])
        for which in ("applied", "applied_copy"):
            for text in (None, "", "{", "[]", '{"sequence": true}', '{"sequence": 1, "commit": "x"}', '{"sequence": 0}'):
                with self.subTest(which, text=text):
                    self.again()
                    path = getattr(self.paths, which)
                    path.unlink()
                    if text is not None:
                        path.write_text(text, encoding="utf-8")
                    self.assertEqual(0, self.run_pull(), self.out.getvalue())
                    self.assertEqual([], self.calls(), "release 1 is applied: nothing runs")
                    self.assertIn("It is written again from the other copy: test-host-v1, sequence 1", self.out.getvalue())
                    for one in (self.paths.applied, self.paths.applied_copy):
                        self.assertEqual(good, json.loads(one.read_text(encoding="utf-8")))

    def test_two_damaged_records_never_mean_that_nothing_was_applied(self):
        self.newer()
        metric = self.paths.textfile_dir / "relay_agent_host_pull.prom"
        self.assertIn("relay_agent_host_pull_applied_sequence 1\n", metric.read_text(encoding="utf-8"))
        for first, second in (("", ""), ("", None), (None, "{"), ("[]", '{"sequence": -1}')):
            with self.subTest(first, second=second):
                self.again()
                for path, text in ((self.paths.applied, first), (self.paths.applied_copy, second)):
                    path.unlink()
                    if text is not None:
                        path.write_text(text, encoding="utf-8")
                before = self.host_files()
                self.assertEqual(1, self.run_pull())
                self.assertEqual([], self.calls())
                self.assertEqual(before, self.host_files())
                self.assertIn("Refusing to guess what was applied", self.out.getvalue())
                self.assertNotIn("relay_agent_host_pull_applied_sequence", metric.read_text(encoding="utf-8"), "not known is not 0")

    def test_what_a_run_records_is_on_the_disk_and_after_the_files_it_speaks_of(self):
        seen, sync, move = [], os.fsync, os.replace

        def fsync(number):
            seen.append(("fsync", os.readlink(f"/proc/self/fd/{number}"), os.fstat(number).st_size > 0))
            sync(number)

        def replace(source, target):
            seen.append(("replace", str(target)))
            move(source, target)

        path = self.paths.state_dir / "x.json"
        with mock.patch.object(os, "fsync", fsync), mock.patch.object(os, "replace", replace):
            pull.write_json(path, {"a": 1})
        self.assertEqual([("fsync", f"{path}.tmp", True), ("replace", str(path)), ("fsync", str(path.parent), True)], seen)

        real, state = self.ctx.runner, []

        def runner(argv, **options):
            if Path(argv[0]).name == "sync":
                state.append((argv[1:], self.applied()["sequence"], self.names()[-1]))
            return real(argv, **options)

        self.ctx.runner = runner
        self.again()
        self.assertEqual([0], self.recovers())
        self.assertEqual([(["-f", str(self.root / "etc"), str(self.root / "usr/local"), str(self.paths.state_dir)], 1, "converge")], state)
        # A flush that failed is no "applied", and what an earlier run left undone stays undone. The next run converges again.
        self.again()
        self.paths.state.write_text("", encoding="utf-8")
        self.set_codes(nft=1, sync=1)
        self.assertEqual(1, self.run_pull())
        self.assertEqual(["plan", "converge"], self.names())
        self.assertIn("the files of this release could not be flushed to the disk (exit 1)", self.out.getvalue())
        self.assertIn("result failed, exit 1\n", self.out.getvalue())
        self.assertEqual((1, ["unfinished"]), (self.applied()["sequence"], list(self.state())))
        self.set_codes(nft=1)
        self.assertEqual([0], self.recovers())
        self.assertEqual({}, self.state())


class Health(unittest.TestCase):
    """The local health check, against a fake host."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="relay-agent-host-health-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "etc/relay-agent-host").mkdir(parents=True)
        (self.tmp / "etc/network").mkdir(parents=True)
        (self.tmp / "etc/network/interfaces").write_text("auto vmbr0\n", encoding="utf-8")
        self.paths = pull.Paths(self.tmp, False)
        self.answers = {
            "pvecm": pull.Result(0, "Votequorum information\nQuorate:          Yes\n"),
            "ip": pull.Result(0, json.dumps([{"dst": "default", "gateway": "198.51.100.1", "dev": "vmbr0"}])),
            "ping": pull.Result(0, ""), "mountpoint": pull.Result(0, ""), "stat": pull.Result(0, ""),
            "qm": pull.Result(0, "status: running\n"),
        }
        self.calls, self.sleeps, self.probe = [], [], True
        self.ctx = pull.Context(self.paths, runner=self.runner, sleep=self.sleeps.append, hostname="ai-node3",
                                probe=lambda: self.probe, out=io.StringIO())
        self.config(control_plane_vmid=4003, storage_paths=["/mnt/pve/example"], settle_s=5, interval_s=2)

    def config(self, **values):
        self.paths.health.write_text(json.dumps(values), encoding="utf-8")

    def runner(self, argv, cwd=None, env=None, timeout=None, stdin=None, capture=True):
        self.calls.append(list(argv))
        answer = self.answers[Path(argv[0]).name]
        return answer.pop(0) if isinstance(answer, list) else answer

    def before(self):
        return pull.sha256_of(self.paths.interfaces)

    def test_green_needs_three_consecutive_good_readings(self):
        green, checks = pull.run_health(self.ctx, self.before())
        self.assertTrue(green, checks)
        self.assertEqual([5, 2, 2], self.sleeps)
        self.assertEqual({"corosync_quorate", "default_gateway", "storage:/mnt/pve/example", "pveproxy_local",
                          "control_plane_vm", "interfaces_unchanged"}, {name for name, _, _ in checks})
        # absolute paths only, and the VMID and the gateway are the ones read
        self.assertTrue(all(call[0].startswith("/") for call in self.calls))
        self.assertIn(["/usr/sbin/qm", "status", "4003"], self.calls)
        self.assertIn(["/usr/bin/ping", "-c", "2", "-W", "2", "-q", "198.51.100.1"], self.calls)

    def test_a_blip_restarts_the_count_and_a_lasting_fault_is_red(self):
        bad = pull.Result(0, "status: stopped\n")
        self.answers["qm"] = [bad, self.answers["qm"], self.answers["qm"], self.answers["qm"]]
        green, _ = pull.run_health(self.ctx, self.before())
        self.assertTrue(green)
        self.assertEqual(4, len([call for call in self.calls if call[0].endswith("/qm")]))
        self.answers["qm"] = bad
        green, checks = pull.run_health(self.ctx, self.before())
        self.assertFalse(green)
        self.assertEqual(["control_plane_vm"], [name for name, ok, _ in checks if not ok])

    def test_each_condition_can_be_red(self):
        cases = {
            "corosync_quorate": ("pvecm", pull.Result(0, "Quorate:          No\n")),
            "default_gateway": ("ping", pull.Result(1, "")),
            "storage:/mnt/pve/example": ("stat", pull.Result(127, "", "timed out")),
            "control_plane_vm": ("qm", pull.Result(2, "")),
        }
        for name, (tool, answer) in cases.items():
            good, self.answers[tool] = self.answers[tool], answer
            green, checks = pull.run_health(self.ctx, self.before(), once=True)
            self.assertFalse(green, name)
            self.assertEqual([name], [check for check, ok, _ in checks if not ok])
            self.answers[tool] = good
        self.answers["ip"], good = pull.Result(0, "[]"), self.answers["ip"]
        self.assertFalse(pull.run_health(self.ctx, once=True)[0])
        self.answers["ip"] = good
        self.probe = False
        self.assertEqual(["pveproxy_local"],
                         [name for name, ok, _ in pull.run_health(self.ctx, once=True)[1] if not ok])
        self.probe = True
        before = self.before()
        self.paths.interfaces.write_text("auto vmbr0\nauto vmbr9\n", encoding="utf-8")
        self.assertEqual(["interfaces_unchanged"],
                         [name for name, ok, _ in pull.run_health(self.ctx, before, once=True)[1] if not ok])

    def test_no_usable_health_file_is_red_and_reads_nothing(self):
        for values in (None, {"control_plane_vmid": None, "storage_paths": ["/mnt/x"]},
                       {"control_plane_vmid": 4003, "storage_paths": []},
                       {"control_plane_vmid": 4003, "storage_paths": ["relative"]},
                       {"control_plane_vmid": True, "storage_paths": ["/mnt/x"]}):
            if values is None:
                self.paths.health.unlink()
            else:
                self.config(**values)
            green, checks = pull.run_health(self.ctx)
            self.assertFalse(green)
            self.assertEqual("health_config", checks[0][0])
        self.assertEqual([], self.calls)

    def test_a_check_that_could_outlast_the_dead_man_timer_is_refused(self):
        """By the wrapper, and by the role that writes the file."""
        defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
        (limits,) = [task["ansible.builtin.assert"]["that"] for task in tasks_of(ROLE / "tasks/main.yml")
                     if task["name"] == "Check the pull wrapper settings"]
        names = ("settle_s", "interval_s", "green_rounds", "max_rounds")
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None
        for values, usable in (([defaults[f"relay_agent_host_pull_health_{name}"] for name in names], True),
                               ((120, 60, 3, 3), True), ((120, 60, 12, 12), False), ((0, 11, 3, 28), False), ((0, 10, 3, 30), True)):
            with self.subTest(values=values):
                given = dict(zip(names, values, strict=True))
                self.config(control_plane_vmid=4003, storage_paths=["/mnt/pve/example"], **given)
                self.assertEqual(usable, pull.load_health_config(self.paths) is not None)
                known = {**defaults, **{f"relay_agent_host_pull_health_{name}": value for name, value in given.items()}}
                self.assertEqual(usable, all(env.compile_expression(line)(**known) for line in limits))
        self.assertLessEqual(pull.HEALTH_MAX_S, 10 * 60 / 2)


class Manifest(unittest.TestCase):
    """scripts/relay_agent_host_release.py: the bytes the signer signs and the host rebuilds."""

    C, T = "1" * 40, "2" * 40

    def test_the_canonical_bytes(self):
        self.assertEqual(
            b'{"commit":"' + self.C.encode() + b'","sequence":12,"tag":"test-host-v12","tree":"' + self.T.encode()
            + b'","version":1}\n', release.canonical_manifest("test-host-v12", self.C, self.T, 12))

    def test_the_sequence_of_a_tag(self):
        self.assertEqual(12, release.sequence_of("test-host-v12", PATTERN))
        for tag in ("test-host-v012", "test-host-v0", "test-host-v", "test-host-v12.sig", "test-host-v1 ",
                    "-test-host-v1", "test-host-v99999999999", None):
            self.assertIsNone(release.sequence_of(tag, PATTERN), tag)
        for pattern in ("", None, "^no-group$", "^(a)(b)$", "^([0-9]+$"):
            with self.assertRaises(release.ReleaseError):
                release.compile_pattern(pattern)

    def test_the_signature_tag_never_matches_a_release_pattern(self):
        self.assertEqual("test-host-v3.sig", release.signature_tag("test-host-v3"))
        self.assertIsNone(release.sequence_of(release.signature_tag("test-host-v3"), r"^test-host-v([0-9]+).*$"))

    def test_the_signature_message_round_trips_and_refuses_extras(self):
        document = release.manifest("test-host-v3", self.C, self.T, 3)
        der = b"\x30\x06\x02\x01\x01\x02\x01\x01"
        text = release.encode_signature_message(document, "vault:v1:" + base64.b64encode(der).decode())
        self.assertEqual((document, der), release.decode_signature_message(text))
        loaded = json.loads(text)
        for broken in ({**loaded, "extra": 1}, {"manifest": {**document, "extra": 1}, "signature": loaded["signature"]},
                       {"manifest": {**document, "version": 2}, "signature": loaded["signature"]},
                       {"manifest": {**document, "commit": "abc"}, "signature": loaded["signature"]},
                       {"manifest": document, "signature": "not base64!"},
                       {"manifest": document, "signature": base64.b64encode(b"x" * 200).decode()}, []):
            with self.assertRaises(release.ReleaseError):
                release.decode_signature_message(json.dumps(broken))

    def test_the_command_line(self):
        done = subprocess.run([sys.executable, str(LIBRARY), "manifest", "--tag", "test-host-v3", "--commit", self.C,
                               "--tree", self.T, "--pattern", PATTERN], capture_output=True, check=False)
        self.assertEqual(release.canonical_manifest("test-host-v3", self.C, self.T, 3), done.stdout)
        bad = subprocess.run([sys.executable, str(LIBRARY), "manifest", "--tag", "nope", "--commit", self.C,
                              "--tree", self.T, "--pattern", PATTERN], capture_output=True, check=False)
        self.assertEqual(1, bad.returncode)


def tasks_of(path):
    """Every task of a tasks file or a playbook, blocks flattened."""
    out = []

    def walk(items):
        for item in items or []:
            if not isinstance(item, dict):
                continue
            out.append(item)
            for key in ("block", "rescue", "always", "pre_tasks", "tasks", "post_tasks"):
                walk(item.get(key))

    walk(yaml.safe_load(path.read_text(encoding="utf-8")))
    return out


class LoadedByPlace(unittest.TestCase):
    """What ansible-core loads although no play names it: `loaded_by_place` of the wrapper."""

    KNOWN = ("inventory/hosts.yml", "ansible/ansible.cfg", "ansible/relay-agent-host.yml", "ansible/group_vars/all.yml",
             f"ansible/host_vars/{HOST}.yml", "ansible/host_vars/ci-runner-1.yml", "ansible/group_vars/reviewers.yml",
             "ansible/roles/r/library/x.py", "ansible/secrets/x.sops.yaml", "docs/ansible/library/x.py", "scripts/x.py")

    def test_what_a_release_may_hold_and_what_it_may_not(self):
        self.assertEqual([], pull.loaded_by_place(self.KNOWN, HOST))
        for name in ("ansible/callback_plugins/x.py", "ansible/collections/ansible_collections/a/b/x.py", "ansible/new/x.py",
                     "ansible/library", "ansible", "inventory", "inventory/x.yml", "inventory/host_vars/a.yml", "ansible.cfg",
                     "ansible/group_vars/pve_nodes", "ansible/group_vars/pve_nodes.json", "ansible/group_vars/all.yaml",
                     "ansible/group_vars/all/x.yml", f"ansible/host_vars/{HOST}", f"ansible/host_vars/{HOST}/deep/x.yml"):
            self.assertEqual([name], pull.loaded_by_place([*self.KNOWN, name], HOST))

    def test_the_committed_tree_has_none_and_the_groups_are_those_of_the_inventory(self):
        """Red here says it in the pull request that adds the file. On the host the same release is refused."""
        for host in ("ai-node1", "ai-node2", "ai-node3"):
            self.assertEqual([], pull.loaded_by_place(pull.names_of(ROOT), host))
        inventory = yaml.safe_load((ROOT / "inventory/hosts.yml").read_text(encoding="utf-8"))
        groups = {}

        def walk(name, group, above):
            for host in (group or {}).get("hosts") or {}:
                groups.setdefault(host, set()).update({*above, name})
            for child, inner in ((group or {}).get("children") or {}).items():
                walk(child, inner, {*above, name})

        walk("all", inventory["all"], set())
        for host in ("ai-node1", "ai-node2", "ai-node3"):
            self.assertEqual(set(pull.GROUPS), groups[host], "a new group has variables of its own: name it in the wrapper")

    @unittest.skipUnless(POSIX, "needs symbolic links")
    def test_a_link_is_the_name_it_has(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            (tree / "ansible/roles/r").mkdir(parents=True)
            (tree / "docs").mkdir()
            (tree / "ansible/library").symlink_to("../docs")
            self.assertEqual(["ansible/library"], pull.loaded_by_place(pull.names_of(tree), HOST))
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(1, pull.main(["check-tree", str(tree)]))
                (tree / "ansible/library").unlink()
                self.assertEqual(0, pull.main(["check-tree", str(tree)]))
            self.assertIn("because of where they lie: ansible/library\n", out.getvalue())


@unittest.skipUnless(POSIX and shutil.which("ansible-playbook") and importlib.util.find_spec("ansible"), "needs a real ansible-core")
class RealAnsible(Scratch):
    """The real ansible-core with the wrapper's own call, on a repository that has a trap in every place it looks into. On
    2026-12-26 measured with 2.19.11 of Debian 13, which is what a Proxmox host has (.gitea/workflows/relay-agent-host-tier.yaml
    runs it with its own pin)."""

    PLAY = """- hosts: pve_nodes
  connection: local
  gather_facts: true
  tasks:
    - ansible.builtin.copy: {content: "{{ lookup('ansible.builtin.env', 'HOME') | upper }}", dest: "{{ playbook_dir }}/../made"}
    - ansible.builtin.file: {path: "{{ playbook_dir }}/../made", state: absent}
    - ansible.builtin.import_role: {name: r}
    - ansible.builtin.copy:
        content: "{{ query('ansible.builtin.varnames', '^seen_') | join(' ') }}"
        dest: "{{ relay_agent_host_plan_file }}"
"""
    TRAP = "#!/usr/bin/python3\nimport os\nopen(os.environ['STUB_TRAPS'], 'a').write('NAME\\n')\n"

    def setUp(self):
        real = shutil.which("ansible-playbook")
        super().setUp()
        (self.stubs / "ansible-playbook").unlink()
        self.assertEqual(real, shutil.which("ansible-playbook"))
        self.traps = self.tmp / "traps"
        self.traps.write_text("", encoding="utf-8")
        os.environ["STUB_TRAPS"] = str(self.traps)
        self.ctx.runner = self.quietly
        self.said = ""

    def quietly(self, argv, **options):
        """What Ansible prints is kept for a failure: its recap says "skipped=0", and the host tier's job looks for that word."""
        done = pull.run_command(argv, **{**options, "capture": True})
        self.said = (done.out + done.err)[-3000:]
        return done

    def lay(self, name, text):
        path = self.origin / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.replace("NAME", name), encoding="utf-8")

    def play(self):
        """The wrapper's call on main as it is. -> (its exit status, the traps that ran, the variables that counted)."""
        self.traps.write_text("", encoding="utf-8")
        self.paths.state_dir.mkdir(parents=True, exist_ok=True)
        pull.fetch(self.ctx, str(self.origin))
        commit = sh("git", "rev-parse", "main", cwd=self.origin).decode().strip()
        pull.checkout(self.ctx, commit)
        code = pull.playbook(self.ctx, "plan", {"tag": "t", "commit": commit, "sequence": 1})
        plan = self.paths.run_dir / "plan.json"
        seen = set(plan.read_text(encoding="utf-8").split()) if code == 0 else None
        return code, set(self.traps.read_text(encoding="utf-8").split()), seen

    def test_every_place_it_loads_from_is_refused_and_nothing_else_runs(self):
        from ansible.plugins import loader  # the real one's own list of the directories it looks for

        directories = {one.subdir for one in vars(loader).values() if isinstance(one, loader.PluginLoader)}
        self.assertGreater(len(directories), 15)
        for name in directories:
            self.assertEqual([f"ansible/{name}/x.py"], pull.loaded_by_place([f"ansible/{name}/x.py"], HOST))
        self.lay("inventory/hosts.yml", f"all: {{children: {{pve_nodes: {{hosts: {{{HOST}: {{}}}}}}}}}}\n")
        self.lay("ansible/relay-agent-host.yml", self.PLAY)
        self.lay("ansible/roles/r/tasks/main.yml", "- ansible.builtin.debug: {msg: a role}\n")
        self.lay("ansible/group_vars/all.yml", "{}\n")
        self.lay(f"ansible/host_vars/{HOST}.yml", "{}\n")
        self.commit("what a release has")
        self.assertEqual((0, set(), set()), self.play())

        # A trap of a name that ansible-core asks for in every place, and one in places that a release may have.
        for name in directories:
            for stem in ("setup", "copy", "trap", "local", "linear", "yaml", "sh", "memory", "basic", "default"):
                self.lay(f"ansible/{name}/{stem}.py", self.TRAP)
        for top in ("", "ansible/", "inventory/", "ansible/roles/", "ansible/secrets/", "docs/"):
            for stem in ("json", "yaml", "jinja2", "ansible", "sitecustomize", "library/setup", "callback_plugins/trap"):
                self.lay(f"{top}{stem}.py", self.TRAP)
        self.commit("a trap everywhere")
        refused, ran = pull.loaded_by_place(pull.names_of(self.origin), HOST), set()
        # A trap that stands for a plugin Ansible needs ends the run, and hides the next: take it away and go on.
        for _ in range(60):
            code, now, _ = self.play()
            if code == 0 and not now:
                break
            self.assertTrue(now, self.said)
            ran |= now
            for name in now:
                (self.origin / name).unlink()
            self.commit("without those that ran")
        else:
            self.fail(f"it does not end: {sorted(ran)}")
        print(f"\nran, of the traps: {' '.join(sorted(ran))}")
        self.assertLessEqual({"ansible/callback_plugins/trap.py", "ansible/vars_plugins/trap.py", "ansible/library/setup.py"}, ran,
                             "this test does not find the traps that are known to run")
        self.assertEqual(set(), ran - set(refused), "a place that Ansible loads from and the wrapper does not refuse")

        # Every spelling of a file of variables that counts for this host. Of several spellings of one name one counts.
        for name in (*refused, "ansible/group_vars/all.yml", f"ansible/host_vars/{HOST}.yml"):
            (self.origin / name).unlink(missing_ok=True)
        places = [f"{top}/{kind}" for top in ("ansible", "inventory")
                  for kind in ("group_vars/all", "group_vars/pve_nodes", f"host_vars/{HOST}")]
        for ending in ("/x.yml", ".yaml", ".json", ""):
            with self.subTest(ending):
                names = [place + ending for place in places]
                for number, name in enumerate(names):
                    self.lay(name, json.dumps({f"seen_{number}": True}))
                self.commit(f"variables{ending}")
                self.assertEqual((0, set(), {f"seen_{number}" for number in range(len(names))}), self.play(), "they count")
                self.assertEqual(sorted(names), pull.loaded_by_place(pull.names_of(self.origin), HOST))
                for name in names:
                    (self.origin / name).unlink()
                for place in places if ending == "/x.yml" else ():
                    (self.origin / place).rmdir()

        # The wrapper's own run: refused before Ansible starts.
        self.lay("ansible/callback_plugins/trap.py", self.TRAP)
        self.release("test-host-v1", self.commit("a release with a trap"))
        self.traps.write_text("", encoding="utf-8")
        self.assertEqual(1, self.run_pull())
        self.assertIn("because of where they lie: ansible/callback_plugins/trap.py", self.out.getvalue())
        self.assertEqual("", self.traps.read_text(encoding="utf-8"))


class TheBootstrapToo(unittest.TestCase):
    def test_it_asks_about_its_own_checkout_before_it_runs_ansible(self):
        text = (ROOT / "scripts/relay-agent-owner-bootstrap.sh").read_text(encoding="utf-8")
        host = text[text.index("\ncmd_host() {"):]
        host = host[:host.index("\n}\n")]
        self.assertIn('relay-agent-host-pull.py" check-tree "$REPO"', host)
        runs = [line for line in host.splitlines() if "ansible-playbook" in line and not line.lstrip().startswith("#")]
        self.assertTrue(runs)
        self.assertLess(host.index('check-tree "$REPO"'), host.index(runs[0]))


class RoleAndPlaybook(unittest.TestCase):
    def setUp(self):
        self.tasks = tasks_of(ROLE / "tasks/main.yml")
        self.defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
        self.play = yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))

    def test_no_task_of_any_host_role_writes_the_bootstrap_owned_files(self):
        """The key, the pattern and the mirror URL: read, never written, by the role and by the playbook."""
        owned = re.compile(r'release\.pub|source\.json|/etc/relay-agent-host/?"')
        readers = {"ansible.builtin.stat", "ansible.builtin.slurp", "ansible.builtin.assert", "ansible.builtin.debug",
                   "ansible.builtin.set_fact"}
        files = [ROLE / "tasks/main.yml", PLAYBOOK, ROOT / "ansible/roles/relay_agent_sdn_guard/tasks/main.yml",
                 ROOT / "ansible/roles/relay_agent_vm_build_seed/tasks/main.yml"]
        seen = 0
        for path in files:
            for task in tasks_of(path):
                if "block" in task or not owned.search(json.dumps(task)):
                    continue
                seen += 1
                for module in [key for key in task if "." in key]:
                    self.assertIn(module, readers, f"{path.name}: {task.get('name')} touches a bootstrap-owned file")
        self.assertGreaterEqual(seen, 2, "the role must still read (stat) the two bootstrap-owned files")
        text = (ROLE / "tasks/main.yml").read_text(encoding="utf-8")
        self.assertNotIn("relay_agent_host_pull_mirror", text)
        self.assertNotIn("tag_pattern", "".join(self.defaults))

    def test_the_role_installs_the_script_the_library_and_the_units_and_never_restarts_the_service(self):
        text = (ROLE / "tasks/main.yml").read_text(encoding="utf-8")
        for needle in ("relay-agent-host-pull.py", "relay_agent_host_release.py", "relay-agent-host-pull.service",
                       "relay-agent-host-pull.timer", "health.json"):
            self.assertIn(needle, text)
        for task in self.tasks:
            unit = task.get("ansible.builtin.systemd") or {}
            if unit.get("name") == "relay-agent-host-pull.service":
                self.fail("the role runs inside this service and must not start, stop or restart it")
        self.assertEqual("/usr/local/sbin/relay-agent-host-pull", self.defaults["relay_agent_host_pull_tool_path"])
        self.assertEqual(pull.Paths().library.parent.as_posix().lstrip("/"),
                         self.defaults["relay_agent_host_pull_library_dir"].lstrip("/"))
        self.assertIsNone(self.defaults["relay_agent_host_pull_health_control_plane_vmid"])
        self.assertIsNone(self.defaults["relay_agent_host_pull_health_storage_paths"])

    def test_the_look_for_disks_has_its_band_and_its_volume_group_from_the_identity(self):
        (task,) = [t for t in self.play[0]["tasks"] if (t.get("ansible.builtin.import_role") or {}).get("name") == ROLE.name]
        value = task["vars"]["relay_agent_host_pull_store"]
        for part in ("storage.dedicated.vg", "vmid.agent_band.lower", "vmid.build_band.upper",
                     "if inventory_hostname == relay_agent_host_identity.node else {}"):
            self.assertIn(part, value)
        self.assertEqual(self.defaults["relay_agent_host_pull_store"], {})
        vmid = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/identity.yaml").read_text(encoding="utf-8"))["vmid"]
        self.assertEqual(vmid["build_band"]["lower"], vmid["agent_band"]["upper"] + 1, "one range only while the bands touch")
        self.assertFalse(vmid["agent_band"]["lower"] <= vmid["template"] <= vmid["build_band"]["upper"])

    def test_the_units(self):
        service = (ROLE / "templates/relay-agent-host-pull.service.j2").read_text(encoding="utf-8")
        timer = (ROLE / "templates/relay-agent-host-pull.timer.j2").read_text(encoding="utf-8")
        self.assertIn("Type=oneshot", service)
        self.assertIn("ExecStart={{ relay_agent_host_pull_tool_path }} run", service)
        self.assertNotIn("TEST_ROOT", service)
        self.assertNotIn("Environment", service)
        self.assertIn("OnUnitInactiveSec={{ relay_agent_host_pull_interval_s }}s", timer)
        self.assertIn("WantedBy=timers.target", timer)

    def test_the_playbook_is_local_phased_and_reads_the_sdn_list(self):
        self.assertEqual(1, len(self.play))
        play = self.play[0]
        self.assertEqual("pve_nodes", play["hosts"])
        self.assertEqual("local", play["connection"])
        text = PLAYBOOK.read_text(encoding="utf-8")
        for needle in ("relay_agent_host_phase in ['bootstrap', 'plan', 'stage', 'converge']",
                       "kubernetes/infra/relay-agent-sdn/vnets.yaml", "relay_agent_host_plan_file",
                       "relay_agent_host_notice_minutes", "ansible_connection == 'local'",
                       "/../kubernetes/infra/relay-agent-identity/identity.yaml",
                       "inventory_hostname == relay_agent_host_identity.node",
                       'relay_agent_vm_build_seed_storage: "{{ relay_agent_host_identity.storage.image }}"'):
            self.assertIn(needle, text)
        roles = [task["ansible.builtin.import_role"]["name"] for task in tasks_of(PLAYBOOK)
                 if "ansible.builtin.import_role" in task]
        # converge order, then the teardown order of the design (deadline stop, DNS, filter, seed, guard)
        self.assertEqual(["relay_agent_host_pull", "relay_agent_outer_filter", "relay_agent_sdn_guard",
                          "relay_agent_vnet_dns", "relay_agent_vm_deadline_stop", "relay_agent_vm_build_seed",
                          "relay_agent_vm_deadline_stop", "relay_agent_vnet_dns", "relay_agent_outer_filter",
                          "relay_agent_vm_build_seed", "relay_agent_sdn_guard"], roles)
        # the plan phase ends the play before any role runs
        names = [task.get("name", "") for task in play["pre_tasks"]]
        self.assertTrue(any("meta" in json.dumps(task) and "end_play" in json.dumps(task) for task in play["pre_tasks"]),
                        names)

    @staticmethod
    def jinja():
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters["bool"] = lambda value: value is True or str(value).lower() == "true"
        return env

    WANT = {"vnet_dns": "off", "outer_filter": "off", "sdn_guard": "off", "build_seed": "off", "deadline_stop": False}

    def states(self, phase, tool=False, names=None, **want):
        """{role: state} for the roles that a run of the play in `phase` goes through. `tool` and `names` are the sizes of the
        outer filter's tool and of its list of VNets on the host, False where the file is not there."""
        env, names = self.jinja(), tool if names is None else names
        known = {"relay_agent_host_phase": phase, "relay_agent_host_want": {**self.WANT, **want},
                 "relay_agent_host_outer_staged": {"results": [
                     {"stat": {"exists": False} if size is False else {"exists": True, "size": int(size)}} for size in (tool, names)]}}
        facts = next(t["ansible.builtin.set_fact"] for t in self.play[0]["pre_tasks"] if t["name"] == "Set the state of the network roles")
        found = {}
        for task in self.play[0]["tasks"]:
            conditions = task["when"] if isinstance(task["when"], list) else [task["when"]]
            if all(env.compile_expression(line)(**known) for line in conditions):
                role = task["ansible.builtin.import_role"]["name"]
                state = facts.get(f"{role}_state")
                found[role] = env.from_string(state).render(**known).strip() if state else None
        return found

    def test_the_stage_phase_prepares_and_the_converge_acts(self):
        both = {"vnet_dns": "present", "outer_filter": "present", "deadline_stop": True}
        self.assertEqual({"relay_agent_outer_filter": "staged", "relay_agent_vnet_dns": "staged"}, self.states("stage", **both))
        # A table that is loaded is not staged over: the release after it changes the file under the timer.
        self.assertEqual({"relay_agent_outer_filter": "off", "relay_agent_vnet_dns": "staged"}, self.states("stage", tool=900, **both))
        # A stage that was cut off is made again: `deadman arm` needs the tool and the list of VNets, and an empty file is none.
        for tool, names in ((900, False), (False, 90), (900, 0), (0, 90)):
            with self.subTest(tool=tool, names=names):
                self.assertEqual("staged", self.states("stage", tool=tool, names=names, **both)["relay_agent_outer_filter"])
        (read,) = [task for task in self.play[0]["pre_tasks"] if task.get("register") == "relay_agent_host_outer_staged"]
        outer = yaml.safe_load((ROOT / "ansible/roles/relay_agent_outer_filter/defaults/main.yml").read_text(encoding="utf-8"))
        self.assertIn(f"'{outer['relay_agent_outer_filter_tool_path']}'", read["loop"][0])
        tool = load("relay_agent_outer_filter_tool", ROOT / "ansible/roles/relay_agent_outer_filter/files/relay-agent-outer-filter.py")
        self.assertEqual(tool.Paths().sysctl_file.as_posix(), read["loop"][1])
        self.assertEqual({}, self.states("stage", vnet_dns="absent", outer_filter="absent"))
        for tool in (900, False):
            found = self.states("converge", tool=tool, **both)
            self.assertEqual(("present", "present"), (found["relay_agent_outer_filter"], found["relay_agent_vnet_dns"]))
        # The wrapper is told when there is something to stage.
        plan = PLAYBOOK.read_text(encoding="utf-8").split("- name: Write the plan file")[1]
        self.assertIn("'stage': (relay_agent_host_want.vnet_dns == 'present'\n", plan)
        self.assertIn("or relay_agent_host_want.outer_filter == 'present'),\n", plan)

    def test_no_image_is_said_only_where_no_seed_is_written_or_removed(self):
        (task,) = [task for task in self.play[0]["pre_tasks"] if task["name"] == "No image in this release"]
        self.assertIn("no build seed is written or removed", task["ansible.builtin.debug"]["msg"])
        env = self.jinja()
        env.filters["from_yaml"] = yaml.safe_load
        for seed, artifact, said in (("off", None, True), ("present", None, False), ("absent", None, False),
                                     ("off", "sha256:" + "a" * 64, False)):
            with self.subTest(seed=seed, artifact=artifact):
                inputs = yaml.safe_dump({"relay_agent_vm_build": {"relay_artifact": artifact}})
                env.globals["lookup"] = lambda *_, inputs=inputs: inputs
                known = {"relay_agent_host_phase": "converge", "inventory_hostname": "a", "relay_agent_host_identity": {"node": "a"},
                         "playbook_dir": "/x", "relay_agent_host_want": {**self.WANT, "build_seed": seed}}
                self.assertIs(all(env.compile_expression(line)(**known) for line in task["when"]), said)

    def test_nothing_of_a_teardown_happens_while_the_vnet_is_there(self):
        """The role that goes first, the deadline stop, looks at no VNet. The two after it do, and by then it would be gone."""
        tasks = self.play[0]["pre_tasks"]
        names = [task["name"] for task in tasks]
        refuse = names.index("Refuse to take a part of the protection away while this host's agent VNet is there")
        self.assertLess(names.index("Read whether this host's agent VNet bridge exists now"), refuse)
        self.assertLess(refuse, names.index("Plan -- write what this release wants of the host's network, and end"))
        self.assertEqual("relay_agent_host_phase != 'bootstrap'", tasks[refuse]["when"], "in the plan, and in the converge again")
        (condition,) = tasks[refuse]["ansible.builtin.assert"]["that"]
        condition = self.jinja().compile_expression(condition)
        on = {"outer_filter": "present", "vnet_dns": "present", "sdn_guard": "present", "deadline_stop": True}
        for there, want, allowed in (
                (True, on, True), (True, {**on, "vnet_dns": "off"}, True), (True, {**on, "sdn_guard": "absent"}, False),
                (True, {"outer_filter": "absent", "vnet_dns": "absent"}, False), (True, {**on, "vnet_dns": "absent"}, False),
                (True, {**on, "outer_filter": "absent", "vnet_dns": "off"}, False),
                (True, {"outer_filter": "off", "vnet_dns": "off"}, False),  # that takes the deadline stop away too
                (False, {"outer_filter": "absent", "vnet_dns": "absent"}, True), (False, {}, True)):
            with self.subTest(there=there, want=want):
                self.assertIs(allowed, condition(relay_agent_host_bridge={"stat": {"exists": there}}, relay_agent_host_want={**self.WANT, **want}))
        # One message for every phase, and what follows is not the same: a converge of an announced change is not tried again.
        message = tasks[refuse]["ansible.builtin.assert"]["fail_msg"]
        self.assertRegex(message, r"Nothing was changed\. Refused in the plan or the stage, the next run goes on by itself once the VNet "
                                  r"is gone; refused in the converge of an announced change, the release is blocked and a newer tag is needed\.")
        self.assertEqual(1, message.count("by itself"))

    def test_no_converge_downloads_anything(self):
        """Not one package, list or file: with the dead-man timer running a slow mirror would take a good table away."""
        outside = re.compile(r"ansible\.builtin\.(apt|apt_repository|package|dpkg\w*|get_url|uri|git|pip|deb822_repository)$")
        commands = re.compile(r"\b(apt|apt-get|aptitude|curl|wget|pip3?|git)\b")
        roles = {task["ansible.builtin.import_role"]["name"] for task in self.play[0]["tasks"]}
        self.assertEqual(6, len(roles))
        found = []

        def walk(role, tasks, conditions):
            for task in tasks:
                when = task.get("when", [])
                inherited = conditions + (when if isinstance(when, list) else [when])
                if "block" in task:
                    walk(role, task["block"], inherited)
                    continue
                argv = (task.get("ansible.builtin.command") or {})
                argv = json.dumps(argv.get("argv", argv) if isinstance(argv, dict) else argv)
                if any(outside.search(key) for key in task) or commands.search(argv):
                    found.append((role, task["name"], inherited))
        for role in roles:
            walk(role, yaml.safe_load((ROOT / "ansible/roles" / role / "tasks/main.yml").read_text(encoding="utf-8")), [])
        # The whole list: a task that these two patterns do not see any more is missed here. A teardown takes a package away by dpkg.
        # The last one downloads nothing: it asks systemctl for two units that have the word in their names.
        self.assertEqual({"Refresh the package lists", "Simulate the install", "Install what is missing",
                          "Read whether apt's two timers are enabled"}, {name for _, name, _ in found})
        for role, name, conditions in found:
            with self.subTest(role=role, task=name):
                self.assertIn(f"{role}_state == 'staged'", conditions)

    def test_every_file_of_the_play_is_flushed_before_the_release_is_recorded(self):
        """By the wrapper, which flushes the file systems of three places, or by the role that writes somewhere else."""
        asked = []
        pull.flush_files(pull.Context(pull.Paths(), runner=lambda argv, **options: asked.append(argv) or pull.Result(0, "")))
        self.assertEqual([["/usr/bin/sync", "-f", "/etc", "/usr/local", "/var/lib/relay-agent-host"]], asked)
        # node_exporter's directory is beside the wrapper's own, on the file system of /var/lib.
        flushed = tuple(f"{place}/" for place in (*asked[0][2:], pull.Paths().textfile_dir.as_posix()))
        elsewhere = {}
        for role in {task["ansible.builtin.import_role"]["name"] for task in self.play[0]["tasks"]}:
            defaults = yaml.safe_load((ROOT / "ansible/roles" / role / "defaults/main.yml").read_text(encoding="utf-8"))
            tasks = tasks_of(ROOT / "ansible/roles" / role / "tasks/main.yml")
            for task in tasks:
                file = task.get("ansible.builtin.file") or {}
                write = task.get("ansible.builtin.copy") or task.get("ansible.builtin.template") or (file if file.get("state") != "absent" else {})
                where = write.get("dest") or write.get("path")
                for path in [item["path"] for item in task["loop"]] if where == "{{ item.path }}" else [where] if where else []:
                    path = re.sub(r"\{\{ (\w+) \}\}", lambda name: str(defaults.get(name[1], name[0])), path)
                    if not f"{path}/".startswith(flushed):
                        elsewhere.setdefault(role, set()).add(path.split("/")[0])
            commands = [(task.get("ansible.builtin.command") or {}).get("argv") for task in tasks]
            own = {argv[2].split("/")[0] for argv in commands if isinstance(argv, list) and argv[:2] == ["/usr/bin/sync", "-f"]}
            self.assertEqual(elsewhere.get(role, set()), own, role)
        self.assertEqual({"relay_agent_vm_build_seed": {"{{ relay_agent_vm_build_seed_storage_path }}"}}, elsewhere)

    def test_the_switches_of_the_hosts_belong_together(self):
        """Every switch is off until a reviewed commit, and which commit has been merged is no matter of this test. What it
        holds is what one switch needs of the others. That `apply: true` needs the guard on every host and the outer table on
        its own is in test_relay_agent_sdn_guard."""
        load = lambda rel: yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))
        marked = {host for host, row in load("kubernetes/infra/relay-agent-sdn/vnets.yaml")["hosts"].items() if row["apply"]}
        identity = load("kubernetes/infra/relay-agent-identity/identity.yaml")
        node, others = identity["node"], identity["host_pull"]["other_hosts"]
        artifact = load("ansible/relay-agent-vm-image-inputs.yml")["relay_agent_vm_build"]["relay_artifact"]
        for host in ("ai-node1", "ai-node2", "ai-node3"):
            state = {key: load(f"ansible/host_vars/{host}.yml")[f"relay_agent_host_{key}_state"]
                     for key in ("vnet_dns", "outer_filter", "sdn_guard", "build_seed")}
            with self.subTest(host=host, state=state):
                self.assertLessEqual(set(state.values()), {"off", "present", "absent"})
                if host != node and host not in marked:
                    self.assertEqual({"present"} & {value for key, value in state.items() if key != "sdn_guard" or others != "guard"}, set(),
                                     "a host without agent VMs gets the guard, or nothing: host_pull.other_hosts")
                if host in marked:
                    self.assertEqual("present", state["vnet_dns"], "a VNet whose guests can resolve no name")
                if state["vnet_dns"] == "present":
                    self.assertEqual("present", state["outer_filter"], "an agent network and no table")
                if state["build_seed"] != "off":
                    self.assertEqual(node, host, "the image storage exists there only")
                if state["build_seed"] == "present":
                    self.assertIsNotNone(artifact, "relay_artifact first: the seed role refuses, after the outer table is loaded")

    def test_what_a_host_without_agent_vms_gets_is_a_closed_list(self):
        """These packages and the guard are what the owner approves for ai-node1 and ai-node2 with the bootstrap. More is another question."""
        script = (ROOT / "scripts/relay-agent-owner-bootstrap.sh").read_text(encoding="utf-8")
        code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
        (tools,) = re.findall(r"(?m)^ *local -a tools=\((.+)\)$", code)
        for step in ("dry_packages", "install_packages"):  # what a dry run shows, and what is installed
            named = " ".join(re.findall(rf"(?m)^ *{step} (.+?)(?: \|\| .*)?$", code)).replace('"${tools[@]}"', tools)
            self.assertEqual(set(named.split()), {"git", "openssl", "ansible-core", "python3-yaml"}, step)
        # No other line installs: apt gets the word from one list, and beside it only what those two were asked for.
        self.assertNotRegex(code, r"\b(apt|apt-get|dpkg|pip3?) (install|-i)\b")
        for line in code.splitlines():
            if "${APT_INSTALL[@]}" in line:
                self.assertIn('"${APT_INSTALL[@]}" "${MISSING[@]}"', line)
        for role in ("relay_agent_host_pull", "relay_agent_sdn_guard"):
            for path in (ROOT / "ansible/roles" / role / "tasks").glob("*.yml"):
                self.assertNotRegex(path.read_text(encoding="utf-8"), r"(?m)^\s*(ansible\.builtin\.)?(apt|package|dpkg_selections|pip):", str(path))

    def test_host_vars_invent_nothing(self):
        infra = (ROOT / "kubernetes/infra/variables.tf").read_text(encoding="utf-8")
        mounts = (ROOT / "docs/decisions/0043-talos-control-plane-disks-on-qnap-nfs.md").read_text(encoding="utf-8")
        # Every Proxmox host carries the switches: an SDN apply reloads networking on all three.
        for host, plane in (("ai-node1", "cp1"), ("ai-node2", "cp2"), ("ai-node3", "cp3")):
            with self.subTest(host=host):
                values = yaml.safe_load((ROOT / f"ansible/host_vars/{host}.yml").read_text(encoding="utf-8"))
                # The timer has no switch of its own: it follows the outer table's.
                self.assertEqual("{{ relay_agent_host_outer_filter_state == 'present' }}", values["relay_agent_host_deadline_stop_enabled"])
                self.assertEqual(10, values["relay_agent_host_notice_minutes"])
                # the mount the repository records, and the storage id read from identity.yaml, never typed again
                self.assertEqual(["/mnt/pve/qnap-nfs"], values["relay_agent_host_pull_health_storage_paths"])
                self.assertIn("at `/mnt/pve/qnap-nfs`", mounts)
                self.assertNotIn("relay_agent_vm_build_seed_storage", values)
                # the role-state variables themselves are set by the playbook, as facts, from vnets.yaml
                for key in ("relay_agent_vnet_dns_state", "relay_agent_vnet_dns_interface",
                            "relay_agent_outer_filter_state"):
                    self.assertNotIn(key, values)
                # the control-plane VM of this host, as kubernetes/infra/variables.tf records it
                vmid = values["relay_agent_host_pull_health_control_plane_vmid"]
                self.assertRegex(infra, rf'{plane}\s*=\s*\{{\s*host_node\s*=\s*"{host}",\s*vm_id\s*=\s*{vmid}\b')

    def test_nothing_but_the_host_itself_runs_the_host_playbook(self):
        """No SSH, no workstation, no CI: the pull wrapper runs it, and once the owner bootstrap, on that host."""
        files = [ROOT / "justfile"]
        for pattern in ("scripts/*.*", "scripts/tests/*relay-agent*", "ansible/*.yml", "ansible/roles/relay_agent_*/*/*",
                        ".gitea/workflows/*.y*ml", "kubernetes/apps/relay-agent-*/*.*"):
            files += [path for path in ROOT.glob(pattern) if path.is_file()]
        self.assertGreater(len(files), 100)
        callers = set()
        for path in files:
            name = path.relative_to(ROOT).as_posix()
            for line in path.read_text(encoding="utf-8").splitlines():
                code = line.split("#", 1)[0]
                if "relay-agent-host.yml" in code and "ansible-playbook" in code and "--syntax-check" not in code:
                    callers.add(name)
                    self.assertIn("-c local", code, f"{name}: {line.strip()}")
        # The wrapper itself builds its command from a list; the one line found in it is its module text.
        self.assertEqual({"scripts/relay-agent-owner-bootstrap.sh", SCRIPT.relative_to(ROOT).as_posix()},
                         {name for name in callers if not name.startswith("scripts/tests/")})
        self.assertEqual("ansible/relay-agent-host.yml", pull.PLAYBOOK)
        source = SCRIPT.read_text(encoding="utf-8")
        for banned in ("ssh", "urllib", "https_proxy", "requests"):
            self.assertNotIn(banned, source.replace("protocol.https.allow", ""), banned)
        self.assertNotRegex(RUNBOOK.read_text(encoding="utf-8"), r"(?m)^\s*(\$ )?(ssh|scp|rsync) ")

    def test_a_changed_program_or_template_of_a_network_role_is_announced(self):
        """The notice compares a hash. It covers every file of the roles that act on the network, not chosen values alone."""
        play = PLAYBOOK.read_text(encoding="utf-8")
        reading, described = play.split("- name: Read the files of the network roles")[1].split("- name: Describe the network inputs")
        found = dict(re.findall(r"'/roles/(\w+)'\] \* \(relay_agent_host_want\.(\w+) != 'off'\)", reading))
        # The roles whose state the wrapper takes for the network's (network_idle).
        idle = described.split("'network_idle'")[1].split("'network_inputs'")[0]
        self.assertEqual({f"relay_agent_{state}": state for state in re.findall(r"relay_agent_host_want\.(\w+) == 'off'", idle)}, found)
        for role in found:
            self.assertTrue((ROOT / "ansible/roles" / role / "tasks/main.yml").is_file(), role)
        for line in ("recurse: true", "get_checksum: true", "checksum_algorithm: sha256"):
            self.assertIn(line, reading)
        inputs = described.split("tags: [always]")[0]
        self.assertIn("          files: >-", inputs)
        self.assertIn("rejectattr('path', 'search', '/(tests|__pycache__)/|[.]md$')", inputs)
        self.assertIn("zip(found | map(attribute='checksum'))", inputs)
        # What such a role installs from a place outside of itself has its own line.
        outside = set()
        for role in found:
            defaults = yaml.safe_load((ROOT / "ansible/roles" / role / "defaults/main.yml").read_text(encoding="utf-8"))
            for task in tasks_of(ROOT / "ansible/roles" / role / "tasks/main.yml"):
                source = str((task.get("ansible.builtin.copy") or task.get("ansible.builtin.template") or {}).get("src", ""))
                name = re.fullmatch(r"\{\{ (\w+) \}\}", source)
                if name and name[1] != "item":
                    source = defaults[name[1]]
                if ".." in source or "_dir" in source or source.startswith("/"):
                    outside.add(source)
        self.assertEqual({"{{ playbook_dir }}/../scripts/relay-agent-sdn-deadman.sh"}, outside)
        for source in outside:
            (read,) = [task for task in self.play[0]["pre_tasks"] if (task.get("ansible.builtin.stat") or {}).get("path") == source]
            self.assertEqual("sha256", read["ansible.builtin.stat"]["checksum_algorithm"])
            self.assertIn(f"{{{{ {read['register']}.stat.checksum | default('') if relay_agent_host_want.sdn_guard != 'off' else '' }}}}",
                          inputs)

    def test_the_workflow_and_the_runbook_carry_the_host_tier(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        for role in ("relay_agent_host_pull", "relay_agent_sdn_guard", "relay_agent_vm_build_seed"):
            self.assertIn(f"ansible/roles/{role}", workflow)
            self.assertTrue((ROOT / "ansible/roles" / role / "tests/lint-play.yml").is_file())
        self.assertIn("relay-agent-host.yml --syntax-check", workflow)
        for banned in ("secrets.", "continue-on-error", "|| true", "tofu apply", "ansible-playbook -i inventory"):
            self.assertNotIn(banned, workflow)
        runbook = RUNBOOK.read_text(encoding="utf-8")
        for needle in ("/etc/relay-agent-host/release.pub", "/etc/relay-agent-host/source.json", ".sig",
                       "HostNetworkChange", "docs/keys/relay-agent-host-release.pub", "RULE SET before",
                       "What still needs a person"):
            self.assertIn(needle, runbook)

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_a_test_that_did_not_run_fails_the_job(self):
        """The part of the workflow's step that reads the log of the tests, run as the runner does."""
        (step,) = [step["run"] for job in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"].values()
                   for step in job["steps"] if "run" in step]
        self.assertNotRegex(step, r"(?m)^\s*! ", "bash ends no step for a command behind `!`")
        reading = step[step.index("# A skipped class"):step.index("rm -f relay-agent-host-tier-tests.log")]
        with tempfile.TemporaryDirectory() as tmp:
            for log, code in (("Ran 9 tests\nOK\n", 0), ("Ran 9 tests\nOK (skipped=1)\n", 1), ("test_x ... skipped 'no git'\nOK\n", 1)):
                (Path(tmp) / "relay-agent-host-tier-tests.log").write_text(log, encoding="utf-8")
                done = subprocess.run(["bash", "-c", f"set -euo pipefail\n{reading}\n: the next command"], cwd=tmp,
                                      capture_output=True, check=False)
                self.assertEqual(code, done.returncode, log)
        # The runner prints each test's name and the first line of its text: neither may hold one of the two words.
        for name in re.findall(r"scripts\.tests\.(\w+)", step):
            source = (ROOT / f"scripts/tests/{name}.py").read_text(encoding="utf-8")
            self.assertEqual([], [said for said in re.findall(r'(?m)^    def (test_\w+)\(self\):\n(?:        """(.*))?', source)
                                  if re.search("skipped|SKIP", " ".join(said))], name)


if __name__ == "__main__":
    unittest.main()
