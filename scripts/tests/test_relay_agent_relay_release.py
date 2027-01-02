"""The Relay release that the next agent VM image is built from becomes a pull request (relay issue 1051):
scripts/relay_agent_relay_release.py and its workflow.

    python3 -m unittest scripts.tests.test_relay_agent_relay_release -v

Offline: a registry on the loopback, a stand-in `docker` for cosign, a clone made here, and an object that stands for the forge.
Held:
  * the newest signed release is proposed, with everything that follows from its digest and nothing that runs;
  * a release that nobody signed yet waits, and does not hide a signed one; a check that did not run is a failed run;
  * a tag that names the artifact of another release is refused, and so is a release that does not fit the image role;
  * a release without a VM agent is proposed as one;
  * a release whose guest is the one of the VM image that stands is proposed as a pair with it, and builds nothing;
  * a pull request that a person closed is not opened again, nor through the one of another release, and a registry without its releases closes none;
  * that the automation closed one is taken from its own account alone, and an answer from the branch of this repository alone;
  * a guest artifact that main pins and that is gone or not signed fails the run, and nothing is proposed in its place;
  * no release older than the pinned one, and none newer than the hub while VM sites are on;
  * the pull request carries the label that no bot merges, and the token is printed nowhere.
"""
import datetime
import io
import json
import os
import pathlib
import re
import sys
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
import relay_agent_relay_release as tool  # noqa: E402
import relay_agent_runtime as runtime  # noqa: E402
from scripts.tests import relay_guest_release as made, test_relay_agent_vm_job as jobs  # noqa: E402
from scripts.tests.test_relay_agent_ci_workflows import looks_by_itself  # noqa: E402
from scripts.tests.test_relay_agent_guest_units import SIGNED, Registry  # noqa: E402
from scripts.tests.test_relay_agent_plan_review import FACTS, HOST_RELEASE, IMAGE, TOKEN, Case, FakeForge  # noqa: E402

units, site = tool.units, tool.review.site
WORKFLOW = ROOT / ".gitea/workflows/relay-agent-relay-release.yaml"
AGENT, INSTALLER, WORKER = ("sha256:" + digit * 64 for digit in "456")


class Forge(FakeForge):
    """It also has the comments of each pull request, with who wrote each, and the time at which one was closed. A minute passes between two of
    these. What comes over its API is the workflow's own."""
    ACTIONS = {"id": -2, "login": "gitea-actions", "type": "Bot", "full_name": "Gitea Actions", "username": "gitea-actions"}

    def __init__(self):
        super().__init__()
        self.at, self.said = datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc), []

    def time(self):
        self.at += datetime.timedelta(minutes=1)
        return self.at.strftime("%Y-%m-%dT%H:%M:%SZ")

    def close(self, number):
        """As a person does: without a word."""
        self.pulls[number].update(state="closed", closed_at=self.time())

    def say(self, number, body, user):
        self.said.append((str(number), {"body": body, "created_at": self.time(), **({} if user is None else {"user": user})}))

    def open(self, request, timeout=None):
        method, path = request.get_method(), request.full_url.split("/repos/owner/name", 1)[1]
        talk = re.fullmatch(r"/issues/(\d+)/comments", path)
        if method == "GET" and talk:
            response = mock.MagicMock(status=200)
            response.__enter__.return_value = response
            response.read.return_value = json.dumps([row for number, row in self.said if number == talk[1]]).encode()
            return response
        response = super().open(request, timeout)
        if talk:
            self.say(talk[1], self.comments[-1], self.ACTIONS)
        elif method == "PATCH" and json.loads(request.data).get("state") == "closed":
            self.close(int(path.rsplit("/", 1)[1]))
        return response


