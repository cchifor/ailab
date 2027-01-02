"""Offline tests of scripts/relay_agent_guest_units.py: the pin of the relay release the agent VM image is built from, one
digest, and what follows from it; and of the workflow that runs it, .gitea/workflows/relay-agent-guest-units.yaml. No
network: each case makes a release up (scripts/tests/relay_guest_release.py), a registry on the loopback serves it, and a
stand-in `docker` answers for cosign. The inputs file is made here too: what the committed one pins at the moment changes no
case. The workflow's one step is also run, with this repository's side made here and the registry's address replaced.

    python3 -m unittest discover -s scripts/tests -p "test_relay_agent_guest_units.py" -v
"""
import contextlib
import copy
import hashlib
import http.server
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/relay_agent_guest_units.py"
WORKFLOW = ROOT / ".gitea/workflows/relay-agent-guest-units.yaml"  # main
RENDER = ROOT / ".gitea/workflows/relay-agent-site-render.yaml"  # a pull request
sys.path.insert(0, str(pathlib.Path(__file__).parent))
import relay_guest_release as made  # noqa: E402

SPEC = importlib.util.spec_from_file_location("relay_agent_guest_units", SCRIPT)
tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tool)
INPUTS_TEXT = "---\n# stand-in\nrelay_agent_vm_build:\n  # decided by pull request\n  relay_artifact: null\n\n"


