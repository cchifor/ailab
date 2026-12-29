"""A fresh dev worker's first converge through tasks/openbao.yml (ansible role dev_worker, ADR 0020/0028).

    python3 -m unittest scripts.tests.test_dev_worker_fresh_host_cred -v

On 2026-12-28 the first converge of two new VMs (dev-worker-5 and dev-worker-6) stopped at "Check that the
vault is reachable under this host's own AppRole": it ran /usr/local/bin/cred, which the role installed
only further down. And once installed, `cred` reads the bao agent's sink token, which a fresh host
does not have until openbao_switch.yml first starts the agent. Later that night a first switch that
failed and rolled back left agent.hcl in place, with no agent.hcl.last-good and the agent dead, and the
next run failed closed at the same check. These tests hold:

- the cred helper is installed before every task that runs /usr/local/bin/cred, imported files included;
- the vault check defers ("deferred: ...", exit 0, `cred` never run) only on a host whose agent has never
  been verified: no agent.hcl.last-good (the copy openbao_switch.yml keeps of the last verified agent.hcl)
  and no readable sink token, whether agent.hcl is there or not. The probe is then skipped, the platform
  fact is false, so this run renders no platform stanza, and the report does not claim the KV lacks the
  fields (that is not known);
- everywhere else it still runs `cred list`, and an unreachable vault fails the play: an outage must never
  remove the platform stanzas from a working agent.hcl.

The check's shell is rendered from the task with jinja2 and run with bash against a stub cred and fixture
paths, for every combination of agent.hcl.last-good, agent.hcl, sink token and vault state. Nothing here
touches a vault or a host.
"""

import itertools
import os
import pathlib
import re
import shlex
import subprocess
import tempfile
import unittest

import jinja2
import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
ROLE = REPO / "ansible/roles/dev_worker"
TASKS = ROLE / "tasks"
DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
SWITCH_FILES = yaml.safe_load((ROLE / "vars/main.yml").read_text(encoding="utf-8"))["dev_worker_openbao_switch_files"]
CRED = "/usr/local/bin/cred"
CHECK = "Check that the vault is reachable under this host's own AppRole"
PROBE = "Probe this host's platform_* KV fields"
RECORD = "Record whether this host has its platform credentials yet"
REPORT = "Report that platform access is not provisioned yet on this host"
HOST = "dev-worker-5"

ENV = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True, keep_trailing_newline=True)
ENV.filters["quote"] = lambda s: shlex.quote(str(s))  # ansible's `quote` is shlex.quote
ENV.filters["bool"] = lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
ENV.tests["succeeded"] = lambda r: not r.get("failed", False)  # ansible's `succeeded`: not failed
ENV.tests["search"] = lambda v, pat: re.search(pat, str(v)) is not None  # ansible's `search` test

DEFERRED = {"rc": 0, "failed": False, "stdout": "deferred: no verified bao agent on this host yet"}
LISTED = {"rc": 0, "failed": False, "stdout": "Keys\n----\ncommon"}
SKIPPED = {"changed": False, "skipped": True, "skip_reason": "Conditional result was False"}


def flatten(items):
    """Every task of a task list, block/rescue/always flattened, in file order."""
    out = []
    for t in items or []:
        out.append(t)
        for k in ("block", "rescue", "always"):
            out.extend(flatten(t.get(k)))
    return out


def tasks(name):
    return flatten(yaml.safe_load((TASKS / name).read_text(encoding="utf-8")))


def task(name, prefix):
    hits = [t for t in tasks(name) if str(t.get("name", "")).startswith(prefix)]
    assert len(hits) == 1, "%s has %d tasks named %r" % (name, len(hits), prefix)
    return hits[0]