@unittest.skipUnless(os.name == "posix", "the stand-in docker is a script with a shebang")
class Proposal(Case):
    def setUp(self):
        super().setUp()
        self.forge = Forge()
        for rel in (units.ROLE_VARS, units.ROLE_DEFAULTS, units.SIGNER, *units.PUBLIC_KEYS, units.JOBS, tool.MODULE):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_bytes((ROOT / rel).read_bytes())
        for harness in ("codex/0.159.1", "pi/1.1.0"):  # those of the made-up release
            lock = self.root / units.ROLE_LOCKS / harness / "package-lock.json"
            lock.parent.mkdir(parents=True, exist_ok=True)
            lock.write_text("{}", encoding="utf-8")
        units.render(self.root, None)  # the Jobs' settings too are those of no release, whatever main has by now
        self.commit()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Registry)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.server.asked, self.server.answers = [], {}
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(SIGNED, encoding="utf-8")
        (bin_dir / "docker").chmod(0o755)
        for patch in (mock.patch.object(units, "REGISTRY", f"http://127.0.0.1:{self.server.server_port}"),
                      mock.patch.object(tool, "run_suites", self.suites),  # they read this repository whole
                      mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "STUB_SIGNED": "",
                                                   "STUB_LOG": str(self.dir / "calls")})):
            patch.start()
            self.addCleanup(patch.stop)
        self.trees = []

    def suites(self, tree):
        self.trees.append(yaml.safe_load((tree / units.INPUTS).read_text(encoding="utf-8"))[units.RELEASE_KEY]["version"])

    def publish(self, version, signed=True, agent=True, listed=False, **over):
        # Whether it has a VM agent is main's to say (the signing contract), and not the registry's. LISTED: that has the two images all the same.
        made.contract(self.root / units.SIGNER, tuple(map(int, version.removeprefix("v").split(".")[:2])), agent)
        self.commit()
        manifest, config, tar = made.make(version=version, **over)
        answers = self.server.answers
        tags = json.loads(answers.get("tags/list", (200, b'{"tags": []}'))[1])["tags"] + [f"{version}-{len(answers) + 1}"]
        answers.update({"manifests/" + made.digest(manifest): (200, manifest), "manifests/" + tags[-1]: (200, manifest),
                        "blobs/" + made.digest(config): (200, config), "blobs/" + made.digest(tar): (200, tar),
                        "tags/list": (200, json.dumps({"tags": tags}).encode())})
        for name, digest in zip(units.AGENT_IMAGES, (AGENT, INSTALLER) if agent or listed else ()):
            tag = f"source-{made.COMMIT}-0"
            index = {"manifests": [{"digest": digest, "platform": {"os": "linux", "architecture": "amd64"}}]}
            answers[f"{name}/tags/list"] = (200, json.dumps({"tags": [tag]}).encode())
            answers[f"{name}/manifests/{tag}"] = (200, json.dumps(index).encode())
        tag, index = f"{version}-terminal-1", {"manifests": [{"digest": WORKER, "platform": {"os": "linux", "architecture": "amd64"}}]}
        answers[f"{units.WORKER_IMAGE}/tags/list"] = (200, json.dumps({"tags": [tag]}).encode())
        answers[f"{units.WORKER_IMAGE}/manifests/{tag}"] = (200, json.dumps(index).encode())
        os.environ["STUB_VERSION"] = version
        if signed:
            os.environ["STUB_SIGNED"] += " ".join(("", made.digest(manifest), AGENT, INSTALLER, WORKER))
        return made.digest(manifest)

    def run_it(self, *more):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = tool.main(["--api", "https://forge.example/api/v1", "--repo", "owner/name", *more], io.StringIO(TOKEN + "\n"),
                             self.forge, self.root)
        self.assertNotIn(TOKEN, out.getvalue())
        self.assertEqual(self.git("status", "--porcelain"), "", "the checkout is left as it was")
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)
        return code, out.getvalue()

    def merge(self):
        self.git("merge", "-q", "--ff-only", f"origin/{tool.BRANCH}")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")

    def test_the_newest_release_with_everything_that_follows_and_nothing_that_runs(self):
        self.assertIn("no Relay release with a guest artifact", self.run_it()[1])
        self.publish("v0.30.0")
        digest = self.publish("v0.31.0")
        before = {rel: (self.root / rel).read_bytes() for rel in (*runtime.RENDERED, runtime.RELEASE)}
        self.assertIn(f"would propose relay v0.31.0, {digest}, if it is signed", self.run_it("--dry-run")[1])
        self.assertEqual(self.forge.open_branches(), [])
        code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches(), self.trees), (0, [tool.BRANCH], ["v0.31.0"]), out)
        (pull,) = self.forge.pulls.values()
        self.assertEqual([row["name"] for row in pull["labels"]], ["no-automerge"])
        for word in ("v0.31.0", digest, "/opt/relay/bin/relay-connector", "does not change what agents run from"):
            self.assertIn(word, pull["title"] + pull["body"])
        for word in ("`script-tests` passes only after a person has read", "`scripts/tests/test_relay_agent_network_rows.py`", f"\ncommit: {made.COMMIT}\n",
                     "generate --installer <checkout of relay at v0.31.0>`", "on a branch of your own that starts from this one",
                     "its next run makes it anew without a commit of yours",
                     "closes this one, or brings it to a newer signed release, or leaves it open while the signatures of a newer one are missing"):
            self.assertIn(word, pull["body"], "what a new guest asks of a person")
        changed = self.git("diff", "--name-only", "main", f"origin/{tool.BRANCH}").splitlines()
        self.assertEqual(sorted(changed), sorted((units.INPUTS, units.JOBS, runtime.GUEST_RELEASE)))
        self.merge()
        self.assertEqual({rel: (self.root / rel).read_bytes() for rel in before}, before)
        self.assertEqual(units.pinned(self.root), digest)
        release = runtime.pinned_release(self.root)
        self.assertEqual((release["relay.version"], release["agent_image"].split("@")[1], release["installer_image"].split("@")[1]),
                         ("v0.31.0", AGENT, INSTALLER))
        self.assertEqual(runtime.pinned_part(self.root)["hubRelease"], "0.31.0", "with what its installer says of a VM site")
        self.assertEqual((units.check(self.root, None)[0], runtime.check(self.root)[0]), ([], []))
        code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches()), (0, []), "main has it")
        self.assertIn("main pins relay v0.31.0", out)

    def test_the_file_of_the_release_that_the_pin_leaves_is_named_in_the_module(self):
        """The applier may not delete it. test_relay_agent_tofu_modules.py is red while one is missing that main has pinned."""
        def former():
            return re.search(r"(?ms)^  former_rootfs = \[\n(.*?)^  \]$", (self.root / tool.MODULE).read_text(encoding="utf-8"))[1]

        before = former()
        self.publish("v0.30.0")
        self.run_it()
        self.merge()
        self.run_it()  # it closes what was merged
        self.assertEqual(former(), before, "nothing was pinned before")
        left = yaml.safe_load((self.root / units.INPUTS).read_text(encoding="utf-8"))[units.RELEASE_KEY]["rootfs"].removeprefix("sha256:")
        self.publish("v0.31.0", files={units.TURN_DRIVER: b"another\n"})
        code, out = self.run_it()
        self.assertEqual(code, 0, out)
        self.merge()
        self.run_it()
        self.assertEqual(former(), f'{before}    "{left}", # v0.30.0\n')
        text = (self.root / tool.MODULE).read_text(encoding="utf-8")
        tool.keep_the_file(self.root, {"rootfs": f"sha256:{left}", "version": "v0.30.0"})
        self.assertEqual((self.root / tool.MODULE).read_text(encoding="utf-8"), text, "once is enough")
        entry = f'    "{left}", # v0.30.0\n'
        for other, added in ((f"    #{entry[4:]}", entry), (f"    /*\n{entry}    */\n", None), (f"    /* kept */ {entry[4:]}", None),
                             (f'    "{"0" * 64}", {entry[4:]}', None)):
            with self.subTest(other):
                (self.root / tool.MODULE).write_text(text.replace(entry, other), encoding="utf-8")
                if added is None:
                    with self.assertRaisesRegex(tool.Problem, "neither one digest nor a `#` comment.*the file of relay v0.30.0"):
                        tool.keep_the_file(self.root, {"rootfs": f"sha256:{left}", "version": "v0.30.0"})
                else:
                    tool.keep_the_file(self.root, {"rootfs": f"sha256:{left}", "version": "v0.30.0"})
                self.assertEqual((self.root / tool.MODULE).read_text(encoding="utf-8"), text.replace(entry, other + (added or "")))
        block = re.search(r"(?ms)^  former_rootfs = \[\n.*?^  \]\n", text)[0]
        twice = text.replace(block, f"  /*\n{block}  */\n{block}")
        (self.root / tool.MODULE).write_text(twice, encoding="utf-8")
        with self.assertRaisesRegex(tool.Problem, "`former_rootfs = .` more than once.*the file of relay v0.30.0"):
            tool.keep_the_file(self.root, {"rootfs": f"sha256:{'0' * 64}", "version": "v0.30.0"})
        self.assertEqual((self.root / tool.MODULE).read_text(encoding="utf-8"), twice)
        (self.root / tool.MODULE).write_text(text.replace("former_rootfs = [", "former = ["), encoding="utf-8")
        self.commit()
        self.publish("v0.32.0", files={units.TURN_DRIVER: b"a third\n"})
        code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches()), (1, []), out)
        self.assertIn("has no list `former_rootfs`, and it has to name the file of relay v0.31.0", out)

    def test_an_unsigned_release_waits(self):
        self.publish("v0.30.0", signed=False)
        code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches()), (0, []))
        self.assertRegex(out, r"v0\.30\.0-\d+ waits: no signature of relay/vm-guest@")

    def test_an_unsigned_run_does_not_hide_a_signed_one(self):
        digest = self.publish("v0.31.0")
        self.publish("v0.31.0", signed=False, commit="1" * 40)  # a later run that failed after its push
        code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches()), (0, [tool.BRANCH]), out)
        self.assertIn(digest, self.forge.pulls[1]["body"])
        self.assertRegex(out, r"relay-agent/relay-release: opened \(relay v0\.31\.0, v0\.31\.0-\d+\); v0\.31\.0-\d+ waits: no signature")

    def test_what_main_has_stays_open_for_a_newer_release(self):
        """As its text says. That it is closed when there is none is in the first test."""
        def branch():
            return self.git("ls-remote", "origin", f"refs/heads/{tool.BRANCH}").split()[0]

        self.publish("v0.30.0")
        self.run_it()
        self.merge()
        before = branch()
        self.publish("v0.31.0", signed=False, commit="1" * 40)
        code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches(), self.forge.pulls[1]["title"].split()[-1]), (0, [tool.BRANCH], "v0.30.0"), out)
        self.assertRegex(out, r"^relay_agent_relay_release: v0\.31\.0-\d+ waits: no signature")
        self.assertEqual(branch(), before, "and nothing moved")
        digest = self.publish("v0.31.0")
        code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches(), self.forge.pulls[1]["title"].split()[-1]), (0, [tool.BRANCH], "v0.31.0"), out)
        self.assertEqual(len(self.forge.pulls), 1)
        self.assertEqual(units.named(self.root, branch()), digest, "the branch pins the release that the title names")

    def test_a_check_that_did_not_run_fails_the_run(self):
        self.publish("v0.30.0", signed=False)
        with mock.patch.dict(os.environ, {"STUB_VERIFY_EXIT": "125"}):
            code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches()), (1, []), out)
        self.assertIn("could not be found out: cosign's container ended with exit 125", out)

    def test_a_tag_of_one_release_on_the_artifact_of_another_is_refused(self):
        older = self.publish("v0.30.0")
        self.publish("v0.31.0")
        self.run_it()
        self.merge()
        tags = json.loads(self.server.answers["tags/list"][1])["tags"]
        for tag in ("v0.99.0-1", "v0.31.1-9"):
            with self.subTest(tag=tag):
                self.server.answers["tags/list"] = (200, json.dumps({"tags": [*tags, tag]}).encode())
                self.server.answers["manifests/" + tag] = self.server.answers["manifests/" + older]
                os.environ["STUB_VERSION"] = "v0.30.0"
                code, out = self.run_it()
                self.assertEqual((code, self.forge.open_branches()), (1, [tool.BRANCH]), "what is open is left alone")
                self.assertEqual(len(self.forge.pulls), 1)
                self.assertIn(f"a tag of relay {tag.split('-')[0]} in the registry names the signed guest artifact of relay v0.30.0", out)

    def test_a_release_without_a_vm_agent_says_so(self):
        self.publish("v0.30.0", agent=False, listed=True)  # signed images of its commit, which the signing contract does not know
        code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches()), (0, [tool.BRANCH]), out)
        text = self.forge.pulls[1]["body"]
        self.assertIn("**This release has no VM agent.**", text)
        self.assertNotIn("of its installer", text)
        self.assertNotIn("generate --installer", text)
        self.merge()
        self.assertIn("main pins relay v0.30.0", self.run_it()[1])
        self.assertEqual(self.forge.open_branches(), [], "and it is not looked at again")
        self.publish("v0.30.0")  # the signing contract names one for it now, and that change did not bring its values
        code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches()), (1, []), out)
        self.assertIn("has no value of relay v0.30.0, and that release has a VM agent: the job relay-agent-site-render", out)

    def built(self, **over):
        """Main pins v0.30.0, which has no VM agent, and the cluster reports the finished image of it. -> the report."""
        self.publish("v0.30.0", agent=False)
        self.run_it()
        self.merge()
        self.run_it()  # the forge closes what was merged; here the next run does
        self.git("tag", HOST_RELEASE)  # the host release with this pin, which the image is built from
        self.set_facts(**FACTS, image_release_tag=HOST_RELEASE)
        site.render(self.root, site.Behind(site.Git(self.root)))
        runtime.render(self.root)
        self.commit()
        return self.report(**{"updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              "built_image": {**IMAGE, "relay_commit": made.COMMIT},
                              "image": {"state": "template", "release": HOST_RELEASE, "applied_sequence": 1,
                                        **tool.review.days_wanted(self.root)}, **over})

    def reported(self, report):
        def fetch_json(path, where=None):
            if isinstance(report, Exception):
                raise report
            return report
        return mock.patch.object(tool.review.report_api, "fetch_json", fetch_json)

    def of_this_registry(self):
        """What runs may come from the registry of these tests as from the estate's."""
        host = re.escape(units.REGISTRY.partition("//")[2])
        return mock.patch.dict(runtime.RELEASE_SHAPES, {row: re.compile(f"{host}/{name}@sha256:[0-9a-f]{{64}}") for row, name in zip(
            ("agent_image", "installer_image"), units.AGENT_IMAGES)})

    def test_a_release_with_the_same_guest_keeps_the_vm_image_that_stands(self):
        """One merge instead of a new template: the two releases are named, and what runs moves with it."""
        report = self.built()
        digest = self.publish("v0.31.0", files={units.CONNECTOR: b"0.31.0\n"})  # every release's carries its version
        pinned = units.pinned(self.root)
        with self.reported(report), self.of_this_registry():
            code, out = self.run_it()
            self.assertEqual((code, self.forge.open_branches()), (0, [tool.BRANCH]), out)
            pull = self.forge.pulls[max(self.forge.pulls)]
            self.assertEqual(pull["title"], "feat(relay-agent): agents of relay v0.31.0 run from the VM image of v0.30.0")
            for word in ("the yes to one pair", "No VM is built", f"`guest_release: v0.30.0` with its guest artifact `{pinned}`", digest,
                         IMAGE["template_name"], "while main pins v0.30.0;", "generate --installer <checkout of relay at v0.31.0>`",
                         "on a branch of your own that starts from this one", "or brings it to a newer signed release, or leaves it open while",
                         f"differ between the two releases: {units.CONNECTOR}.**", "no check here can see that"):
                self.assertIn(word, pull["body"])
            self.assertNotIn("test_relay_agent_network_rows", pull["body"], "the guest stays, and the probe with it")
            changed = set(self.git("diff", "--name-only", "main", f"origin/{tool.BRANCH}").splitlines())
            self.assertLessEqual({units.PAIR, runtime.GUEST_RELEASE, runtime.RELEASE, runtime.RELEASE_PART}, changed)
            guards = runtime.guards
            self.assertLessEqual({guards.GUARDS, guards.AGENT_GUARDS}, changed, "both admit the new installer, by its digest")
            self.assertIn(INSTALLER, self.git("show", f"origin/{tool.BRANCH}:{guards.AGENT_GUARDS}"))
            self.assertFalse(changed & {units.INPUTS, units.JOBS}, "the pin stays, so nothing is built")
            self.merge()
            runs = runtime.release_of(self.root)
            self.assertEqual([runs[name] for name in ("relay.version", "relay.artifact", "guest_image.release", "guest_image.artifact", "guest_image.name")],
                             ["v0.31.0", digest, "v0.30.0", pinned, IMAGE["template_name"]])
            self.assertEqual(units.pair(self.root), {"guest_release": "v0.30.0", "guest_artifact": pinned, "agent_release": "v0.31.0",
                                                     "agent_commit": made.COMMIT, "agent_artifact": digest, "differs": units.CONNECTOR})
            self.assertEqual((units.check(self.root, None)[0], runtime.check(self.root)[0]), ([], []))
            code, out = self.run_it()
            self.assertEqual((code, self.forge.open_branches()), (0, []), "main has it")
            self.assertIn("main pins relay v0.31.0", out)
            # The next release that changes the driver asks for an image of its own, and what runs stays until that is built.
            self.publish("v0.32.0", files={units.TURN_DRIVER: b"another\n"})
            before = (self.root / runtime.RELEASE).read_bytes()
            code, out = self.run_it()
            self.assertEqual(code, 0, out)
            self.assertIn("a new VM image is needed: the turn driver in the guest artifact of relay v0.30.0 is not the one of relay v0.32.0", out)
            self.merge()
            self.assertEqual(((self.root / runtime.RELEASE).read_bytes(), units.pair(self.root)["agent_release"]), (before, "v0.31.0"))
            self.assertEqual(runtime.check(self.root)[0], [])

    def test_the_report_that_the_job_writes_names_the_image_that_stands(self):
        """Every other report of these tests is made up. This one is what the change notice writes of that image."""
        self.built()
        self.publish("v0.31.0", files={units.CONNECTOR: b"0.31.0\n"})
        writer, job, days = jobs.Notice(), jobs.job, tool.review.days_wanted(self.root)
        writer.setUp()
        self.addCleanup(writer.doCleanups)
        writer.image = {job.IMAGE_STATE: "template", job.IMAGE_RELEASE: HOST_RELEASE, job.IMAGE_UBUNTU: days["ubuntu"],
                        job.IMAGE_PACKAGES: days["packages"]}
        writer.published = {**IMAGE, "relay_commit": made.COMMIT}
        self.assertEqual(job.notice(writer.config), 0)
        with self.reported(writer.reported), self.of_this_registry():
            code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches()), (0, [tool.BRANCH]), out)
        self.assertEqual(self.forge.pulls[max(self.forge.pulls)]["title"], "feat(relay-agent): agents of relay v0.31.0 run from the VM image of v0.30.0")

    def test_without_an_image_that_stands_or_with_a_report_that_nobody_can_read(self):
        report = self.built()
        self.publish("v0.31.0")
        for broken, said in ((tool.review.report_api.Problem("no answer"), "no answer"), ({**report, "image": {"state": None}}, "does not say what the VM image is"),
                             ({key: value for key, value in report.items() if key != "built_image"}, "and does not name it"),
                             ({**report, "built_image": None}, "Nothing is proposed until the report has `built_image`"),
                             ({**report, "updated_at": "2026-01-02T11:58:00Z"}, "is of 2026-01-02T11:58:00Z")):
            with self.subTest(said=said), self.reported(broken):
                code, out = self.run_it()
                self.assertEqual((code, self.forge.open_branches()), (1, []), out)
                self.assertIn(said, out)
        with self.reported({**report, "image": {**report["image"], "state": "failed"}}):
            code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches()), (0, [tool.BRANCH]), out)
        self.assertIn(units.INPUTS, self.git("diff", "--name-only", "main", f"origin/{tool.BRANCH}").splitlines())

    def test_a_pinned_guest_artifact_that_nobody_can_verify_again_fails_the_run(self):
        """It is main's own, so no older candidate is looked at in its place, and the newer release is not the one to blame."""
        report, pinned = self.built(), units.pinned(self.root)
        self.publish("v0.31.0", files={units.CONNECTOR: b"0.31.0\n"})
        with self.reported(report), self.of_this_registry():
            self.assertEqual(self.run_it()[0], 0)
            before, (older,) = json.dumps(self.forge.pulls), [tag for release, tag in units.published() if release == "v0.31.0"]
            self.publish("v0.32.0", files={units.CONNECTOR: b"0.32.0\n"})
            signed, answers = os.environ["STUB_SIGNED"], dict(self.server.answers)
            for broken, said in (("not signed", f"no signature of {units.REPOSITORY}@{pinned} verifies"), ("gone", "HTTP 404 for ")):
                with self.subTest(broken):
                    os.environ["STUB_SIGNED"] = signed.replace(pinned, "") if broken == "not signed" else signed
                    self.server.answers = {path: answer for path, answer in answers.items() if broken != "gone" or path != f"manifests/{pinned}"}
                    self.server.asked.clear()
                    code, out = self.run_it()
                    self.assertEqual((code, json.dumps(self.forge.pulls)), (1, before), out)
                    self.assertIn(f"main pins the guest artifact of relay v0.30.0, {pinned}, and", out)
                    self.assertIn(said, out)
                    self.assertNotIn("v0.32.0", out)
                    self.assertFalse([path for path, _ in self.server.asked if path.endswith(older)], "the next candidate")
            os.environ["STUB_SIGNED"], self.server.answers = signed, answers
            self.assertEqual(self.run_it()[0], 0)
            self.assertIn("agents of relay v0.32.0 run from the VM image of v0.30.0", json.dumps(self.forge.pulls))

    def test_a_pull_request_that_a_person_closed_is_an_answer(self):
        self.publish("v0.30.0")
        self.run_it()
        self.forge.pulls[1]["state"] = "closed"
        code, out = self.run_it()
        self.assertEqual((code, len(self.forge.pulls)), (0, 1), out)
        self.assertIn("relay v0.30.0 is not proposed again: pull request 1 was closed", out)
        self.publish("v0.31.0")
        self.run_it()
        self.assertEqual((self.forge.open_branches(), len(self.forge.pulls)), ([tool.BRANCH], 2), "another digest is another question")
        self.forge.pulls[2]["state"] = "closed"
        self.git("push", "-q", "origin", f":refs/heads/{tool.BRANCH}")
        self.run_it()
        self.assertEqual((self.forge.open_branches(), len(self.forge.pulls)), ([tool.BRANCH], 3), "its branch was deleted")
        self.assertIn("relay-agent/relay-release: unchanged (relay v0.31.0, ", self.run_it()[1], "and while it is open the closed one says nothing")

    def without(self, version, newest):
        """The tags of VERSION are gone from the registry, and NEWEST is its newest release again."""
        answers, tags = self.server.answers, json.loads(self.server.answers["tags/list"][1])["tags"]
        answers["tags/list"] = (200, json.dumps({"tags": [tag for tag in tags if not tag.startswith(f"{version}-")]}).encode())
        answers[f"{units.WORKER_IMAGE}/tags/list"] = (200, json.dumps({"tags": [f"{newest}-terminal-1"]}).encode())
        os.environ["STUB_VERSION"] = newest

    def test_a_declined_release_does_not_come_back_through_the_pull_request_of_another(self):
        older = self.publish("v0.30.0")
        self.run_it()
        self.forge.close(1)
        newer = self.publish("v0.31.0")
        self.run_it()
        self.without("v0.31.0", "v0.30.0")
        open_one = dict(self.forge.pulls[2])
        code, out = self.run_it()
        self.assertEqual((code, self.forge.pulls[2], len(self.forge.pulls)), (0, open_one, 2), out)
        self.assertIn(newer, open_one["body"])
        # Without a branch the open one would be gone too, so that is not what the line says here.
        self.assertIn("relay v0.30.0 is not proposed again: pull request 1 was closed. To have it after all, close pull request 2 first, "
                      "which is open for another digest, and open that one again\n", out)
        self.forge.close(2)
        self.assertIn("open that one again or delete the branch relay-agent/relay-release\n", self.run_it()[1])
        self.forge.pulls[1]["state"] = "open"
        code, out = self.run_it()
        self.assertEqual((code, self.forge.pulls[1]["state"], len(self.forge.pulls)), (0, "open", 2), out)
        self.assertRegex(out, r"relay-agent/relay-release: updated \(relay v0\.30\.0, ", "somebody opened it again on purpose")
        self.assertEqual(units.named(self.root, self.git("ls-remote", "origin", f"refs/heads/{tool.BRANCH}").split()[0]), older)

    def test_what_the_automation_closed_is_not_declined(self):
        older = self.publish("v0.30.0")
        self.run_it()
        with mock.patch.object(runtime, "switches", lambda root: {"hub": True}), mock.patch.object(runtime, "hub_version", lambda root: (0, 29, 0)):
            self.assertIn("the open pull request was closed", self.run_it()[1])
        self.publish("v0.31.0")
        self.run_it()
        self.assertEqual((self.forge.open_branches(), len(self.forge.pulls)), ([tool.BRANCH], 2))
        self.without("v0.31.0", "v0.30.0")
        code, out = self.run_it()
        self.assertEqual((code, self.forge.pulls[2]["state"], len(self.forge.pulls)), (0, "open", 2), out)
        self.assertIn(older, self.forge.pulls[2]["body"])
        # Its words are of that time. Who opens the same one again and closes it has answered.
        self.forge.close(2)
        self.assertIn("pull request 2 was closed", self.run_it()[1])
        self.forge.close(1)
        self.assertIn("pull request 1 was closed", self.run_it()[1])

    def test_the_words_of_the_automation_count_from_its_account_alone(self):
        """Anybody who can write a comment can write them, and a release that a person declined stays declined."""
        self.publish("v0.30.0")
        self.run_it()
        self.forge.close(1)
        words, actions = f"{tool.CLOSED}: main pins it.", self.forge.ACTIONS
        for user in ({"id": 7, "login": "somebody"}, {"id": 7, "login": "somebody", "full_name": "Gitea Actions"}, {**actions, "id": 7},
                     {**actions, "login": "somebody"}, {}, None):
            with self.subTest(user=user):
                self.forge.say(1, words, user)
                code, out = self.run_it()
                self.assertEqual((code, self.forge.open_branches(), len(self.forge.pulls)), (0, [], 1), out)
                self.assertIn("relay v0.30.0 is not proposed again: pull request 1 was closed", out)
        self.forge.say(1, words, actions)
        code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches(), len(self.forge.pulls)), (0, [tool.BRANCH], 2), out)
        self.assertIn(f'\nACTIONS_USER = "{tool.ACTIONS_USER}" ', (ROOT / "scripts/gitea-owner-merge.sh").read_text(encoding="utf-8"))

    def test_a_closed_pull_request_that_is_not_of_this_branch_into_main_is_no_answer(self):
        """A fork can have a branch of that name, and its pull request any text."""
        older = self.publish("v0.30.0")
        self.publish("v0.31.0")
        self.run_it()
        self.without("v0.31.0", "v0.30.0")
        newer = dict(self.forge.pulls[1])
        strange = {"number": 2, "title": "x", "body": f"{tool.declines(older)}.", "labels": [], "head": {"ref": tool.BRANCH, "repo_id": 2},
                   "base": {"ref": "main", "repo_id": 1}}
        for name, other in (("a fork", {}), ("another base", {"head": {"ref": tool.BRANCH, "repo_id": 1}, "base": {"ref": "other", "repo_id": 1}}),
                            ("another branch", {"head": {"ref": "somebody/else", "repo_id": 1}})):
            with self.subTest(name):
                self.forge.pulls = {1: dict(newer), 2: {**strange, **other}}  # the open one is for the newer release each time
                self.forge.close(2)
                code, out = self.run_it()
                self.assertEqual((code, self.forge.open_branches()), (0, [tool.BRANCH]), out)
                self.assertIn("relay-agent/relay-release: updated (relay v0.30.0, ", out)
                self.assertIn(older, self.forge.pulls[1]["body"])
        # And an open one from a fork is not taken for the automation's own: `open_pulls` of relay_agent_forge.py.
        self.forge.pulls[2] = {**strange, "state": "open"}
        self.assertIn("relay-agent/relay-release: unchanged (relay v0.30.0, ", self.run_it()[1])
        self.assertEqual(self.forge.pulls[2], {**strange, "state": "open"})

    def test_a_declined_pair_declines_the_newer_release_alone(self):
        """Its text names the digest of the older one too, which main could pin anew after it went back."""
        report, older = self.built(), units.pinned(self.root)
        newer = self.publish("v0.31.0", files={units.CONNECTOR: b"0.31.0\n"})
        with self.reported(report), self.of_this_registry():
            self.assertEqual(self.run_it()[0], 0)
        number = max(self.forge.pulls)
        self.assertIn(older, self.forge.pulls[number]["body"])
        self.forge.close(number)
        forge = tool.forge_api.Forge("https://forge.example/api/v1", "owner/name", TOKEN, self.forge)
        self.assertIn(f"pull request {number} was closed", tool.declined(self.root, forge, newer))
        self.assertIsNone(tool.declined(self.root, forge, older))

    def test_a_registry_without_its_releases_closes_nothing(self):
        self.publish("v0.30.0")
        self.run_it()
        tags = self.server.answers.pop("tags/list")
        code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches()), (1, [tool.BRANCH]), out)
        self.assertIn("lists no Relay release, and one is proposed", out)
        self.server.answers["tags/list"] = tags
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(len(self.forge.pulls), 1)
        self.merge()
        del self.server.answers["tags/list"]
        self.assertIn("lists no Relay release, and main pins v0.30.0", self.run_it()[1])

    def test_a_release_that_does_not_fit_the_image_fails_the_run(self):
        self.publish("v0.30.0", needs=[*made.NEEDS, {"kind": "package", "name": "surprise"}])
        code, out = self.run_it()
        self.assertEqual((code, self.forge.open_branches()), (1, []), out)

    def test_never_an_older_one_and_with_vm_sites_on_none_that_the_hub_does_not_have(self):
        self.publish("v0.30.0")
        self.run_it()
        self.merge()
        with mock.patch.object(units, "published", lambda: [("v0.29.9", "v0.29.9-1")]):
            self.assertIn("main pins relay v0.30.0, and the newest it may pin is v0.29.9", self.run_it()[1])
        self.assertEqual(len(runtime.hub_version(ROOT)), 3)
        runs = [("v0.32.0", "v0.32.0-3"), ("v0.31.0", "v0.31.0-2"), ("v0.30.0", "v0.30.0-1")]
        with mock.patch.object(units, "published", lambda: runs), mock.patch.object(runtime, "switches", lambda root: {"hub": True}):
            for hub, found in (((0, 31, 0), [runs[1]]), ((0, 32, 5), runs[:2])):
                with mock.patch.object(runtime, "hub_version", lambda root, hub=hub: hub):
                    self.assertEqual(tool.candidates(self.root, False), (found, None))
            with mock.patch.object(runtime, "hub_version", lambda root: (0, 29, 0)):
                self.assertIn("that is not newer than the hub", self.run_it()[1])