class Fixture(unittest.TestCase):
    """This repository's side in a directory: the role's two lists, and an inputs file with nothing decided."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="relay-agent-guest-units-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "ailab"
        for rel in (tool.ROLE_VARS, tool.ROLE_DEFAULTS, tool.SIGNER, *tool.PUBLIC_KEYS, tool.JOBS):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, self.root / rel)
        # The role's npm locks: their names are all the tool looks at.
        for of in ("codex/0.159.1", "pi/1.1.0"):
            self.lock(of)
        self.inputs = self.root / tool.INPUTS
        self.inputs.write_bytes((INPUTS_TEXT + tool.block(tool.NO_RELEASE) + "\n# after the block\n").encode())
        self.jobs = self.root / tool.JOBS
        self.jobs.write_bytes(tool.jobs_text(self.root, tool.NO_RELEASE)[1].encode())
        self.pair()

    def pair(self, **over):
        """vm-agent-pair.yaml with these values, or with none."""
        path = self.root / tool.PAIR
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(tool.pair_text({**dict.fromkeys(tool.PAIR_SHAPES), **over}), encoding="utf-8")

    def lock(self, of):
        """The role has an npm lock for <tool>/<version>."""
        lock = self.root / tool.ROLE_LOCKS / of / "package-lock.json"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("{}", encoding="utf-8")

    def pin(self, digest):
        """What the reviewed pull request changes: relay_artifact, and nothing else."""
        text, count = re.subn(r"(?m)^  relay_artifact: .*$", f"  relay_artifact: {digest or 'null'}", self.inputs.read_bytes().decode())
        self.assertEqual(count, 1)
        self.inputs.write_bytes(text.encode())

    def release(self, **over):
        """(digest, the directory `fetch` would make) of a made-up release."""
        directory = pathlib.Path(tempfile.mkdtemp(dir=self.tmp))
        return made.write(directory, made.make(**over)), directory

    def pinned(self, **over):
        """The same, pinned; the options of the commands that compare with it."""
        digest, directory = self.release(**over)
        self.pin(digest)
        return "--artifact", str(directory)

    def run_tool(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main(list(args), root=self.root)
        return code, out.getvalue() + err.getvalue()

    def refused(self, said, *args):
        """The command fails, says why, and writes nothing."""
        before = self.inputs.read_bytes()
        code, text = self.run_tool(*args)
        self.assertEqual(code, 1, text)
        self.assertIn(said, text)
        self.assertNotIn("Traceback", text)
        self.assertEqual(self.inputs.read_bytes(), before)
        return text

    def block(self):
        return yaml.safe_load(self.inputs.read_text(encoding="utf-8"))[tool.RELEASE_KEY]


class Pin(Fixture):
    def test_the_committed_file_is_current(self):
        done = subprocess.run([sys.executable, "-B", str(SCRIPT), "check"], capture_output=True, text=True, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        doc = yaml.safe_load((ROOT / tool.INPUTS).read_text(encoding="utf-8"))
        # One value is decided, and until it is there is no pin: no stale and no invented one.
        self.assertEqual((set(doc), set(doc["relay_agent_vm_build"])), ({"relay_agent_vm_build", tool.RELEASE_KEY}, {"relay_artifact"}))
        self.assertEqual({value is None for value in doc[tool.RELEASE_KEY].values()}, {doc["relay_agent_vm_build"]["relay_artifact"] is None})
        # The build stops at a harness version without its npm lock.
        tools = yaml.safe_load((ROOT / tool.ROLE_VARS).read_text(encoding="utf-8"))["relay_agent_vm_harness_tools"]
        for name, version in (doc[tool.RELEASE_KEY]["harness"] or {}).items():
            self.assertTrue((ROOT / tool.ROLE_LOCKS / tools[name] / version / "package-lock.json").is_file(), f"{name} {version}")

    def test_render_writes_what_follows_from_the_digest_and_nothing_else(self):
        args = self.pinned()
        before = self.inputs.read_bytes().decode()
        self.assertEqual(self.run_tool("render", *args)[0], 0)
        after = self.inputs.read_bytes().decode()
        manifest, _, tar = ((pathlib.Path(args[1]) / name).read_bytes() for name in tool.FETCHED)
        self.assertEqual(self.block(), {"version": made.VERSION, "commit": made.COMMIT, "artifact": made.digest(manifest),
                                        "rootfs": made.digest(tar), "rootfs_bytes": len(tar),
                                        "harness": {"codex": "0.159.1", "pi": "1.1.0"},
                                        "probe": {"path": tool.PROBE, "sha256": made.digest(made.PROBE.encode())}})
        self.assertEqual((after.split(tool.BEGIN)[0], after.split(tool.END + "\n")[1]),
                         (before.split(tool.BEGIN)[0], before.split(tool.END + "\n")[1]))
        self.assertNotIn("\r", after)
        self.assertIn("are current", self.run_tool("render", *args)[1])
        self.assertIn(made.VERSION, self.run_tool("check", *args)[1])
        # Without the artifact `check` passes and says what it did not do.
        code, said = self.run_tool("check")
        self.assertEqual(code, 0)
        self.assertIn("NOT compared with the artifact", said)

    def probe_pin(self):
        document = next(d for d in yaml.safe_load_all(self.jobs.read_text(encoding="utf-8")) if "jobs.json" in (d or {}).get("data", {}))
        return json.loads(document["data"]["jobs.json"])["relay"]

    def test_the_jobs_get_the_probes_pin_from_the_same_release_and_lose_it_with_it(self):
        empty = {"probe_commit": "", "probe_path": "", "probe_sha256": ""}
        clean = self.jobs.read_bytes()
        self.assertEqual(self.probe_pin(), empty)
        args = self.pinned()
        self.assertEqual(self.run_tool("render", *args)[0], 0)
        pin = {"probe_commit": made.COMMIT, "probe_path": "/opt/relay/guest/fleet-parity-probe.mjs",
               "probe_sha256": hashlib.sha256(made.PROBE.encode()).hexdigest()}
        self.assertEqual(self.probe_pin(), pin)
        changed = [(a, b) for a, b in zip(clean.decode().split("\n"), self.jobs.read_bytes().decode().split("\n"), strict=True) if a != b]
        self.assertEqual(len(changed), 3, "nothing else of the Jobs is touched")
        good = self.jobs.read_bytes()
        for value in pin.values():
            with self.subTest(value):
                self.jobs.write_bytes(good.replace(value.encode(), b"0" * 64))
                self.refused("the probe's pin is not the one of the block", "check")
        self.jobs.write_bytes(good)
        self.pin(None)
        self.assertEqual(self.run_tool("render")[0], 0)
        self.assertEqual(self.jobs.read_bytes(), clean)
        self.jobs.write_bytes(good)
        self.refused("the probe's pin must be empty", "check")

    def test_a_release_without_the_probe_is_refused(self):
        self.refused(f"the release has no {tool.PROBE}", "render", *self.pinned(files={tool.PROBE: None}))
        self.assertIsNone(self.block()["probe"])

    def test_a_changed_digest_without_a_render_is_stale_with_and_without_the_artifact(self):
        self.run_tool("render", *self.pinned())
        args = self.pinned(version="v1.2.4")
        for given in (("check",), ("check", *args)):
            with self.subTest(args=given[:2]):
                self.refused("do not edit it by hand", *given)
        self.assertEqual(self.run_tool("render", *args)[0], 0)
        self.assertEqual(self.block()["version"], "v1.2.4")

    def test_a_block_edited_by_hand_is_stale(self):
        clean = self.inputs.read_bytes()
        self.inputs.write_bytes(clean.replace(b"  rootfs: null", b"  rootfs: sha256:" + b"a" * 64))
        self.refused("relay_artifact is null, so the whole block must be", "check")
        self.inputs.write_bytes(clean)
        args = self.pinned()
        self.refused("the block was not computed for the guest artifact", "check")
        self.run_tool("render", *args)
        good = self.inputs.read_bytes()
        rootfs = self.block()["rootfs"].encode()
        # A well-formed other value shows against the artifact only: `check` says when it had none.
        self.inputs.write_bytes(good.replace(rootfs, b"sha256:" + b"a" * 64))
        self.assertEqual(self.run_tool("check")[0], 0)
        self.refused("the block is not what the guest artifact", "check", *args)
        for bad in (b"null", b"sha256:" + b"A" * 64, b"a" * 64):
            with self.subTest(bad=bad):
                self.inputs.write_bytes(good.replace(rootfs, bad))
                self.refused("the block was not computed for the guest artifact", "check")
        for name, bad in (("version", "1.2.3"), ("version", "v01.2.3"), ("commit", "abc"), ("rootfs_bytes", "0"), ("rootfs_bytes", "'1'"),
                          ("harness", "null"), ("harness", "{}"), ("harness", "{codex: latest}"), ("harness", "{codex: ^0.159.1}")):
            with self.subTest(name=name, bad=bad):
                self.inputs.write_bytes(re.sub(rf"(?m)^  {name}: .*$", f"  {name}: {bad}", good.decode()).encode())
                self.refused("the block was not computed for the guest artifact", "check")

    def test_taking_the_digest_back_takes_the_block_back(self):
        clean = self.inputs.read_bytes()
        self.run_tool("render", *self.pinned())
        self.pin(None)
        self.refused("the whole block must be", "check")
        self.assertEqual(self.run_tool("render")[0], 0)
        self.assertEqual(self.inputs.read_bytes(), clean)

    def test_the_pin_is_a_digest_and_never_a_tag(self):
        for bad in ("v1.2.3", "v1.2.3-7", "a" * 64, "sha256:" + "a" * 63, "sha256:" + "A" * 64, "''", "latest", "[]"):
            with self.subTest(bad=bad):
                self.pin(bad)
                self.refused("is neither null nor `sha256:` and 64 hex digits", "check")
                self.refused("is neither null nor `sha256:` and 64 hex digits", "fetch", "--into", str(self.tmp / "never"))
        self.assertFalse((self.tmp / "never").exists())
        self.inputs.write_bytes(self.inputs.read_bytes().replace(b"  relay_artifact: []\n", b""))
        self.refused("is neither null", "check")

    def test_another_releases_artifact_does_not_stand_in(self):
        self.pinned()
        _, other = self.release(version="v1.2.4")
        for verb in ("render", "check", "signature"):
            with self.subTest(verb=verb):
                self.refused("holds the guest artifact sha256:", verb, "--artifact", str(other))
        self.refused("render needs --artifact", "render")

    def test_the_markers_are_there_once_and_nothing_is_set_beside_them(self):
        good, end = self.inputs.read_bytes(), tool.END.encode() + b"\n"
        self.assertEqual(good.count(end), 1)
        for text, said in (
                (good.replace(tool.BEGIN.encode() + b"\n", b""), "markers are missing"),
                (good + good[good.index(tool.BEGIN.encode()):], "not there exactly once"),
                (good.replace(end, end + end), "not there exactly once"),
                (good.replace(end, b"  # a note, " + end + end), "each on a line of its own"),
                (good.replace(end, b"  # a note, " + end), "each on a line of its own"),
                (end + good.replace(end, b""), "the END marker is above the BEGIN marker"),
                (good + b"relay_agent_vm_relay_release: {}\n", "is also set outside the GENERATED markers")):
            with self.subTest(said=said):
                self.inputs.write_bytes(text)
                self.refused(said, "check")

    def test_no_spelling_of_the_blocks_key_stands_beside_the_block(self):
        """Every other reader takes the whole file, where another key of the same name can be the one that counts."""
        nothing = self.inputs.read_bytes().decode()
        args = self.pinned()
        self.assertEqual(self.run_tool("render", *args)[0], 0)
        good, into = self.inputs.read_bytes().decode(), self.tmp / "never"
        other = json.dumps({**self.block(), "version": "v9.9.9", "commit": "f" * 40})
        unpack = ("unpack", "--from", str(pathlib.Path(args[1]) / "rootfs.tar"), "--into", str(into))
        for key in (f"{tool.RELEASE_KEY}:", f'"{tool.RELEASE_KEY}":', f"'{tool.RELEASE_KEY}':", f"{tool.RELEASE_KEY} :", f"? {tool.RELEASE_KEY}\n:",
                    '"\\x72elay_agent_vm_relay_release":', f"<<: {{{tool.RELEASE_KEY}:"):
            line = f"{key} {other}{'}' if key.startswith('<<') else ''}\n"
            for text, commands in ((good, (("check",), ("check", *args), ("render", *args), unpack)), (nothing, (("check",), ("render",)))):
                for place, put in (("above", text.replace(tool.BEGIN, line + tool.BEGIN)), ("below", text + line)):
                    self.inputs.write_bytes(put.encode())
                    self.assertIn(tool.RELEASE_KEY, yaml.safe_load(put.replace(tool.RELEASE_KEY + ":\n", "a_block:\n")), "the line sets the key")
                    for command in commands:
                        with self.subTest(key=key, place=place, command=command[:2]):
                            self.refused("is also set outside the GENERATED markers", *command)
        self.assertFalse(into.exists())

    def test_a_block_that_the_whole_file_does_not_read_is_none(self):
        """The markers and the block are there, and stand in a text that goes round them."""
        nothing = self.inputs.read_bytes().decode()
        args = self.pinned()
        self.assertEqual(self.run_tool("render", *args)[0], 0)
        good, into = self.inputs.read_bytes().decode(), self.tmp / "never"
        unpack = ("unpack", "--from", str(pathlib.Path(args[1]) / "rootfs.tar"), "--into", str(into))
        for text, commands in ((good, (("check",), ("check", *args), unpack)), (nothing, (("check",),))):
            self.inputs.write_bytes((text.replace("\n\n" + tool.BEGIN, "\n  note: '\n" + tool.BEGIN) + "  '\n").encode())
            self.assertEqual(list(yaml.safe_load(self.inputs.read_bytes())), ["relay_agent_vm_build"])
            for command in commands:
                with self.subTest(command=command[:2], pinned=text is good):
                    self.refused("of the whole file is not what the block says", *command)
        self.assertFalse(into.exists())

    def test_show_lists_what_an_artifact_holds_for_the_review(self):
        _, directory = self.release()
        code, text = self.run_tool("show", "--artifact", str(directory))
        self.assertEqual(code, 0, text)
        for path, body in made.content().items():
            self.assertRegex(text, rf"(?m)^file 0[0-7]+ {re.escape(path)} {hashlib.sha256(body).hexdigest()}$")
        self.assertIn("link 0777 /opt/relay/bin/relay-turn -> /opt/relay/runtime/relay-turn.mjs", text)


def need(kind, name, **change):
    """NEEDS with one entry changed; a change to None takes the member away."""
    needs = copy.deepcopy(made.NEEDS)
    for entry in needs:
        if entry["kind"] == kind and name in (entry.get("name"), entry.get("path"), (entry.get("names") or [None])[0]):
            entry.update(change)
            return [{k: v for k, v in one.items() if v is not None} for one in needs]
    raise AssertionError(name)


class Contract(Fixture):
    """What a release may hold and ask for, against the image role's own lists."""

    def unfit(self, said, **over):
        text = self.refused(said, "render", *self.pinned(**over))
        self.pin(None)
        return text

    def test_the_role_follows_the_relay_repositorys_list(self):
        # NEEDS is the relay repository's whole list; the role's lists are its other side.
        self.assertEqual(self.run_tool("render", *self.pinned())[0], 0)
        # A release that names no version of a search program is taken as before: the image has a new one either way.
        both = [n for n in made.NEEDS if n.get("names") not in (["fd"], ["rg"])] + [{"kind": "programs", "names": ["fd", "rg"], "in": made.WHERE}]
        for needs in (need("programs", "fd", minimumVersion=None), both):
            self.assertEqual(self.run_tool("render", *self.pinned(needs=needs))[0], 0)

    def test_the_stand_in_holds_what_relays_allowlist_does(self):
        artifact = tool.Artifact(self.release()[1])
        links = {path: entry["target"] for path, entry in artifact.entries.items() if entry["type"] == "link"}
        self.assertEqual((len(artifact.files), len(links)), (25, 4))
        self.assertIn("/usr/lib/systemd/system-preset/00-relay-guest.preset", artifact.files)
        self.assertEqual({target.rsplit("/", 1)[1] for target in links.values()},
                         {"relay-bootstrap.path", "workspace.mount", "relay-identity-reset.service", "relay-turn.mjs"})

    def test_what_the_release_asks_of_the_image_is_what_the_role_provides(self):
        for said, needs in (
                ("same users", need("user", "relay", group="agents")),
                ("same programs of the image; not the same on both sides: /usr/bin/tmux (role 3.2, release 3.4)",
                 need("program", "/usr/bin/tmux", minimumVersion="3.4")),
                ("same programs of the image; not the same on both sides: /usr/bin/node (role 22, release 24)",
                 need("program", "/usr/bin/node", minimumVersion="24")),
                ("same services; not the same on both sides: docker (role data on the root disk, not below /workspace, "
                 "release data on the cache disk, not below /workspace)",
                 need("service", "docker", dataRoot={"on": "cache disk", "notBelow": "/workspace"})),
                ("same services; the role lists and the release has not: docker", [n for n in made.NEEDS if n["kind"] != "service"]),
                ("same services; the release has and the role does not list: podman",
                 made.NEEDS + [{"kind": "service", "name": "podman", "dataRoot": {"on": "root disk", "notBelow": "/workspace"}}]),
                ("not of the shape this tool knows", need("service", "docker", dataRoot=None)),
                ("the release has and the role does not list: /usr/bin/git", made.NEEDS + [{"kind": "program", "path": "/usr/bin/git"}]),
                ("the role lists and the release has not: /usr/sbin/wipefs", [n for n in made.NEEDS if n.get("path") != "/usr/sbin/wipefs"]),
                ("same harness programs; the release has and the role does not list: gemini",
                 need("programs", "claude", names=["claude", "codex", "pi", "gemini"])),
                ("same harness programs; the role lists and the release has not: fd, rg", [n for n in made.NEEDS if n.get("names") not in (["fd"], ["rg"])]),
                ("same least versions of the harness programs; not the same on both sides: fd (role 8.7, release 9.1)",
                 need("programs", "fd", minimumVersion="9.1")),
                ("same least versions of the harness programs; not the same on both sides: rg (role any version, release 14)",
                 need("programs", "rg", minimumVersion="14")),
                ("not the same on both sides: claude (role any version, release 2), codex (role any version, release 2)",
                 need("programs", "claude", minimumVersion="2")),
                ("same harness programs; not the same on both sides", need("programs", "fd", **{"in": ["/opt/tools"]})),
                ("not named: pi; no program of the role, or no exact version: none", need("programs", "claude", screensOf={"codex": "0.159.1"})),
                ("not named: codex, pi", need("programs", "claude", screensOf=None)),
                ("no exact version: gemini 1.0.0", need("programs", "claude", screensOf={"codex": "0.159.1", "pi": "1.1.0", "gemini": "1.0.0"})),
                ("no exact version: codex latest", need("programs", "claude", screensOf={"codex": "latest", "pi": "1.1.0"})),
                ("no exact version: pi ^1.1.0", need("programs", "claude", screensOf={"codex": "0.159.1", "pi": "^1.1.0"})),
                ("same packages of the image; the release has and the role does not list: podman",
                 made.NEEDS + [{"kind": "package", "name": "podman"}]),
                ("same site content; not the same on both sides: hub-ca", need("site", "hub-ca", path="/etc/hub-ca.pem")),
                ("same site content; the release has and the role does not list: tenant", made.NEEDS + [{"kind": "site", "name": "tenant"}]),
                ("asks for a 'device'", made.NEEDS + [{"kind": "device", "name": "gpu"}]),
                ("not of the shape this tool knows", made.NEEDS + [{"name": "no kind"}])):
            with self.subTest(said=said):
                self.unfit(said, needs=needs)

    def test_a_release_that_names_other_harness_versions_changes_the_image_with_the_pin(self):
        """No edit of a list of the role, and Claude Code follows too once a release has captured its screen. The npm lock of the
        version comes in the same pull request: without it the build would stop, so the pin does."""
        for screens, locks in (({"codex": "0.200.0", "pi": "1.2.0"}, ["codex/0.200.0", "pi/1.2.0"]),
                               ({"claude": "2.1.300", "codex": "0.159.1", "pi": "1.1.0"}, ["claude-code/2.1.300"])):
            with self.subTest(screens=screens):
                for lock in locks:
                    self.unfit(f"files/npm/{lock}", needs=need("programs", "claude", screensOf=screens))
                    self.lock(lock)
                args = self.pinned(needs=need("programs", "claude", screensOf=screens))
                self.assertEqual(self.run_tool("render", *args)[0], 0)
                self.assertEqual(self.block()["harness"], screens)
                self.assertEqual(self.run_tool("check", *args)[0], 0)
                into = pathlib.Path(tempfile.mkdtemp(dir=self.tmp)) / "unpacked"
                self.assertEqual(self.run_tool("unpack", "--from", str(pathlib.Path(args[1]) / "rootfs.tar"), "--into", str(into))[0], 0)
                self.assertEqual(json.loads((into / "release.json").read_text(encoding="utf-8"))["release"]["harness"], screens)

    def test_the_place_owner_and_mode_of_every_entry(self):
        for said, over in (
                ("file /etc/cron.d/x (0644, root:root)", {"files": {"/etc/cron.d/x": b"x"}}),
                ("directory /etc/cron.d", {"files": {"/etc/cron.d/x": b"x"}}),
                ("file /etc/systemd/system/x.service", {"files": {"/etc/systemd/system/x.service": b"[Unit]\n"}}),
                ("directory /home", {"files": {"/home/relay/.ssh/authorized_keys": b"x"}}),
                ("file /opt/relay/runtime/x (4755", {"files": {"/opt/relay/runtime/x": b"x"}, "modes": {"/opt/relay/runtime/x": "4755"}}),
                ("file /opt/relay/bin/relay-holder (0644", {"modes": {"/opt/relay/bin/relay-holder": "0644"}}),
                ("link /opt/relay/bin/sh (0777, root:root, to /bin/sh)", {"links": {"/opt/relay/bin/sh": "/bin/sh"}}),
                ("link /opt/relay/bin/web", {"links": {"/opt/relay/bin/web": "/opt/relay/runtime/relay-web.cjs"}}),
                ("link /opt/relay/runtime/x", {"links": {"/opt/relay/runtime/x": "/opt/relay/runtime/relay-turn.mjs"}}),
                ("link /etc/systemd/system/multi-user.target.wants/ssh.service",
                 {"links": {"/etc/systemd/system/multi-user.target.wants/ssh.service": "/usr/lib/systemd/system/ssh.service"}}),
                ("the release has no /etc/machine-id", {"files": {"/etc/machine-id": None}})):
            with self.subTest(said=said):
                before = said if said.startswith("directory") else None
                # A directory comes before the file in it, so one of the two is what is named.
                text = self.unfit("", **over)
                self.assertTrue(said in text or (before is None and "directory" in text), text)

        def owned(guest):
            guest["entries"][-1]["owner"] = "1000:1000"
        self.unfit("does not hold what its guest manifest says", change=owned)

    def test_the_units_enable_what_they_ask_for_and_nothing_else(self):
        unit = made.UNITS + "relay-holder.service"
        self.unfit("the release enables", links={"/etc/systemd/system/multi-user.target.wants/relay-holder.service": unit})
        self.unfit("the release enables", links={"/etc/systemd/system/multi-user.target.wants/workspace.mount": None})
        self.unfit("the release enables", change=lambda guest: guest["enabledUnits"].pop())
        self.unfit("has no relay-holder.service, which the image role writes a drop-in for", files={unit: None})
        self.unfit("has a CR", files={unit: b"[Unit]\r\n"})

    def test_the_lines_without_which_a_guest_does_not_come_up(self):
        for path, old, new, said in (
                ("/usr/lib/tmpfiles.d/relay-guest.conf", "d /run/relay/router ", "d /run/relay/other ", "makes no /run/relay/router"),
                ("/usr/lib/tmpfiles.d/relay-guest.conf", "d /run/relay/router ", "#d /run/relay/router ", "makes no /run/relay/router"),
                (made.UNITS + "workspace.mount", "noatime,nofail", "noatime", "is not `nofail`"),
                (made.UNITS + "workspace.mount", "noatime,nofail", "noatime,x-nofail.y", "is not `nofail`"),
                (tool.PRESET, "disable *", "enable relay-*\ndisable *", "does not say `disable *` and nothing else"),
                (tool.PRESET, "disable *", "#disable *", "does not say `disable *` and nothing else")):
            with self.subTest(said=said, new=new):
                self.unfit(said, files={path: made.FILES[path].replace(old, new).encode()})
        for path in {line[0] for line in tool.LINES}:
            with self.subTest(gone=path):
                self.unfit(path, files={path: None})
        # `nofail` first, last or alone is the same option.
        for options in ("nofail", "nofail,noatime"):
            files = {made.UNITS + "workspace.mount": made.FILES[made.UNITS + "workspace.mount"].replace("noatime,nofail", options).encode()}
            self.assertEqual(self.run_tool("render", *self.pinned(files=files))[0], 0)

    def test_a_private_key_is_refused_and_not_printed(self):
        header = b"-----BEGIN PRIVATE " + b"KEY-----"
        body = b"QUJDREVGR0hJSktMTU5PUA=="
        text = self.unfit("holds a private key in /opt/relay/runtime/relay-web.cjs",
                          files={"/opt/relay/runtime/relay-web.cjs": header + b"\n" + body + b"\n"})
        self.assertNotIn(body.decode(), text)
        # A program that names the header holds no key.
        named = {"/opt/relay/runtime/relay-web.cjs": b'if (text.startsWith("' + header + b'")) throw 1;\n'}
        self.assertEqual(self.run_tool("render", *self.pinned(files=named))[0], 0)

    def test_the_role_names_no_file_of_a_release(self):
        """The one copy of what a release holds is the release's own list. The probe is named: its runner is the image's."""
        text = (ROOT / tool.ROLE_VARS).read_text(encoding="utf-8")
        role = yaml.safe_load(text)
        known = {path.rsplit("/", 1)[1] for path in made.content()} - set(
            role["relay_agent_vm_harness_units"]) - {"machine-id", tool.PROBE.rsplit("/", 1)[1]}
        named = {word for line in text.splitlines() if not line.lstrip().startswith("#") for word in re.findall(r"[A-Za-z0-9._-]+", line)}
        self.assertEqual(sorted(known & named), [])