def runs_cred(t, seen=()):
    """Does this task, or a task file it imports or includes, reference the cred helper?"""
    body = dict(t)
    body.pop("name", None)
    if CRED in yaml.safe_dump(body):
        return True
    for key in ("ansible.builtin.import_tasks", "ansible.builtin.include_tasks", "import_tasks", "include_tasks"):
        sub = t.get(key)
        if isinstance(sub, str) and sub not in seen and (TASKS / sub).exists():
            if any(runs_cred(x, seen + (sub,)) for x in tasks(sub)):
                return True
    return False


def is_cred_install(t):
    copy = t.get("ansible.builtin.copy") or {}
    return copy.get("src") == "cred" and copy.get("dest") == CRED


def when_list(t):
    w = t.get("when", [])
    return w if isinstance(w, list) else [w]


def holds(expr, **v):
    return ENV.from_string("{{ (" + expr + ") | bool }}").render(**v) == "True"


class CredHelperOrderTest(unittest.TestCase):
    def test_cred_is_installed_before_every_task_that_runs_it(self):
        ts = tasks("openbao.yml")
        installs = [i for i, t in enumerate(ts) if is_cred_install(t)]
        self.assertEqual(len(installs), 1, "openbao.yml must install %s exactly once" % CRED)
        users = [(i, t.get("name")) for i, t in enumerate(ts) if not is_cred_install(t) and runs_cred(t)]
        self.assertTrue(any(n == CHECK for _, n in users), "the vault check no longer runs %s?" % CRED)
        early = [n for i, n in users if i < installs[0]]
        self.assertEqual(early, [], "these tasks run %s before it is installed" % CRED)

    def test_the_install_is_unchanged(self):
        copy = next(t for t in tasks("openbao.yml") if is_cred_install(t))["ansible.builtin.copy"]
        self.assertEqual(copy, {"src": "cred", "dest": CRED, "owner": "root", "group": "root", "mode": "0755"})


class VaultCheckDeferralTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.check = task("openbao.yml", CHECK)
        # The agent's config, and the copy of it that the switch records after a verified start: the
        # check must look where openbao_switch.yml writes them.
        cls.hcl = task("openbao_switch.yml", "Lay down the bao agent config")["ansible.builtin.template"]["dest"]
        record = task("openbao_switch.yml", "Record every managed file as the last verified version")
        assert record["loop"] == "{{ dev_worker_openbao_switch_files }}" and "agent.hcl" in SWITCH_FILES
        cls.last_good = ENV.from_string(record["ansible.builtin.copy"]["dest"]).render(item="agent.hcl")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        stub = self.dir / "cred"
        stub.write_text('#!/bin/sh\necho "$*" >>"$STUB_CALLS"\n[ "$1" = list ] || exit 2\n'
                        '[ -n "$STUB_VAULT_UP" ] || { echo "cred: vault unreachable" >&2; exit 1; }\n'
                        'printf "Keys\\n----\\ncommon\\n"\n', encoding="utf-8")
        stub.chmod(0o755)
        self.stub = str(stub)

    def run_check(self, last_good, hcl, sink, vault_up):
        case = self.dir / ("case-%d%d%d%d" % (last_good, hcl, sink, vault_up))
        case.mkdir()
        f_last_good, f_hcl, f_sink, calls = case / "agent.hcl.last-good", case / "agent.hcl", case / "sink", case / "calls"
        for want, f, text in ((last_good, f_last_good, "vault {}\n"), (hcl, f_hcl, "vault {}\n"), (sink, f_sink, "stub-sink")):
            if want:
                f.write_text(text, encoding="utf-8")
        script = ENV.from_string(self.check["ansible.builtin.shell"]).render(dev_worker_openbao_sink_token=str(f_sink))
        # last-good first: the agent.hcl path is a prefix of it.
        script = script.replace(self.last_good, str(f_last_good)).replace(self.hcl, str(f_hcl)).replace(CRED, self.stub)
        env = dict(os.environ, STUB_CALLS=str(calls), STUB_VAULT_UP="1" if vault_up else "")
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
        called = calls.exists() and calls.read_text(encoding="utf-8").strip() != ""
        return r.returncode, r.stdout, r.stderr, called

    def test_the_task_fails_closed(self):
        c = self.check
        self.assertEqual(c.get("register"), "dev_worker_cred_list")
        self.assertIs(c.get("check_mode"), False, "read-only: it must run in check mode too")
        self.assertIs(c.get("changed_when"), False)
        for k in ("failed_when", "ignore_errors", "when"):
            self.assertNotIn(k, c, "a non-zero exit must fail the play, on every host")

    def test_it_keys_on_the_last_verified_config(self):
        self.assertEqual(self.last_good, self.hcl + ".last-good")
        self.assertIn(self.last_good, self.check["ansible.builtin.shell"])

    def test_every_combination(self):
        for last_good, hcl, sink, vault_up in itertools.product((False, True), repeat=4):
            with self.subTest(last_good=last_good, agent_hcl=hcl, sink_token=sink, vault_up=vault_up):
                rc, out, err, called = self.run_check(last_good, hcl, sink, vault_up)
                if not last_good and not sink:
                    # Never verified here (a fresh host, or a first switch that rolled back): defer.
                    self.assertEqual((rc, called), (0, False), (out, err))
                    self.assertTrue(out.startswith("deferred: "), out)
                    self.assertNotRegex(out, r"(?i)no platform_\* fields|has no platform", "unknown when deferred")
                else:
                    self.assertTrue(called and not out.startswith("deferred"), (out, err))
                    if vault_up:
                        self.assertEqual(rc, 0, err)
                        self.assertTrue(out.startswith("Keys"), out)
                    else:
                        self.assertNotEqual(rc, 0, "an unreachable vault must fail the play (%r)" % out)

    def test_the_sink_token_is_the_one_cred_reads(self):
        cred_sink = re.search(r"CRED_TOKEN_FILE:-([^}]+)\}", (ROLE / "files/cred").read_text(encoding="utf-8")).group(1)
        self.assertEqual(DEFAULTS["dev_worker_openbao_sink_token"], cred_sink)
        self.assertIn("dev_worker_openbao_sink_token", self.check["ansible.builtin.shell"])