class TheWorkflow(unittest.TestCase):
    def test_it_opens_a_pull_request_and_can_do_no_more(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        document = yaml.safe_load(text)
        for word in ("secrets.", "continue-on-error", "|| true", "needs:", "matrix:", "--force", "git merge", "/merge", "set -x", "curl", "kubectl"):
            self.assertNotIn(word, body)
        self.assertEqual(document["permissions"], {"contents": "write", "pull-requests": "write"})
        (job,) = document["jobs"].values()
        step = job["steps"][-1]
        self.assertIsInstance(job["timeout-minutes"], int)
        self.assertEqual((step["env"], job["steps"][0]["with"]["ref"]), ({"FORGE_TOKEN": "${{ github.token }}"}, "main"))
        self.assertRegex(step["run"], r"^set -euo pipefail\n")
        self.assertNotIn("${{", step["run"])
        self.assertRegex(step["run"].splitlines()[-1], r"^printf '%s\\n' \"\$FORGE_TOKEN\" \| python3 scripts/relay_agent_relay_release\.py ")

    def test_it_looks_by_itself_exactly_while_the_hub_has_vm_sites(self):
        """Before that nothing can use a newer release, and off is no job at all. The merge that moves the hub starts it either way."""
        on, cron = looks_by_itself("relay-agent-relay-release")
        self.assertEqual(on, runtime.switches(ROOT)["hub"], "the schedule and switch 1 are one pull request")
        self.assertRegex(cron, r"^\d+ \* \* \* \*$")
        events = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))[True]
        self.assertEqual((set(events) - {"schedule"}, events["workflow_dispatch"]), ({"push", "workflow_dispatch"}, None), "nobody can tell it anything")
        self.assertIn(runtime.pairing.HUB, events["push"]["paths"])
        # No merge that only brings or changes the program starts it: a run pushes a branch and opens a pull request.
        self.assertEqual([path for path in events["push"]["paths"] if "relay_release" in path or "relay-release" in path or "*" in path], [])
        self.assertEqual(runtime.LOOKING["hub"], WORKFLOW.relative_to(ROOT).as_posix())

    def test_the_suites_are_the_ones_of_a_digest_that_a_person_typed(self):
        text = (ROOT / ".gitea/workflows/relay-agent-site-render.yaml").read_text(encoding="utf-8")
        self.assertIn(tool.SUITES, [tuple(found.split()) for found in re.findall(r"for module in (.*); do", text)])
        for name in tool.SUITES:
            self.assertTrue((ROOT / f"scripts/tests/test_{name}.py").is_file())


if __name__ == "__main__":
    unittest.main()