class ArtifactFile(Fixture):
    """The artifact itself: every byte is held to the digests of its manifest."""

    def test_a_directory_that_is_not_what_the_manifest_names(self):
        args = self.pinned()
        directory = pathlib.Path(args[1])
        for name, said in (("config.json", "the guest manifest of the guest artifact is not the one"),
                           ("rootfs.tar", "the root filesystem of the guest artifact is not the one"),
                           ("manifest.json", "")):
            with self.subTest(name=name):
                good = (directory / name).read_bytes()
                (directory / name).write_bytes(good + b" ")
                self.refused(said, "render", *args)
                (directory / name).unlink()
                self.refused("is not what `fetch` makes", "render", *args)
                (directory / name).write_bytes(good)
        self.assertEqual(self.run_tool("render", *args)[0], 0)

    def test_a_guest_manifest_that_is_not_the_kind(self):
        def set_member(name, value):
            return lambda guest: guest.__setitem__(name, value)
        for name, value in (("version", 2), ("component", "vm-guest"), ("platform", "linux/arm64"), ("release", "1.2.3"),
                            ("sourceCommit", "main"), ("holderProfiles", 1), ("rootfs", {})):
            with self.subTest(name=name):
                self.refused("is not of the kind this tool knows", "render", *self.pinned(change=set_member(name, value)))
        self.refused("not of the shape this tool knows", "render", *self.pinned(change=lambda guest: guest.pop("entries")))
        self.refused("does not hold what its guest manifest says", "render", *self.pinned(change=lambda guest: guest["entries"].pop()))

    def test_the_annotations_and_the_media_types(self):
        manifest, config, tar = made.make()

        def with_manifest(change):
            document = json.loads(manifest)
            change(document)
            directory = pathlib.Path(tempfile.mkdtemp(dir=self.tmp))
            self.pin(made.write(directory, [json.dumps(document).encode(), config, tar]))
            return "render", "--artifact", str(directory)
        note = "org.opencontainers.image.version"
        self.refused("is not of the kind this tool knows", *with_manifest(lambda d: d["annotations"].__setitem__(note, "v9.9.9")))
        self.refused("not of the shape", *with_manifest(lambda d: d.pop("annotations")))
        for change in (lambda d: d.__setitem__("artifactType", "application/vnd.oci.image.config.v1+json"),
                       lambda d: d["layers"].pop(), lambda d: d["layers"].reverse(),
                       lambda d: d["config"].__setitem__("mediaType", "x"), lambda d: d.__setitem__("schemaVersion", 1)):
            self.refused("it is no guest artifact of a relay release", *with_manifest(change))

    def test_a_tar_with_a_path_twice_or_a_device(self):
        for change in (lambda entries: entries + [entries[-1]],
                       lambda entries: entries + [dict(entries[-1], path="/opt/relay/../../etc/passwd")]):
            manifest, config, _ = made.make()
            guest, document = json.loads(config), json.loads(manifest)
            guest["entries"] = change(guest["entries"])
            tar = made.rootfs(guest["entries"], {**made.content(), "/opt/relay/../../etc/passwd": b"x"})
            guest["rootfs"] = {"digest": made.digest(tar), "bytes": len(tar), "unpackAt": "/"}
            config = json.dumps(guest).encode()
            document["config"].update(digest=made.digest(config), size=len(config))
            document["layers"][0].update(digest=made.digest(tar), size=len(tar))
            directory = pathlib.Path(tempfile.mkdtemp(dir=self.tmp))
            self.pin(made.write(directory, [json.dumps(document).encode(), config, tar]))
            self.refused("names a path twice, or one that is not plain", "render", "--artifact", str(directory))

    def test_unpack_writes_the_pinned_bytes_for_the_role(self):
        args = self.pinned()
        given = pathlib.Path(args[1]) / "rootfs.tar"
        into = self.tmp / "unpacked"
        # Not before `render`: the block has the digest that the bytes are compared with.
        self.refused("the block was not computed", "unpack", "--from", str(given), "--into", str(into))
        self.run_tool("render", *args)
        # The disk is larger than the tar: Proxmox rounds an image up.
        disk = self.tmp / "disk"
        disk.write_bytes(given.read_bytes() + b"\0" * 5000)
        code, said = self.run_tool("unpack", "--from", str(disk), "--into", str(into))
        self.assertEqual(code, 0, said)
        for path, body in made.content().items():
            self.assertEqual((into / "files" / path[1:]).read_bytes(), body)
        record = json.loads((into / "release.json").read_text(encoding="utf-8"))
        self.assertEqual(record["release"], self.block())
        self.assertEqual([(e["path"], e["type"], e["mode"], e["owner"]) for e in record["entries"]],
                         [(e["path"], e["type"], e["mode"], e["owner"]) for e in json.loads(made.make()[1])["entries"]])
        self.refused("exists: name a directory that does not", "unpack", "--from", str(disk), "--into", str(into))

    def test_unpack_takes_nothing_but_the_pinned_bytes(self):
        into = self.tmp / "never"
        given = self.tmp / "disk"
        given.write_bytes(b"x")
        self.refused("no relay release is pinned", "unpack", "--from", str(given), "--into", str(into))
        args = self.pinned()
        self.run_tool("render", *args)
        tar = (pathlib.Path(args[1]) / "rootfs.tar").read_bytes()
        for data in (b"", b"\0" * len(tar), tar[:-1], b"\0" + tar):
            given.write_bytes(data)
            self.refused("does not start with the root filesystem of relay", "unpack", "--from", str(given), "--into", str(into))
        self.refused("could not be read", "unpack", "--from", str(self.tmp / "no-such-disk"), "--into", str(into))
        self.assertFalse(into.exists())