class DeferredProbeTest(unittest.TestCase):
    """A deferred check skips the probe and leaves the platform fact false; a real list still probes."""

    def test_the_probe_is_skipped_when_the_check_deferred(self):
        probe = task("openbao.yml", PROBE)
        self.assertIs(probe.get("check_mode"), False)
        cond = " and ".join("(%s)" % w for w in when_list(probe))
        self.assertFalse(holds(cond, dev_worker_cred_list=DEFERRED), "the probe must not run on a deferred check")
        self.assertTrue(holds(cond, dev_worker_cred_list=LISTED), "the probe must run after a real list")

    def test_a_skipped_probe_records_no_platform_fields(self):
        expr = task("openbao.yml", RECORD)["ansible.builtin.set_fact"]["dev_worker_platform_fields_present"]
        self.assertEqual(ENV.from_string(expr).render(dev_worker_platform_probe=SKIPPED).strip(), "False")
        self.assertEqual(ENV.from_string(expr).render(dev_worker_platform_probe={"rc": 0}).strip(), "True")

    def test_the_report_does_not_claim_absent_fields_when_deferred(self):
        msg = task("openbao.yml", REPORT)["ansible.builtin.debug"]["msg"]
        deferred = ENV.from_string(msg).render(inventory_hostname=HOST, dev_worker_cred_list=DEFERRED,
                                               dev_worker_platform_probe=SKIPPED)
        self.assertNotRegex(deferred, r"has no platform_\* fields", "whether the KV has them is not known")
        self.assertIn("skipped", deferred)
        missing = ENV.from_string(msg).render(inventory_hostname=HOST, dev_worker_cred_list=LISTED,
                                              dev_worker_platform_probe={"rc": 90, "stdout": "missing:platform_pg_user"})
        self.assertIn("has no platform_* fields yet (missing:platform_pg_user)", missing)


if __name__ == "__main__":
    unittest.main()