class Registry(http.server.BaseHTTPRequestHandler):
    """Serves `answers` = {path below /v2/relay/vm-guest/, or below /v2/ for another repository: (status, body)} and records
    every request."""

    def do_GET(self):  # noqa: N802
        self.server.asked.append((self.path, dict(self.headers)))
        status, body = self.server.answers.get(self.path.removeprefix("/v2/").removeprefix("relay/vm-guest/"), (404, b"{}"))
        self.send_response(status)
        if self.path in getattr(self.server, "paged", ()):
            self.send_header("Link", "")  # a header may come more than once, and the first one may say nothing
            self.send_header("Link", f'<{self.path}?last=x>; rel="next"')
        if status in (301, 302, 307):
            self.send_header("Location", body.decode())
            body = b""
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class Served(Fixture):
    """A registry on the loopback that holds one release."""

    def setUp(self):
        super().setUp()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Registry)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.address = f"http://127.0.0.1:{self.server.server_port}"
        for patch in (mock.patch.object(tool, "REGISTRY", self.address),
                      # A proxy of the environment is not used: this one answers nothing.
                      mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1", "https_proxy": "http://127.0.0.1:1"})):
            patch.start()
            self.addCleanup(patch.stop)
        self.parts = made.make()
        self.digest = self.serve(self.parts)
        self.pin(self.digest)

    def serve(self, parts):
        manifest, config, tar = parts
        self.server.asked = []
        self.server.answers = {"manifests/" + made.digest(manifest): (200, manifest), "blobs/" + made.digest(config): (200, config),
                               "blobs/" + made.digest(tar): (200, tar)}
        return made.digest(manifest)


class Fetch(Served):
    def fetch(self, name="fetched"):
        return "fetch", "--into", str(self.tmp / name)

    def test_it_reads_the_artifact_by_its_digest_and_nothing_else(self):
        code, said = self.run_tool(*self.fetch())
        self.assertEqual(code, 0, said)
        self.assertIn(made.VERSION, said)
        self.assertEqual([(self.tmp / "fetched" / name).read_bytes() for name in tool.FETCHED], self.parts)
        # Three requests, each names a digest: no tag, no list of tags, and not the unpack program.
        paths = [path for path, _ in self.server.asked]
        self.assertEqual(paths, ["/v2/relay/vm-guest/" + path for path in self.server.answers])
        self.assertEqual([p for p in paths if "tags" in p or not re.search(r"/(manifests|blobs)/sha256:[0-9a-f]{64}$", p)], [])
        for _, headers in self.server.asked:
            self.assertNotIn("Authorization", headers)
            self.assertNotIn("docker", headers["User-Agent"].lower())  # the registry asks such a client to log in
        self.assertEqual(self.run_tool("render", "--artifact", str(self.tmp / "fetched"))[0], 0)
        self.refused("exists: name a directory that does not", *self.fetch())

    def test_nothing_is_fetched_while_nothing_is_pinned(self):
        self.pin(None)
        self.assertEqual(self.run_tool(*self.fetch()), (0, "relay_agent_guest_units: no relay release is pinned: nothing was fetched\n"))
        self.assertEqual((self.server.asked, (self.tmp / "fetched").exists()), ([], False))

    def test_what_the_registry_serves_wrong(self):
        manifest, config, tar = self.parts
        for name, data in (("manifests/" + self.digest, manifest), ("blobs/" + made.digest(config), config), ("blobs/" + made.digest(tar), tar)):
            for answer, said in (((200, data + b" "), "larger than it may be" if name.startswith("blobs") else "is not what the registry served"),
                                 ((200, data[:-1]), "is not what the registry served"), ((404, b"{}"), "HTTP 404"), ((401, b"{}"), "HTTP 401"),
                                 ((307, f"{self.address}/elsewhere".encode()), "HTTP 307")):
                with self.subTest(name=name[:12], said=said):
                    self.serve(self.parts)
                    self.server.answers[name] = answer
                    self.refused(said, *self.fetch("never"))
                    self.assertFalse((self.tmp / "never").exists())
        self.assertNotIn("/elsewhere", [path for path, _ in self.server.asked])

    def test_a_manifest_with_sizes_nobody_should_read(self):
        document = json.loads(self.parts[0])
        for size in (0, -1, tool.ROOTFS_LIMIT + 1, "10", None):
            with self.subTest(size=size):
                document["layers"][0]["size"] = size
                self.pin(self.serve([json.dumps(document).encode(), *self.parts[1:]]))
                self.refused("has a descriptor that is none", *self.fetch("never"))

    def test_a_registry_that_is_not_there(self):
        with mock.patch.object(tool, "REGISTRY", "http://127.0.0.1:1"):
            self.refused("could not be read", *self.fetch("never"))


DOCKER = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
key = next(a for a in sys.argv if a.startswith("type=bind"))
if os.environ["STUB_SIGNED_BY"] not in key:
    print("no matching signatures", file=sys.stderr)
    sys.exit(int(os.environ.get("STUB_EXIT", "12")))
print("\\nVerification for ...\\n" + json.dumps([{"critical": {"image": {"docker-manifest-digest": os.environ["STUB_DIGEST"]}}}]))
"""


# Signs the digests of STUB_SIGNED, whatever the key. And it is the two images of a release that are run: the worker's prints
# its manifest, and the installer's makes the part of it, or says STUB_PART.
SIGNED = """#!/usr/bin/env python3
import json, os, sys
sys.path.insert(0, """ + repr(str(ROOT / "scripts/tests")) + """)
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if "exec kubectl version --client" in sys.argv:
    print("sh: 1: exec: kubectl: not found", file=sys.stderr)
    sys.exit(int(os.environ.get("STUB_KUBECTL", "0")))
if "--entrypoint" in sys.argv:
    print(json.dumps({"by": "the worker image"}), end="")
    sys.exit(0)
if "release" in sys.argv:
    import relay_guest_release as made
    assert json.loads(sys.stdin.read()) == {"by": "the worker image"}
    version = os.environ.get("STUB_VERSION", made.VERSION)
    print(os.environ.get("STUB_PART") or json.dumps(made.part(version, os.environ.get("STUB_COMMIT", made.COMMIT), *sys.argv[-2:])))
    sys.exit(int(os.environ.get("STUB_EXIT", "0")))
digest = sys.argv[-1].split("@")[1]
if digest not in os.environ["STUB_SIGNED"].split():
    print("no signatures found", file=sys.stderr)
    sys.exit(int(os.environ.get("STUB_VERIFY_EXIT", "10")))
print(json.dumps([{"critical": {"image": {"docker-manifest-digest": digest}}}]))
"""


HANGS = """#!/usr/bin/env python3
import json, os, sys, time
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1] == "run":
    time.sleep(60)
"""


@unittest.skipUnless(os.name == "posix", "the stand-in docker is a script with a shebang")
class Signature(Fixture):
    def setUp(self):
        super().setUp()
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(DOCKER, encoding="utf-8")
        (bin_dir / "docker").chmod(0o755)
        self.log = self.tmp / "calls"
        self.args = self.pinned()
        env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "STUB_LOG": str(self.log), "STUB_DIGEST": tool.pinned(self.root),
               "STUB_SIGNED_BY": "relay-image-signing.pub"}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        self.assertEqual(shutil.which("docker"), str(bin_dir / "docker"), "the stand-in must be the first docker on PATH")

    def calls(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_the_active_key_verifies_the_digest_the_release_and_the_commit(self):
        code, said = self.run_tool("signature", *self.args)
        self.assertEqual(code, 0, said)
        self.assertIn("is signed", said)
        call, = self.calls()
        signer = importlib.util.spec_from_file_location("signer", ROOT / tool.SIGNER)
        module = importlib.util.module_from_spec(signer)
        signer.loader.exec_module(module)
        self.assertRegex(module.COSIGN_IMAGE, r"@sha256:[0-9a-f]{64}$")
        at = call.index(module.COSIGN_IMAGE)
        self.assertEqual(call[at + 1:], [
            "verify", "--key", "/key.pub", "--insecure-ignore-tlog=true", "--offline=true", "--check-claims=true",
            "-a", "repo=relay/vm-guest", "-a", f"version={made.VERSION}", "-a", f"commit={made.COMMIT}", "-o", "json",
            f"registry.chifor.me/relay/vm-guest@{tool.pinned(self.root)}"])
        # Nothing but the public key goes into the container, and no credential.
        self.assertRegex(call[2], r"^relay-agent-[0-9a-f]{16}$")
        self.assertEqual(call[:at], ["run", "--name", call[2], "--rm", "--mount",
                                     f"type=bind,source={(self.root / tool.PUBLIC_KEYS[0]).resolve()},target=/key.pub,readonly"])

    def test_the_sha256_the_host_checks_is_the_one_the_signature_covers(self):
        """Acceptance point (a). The signature is on the digest of the manifest, the manifest names the root filesystem by its
        digest, and that digest is the `checksum` of the Proxmox host's download: no value on the way is another one's."""
        for command in ("render", "signature"):
            self.assertEqual(self.run_tool(command, *self.args)[0], 0)
        signed = self.calls()[-1][-1].rpartition("@")[2]
        manifest = (pathlib.Path(self.args[1]) / "manifest.json").read_bytes()
        self.assertEqual(signed, "sha256:" + tool.sha256(manifest))
        covered = json.loads(manifest)["layers"][0]["digest"]
        self.assertEqual(covered, "sha256:" + tool.sha256((pathlib.Path(self.args[1]) / "rootfs.tar").read_bytes()))
        self.assertEqual((self.block()["artifact"], self.block()["rootfs"]), (signed, covered))
        module = (ROOT / "kubernetes/infra/relay-agent-template/main.tf").read_text(encoding="utf-8")
        self.assertRegex(module, r'relay_release += yamldecode\(file\("[^"]*/' + re.escape(tool.INPUTS) + r'"\)\)\.' + tool.RELEASE_KEY + r"\n")
        self.assertIn('(trimprefix(local.relay_release.rootfs, "sha256:")) = local.relay_release }', module)
        download = module.split('resource "proxmox_download_file" "relay_release"')[1].split("\n}\n")[0]
        for line in (r"for_each = toset\(local\.relay_files\)", r'url += ".*/blobs/sha256:\$\{each\.key\}"', r"checksum += each\.key",
                     r'checksum_algorithm += "sha256"'):
            self.assertRegex(download, line)

    def test_the_standby_key_is_the_second_and_there_is_no_third(self):
        with mock.patch.dict(os.environ, {"STUB_SIGNED_BY": "relay-image-signing-standby.pub"}):
            self.assertIn("signing-standby.pub", self.run_tool("signature", *self.args)[1])
        self.log.unlink()
        with mock.patch.dict(os.environ, {"STUB_SIGNED_BY": "nobody"}):
            self.refused("no signature of relay/vm-guest@sha256:", "signature", *self.args)
        self.assertEqual(len(self.calls()), 2)

    def test_an_answer_for_another_digest_is_no_signature(self):
        for digest in ("sha256:" + "0" * 64, ""):
            with self.subTest(digest=digest), mock.patch.dict(os.environ, {"STUB_DIGEST": digest}):
                self.refused("no signature of", "signature", *self.args)

    def test_a_check_that_did_not_run_is_not_a_missing_signature(self):
        """The release would be waited for, every hour and in green, and nobody would look at the check."""
        for code in tool.NOT_SIGNED:
            with mock.patch.dict(os.environ, {"STUB_SIGNED_BY": "nobody", "STUB_EXIT": str(code)}):
                self.refused("no signature of", "signature", *self.args)
        for code in (1, 125, 127):
            with self.subTest(code=code), mock.patch.dict(os.environ, {"STUB_SIGNED_BY": "nobody", "STUB_EXIT": str(code)}):
                self.refused(f"is signed could not be found out: cosign's container ended with exit {code}: no matching", "signature", *self.args)
                with self.assertRaises(tool.Problem) as caught:
                    tool.signature(self.root, pathlib.Path(self.args[1]))
                self.assertNotIsInstance(caught.exception, tool.Unsigned)

    def test_a_missing_key_or_a_missing_docker_fails(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.tmp / "empty")}):
            self.refused("docker could not be run", "signature", *self.args)
        (self.root / tool.PUBLIC_KEYS[0]).unlink()
        self.refused(f"{tool.PUBLIC_KEYS[0]} is missing", "signature", *self.args)


class SignedBeforeUse(unittest.TestCase):
    def test_a_workflow_that_fetches_a_release_verifies_it_before_anything_else(self):
        """In the same step. A job beside it, or the run on main, comes too late for what this one has started by then."""
        found = set()
        for path in sorted(WORKFLOW.parent.glob("*.y*ml")):
            for job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].values():
                for step in job.get("steps", []):
                    lines = [line for line in step.get("run", "").splitlines() if not line.lstrip().startswith("#")]
                    called = re.findall(r'relay_agent_guest_units\.py"?[ \t]+([a-z]+)([^\n]*)', "\n".join(lines))
                    verbs = [verb for verb, _ in called]
                    if not set(verbs) & {"fetch", "render", "unpack", "show"}:
                        continue
                    found.add(path.name)
                    with self.subTest(workflow=path.name, step=step.get("name")):
                        self.assertEqual((lines[0], verbs[:2]), ("set -euo pipefail", ["fetch", "signature"]))
                        self.assertNotRegex(called[1][1], r"[|&;]", "a signature that does not verify ends the step")
        self.assertLessEqual({"relay-agent-guest-units.yaml", "relay-agent-vm-image.yaml"}, found)


class BuildWrapper(unittest.TestCase):
    """scripts/relay-agent-vm-build-guest.sh, which unpacks the release in the build VM. Its test is a shell script, and
    script-tests finds test_*.py only."""

    @unittest.skipIf(os.name == "nt", "run it directly: bash scripts/tests/test-relay-agent-vm-build-guest.sh")
    @unittest.skipUnless(shutil.which("bash"), "bash is not installed")
    def test_the_wrapper_in_a_scratch_root(self):
        done = subprocess.run(["bash", str(ROOT / "scripts/tests/test-relay-agent-vm-build-guest.sh")], capture_output=True, text=True, timeout=600)
        self.assertEqual(done.returncode, 0, "\n".join(line for line in done.stdout.splitlines() if not line.startswith("PASS: ")) + done.stderr)
        self.assertEqual(done.stdout.splitlines()[-1], "ALL PASSED")


@unittest.skipUnless(os.name == "posix", "the stand-in docker is a script with a shebang")
class Images(Served):
    """The VM agent and its installer of the pinned release, found by its commit. The stand-in signs what STUB_SIGNED names."""

    def setUp(self):
        super().setUp()
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(SIGNED, encoding="utf-8")
        (bin_dir / "docker").chmod(0o755)
        self.assertEqual(self.run_tool("fetch", "--into", str(self.tmp / "fetched"))[0], 0)
        patch = mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "STUB_SIGNED": "",
                                             "STUB_LOG": str(self.tmp / "calls")})
        patch.start()
        self.addCleanup(patch.stop)
        self.args = ("images", "--artifact", str(self.tmp / "fetched"))
        for line in ((1, 2), (1, 3)):
            made.contract(self.root / tool.SIGNER, line, agent=True)

    def publish(self, repository, *bodies, commit=made.COMMIT):
        """Puts images of a commit into the registry. -> the digests a release would sign."""
        tags, digests = [f"source-{'b' * 40}-1", "latest"], []
        for number, body in enumerate(bodies):
            tags.append(f"source-{commit}-{number}")
            self.server.answers[f"{repository}/manifests/{tags[-1]}"] = (200, body)
            document = json.loads(body)
            digests += [one["digest"] for one in document["manifests"] if one["platform"]["os"] == "linux"] if "manifests" in document \
                else [made.digest(body)]
        self.server.answers[f"{repository}/tags/list"] = (200, json.dumps({"name": repository, "tags": tags}).encode())
        return digests

    @staticmethod
    def index(digest, *more):
        rows = [("linux", "amd64", digest), ("unknown", "unknown", "sha256:" + "9" * 64), *more]
        return json.dumps({"schemaVersion": 2, "manifests": [{"digest": d, "platform": {"os": o, "architecture": a}} for o, a, d in rows]}).encode()

    def sign(self, *digests):
        os.environ["STUB_SIGNED"] = " ".join(digests)

    def found(self):
        return json.loads((self.tmp / "fetched" / tool.IMAGES).read_text(encoding="utf-8"))

    def test_the_signature_decides_and_the_tag_only_says_where_to_look(self):
        agent, installer = "sha256:" + "4" * 64, b'{"schemaVersion": 2, "config": {}}'
        self.publish("relay/vm-agent", self.index("sha256:" + "5" * 64), self.index(agent))
        self.publish("relay/vm-agent-install", installer)
        self.sign(agent, made.digest(installer))
        code, said = self.run_tool(*self.args)
        self.assertEqual(code, 0, said)
        self.assertEqual(self.found(), {"relay/vm-agent": agent, "relay/vm-agent-install": made.digest(installer)})
        calls = [json.loads(line) for line in (self.tmp / "calls").read_text(encoding="utf-8").splitlines()]
        for call in calls:
            repository = call[-1].split("/", 1)[1].split("@")[0]
            for claim in (f"repo={repository}", f"version={made.VERSION}", f"commit={made.COMMIT}"):
                self.assertIn(claim, call)
        for _, headers in self.server.asked:
            self.assertNotIn("Authorization", headers)

    def test_the_signing_contract_says_whether_a_release_has_them(self):
        """Not the registry: one that lists nothing would make every release one without them, in green."""
        made.contract(self.root / tool.SIGNER, (1, 2), agent=False)
        self.server.asked.clear()
        self.assertEqual((self.run_tool(*self.args)[0], self.server.asked), (0, []))
        self.assertEqual(self.found(), dict.fromkeys(tool.AGENT_IMAGES))
        (self.tmp / "fetched" / tool.IMAGES).unlink()
        made.contract(self.root / tool.SIGNER, (1, 2), agent=True)
        for name in tool.AGENT_IMAGES:  # it knows neither repository, and then only images of another release
            self.assertIn(f"lists no image of relay/vm-agent from commit {made.COMMIT}, and relay v1.2.3 has one", self.run_tool(*self.args)[1])
            self.publish(name, b"{}", commit="c" * 40)
        self.assertIn("lists no image of relay/vm-agent from", self.run_tool(*self.args)[1])
        # A line that the contract does not know, and one with half of the two, say nothing about the release.
        text = (self.root / tool.SIGNER).read_text(encoding="utf-8")
        for after, said in (("del SIGNED_REPOS_BY_LINE[1, 2]", "signs nothing"),
                            ("SIGNED_REPOS_BY_LINE[1, 2] = ('relay/vm-agent', 'relay/vm-guest')", "signs relay/vm-agent\n"),
                            ("del SIGNED_REPOS_BY_LINE", "does not say SIGNED_REPOS_BY_LINE (AttributeError)")):
            (self.root / tool.SIGNER).write_text(f"{text}\n{after}\n", encoding="utf-8")
            code, out = self.run_tool(*self.args)
            self.assertEqual((code, said in out), (1, True), out)
        self.assertFalse((self.tmp / "fetched" / tool.IMAGES).exists())
        # The lines of the real one, which main's pin and the next one are of.
        for version, has in (("v0.29.4", False), ("v0.30.0", False), ("v0.31.3", True)):
            self.assertEqual(tool.has_agent(ROOT, version), has, version)

    def test_reading_the_signing_contract_leaves_no_cache_file_beside_it(self):
        """However this was started: the switch is off here, and some who run these tests have it on."""
        with mock.patch.object(sys, "dont_write_bytecode", False):
            tool.cosign_image(self.root)
            self.assertFalse(sys.dont_write_bytecode, "and it is as it was")
        self.assertEqual(list(self.root.rglob("__pycache__")), [])

    def test_what_nobody_signed_or_what_is_not_clear_is_refused(self):
        digest = "sha256:" + "4" * 64
        self.publish("relay/vm-agent", self.index(digest))
        self.publish("relay/vm-agent-install", self.index(digest))
        self.assertIn("0 of the 1 images of relay/vm-agent", self.run_tool(*self.args)[1])
        self.sign(digest)
        both = self.publish("relay/vm-agent", self.index(digest), self.index("sha256:" + "5" * 64))
        self.sign(*both)
        self.assertIn("2 of the 2 images of relay/vm-agent", self.run_tool(*self.args)[1])
        self.sign(digest)
        for body in (self.index(digest, ("linux", "amd64", digest)), self.index("latest"), b"[]", b"{"):
            with self.subTest(body=body[:40]):
                self.server.answers["relay/vm-agent/manifests/source-" + made.COMMIT + "-0"] = (200, body)
                self.assertIn("names no single linux/amd64 image", self.run_tool(*self.args)[1])
        self.publish("relay/vm-agent", self.index(digest))
        self.server.paged = ["/v2/relay/vm-agent-install/tags/list"]
        self.assertIn("tags/list of relay/vm-agent-install is not the whole list", self.run_tool(*self.args)[1])
        self.server.paged = []
        self.server.answers["relay/vm-agent-install/tags/list"] = (404, b"{}")
        self.assertIn("lists no image of relay/vm-agent-install from", self.run_tool(*self.args)[1])
        self.server.answers["relay/vm-agent/tags/list"] = (500, b"{}")
        self.assertEqual(self.run_tool(*self.args)[0], 1, "a registry that cannot be read is not one without the image")
        self.assertFalse((self.tmp / "fetched" / tool.IMAGES).exists())

    def test_the_release_part_is_what_the_installer_of_the_release_prints(self):
        """Two images of the release are run for it, by signed digests, and they get nothing: no network, no volume, no right."""
        part = ("part", *self.args[1:])
        self.assertIn("run it first", self.run_tool(*part)[1])
        made.contract(self.root / tool.SIGNER, (1, 2), agent=False)
        self.assertEqual(self.run_tool(*self.args)[0], 0)
        self.assertEqual(self.run_tool(*part)[0], 0)
        where = self.tmp / "fetched" / tool.PART
        self.assertIsNone(json.loads(where.read_text(encoding="utf-8")), "a release without a VM agent has none")
        where.unlink()
        made.contract(self.root / tool.SIGNER, (1, 2), agent=True)
        self.assertIn("run it first", self.run_tool(*part)[1])
        self.assertFalse(where.exists(), "a file that says so does not make it one without")
        agent, installer, worker = ("sha256:" + digit * 64 for digit in "456")
        self.publish("relay/vm-agent", self.index(agent))
        self.publish("relay/vm-agent-install", self.index(installer))
        self.sign(agent, installer, worker)
        self.assertEqual(self.run_tool(*self.args)[0], 0)
        self.assertIn("lists no image of relay/worker-runtime-pi from", self.run_tool(*part)[1])
        tags = [f"{made.VERSION}-terminal-7", "v0.0.1-terminal-6", f"source-{made.COMMIT}-1"]
        self.server.answers["relay/worker-runtime-pi/tags/list"] = (200, json.dumps({"tags": tags}).encode())
        self.server.answers[f"relay/worker-runtime-pi/manifests/{tags[0]}"] = (200, self.index(worker))
        self.sign(agent, installer)
        self.assertIn("0 of the 1 images of relay/worker-runtime-pi", self.run_tool(*part)[1])
        self.sign(agent, installer, worker)
        (self.tmp / "calls").unlink()
        code, said = self.run_tool(*part)
        self.assertEqual(code, 0, said)
        image, driver = tool.reference("relay/vm-agent", agent), tool.sha256(made.content()[tool.TURN_DRIVER])
        self.assertEqual(json.loads(where.read_text(encoding="utf-8")), made.part(made.VERSION, made.COMMIT, image, driver))
        calls = [json.loads(line) for line in (self.tmp / "calls").read_text(encoding="utf-8").splitlines()]
        ran = [call for call in calls if "verify" not in call]
        self.assertEqual({call.pop(1) for call in ran}, {"--name"})
        self.assertEqual(len({call.pop(1) for call in ran}), 3, "each run has a name of its own")
        sealed = list(tool.SEALED[1:])
        self.assertEqual([call[:len(sealed)] for call in ran], [sealed] * 3)
        for limit in ("--memory", "--pids-limit"):
            self.assertIn(limit, sealed)
        self.assertRegex(sealed[sealed.index("--user") + 1], r"^[1-9]\d*:[1-9]\d*$", "not root, whatever the image says")
        # The Job of the VM site starts the installer's image with its shell first, and that calls kubectl.
        (job,) = [d for d in yaml.safe_load_all((ROOT / "kubernetes/apps/relay-agent-runtime/installer.yaml").read_text(encoding="utf-8"))
                  if d and d["kind"] == "Job"]
        (shell,) = [c for c in job["spec"]["template"]["spec"]["initContainers"] if c.get("command", [""])[0] == "sh"]
        self.assertEqual(shell["image"], job["spec"]["template"]["spec"]["containers"][0]["image"])
        self.assertRegex(" ".join(shell["command"] + shell.get("args", [])), r"^sh -euc? exec kubectl ")
        self.assertEqual(ran[0][len(sealed):], ["--entrypoint", "sh", tool.reference("relay/vm-agent-install", installer), "-euc",
                                                "exec kubectl version --client"])
        self.assertEqual(ran[1][len(sealed):-1], ["--entrypoint", "/opt/relay/node", tool.reference("relay/worker-runtime-pi", worker), "-e"])
        self.assertEqual(ran[2][len(sealed):], ["-i", tool.reference("relay/vm-agent-install", installer), "release", image, driver])
        where.unlink()
        for code, what in (("127", "does not start kubectl from sh"), ("125", "could not be pulled or run")):
            with mock.patch.dict(os.environ, {"STUB_KUBECTL": code}):
                self.assertIn(f"{what} (exit {code}): sh: 1: exec: kubectl: not found", self.run_tool(*part)[1])
        # What the file beside the artifact names is not run before its own signature verifies, and it names exactly the two.
        images, found = self.tmp / "fetched" / tool.IMAGES, self.found()
        for name in tool.AGENT_IMAGES:
            (self.tmp / "calls").unlink()
            images.write_text(json.dumps({**found, name: "sha256:" + "7" * 64}), encoding="utf-8")
            self.assertIn(f"names {name}@sha256:{'7' * 64}, and no signature of it verifies for relay v1.2.3", self.run_tool(*part)[1])
            self.assertEqual({"verify" in json.loads(line) for line in (self.tmp / "calls").read_text(encoding="utf-8").splitlines()}, {True})
        for has, over in ((True, {"relay/vm-agent": None}), (True, {"relay/vm-agent-install": "latest"}), (True, {"relay/another": agent}),
                          (False, {"relay/vm-agent": None})):
            with self.subTest(has=has, over=over):
                made.contract(self.root / tool.SIGNER, (1, 2), agent=has)
                images.write_text(json.dumps({**found, **over}), encoding="utf-8")
                self.assertIn("run it first", self.run_tool(*part)[1])
        made.contract(self.root / tool.SIGNER, (1, 2), agent=True)
        self.assertFalse(where.exists())
        self.assertEqual(self.run_tool(*self.args)[0], 0)
        for env, word in (({"STUB_EXIT": "2", "STUB_PART": '{"event": "release_refused"}'}, "release_refused"), ({"STUB_VERSION": "v0.0.1"}, "the hub's release"),
                          ({"STUB_PART": "not JSON"}, "not the members"), ({"STUB_PART": "{}"}, "not the members")):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                code, said = self.run_tool(*part)
                self.assertEqual((code, where.exists()), (1, False), said)
                self.assertIn(word, said)

    def test_what_runs_at_the_vm_site_is_signed_whatever_is_pinned(self):
        """vm-agent-release.yaml is changed by a proposal of its own, and nothing else asks who made the image that it names."""
        path = self.root / tool.RUNNING
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((ROOT / tool.RUNNING).read_text(encoding="utf-8"), encoding="utf-8")
        none = {"relay": {"version": None, "commit": None}, "agent_image": None, "installer_image": None}
        path.write_text(yaml.safe_dump(none), encoding="utf-8")
        code, said = self.run_tool("running")
        self.assertEqual((code, (self.tmp / "calls").exists()), (0, False), said)
        agent, installer = "sha256:" + "4" * 64, "sha256:" + "5" * 64
        release = {"relay": {"version": "v0.9.0", "commit": "c" * 40}, "agent_image": tool.reference("relay/vm-agent", agent),
                   "installer_image": tool.reference("relay/vm-agent-install", installer)}
        path.write_text(yaml.safe_dump(release), encoding="utf-8")
        for signed, missing in (((), "relay/vm-agent"), ((agent,), "relay/vm-agent-install"), ((installer,), "relay/vm-agent")):
            self.sign(*signed)
            code, said = self.run_tool("running")
            self.assertEqual((code, f"{missing}@sha256:" in said and "no signature of it verifies for relay v0.9.0" in said), (1, True), said)
        self.sign(agent, installer)
        (self.tmp / "calls").unlink()
        self.assertEqual(self.run_tool("running")[0], 0)
        calls = [json.loads(line) for line in (self.tmp / "calls").read_text(encoding="utf-8").splitlines()]
        for call, repository in zip(calls, tool.AGENT_IMAGES, strict=True):
            for claim in (f"repo={repository}", "version=v0.9.0", "commit=" + "c" * 40):
                self.assertIn(claim, call)
        with mock.patch.dict(os.environ, {"STUB_SIGNED": "", "STUB_VERIFY_EXIT": "1"}):
            self.assertIn("could not be found out", self.run_tool("running")[1])
        for change in ({"agent_image": None}, {"installer_image": release["agent_image"]}, {"relay": None}, {"relay": {"version": "0.9.0", "commit": "c" * 40}},
                       {"agent_image": "ghcr.io/" + release["agent_image"].partition("/")[2]}, {"agent_image": release["agent_image"].partition("@")[0] + ":latest"}):
            with self.subTest(change=change):
                path.write_text(yaml.safe_dump({**release, **change}), encoding="utf-8")
                self.assertIn("is not one release of the VM agent", self.run_tool("running")[1])

    def test_the_newer_release_of_a_named_pair_is_read_and_verified_like_the_pinned_one(self):
        """vm-agent-pair.yaml: agents of a newer release in the guest image of the pinned one."""
        self.assertEqual(self.run_tool("render", "--artifact", str(self.tmp / "fetched"))[0], 0)
        into, commit = self.tmp / "agent", "b2" * 20
        code, said = self.run_tool("agent", "--into", str(into))
        self.assertEqual((code, into.exists()), (0, False), said)
        parts = made.make(version="v1.3.0", commit=commit)
        digest = made.digest(parts[0])
        for name, data in zip(("manifests", "blobs", "blobs"), parts):
            self.server.answers[f"{name}/{made.digest(data)}"] = (200, data)
        named = {"guest_release": made.VERSION, "guest_artifact": self.digest, "agent_release": "v1.3.0", "agent_commit": commit,
                 "agent_artifact": digest, "differs": "none"}
        agent, installer, worker = ("sha256:" + digit * 64 for digit in "456")
        self.publish("relay/vm-agent", self.index(agent), commit=commit)
        self.publish("relay/vm-agent-install", self.index(installer), commit=commit)
        self.server.answers["relay/worker-runtime-pi/tags/list"] = (200, json.dumps({"tags": ["v1.3.0-terminal-7"]}).encode())
        self.server.answers["relay/worker-runtime-pi/manifests/v1.3.0-terminal-7"] = (200, self.index(worker))
        self.pair(**named)
        with mock.patch.dict(os.environ, {"STUB_VERSION": "v1.3.0", "STUB_COMMIT": commit}):
            self.sign(agent, installer, worker)
            self.assertIn("no signature of relay/vm-guest@", self.run_tool("agent", "--into", str(self.tmp / "unsigned"))[1])
            self.sign(digest, agent, installer, worker)
            self.pair(**{**named, "agent_commit": "0" * 40})
            self.assertIn(f"and {tool.PAIR} says it is of v1.3.0, commit {'0' * 40}", self.run_tool("agent", "--into", str(self.tmp / "other"))[1])
            self.pair(**named)
            code, said = self.run_tool("agent", "--into", str(into))
        self.assertEqual(code, 0, said)
        self.assertEqual(json.loads((into / tool.IMAGES).read_text(encoding="utf-8")), {"relay/vm-agent": agent, "relay/vm-agent-install": installer})
        self.assertEqual(json.loads((into / tool.PART).read_text(encoding="utf-8"))["hubRelease"], "1.3.0")
        for over in ({"guest_release": "v1.2.2"}, {"guest_artifact": "sha256:" + "0" * 64}):
            with self.subTest(over=over):
                self.pair(**{**named, **over})
                self.assertIn("nothing was fetched", self.run_tool("agent", "--into", str(self.tmp / "old"))[1],
                              "the pin went on, and an older pair may still run")

    def test_a_pair_is_one_pair_or_none_and_its_guest_is_the_older_one(self):
        named = {"guest_release": "v1.2.3", "guest_artifact": "sha256:" + "c" * 64, "agent_release": "v1.3.0", "agent_commit": "b2" * 20,
                 "agent_artifact": "sha256:" + "a" * 64, "differs": "none"}
        self.pair(**named)
        self.assertEqual(tool.pair(self.root), named)
        for over, said in (({"guest_release": "v1.3.0"}, "never of a newer one"), ({"guest_release": "v1.10.0"}, "never of a newer one"),
                           ({"agent_artifact": None}, "one pair or none"), ({"agent_release": "1.3.0"}, "one pair or none"),
                           ({"guest_release": None}, "one pair or none"), ({"agent_commit": "HEAD"}, "one pair or none"),
                           ({"guest_artifact": None}, "one pair or none")):
            with self.subTest(over=over):
                self.pair(**{**named, **over})
                self.assertRaisesRegex(tool.Problem, said, tool.pair, self.root)
        (self.root / tool.PAIR).write_text(tool.pair_text().replace("agent_commit: null\n", ""), encoding="utf-8")
        self.assertRaisesRegex(tool.Problem, "expected exactly", tool.pair, self.root)

    def test_a_container_that_hangs_does_not_outlive_its_time(self):
        docker = self.tmp / "bin" / "docker"
        docker.write_text(HANGS, encoding="utf-8")
        with mock.patch.object(tool, "LIMIT", 2), self.assertRaisesRegex(tool.Problem, "docker could not be run: TimeoutExpired"):
            tool.run([*tool.SEALED, "image"])
        started, removed = [json.loads(line) for line in (self.tmp / "calls").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(removed, ["rm", "--force", started[started.index("--name") + 1]])

    def test_the_releases_by_number_and_not_by_letter(self):
        tags = ["v0.9.0-7", "v0.30.0-12", "v0.30.0-9", "v0.31.0-13", "v1", "latest", "v0.40.0", "sha256-" + "a" * 64 + ".sig"]
        self.server.answers["tags/list"] = (200, json.dumps({"tags": tags}).encode())
        self.assertEqual(tool.published(), [("v0.31.0", "v0.31.0-13"), ("v0.30.0", "v0.30.0-12"), ("v0.30.0", "v0.30.0-9"), ("v0.9.0", "v0.9.0-7")])
        self.server.answers["manifests/v0.31.0-13"] = (200, self.parts[0])
        self.assertEqual(tool.tagged("v0.31.0-13"), self.digest)
        del self.server.answers["tags/list"]
        self.assertEqual(tool.published(), [])


@unittest.skipUnless(os.name == "posix" and shutil.which("git"), "needs git and a stand-in docker")
class Workflow(Served):
    """The step of a pull request, which writes the block, and the step of main, which only compares. Run as they stand: the
    registry on the loopback and a stand-in docker. (That everything written comes as one patch: test_relay_agent_ci_workflows.)"""

    SITE = "kubernetes/infra/relay-agent-identity/vm-guest-release.json"

    def setUp(self):
        super().setUp()
        job = yaml.safe_load(RENDER.read_text(encoding="utf-8"))["jobs"]["relay-agent-site-render"]
        (self.step,) = [s["run"] for s in job["steps"] if "guest_units.py fetch" in s.get("run", "")]
        (self.main,) = [s["run"] for s in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["relay-agent-guest-units"]["steps"] if "run" in s]
        self.head = self.tmp / "clone"
        shutil.copytree(ROOT / "scripts", self.root / "scripts", dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        script = self.root / "scripts/relay_agent_guest_units.py"
        text = script.read_text(encoding="utf-8")
        self.assertEqual(text.count('REGISTRY = "https://registry.chifor.me"'), 1)
        script.write_text(text.replace("https://registry.chifor.me", self.address), encoding="utf-8")
        made.contract(self.root / tool.SIGNER, (1, 2), agent=False)
        # What the VM site states of the artifact has tests of its own (test_relay_agent_runtime.py) and needs the whole
        # tree: here it is a stand-in that writes the one file.
        (self.root / "scripts/relay_agent_runtime.py").write_text(
            "import pathlib, sys\nassert sys.argv[1] == 'guest'\n"
            f"assert ('commit: null' in pathlib.Path('{tool.INPUTS}').read_text()) == (len(sys.argv) == 2)\n"
            "assert len(sys.argv) == 2 or pathlib.Path(sys.argv[3], 'images.json').is_file()\n"
            f"pathlib.Path('{self.SITE}').write_text('of the artifact\\n' if sys.argv[2:] else 'of none\\n')\n", encoding="utf-8")
        self.assertIn(self.SITE, job["env"]["RELEASE_INPUTS"].split())
        self.assertIn(tool.RUNNING, job["env"]["RELEASE_INPUTS"].split())
        self.runs(self.root, None)
        site = self.root / self.SITE
        site.parent.mkdir(parents=True, exist_ok=True)
        site.write_text("of none\n", encoding="utf-8")
        # Not the modules' own tests again, but the fact that they are run on the tree that is pushed.
        for module in re.findall(r"relay_agent_[a-z_]+", re.search(r"for module in (.*); do", self.step).group(1)):
            (self.root / f"scripts/tests/test_{module}.py").write_text(
                "import os, pathlib, unittest\nclass T(unittest.TestCase):\n def test(self):\n"
                f"  self.assertNotIn('commit: null', pathlib.Path('{tool.INPUTS}').read_text())\n"
                f"  pathlib.Path(os.environ['RAN'], '{module}').touch()\n", encoding="utf-8")
        (self.root / "scripts/tests/__init__.py").touch()
        (self.root / "scripts/__init__.py").touch()
        self.git(self.root, "init", "-q", "-b", "main")
        self.git(self.root, "commit", "-q", "--allow-empty", "-m", "main")
        self.git(self.root, "checkout", "-q", "-b", "topic")
        self.git(self.root, "add", "-A")
        self.git(self.root, "commit", "-q", "-m", "the digest")
        self.bare = self.tmp / "forge.git"
        self.git(self.tmp, "clone", "-q", "--bare", str(self.root), str(self.bare))
        self.git(self.tmp, "clone", "-q", "-b", "topic", str(self.bare), str(self.head))
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(DOCKER, encoding="utf-8")
        (bin_dir / "docker").chmod(0o755)
        (self.tmp / "ran").mkdir()
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1", "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "STUB_LOG": str(self.tmp / "calls"),
                    "STUB_DIGEST": self.digest, "STUB_SIGNED_BY": "relay-image-signing.pub", "RAN": str(self.tmp / "ran"),
                    "PYTHONDONTWRITEBYTECODE": "1", "EVENT_NAME": "pull_request", "RELEASE_INPUTS": job["env"]["RELEASE_INPUTS"]}

    def git(self, where, *args):
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        return subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@invalid", "-c", "commit.gpgsign=false",
                               *args], capture_output=True, text=True, check=True, env=env).stdout.strip()

    @staticmethod
    def runs(root, digest):
        """What runs at the VM site: nothing, or two images with this digest."""
        names = [digest and tool.reference(name, digest) for name in tool.AGENT_IMAGES]
        path = root / tool.RUNNING
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump({"relay": {"version": digest and "v0.9.0", "commit": digest and "c" * 40}, "agent_image": names[0],
                                        "installer_image": names[1]}), encoding="utf-8")

    def run_step(self, step=None, **env):
        done = subprocess.run(["bash", "-c", step or self.step], cwd=self.head, env={**self.env, **env}, capture_output=True, text=True, check=False)
        return done.returncode, done.stdout + done.stderr

    def changed(self):
        return self.git(self.head, "diff", "--name-only").split()

    def test_an_image_that_runs_and_that_nobody_signed_stops_both(self):
        """The stand-in signs one digest. A pull request that names another one in vm-agent-release.yaml alone starts the step."""
        self.assertEqual(self.run_step()[0], 0)
        self.git(self.head, "commit", "-q", "-a", "-m", "the block")
        self.git(self.head, "push", "-q", "origin", "HEAD:main")
        self.git(self.head, "fetch", "-q", "origin")
        self.assertIn("Nothing of the relay release changes here", self.run_step()[1])
        registry = 'REGISTRY = "' + self.address + '"'
        for digest, code in (("sha256:" + "0" * 64, 1), (self.digest, 0)):
            self.runs(self.head, digest)
            text = (self.head / tool.RUNNING).read_text(encoding="utf-8").replace("registry.chifor.me", self.address.split("//")[1])
            (self.head / tool.RUNNING).write_text(text, encoding="utf-8")
            self.assertIn(registry, (self.head / "scripts/relay_agent_guest_units.py").read_text(encoding="utf-8"))
            self.git(self.head, "commit", "-q", "-a", "-m", "another image")
            for step in (self.step, self.main):
                with self.subTest(digest=digest, main=step is self.main):
                    ended, said = self.run_step(step)
                    self.assertEqual(ended, code, said)
                    self.assertIn("are signed: relay v0.9.0" if code == 0 else "no signature of it verifies for relay v0.9.0", said)

    def test_a_new_digest_brings_the_block_into_the_tree(self):
        code, said = self.run_step(self.main)
        self.assertEqual(code, 1, "main refuses a block that is not the release's")
        self.assertEqual(self.changed(), [])
        code, said = self.run_step()
        self.assertEqual(code, 0, said)
        self.assertEqual(self.changed(), [tool.INPUTS, tool.JOBS, self.SITE])
        self.assertIn(f"  commit: {made.COMMIT}", (self.head / tool.INPUTS).read_text(encoding="utf-8"))
        self.assertEqual(sorted(p.name for p in (self.tmp / "ran").iterdir()),
                         ["relay_agent_guest_units", "relay_agent_jobs_manifests", "relay_agent_vm_build_seed", "relay_agent_vm_image"])
        self.git(self.head, "commit", "-q", "--all", "-m", "fixup")
        # The next run finds it current, and so does main.
        self.assertIn("is current", self.run_step()[1])
        self.assertEqual(self.run_step(self.main)[0], 0)

    def test_an_artifact_nobody_signed_stops_the_job_whether_the_block_is_current_or_not(self):
        code, said = self.run_step(STUB_SIGNED_BY="nobody")
        self.assertEqual((code, self.changed()), (1, []), said)
        self.assertIn("no signature of relay/vm-guest@", said)
        self.assertEqual(self.run_step()[0], 0)
        for step in (self.step, self.main):
            self.assertEqual(self.run_step(step, STUB_SIGNED_BY="nobody")[0], 1)

    def test_a_release_that_is_listed_without_its_vm_agent_is_red(self):
        """Green with empty values would say that there is nothing to have. The contract says that there is."""
        self.assertEqual(self.run_step()[0], 0)
        made.contract(self.head / tool.SIGNER, (1, 2), agent=True)
        self.git(self.head, "commit", "-q", "-a", "-m", "the block, and its release line signs a VM agent")
        for listed in (None, ["latest", f"source-{'c' * 40}-1"]):
            for name in tool.AGENT_IMAGES if listed else ():
                self.server.answers[f"{name}/tags/list"] = (200, json.dumps({"tags": listed}).encode())
            for step in (self.step, self.main):
                with self.subTest(listed=listed, main=step is self.main):
                    code, said = self.run_step(step)
                    self.assertEqual((code, self.changed()), (1, []), said)
                    self.assertIn(f"lists no image of relay/vm-agent from commit {made.COMMIT}, and relay v1.2.3 has one", said)

    def test_a_file_that_the_commit_took_away_is_a_difference(self):
        """The step makes it anew, and git compares no file that it does not track."""
        self.assertEqual(self.run_step()[0], 0)
        self.git(self.head, "commit", "-q", "-a", "-m", "the block")
        self.assertEqual((self.run_step(self.main)[0], self.run_step()[0], self.changed()), (0, 0, []))
        self.git(self.head, "rm", "-q", self.SITE)
        self.git(self.head, "commit", "-q", "-m", "without what the VM site states")
        code, said = self.run_step(self.main)
        self.assertEqual((code, "+of the artifact" in said), (1, True), said)
        self.git(self.head, "reset", "-q", "--hard")
        (self.head / self.SITE).unlink(missing_ok=True)
        code, said = self.run_step()
        self.assertEqual((code, "is current" in said, self.changed()), (0, False, [self.SITE]), said)  # the next step prints it, and is red

    def test_main_names_what_to_do_when_the_vm_agent_came_after_the_pin(self):
        """Its images are looked up at every push. So main can turn red without a commit, and with it every release of the hosts."""
        prints = yaml.safe_load((WORKFLOW.parent / "relay-agent-site-render.yaml").read_text(encoding="utf-8"))
        self.assertIn(self.SITE, prints["jobs"][prints["name"]]["env"]["RELEASE_INPUTS"].split())
        way = f"a pull request that touches {self.SITE.rpartition('/')[2]} gets it printed by {prints['name']}"
        self.assertEqual(self.run_step()[0], 0)
        self.git(self.head, "commit", "-q", "-a", "-m", "the block")
        code, said = self.run_step(self.main)
        self.assertEqual((code, way in said), (0, False), said)
        # Its line signs one now. Published, and not signed yet.
        made.contract(self.head / tool.SIGNER, (1, 2), agent=True)
        without, tag = dict(self.server.answers), f"source-{made.COMMIT}-1"
        index = {"manifests": [{"digest": "sha256:" + "4" * 64, "platform": {"os": "linux", "architecture": "amd64"}}]}
        for name in tool.AGENT_IMAGES:
            self.server.answers[f"{name}/tags/list"] = (200, json.dumps({"tags": [tag]}).encode())
            self.server.answers[f"{name}/manifests/{tag}"] = (200, json.dumps(index).encode())
        code, said = self.run_step(self.main)
        self.assertEqual((code, "0 of the 1 images of relay/vm-agent " in said, way in said), (1, True, True), said)
        # Signed: they are found, and main's file is not what follows from them. (`guest` is a stand-in here, so another file stands for it.)
        self.server.answers = without
        made.contract(self.head / tool.SIGNER, (1, 2), agent=False)
        (self.head / self.SITE).write_text("of none\n", encoding="utf-8")
        self.git(self.head, "commit", "-q", "-a", "-m", "as it was before the VM agent came")
        code, said = self.run_step(self.main)
        self.assertEqual((code, "-of none" in said, way in said), (1, True, True), said)
        # Two images of one name are signed: that job finds the same two again, so the pin moves.
        both, signed = [tag, f"source-{made.COMMIT}-2"], ["sha256:" + digit * 64 for digit in "45"]
        for name in tool.AGENT_IMAGES:
            self.server.answers[f"{name}/tags/list"] = (200, json.dumps({"tags": both}).encode())
            for one, digest in zip(both, signed):
                index["manifests"][0]["digest"] = digest
                self.server.answers[f"{name}/manifests/{one}"] = (200, json.dumps(index).encode())
        (self.tmp / "bin/docker").write_text(SIGNED, encoding="utf-8")
        made.contract(self.head / tool.SIGNER, (1, 2), agent=True)
        code, said = self.run_step(self.main, STUB_SIGNED=" ".join([self.digest, *signed]))
        self.assertEqual((code, "2 of the 2 images of relay/vm-agent " in said), (1, True), said)
        self.assertIn("with two signed images of one name the pin has to move to another release", said)

    def test_a_pull_request_that_changes_nothing_of_the_release_asks_no_registry(self):
        self.git(self.head, "update-ref", "refs/remotes/origin/main", "HEAD")
        code, said = self.run_step()
        self.assertEqual((code, self.server.asked, self.changed()), (0, [], []), said)

    def test_a_registry_that_does_not_have_it_stops_the_job(self):
        self.server.answers = {}
        for step in (self.step, self.main):
            code, said = self.run_step(step)
            self.assertEqual(code, 1, said)
            self.assertIn("HTTP 404", said)

    def test_nothing_pinned_is_nothing_fetched_and_nothing_verified(self):
        inputs = self.head / tool.INPUTS
        inputs.write_text(re.sub(r"(?m)^  relay_artifact: .*$", "  relay_artifact: null", inputs.read_text(encoding="utf-8")), encoding="utf-8")
        self.git(self.head, "commit", "-q", "--all", "-m", "none")
        for step in (self.step, self.main):
            code, said = self.run_step(step)
            self.assertEqual(code, 0, said)
            self.assertEqual((self.server.asked, (self.tmp / "calls").exists()), ([], False))


@unittest.skipUnless(shutil.which("git"), "needs git")
class ReleaseWithoutAnImage(unittest.TestCase):
    """A tag before the relay release is pinned brings the hosts' filters and guards, and no VM. The files are this
    repository's own, set here to the state such a tag has, whatever has been merged since."""

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="relay-agent-no-image-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        hosts = sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / "ansible/host_vars").glob("*.yml"))
        for rel in (tool.INPUTS, tool.IDENTITY, tool.SITE, tool.VNETS, tool.HOST_FACTS, tool.GATE_JOB, *tool.APPLIER_UNITS, *tool.PLANS, *hosts):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, self.root / rel)
        self.hosts = [rel for rel in hosts if tool.SEED_STATE in (self.root / rel).read_text(encoding="utf-8")]
        self.assertEqual(len(self.hosts), 3)
        self.git("init", "-q", "-b", "main")
        self.put(tool.INPUTS, None, "relay_agent_vm_build", "relay_artifact")
        self.put(tool.SITE, "unset", "runs", "gate")
        self.put(tool.SITE, "registry.invalid/relay-vm-provider-cli:unset", "runs", "gate_image")
        self.put(tool.GATE_JOB, True, "spec", "suspend", kind="Job")
        self.put(tool.HOST_FACTS, "", "image_release_tag")
        for rel in tool.APPLIER_UNITS:
            self.put(rel, True, "spec", "suspend", kind="Kustomization")
        for rel in tool.PLANS:
            self.put(rel, "", "spec", "approvePlan", kind="Terraform")
        for rel in self.hosts:
            self.put(rel, "off", tool.SEED_STATE)
        self.tag(1)

    def git(self, *args):
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        return subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@invalid", "-c", "commit.gpgsign=false",
                               *args], capture_output=True, text=True, check=True, env=env).stdout.strip()

    def put(self, rel, value, *keys, kind=None):
        documents = list(yaml.safe_load_all((self.root / rel).read_text(encoding="utf-8")))
        (at,) = [doc for doc in documents if doc and kind in (None, doc.get("kind"))]
        for key in keys[:-1]:
            at = at[key]
        at[keys[-1]] = value
        (self.root / rel).write_text(yaml.safe_dump_all(documents), encoding="utf-8")

    def tag(self, number):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", f"release {number}")
        self.git("tag", f"relay-agent-host-{number}")
        return number

    def commit_of(self, number):
        return self.git("rev-parse", f"relay-agent-host-{number}^{{commit}}")

    def named(self, number, commit=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main(["named", "--commit", commit or self.commit_of(number), "--tag", f"relay-agent-host-{number}"], root=self.root)
        return code, out.getvalue() + err.getvalue()

    def test_it_is_published_and_says_that_it_has_no_image(self):
        code, said = self.named(1)
        self.assertEqual(code, 0, said)
        self.assertIn("no image in this release", said)

    def test_a_release_with_an_image_is_published_as_before(self):
        # Whatever else is on by then: this release may build.
        self.put(tool.INPUTS, "sha256:" + "a" * 64, "relay_agent_vm_build", "relay_artifact")
        for rel in tool.APPLIER_UNITS:
            self.put(rel, False, "spec", "suspend", kind="Kustomization")
        code, said = self.named(self.tag(2))
        self.assertEqual(code, 0, said)
        self.assertIn("names the guest artifact sha256:" + "a" * 64, said)

    def test_the_tag_and_the_commit_are_one_release(self):
        """With an image and without one: what is asked of one commit says nothing about the tag of another."""
        self.put(tool.INPUTS, "sha256:" + "a" * 64, "relay_agent_vm_build", "relay_artifact")
        self.tag(2)
        for tag, commit in ((2, 1), (1, 2)):
            with self.subTest(tag=tag, commit=commit):
                code, said = self.named(tag, self.commit_of(commit))
                self.assertEqual(code, 1, said)
                self.assertIn(f"relay-agent-host-{tag} is on commit {self.commit_of(tag)}, not on {self.commit_of(commit)}", said)

    @unittest.skipUnless(shutil.which("bash") and shutil.which("python3") and os.name != "nt", "bash and python3, not on Windows")
    def test_the_step_of_the_release_workflow_publishes_it(self):
        """The two other cases of the step: test_relay_agent_host_sign. `TAG` comes from the job, for every step of it."""
        (job,) = yaml.safe_load((ROOT / ".gitea/workflows/relay-agent-host-release.yaml").read_text(encoding="utf-8"))["jobs"].values()
        self.assertEqual(job["env"]["TAG"], "${{ github.ref_name }}")
        (step,) = [step for step in job["steps"] if "guest_units.py named" in step.get("run", "")]
        self.assertNotIn("env", step)
        (self.root / "scripts").mkdir()
        shutil.copy(SCRIPT, self.root / "scripts")
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / "release").mkdir()
            (pathlib.Path(tmp) / "release/commit").write_text(self.commit_of(1) + "\n", encoding="ascii")
            done = subprocess.run(["bash", "-c", step["run"]], cwd=self.root, capture_output=True, text=True, timeout=60,
                                  env={"PATH": os.environ["PATH"], "HOME": tmp, "RUNNER_TEMP": tmp, "TAG": "relay-agent-host-1"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("no image in this release", done.stdout)

    def test_the_seed_is_asked_of_every_host_that_can_have_one(self):
        """`what_can_run` goes through the hosts of vnets.yaml. The seed's state stands in the variables of a host."""
        asked = {f"ansible/host_vars/{host}.yml" for host in yaml.safe_load((ROOT / tool.VNETS).read_text(encoding="utf-8"))["hosts"]}
        have = {path.relative_to(ROOT).as_posix() for path in (ROOT / "ansible/host_vars").glob("*.yml")
                if tool.SEED_STATE in (yaml.safe_load(path.read_text(encoding="utf-8")) or {})}
        self.assertEqual(asked, have)

    def test_a_tag_pattern_that_gives_no_number_is_refused(self):
        cases = {"none": None, "no group": "^relay-agent-host-[1-9][0-9]*$", "two groups": "^relay-agent-(host)-([1-9][0-9]*)$",
                 "no regular expression": "^relay-agent-host-([1-9][0-9]*$"}
        for number, (name, pattern) in enumerate(cases.items(), 2):
            with self.subTest(name):
                self.put(tool.IDENTITY, pattern, "host_pull", "tag_pattern")
                code, said = self.named(self.tag(number))
                self.assertEqual(code, 1, said)
                self.assertRegex(said, "host_pull.tag_pattern of .* is no regular expression with exactly one group")

    def test_it_is_refused_when_anything_in_it_can_build_or_start_a_vm(self):
        cases = [(tool.SITE, "r1-1", "the run of the gate is set", ("runs", "gate"), None),
                 (tool.SITE, "registry.chifor.me/x@sha256:" + "b" * 64, "the run of the gate is set", ("runs", "gate_image"), None),
                 (tool.GATE_JOB, False, "the Job of the gate is not suspended", ("spec", "suspend"), "Job"),
                 (tool.HOST_FACTS, "relay-agent-host-1", "the release of an image is recorded", ("image_release_tag",), None)]
        cases += [(rel, False, f"{rel} is not suspended", ("spec", "suspend"), "Kustomization") for rel in tool.APPLIER_UNITS]
        cases += [(rel, "plan-main-0123456789", f"{rel} holds an approval", ("spec", "approvePlan"), "Terraform") for rel in tool.PLANS]
        cases += [(rel, state, f"{rel} writes or removes a build seed", (tool.SEED_STATE,), None)
                  for rel in self.hosts for state in ("present", "absent")]
        for number, (rel, value, reason, keys, kind) in enumerate(cases, 2):
            with self.subTest(rel=rel, value=value):
                before = (self.root / rel).read_bytes()
                self.put(rel, value, *keys, kind=kind)
                code, said = self.named(self.tag(number))
                self.assertEqual(code, 1, said)
                self.assertIn(reason, said)
                self.assertEqual(said.count("; "), 0, "one reason, and only the one that was made")
                (self.root / rel).write_bytes(before)

    def test_the_seed_of_each_host_is_read_as_yaml(self):
        # As text, because safe_dump takes the quotes away. The two other hosts say `off` in every case.
        rel = self.hosts[2]
        before = (self.root / rel).read_text(encoding="utf-8")
        others = "".join(line for line in before.splitlines(True) if not line.startswith(tool.SEED_STATE))
        cases = {"the line is gone": "", "quoted, absent": f'"{tool.SEED_STATE}": "absent"\n', "quoted, present": f'"{tool.SEED_STATE}": "present"\n'}
        for number, (name, line) in enumerate(cases.items(), 2):
            with self.subTest(name):
                (self.root / rel).write_text(others + line, encoding="utf-8")
                code, said = self.named(self.tag(number))
                self.assertEqual(code, 1, said)
                self.assertIn(f"{rel} writes or removes a build seed", said)

    def test_a_value_that_is_missing_counts_as_set(self):
        for number, (rel, keys, kind) in enumerate([(tool.SITE, ("runs",), None), (tool.APPLIER_UNITS[1], ("spec", "suspend"), "Kustomization"),
                                                    (tool.PLANS[2], ("spec", "approvePlan"), "Terraform")], 2):
            with self.subTest(rel=rel):
                before = (self.root / rel).read_bytes()
                self.put(rel, None, *keys, kind=kind)
                self.assertEqual(self.named(self.tag(number))[0], 1)
                (self.root / rel).unlink()
                self.assertEqual(self.named(self.tag(number + 10))[0], 1)
                (self.root / rel).write_bytes(before)

    def test_after_a_release_with_an_image_there_is_none_without(self):
        before = (self.root / tool.INPUTS).read_bytes()
        self.put(tool.INPUTS, "sha256:" + "a" * 64, "relay_agent_vm_build", "relay_artifact")
        self.tag(9)
        self.git("tag", "relay-agent-host-9.sig")
        (self.root / tool.INPUTS).write_bytes(before)
        code, said = self.named(self.tag(10))
        self.assertEqual(code, 1, "by its number, not by its name: " + said)
        self.assertIn("relay-agent-host-9 had an image", said)
        self.assertNotIn("relay-agent-host-9.sig", said, "one release, one name")
        self.assertEqual(self.named(1)[0], 0, "the run of an earlier release can still be repeated")
        self.git("tag", "-f", "relay-agent-host-9", "relay-agent-host-10")
        code, said = self.named(10)
        self.assertEqual(code, 1, "the tag of the release was moved: " + said)
        self.assertIn("relay-agent-host-9.sig had an image", said)
        self.git("tag", "-d", "relay-agent-host-9")
        self.assertEqual(self.named(10)[0], 1, "the tag of the release was deleted")

    def test_a_tag_this_clone_does_not_have_is_refused(self):
        head = self.git("rev-parse", "HEAD")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(tool.main(["named", "--commit", head, "--tag", "relay-agent-host-7"], root=self.root), 1)
        self.assertIn("is no release tag of this clone", err.getvalue())


class WorkflowFile(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.text)
        self.triggers = self.doc.get("on", self.doc.get(True))

    def test_when_it_runs(self):
        # On main always: the release gate waits for this job's success on the commit it publishes. Never on a pull request:
        # there the render job verifies the release, before it writes the block.
        self.assertEqual(self.triggers, {"push": {"branches": ["main"]}})
        # And for each commit to its end: the next merge must not cancel the run of the commit before it.
        self.assertEqual(self.doc["concurrency"]["group"], "relay-agent-guest-units-${{ github.sha }}")

    def test_it_fails_closed_and_reads_no_secret(self):
        code = "\n".join(line for line in self.text.splitlines() if not line.lstrip().startswith("#"))
        for word in ("secrets.", "continue-on-error", "|| true", "needs:", "matrix", "--force"):
            self.assertNotIn(word, code)
        self.assertEqual(self.doc["permissions"], {"contents": "read"}, "it writes nothing")
        self.assertEqual(list(self.doc["jobs"]), ["relay-agent-guest-units"])
        job = self.doc["jobs"]["relay-agent-guest-units"]
        self.assertIn("timeout-minutes", job)
        for step in job["steps"]:
            self.assertNotIn("${{", step.get("run", ""))  # event data comes as environment variables
        run = job["steps"][-1]["run"]
        self.assertTrue(run.startswith("set -euo pipefail\n"))
        # The signature is judged before anything is written, and before the file is called current.
        self.assertLess(run.index("units.py fetch"), run.index("units.py signature"))
        self.assertLess(run.index("units.py signature"), run.index("units.py images"))
        self.assertLess(run.index("units.py images"), run.index("units.py part"))
        self.assertLess(run.index("units.py part"), run.index("units.py check"))


if __name__ == "__main__":
    unittest.main()
