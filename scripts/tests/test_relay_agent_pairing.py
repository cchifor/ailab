"""Pairing a VM site by a reviewed commit, the estate's half (relay issue 1051).

    python3 -m unittest scripts.tests.test_relay_agent_pairing -v

Offline: a clone made here, an object that stands for the forge's API, a stand-in for the hub's program and one for the
Kubernetes API. Held:
  * everything ships off, with a reviewed file without entries and no approver;
  * the approver's subject is in no file in plain text: an entry has a stand-in, which the cluster fills;
  * the collector may get ONE ConfigMap of the agent's namespace and patch its own result, and publishes six members of
    their form and nothing else;
  * the switch cannot be on without an approver and without the approvals in the hub's overlay;
  * what a site asks for becomes ONE pull request that changes the approvals file, by the hub's own program, and nothing
    else but the record and the policy for that site, with the label the review bots never merge;
  * no request, a request that is approved already, or a report that is old closes an open one;
  * the hub mounts the whole directory, not optionally, under a fixed name.
"""
import datetime
import io
import json
import pathlib
import re
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts/tests")]
import relay_agent_host_signer as signer  # noqa: E402
import relay_agent_pairing as pairing  # noqa: E402
import relay_agent_pairing_collector as collector  # noqa: E402
import relay_agent_report as report_api  # noqa: E402
from test_relay_agent_ci_workflows import looks_by_itself  # noqa: E402
from test_relay_agent_plan_review import TOKEN, FakeForge  # noqa: E402
from test_relay_agent_release_manifests import KUSTOMIZE, NO_KUSTOMIZE, kustomized, scratch  # noqa: E402

TREE = ROOT / "kubernetes/apps/relay-agent-pairing"
RELEASE = ROOT / "kubernetes/apps/relay-agent-release"
NOW = datetime.datetime(2026, 1, 2, 12, 0, tzinfo=datetime.timezone.utc)
ENTRY = {"name": "sample-site", "publicKey": "k" * 43, "clusterUid": "0f0e0d0c-0b0a-4908-8706-050403020100",
         "substrate": "proxmox", "slots": 2, "sizeProfile": "default"}
SUBJECT = "6b1d0c1e-0000-4000-8000-000000000001"  # made up
FILES = pairing.FILES
BY = "https://id.example.invalid|" + pairing.STAND_IN
RECORD = f"{pairing.COMPONENT}/approved-input.json"
ENCRYPTED = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "relay-vm-site-approver", "namespace": "relay"},
             "stringData": {pairing.SUBJECT_KEY: "ENC[AES256_GCM,data:eA==,iv:eA==,tag:eA==,type:str]"}, "sops": {"mac": "ENC[x]"}}


def documents(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def report(request=None, refused=None, updated_at="2026-01-02T11:58:00Z"):
    return {"version": 1, "updated_at": updated_at, "request": request, "refused": refused}


class Shipped(unittest.TestCase):
    @unittest.skipIf(pairing.switched_on(ROOT), "pairing by a commit is on")
    def test_it_is_off_and_approves_nothing(self):
        # An approver may be named: the command for a hub that is down switches the pairing off and leaves the approver where it is.
        self.assertEqual(json.loads((ROOT / pairing.APPROVALS).read_text(encoding="utf-8")), {"version": 1, "approvals": []})
        self.assertEqual(pairing.problems(ROOT), [])
        with mock.patch.object(report_api, "fetch_json", side_effect=AssertionError("it read the report")):
            self.assertIn("is off", pairing.review(ROOT, None))

    def test_the_file_is_as_the_hubs_program_writes_it(self):
        raw = (ROOT / pairing.APPROVALS).read_bytes()
        self.assertEqual(raw.decode(), json.dumps(json.loads(raw), indent=2) + "\n")

    def test_the_two_workflows(self):
        folder = ROOT / ".gitea/workflows"
        review, check = ((folder / f"relay-agent-pairing-{name}.yaml").read_text(encoding="utf-8") for name in ("review", "check"))
        for text in (review, check):
            active = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
            for word in ("secrets.", "continue-on-error", "|| true", "needs:", "matrix:", "merge"):
                self.assertNotIn(word, active)
            (job,) = yaml.safe_load(text)["jobs"].values()
            self.assertIn("timeout-minutes", job)
            for step in job["steps"]:
                self.assertNotIn("${{", step.get("run", ""))
        self.assertIn("relay_agent_pairing.py review --api", review)
        # No schedule while it is off, so no job, and never on without one.
        on, cron = looks_by_itself("relay-agent-pairing-review")
        self.assertEqual(on, pairing.switched_on(ROOT), "the schedule and the unit are switched by one pull request")
        self.assertEqual("schedule" in yaml.safe_load(review)[True], on)
        self.assertRegex(cron, r"^\d+(,\d+){3} \* \* \* \*$")
        self.assertEqual(yaml.safe_load(check)["permissions"], {"contents": "read"})
        self.assertIn("relay_agent_pairing.py check --with-the-hub\n", check)
        triggers = yaml.safe_load(check)[True]
        for event in ("pull_request", "push"):
            # Any component can change what the hub gets, and so can the kustomization above the hub's and a file that it names.
            for path in (*FILES, "kubernetes/components/another-one/x.yaml", f"{pairing.HUB_BUILT}/kustomization.yaml",
                         f"{pairing.HUB_BUILT}/patches/x.yaml"):
                self.assertTrue(any(path == given or (given.endswith("/**") and path.startswith(given[:-2]))
                                    for given in triggers[event]["paths"]), f"{event}: {path}")


class InTheHub(unittest.TestCase):
    """kubernetes/components/relay-vm-site-approvals."""

    def setUp(self):
        self.component = documents(ROOT / pairing.COMPONENT / "kustomization.yaml")[0]
        (self.patch,) = documents(ROOT / pairing.COMPONENT / "deployment.yaml")

    def test_the_configmap_has_a_fixed_name_and_comes_from_the_reviewed_file(self):
        self.assertEqual(self.component["kind"], "Component")
        (made,) = self.component["configMapGenerator"]
        self.assertEqual((made["name"], made["namespace"], made["files"], made["options"]["disableNameSuffixHash"]),
                         ("relay-vm-site-approvals", "relay", ["approvals.json"], True))

    def test_the_hub_mounts_the_directory(self):
        spec = self.patch["spec"]["template"]["spec"]
        (container,), (volume,) = spec["containers"], spec["volumes"]
        (mount,) = container["volumeMounts"]
        self.assertNotIn("subPath", mount)
        self.assertIs(mount["readOnly"], True)
        # The Secret is not there before an approver is named, and then the hub starts and approves nothing.
        self.assertEqual({key: volume["secret"].get(key) for key in ("secretName", "optional")}, {"secretName": "relay-vm-site-approvals", "optional": True})
        self.assertEqual(container["env"], [{"name": "RELAY_VM_SITE_APPROVALS_FILE", "value": mount["mountPath"] + "/approvals.json"}])

    def test_what_is_built_here_is_what_flux_builds(self):
        (unit,) = documents(ROOT / "kubernetes/apps/clusters/ai/apps.yaml")
        self.assertEqual(unit["spec"]["path"], "./" + pairing.HUB_BUILT)
        overlay = pathlib.PurePosixPath(pairing.HUB_OVERLAY).parent
        self.assertIn(overlay.name, documents(ROOT / pairing.HUB_BUILT / "kustomization.yaml")[0]["resources"])
        self.assertEqual(overlay.parent.as_posix(), pairing.HUB_BUILT)

    def test_the_cluster_puts_the_approver_in(self):
        """approvals.json of the ConfigMap, with the one subject of the encrypted Secret, becomes the file that the hub mounts."""
        made = {d["kind"]: d for d in documents(ROOT / pairing.FILLED)}
        (volume,) = self.patch["spec"]["template"]["spec"]["volumes"]
        spec, store = made["ExternalSecret"]["spec"], made["SecretStore"]["spec"]["provider"]["kubernetes"]
        (row,), (source,) = spec["data"], spec["target"]["template"]["templateFrom"]
        self.assertEqual((spec["target"]["name"], source["configMap"]), (volume["secret"]["secretName"], {
            "name": self.component["configMapGenerator"][0]["name"], "items": [{"key": "approvals.json", "templateAs": "Values"}]}))
        self.assertEqual(pairing.STAND_IN, "{{." + row["secretKey"] + "}}")
        secret = ENCRYPTED["metadata"]["name"]
        self.assertEqual(row["remoteRef"], {"key": secret, "property": pairing.SUBJECT_KEY})
        self.assertEqual(made["Role"]["rules"], [{"apiGroups": [""], "resources": ["secrets"], "resourceNames": [secret], "verbs": ["get"]}])
        account = made["ServiceAccount"]["metadata"]["name"]
        self.assertEqual((store["remoteNamespace"], store["auth"]["serviceAccount"]["name"], made["RoleBinding"]["subjects"][0]["name"],
                          made["ServiceAccount"]["automountServiceAccountToken"]), ("relay", account, account, False))
        self.assertEqual({d["metadata"]["namespace"] for d in made.values()}, {"relay"})

    def test_only_the_hubs_overlay_includes_it_and_the_pairing_needs_that(self):
        """It goes on with switch 1 and the pairing with switch 3 (relay-agent-runtime.md), so it may be there without the pairing."""
        name = pathlib.PurePosixPath(pairing.COMPONENT).name
        users = [path.relative_to(ROOT).as_posix() for path in (ROOT / "kubernetes").rglob("kustomization.yaml")
                 if any(str(row).endswith("/" + name) for row in (documents(path) or [{}])[0].get("components") or [])]
        self.assertIn(users, ([pairing.HUB_OVERLAY],) if pairing.switched_on(ROOT) else ([], [pairing.HUB_OVERLAY]))

    @unittest.skipUnless(KUSTOMIZE, NO_KUSTOMIZE)
    def test_the_hub_with_it_builds(self):
        with scratch() as tmp:
            top = pathlib.Path(tmp) / "hub"
            shutil.copytree(ROOT / pairing.COMPONENT, top / "component")
            shutil.copy(ROOT / pairing.HUB, top / "relay.yaml")
            (top / "kustomization.yaml").write_text("resources: [relay.yaml]\ncomponents: [component]\n", encoding="utf-8")
            made = kustomized(top)
        (config,) = [d for d in made if d["kind"] == "ConfigMap"]
        self.assertEqual((config["metadata"]["name"], config["metadata"]["namespace"]), ("relay-vm-site-approvals", "relay"))
        self.assertEqual(config["data"], {"approvals.json": (ROOT / pairing.APPROVALS).read_text(encoding="utf-8")})
        (hub,) = [d for d in made if d["kind"] == "Deployment"]
        (container,) = [c for c in hub["spec"]["template"]["spec"]["containers"] if c["name"] == "relay"]
        self.assertIn("RELAY_VM_SITE_APPROVALS_FILE", [e["name"] for e in container["env"]])
        self.assertGreater(len(container["volumeMounts"]), 1, "the hub kept its own mounts")


class CollectorUnit(unittest.TestCase):
    def setUp(self):
        self.kustomization = documents(TREE / "kustomization.yaml")[0]
        self.all = [d for name in self.kustomization["resources"] for d in documents(TREE / name)]

    def named(self, kind, name):
        (found,) = [d for d in self.all if d["kind"] == kind and d["metadata"]["name"] == name]
        return found

    def test_every_file_is_used_and_the_script_is_a_copy(self):
        self.assertEqual(sorted(self.kustomization["resources"] + ["kustomization.yaml"]),
                         sorted(p.name for p in TREE.glob("*.yaml")))
        self.assertEqual((TREE / "relay_agent_pairing_collector.py").read_bytes(),
                         (ROOT / "scripts/relay_agent_pairing_collector.py").read_bytes(), "cp scripts/relay_agent_pairing_collector.py")
        self.assertFalse([d["kind"] for d in self.all if d["kind"] in ("Secret", "ExternalSecret", "ClusterRole", "ClusterRoleBinding")])

    def test_it_may_get_one_configmap_and_patch_one(self):
        rules = [(d["metadata"]["namespace"], rule) for d in self.all if d["kind"] == "Role" for rule in d["rules"]]
        agent = self.named("Role", "relay-agent-pairing-collector")["metadata"]["namespace"]
        self.assertEqual(rules, [
            (agent, {"apiGroups": [""], "resources": ["configmaps"], "resourceNames": [collector.REQUEST_CONFIGMAP], "verbs": ["get"]}),
            ("relay-agent-release", {"apiGroups": [""], "resources": ["configmaps"], "resourceNames": ["relay-agent-pairing-report"],
                                     "verbs": ["patch"]})])
        for binding in (d for d in self.all if d["kind"] == "RoleBinding"):
            self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": "relay-agent-pairing-collector",
                                                    "namespace": "relay-agent-release"}])
            self.assertEqual(self.named("Role", binding["roleRef"]["name"])["metadata"]["namespace"], binding["metadata"]["namespace"])

    def test_the_pod(self):
        pod = self.named("CronJob", "relay-agent-pairing-collector")["spec"]["jobTemplate"]["spec"]["template"]
        spec = pod["spec"]
        (container,) = spec["containers"]
        self.assertRegex(container["image"], r"@sha256:[0-9a-f]{64}$")
        self.assertIs(spec["securityContext"]["runAsNonRoot"], True)
        self.assertEqual(container["securityContext"]["capabilities"], {"drop": ["ALL"]})
        self.assertIs(container["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertEqual([v["configMap"]["name"] for v in spec["volumes"]], ["relay-agent-pairing-scripts"])
        env = {e["name"]: e["value"] for e in container["env"]}
        self.assertEqual(set(env), set(collector.SETTINGS[:3]))
        self.assertEqual([name for name, value in env.items() if not value], ["REQUEST_NAMESPACE"])
        (rule,) = self.kustomization["replacements"]
        self.assertEqual(rule["source"], {"kind": "Role", "name": "relay-agent-pairing-collector", "fieldPath": "metadata.namespace"})
        policy = self.named("CiliumNetworkPolicy", "relay-agent-pairing-collector")["spec"]
        self.assertEqual(policy["endpointSelector"]["matchLabels"], {"app.kubernetes.io/name": pod["metadata"]["labels"]["app.kubernetes.io/name"]})
        self.assertEqual([rule["toEntities"] for rule in policy["egress"]], [["kube-apiserver"]])
        self.assertNotIn("ingress", policy)

    def test_what_it_publishes_is_what_the_report_serves(self):
        served = signer.REPORTS[pairing.REPORT]
        self.assertEqual(served.rpartition("/")[2], collector.RESULT_KEY)
        result = self.named("ConfigMap", "relay-agent-pairing-report")
        self.assertEqual(result["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/ssa": "IfNotPresent"})
        self.assertNotIn("data", result)
        (server,) = [d for d in documents(RELEASE / "report-server.yaml") if d["kind"] == "Deployment"]
        (volume,) = [v for v in server["spec"]["template"]["spec"]["volumes"] if v["name"] == served.split("/")[0]]
        self.assertEqual(volume["configMap"], {"name": "relay-agent-pairing-report", "optional": True})

    def test_the_flux_object(self):
        (flux,) = documents(ROOT / pairing.SWITCH)
        self.assertEqual(flux["spec"]["path"], "./kubernetes/apps/relay-agent-pairing")
        self.assertEqual([row["name"] for row in flux["spec"]["dependsOn"]], ["relay-agent-release", "relay-agent-runtime"])
        # One merge turns the two units on, and the collector's Role is in the namespace that the other one brings.
        brings = [d["metadata"]["name"] for d in documents(ROOT / "kubernetes/apps/relay-agent-runtime/namespace.yaml") if d["kind"] == "Namespace"]
        roles = {d["metadata"]["namespace"] for d in documents(TREE / "rbac.yaml") if d["kind"] == "Role"}
        self.assertLessEqual(set(brings), roles)

    @unittest.skipUnless(KUSTOMIZE, NO_KUSTOMIZE)
    def test_it_builds_and_the_namespace_reaches_the_pod(self):
        (cron,) = [d for d in kustomized(ROOT, "kubernetes/apps/relay-agent-pairing") if d["kind"] == "CronJob"]
        (container,) = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
        env = {e["name"]: e["value"] for e in container["env"]}
        self.assertEqual(env["REQUEST_NAMESPACE"], self.named("Role", "relay-agent-pairing-collector")["metadata"]["namespace"])


class Collect(unittest.TestCase):
    ENVIRON = {"REQUEST_NAMESPACE": "agent-ns", "RESULT_NAMESPACE": "report-ns", "RESULT_CONFIGMAP": "result",
               "KUBERNETES_SERVICE_HOST": "192.0.2.1", "KUBERNETES_SERVICE_PORT": "443"}

    def collect(self, status=200, data=None, patch=200, **environ):
        calls = []

        def api(method, path, body=None):
            calls.append((method, path, body))
            if method == "GET":
                return status, json.dumps({"kind": "ConfigMap", "data": data}).encode()
            return patch, b"{}"
        with redirect_stdout(io.StringIO()) as out:
            code = collector.main({**self.ENVIRON, **environ}, api)
        self.said = out.getvalue()
        return code, calls

    def published(self, calls):
        method, path, body = calls[1]
        self.assertEqual((method, path, list(body), list(body["data"])),
                         ("PATCH", "/api/v1/namespaces/report-ns/configmaps/result", ["data"], ["pairing.json"]))
        return json.loads(body["data"]["pairing.json"])

    def test_the_entry_is_published_as_it_is(self):
        code, calls = self.collect(data={"approval.json": json.dumps(ENTRY)})
        self.assertEqual(calls[0][:2], ("GET", "/api/v1/namespaces/agent-ns/configmaps/relay-vm-site-approval-request"))
        document = self.published(calls)
        self.assertEqual((code, document["request"], document["refused"]), (0, ENTRY, None))
        with mock.patch.object(report_api, "fetch_json", return_value=document):
            self.assertEqual(pairing.requested(), ENTRY, "the review reads what the collector writes")

    def test_a_site_that_asks_for_nothing(self):
        code, calls = self.collect(status=404)
        self.assertEqual((code, self.published(calls)["request"]), (0, None))

    def test_anything_else_stays_in_the_cluster(self):
        for what, text in (("a seventh member", json.dumps({**ENTRY, "note": "SENTINEL"})),
                           ("a member less", json.dumps({k: v for k, v in ENTRY.items() if k != "slots"})),
                           ("an approver of its own", json.dumps({**ENTRY, "approvedBy": "https://x.invalid|SENTINEL"})),
                           ("a member twice", json.dumps(ENTRY)[:-1] + ', "name": "SENTINEL"}'),
                           ("no JSON", "SENTINEL"), ("a list", '["SENTINEL"]'), ("too long", json.dumps(ENTRY) + " " * 5000),
                           ("no text", None),
                           *((f"{key} {value!r}", json.dumps({**ENTRY, key: value})) for key, value in (
                               ("name", "Sample SENTINEL"), ("publicKey", "k" * 42), ("clusterUid", "x"), ("substrate", ""),
                               ("slots", 0), ("slots", 17), ("slots", True), ("slots", "2"), ("sizeProfile", ["SENTINEL"])))):
            with self.subTest(what=what):
                code, calls = self.collect(data={"approval.json": text, "other": "SENTINEL"})
                document = self.published(calls)
                self.assertEqual((code, document["request"]), (1, None))
                self.assertTrue(document["refused"])
                self.assertNotIn("SENTINEL", json.dumps(document) + self.said)

    def test_an_api_that_does_not_answer_publishes_nothing(self):
        code, calls = self.collect(status=403)
        self.assertEqual((code, len(calls)), (2, 1))
        self.assertEqual(self.collect(data={"approval.json": json.dumps(ENTRY)}, patch=403)[0], 2)
        for name in self.ENVIRON:
            self.assertEqual(self.collect(**{name: ""}), (2, []), name)


class Clone(unittest.TestCase):
    """A clone with the committed files of this work, switched on, with an approver."""

    def setUp(self):
        tmp = scratch()
        self.addCleanup(tmp.cleanup)
        self.root, origin = pathlib.Path(tmp.name) / "clone", pathlib.Path(tmp.name) / "origin"
        origin.mkdir()
        self.git("init", "-q", "--bare", "-b", "main", at=origin)
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "core.autocrlf", "false")
        self.git("remote", "add", "origin", str(origin))
        for rel in (*FILES, pairing.KUSTOMIZE, pairing.SITE_FILE, pairing.REQUEST):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_bytes((ROOT / rel).read_bytes().replace(b"\r\n", b"\n"))
        (self.root / RECORD).write_text("{}\n", encoding="utf-8")
        self.by = f"{pairing.hub(self.root)[1]}|{pairing.STAND_IN}"
        self.turn_on()
        self.commit()
        self.fake, self.ran, self.left, self.late, self.fits = FakeForge(), [], [], [], True

    def git(self, *args, at=None):
        return subprocess.run(["git", "-C", str(at or self.root), *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self):
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "main")
        self.git("push", "-q", "origin", "main")

    def edit(self, rel, *changes):
        text = (self.root / rel).read_text(encoding="utf-8")
        for old, new in changes:
            self.assertEqual(text.count(old), 1, old)
            text = text.replace(old, new)
        (self.root / rel).write_bytes(text.encode())

    def turn_on(self):
        """On, without an approval, whatever main has by now."""
        def rewrite(rel, pattern, new):
            text, count = re.subn(pattern, new, (self.root / rel).read_text(encoding="utf-8"))
            self.assertEqual(count, 1, rel)
            (self.root / rel).write_bytes(text.encode())
        rewrite(pairing.SWITCH, r"(?m)^  suspend: \w+$", "  suspend: false")
        rewrite(pairing.KUSTOMIZATION, r"(?m)^resources:(?: \[\]\n|\n(?:- .*\n)+)", "resources: [approver.yaml, approver.sops.yaml]\n")
        self.approver()
        row = "- ../../../components/relay-vm-site-approvals\n"
        path = self.root / pairing.HUB_OVERLAY
        path.write_bytes((path.read_text(encoding="utf-8").replace(row, "") + row).encode())
        self.approvals()

    def approver(self, **over):
        (self.root / pairing.APPROVER).write_text(yaml.safe_dump({**ENCRYPTED, **over}), encoding="utf-8")

    def approvals(self, *rows):
        (self.root / pairing.APPROVALS).write_text(json.dumps({"version": 1, "approvals": list(rows)}, indent=2) + "\n", encoding="utf-8",
                                                   newline="\n")

    def program(self, change=None, refuse=None):
        """The hub's program: what the relay repository's scripts/vm-site-approvals.ts does with these arguments."""
        def run(command, **_):
            self.ran.append(command)
            work = pathlib.Path(command[command.index("--volume") + 1].removesuffix(":/work"))
            args = command[command.index(pairing.PROGRAM) + 1:]
            path = work / args[1].removeprefix("/work/")
            document = json.loads(path.read_text(encoding="utf-8"))
            if refuse:
                return subprocess.CompletedProcess(command, 2, json.dumps({"event": "refused", "reason": refuse}) + "\n", "")
            if args[0] == "check":
                return subprocess.CompletedProcess(command, 0, '{"event":"usable"}\n', "")
            entry = {**json.loads((work / args[2].removeprefix("/work/")).read_text(encoding="utf-8")), "approvedBy": args[3]}
            rows = document["approvals"]
            old = [r for r in rows if r["name"] == entry["name"] or r["publicKey"] == entry["publicKey"]]
            document["approvals"] = [entry if r in old else r for r in rows] + ([] if old else [entry])
            if change:
                change(document)
            path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8", newline="\n")
            return subprocess.CompletedProcess(command, 0, '{"event":"proposed"}\n', "")
        return run

    def with_the_overlay(self, run, change=lambda config, hub, filled: None):
        """RUN for the hub's program, and for kustomize the objects of Flux's tree that count."""
        def either(command, **options):
            if pairing.PROGRAM in command:
                return run(command, **options)
            self.assertEqual((command[command.index("--network") + 1], command[-2:]), ("none", ["build", "kubernetes/apps/apps"]))
            (hub,) = [d for d in documents(self.root / pairing.HUB) if d["kind"] == "Deployment"]
            (patch,) = documents(self.root / pairing.MOUNT)
            pod, more = (d["spec"]["template"]["spec"] for d in (hub, patch))
            (container,) = [c for c in pod["containers"] if c["name"] == "relay"]
            for key in ("env", "volumeMounts"):
                container[key] += more["containers"][0][key]
            pod["volumes"] += more["volumes"]
            config = {"kind": "ConfigMap", "metadata": {"name": "relay-vm-site-approvals", "namespace": "relay"},
                      "data": {"approvals.json": (self.root / pairing.APPROVALS).read_text(encoding="utf-8")}}
            filled = [*documents(self.root / pairing.FILLED), *documents(self.root / pairing.APPROVER)]
            change(config, hub, filled)
            return subprocess.CompletedProcess(command, 0, yaml.safe_dump_all([config, hub, *filled]), "")
        return either

    def review(self, given=None, run=None, *args):
        # What the record says is scripts/relay_agent_runtime.py's (test_relay_agent_runtime.py); that it goes along is this one's.
        def record(tree):
            (tree / RECORD).write_text('{"recorded": true}\n', encoding="utf-8", newline="\n")
            return self.left, [] if self.fits and (tree / pairing.REQUEST).read_text(encoding="utf-8") == policy_text else self.late

        # And what the policy says is scripts/relay_agent_policy_request.py's (test_relay_agent_policy_request.py).
        def policy(tree, now, run, where):
            self.assertIn(ENTRY["publicKey"], (tree / pairing.APPROVALS).read_text(encoding="utf-8"), "it is made for the site that is approved")
            (tree / pairing.REQUEST).write_text(policy_text, encoding="utf-8", newline="\n")
            return "THE POLICY SAYS THIS\n"
        policy_text = '{"epoch": 1}\n'
        with mock.patch.object(pairing, "record", record), mock.patch.object(pairing, "policy", policy), \
                mock.patch.object(report_api, "fetch_json", side_effect=[given] if isinstance(given, dict) else given), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = pairing.main(["review", *(args or ("--api", "https://forge.invalid/api/v1", "--repo", "owner/name"))],
                                stdin=io.StringIO(TOKEN + "\n"), opener=self.fake, root=self.root, now=NOW,
                                run=self.with_the_overlay(run or self.program()))
        self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".relay")], [], "nothing is left behind")
        return code, out.getvalue() + err.getvalue()


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class Review(Clone):
    def test_a_request_becomes_one_pull_request_with_the_hold(self):
        code, said = self.review(report(ENTRY))
        self.assertEqual((code, self.fake.open_branches()), (0, [pairing.BRANCH]), said)
        (pull,) = self.fake.pulls.values()
        self.assertEqual([label["name"] for label in pull["labels"]], ["no-automerge"])
        for value in (*map(str, ENTRY.values()), self.by, pairing.STAND_IN):
            self.assertIn(f"`{value}`", pull["body"])
        self.assertIn("A change of a row there without a new key in `approvals.json` is never merged", pull["body"])
        self.git("fetch", "-q", "origin", pairing.BRANCH)
        self.assertEqual(self.git("diff", "--name-only", "main", "FETCH_HEAD").split(), sorted([pairing.APPROVALS, pairing.REQUEST, RECORD]))
        self.assertIn("\nTHE POLICY SAYS THIS\n", pull["body"])
        self.assertEqual(json.loads(self.git("show", f"FETCH_HEAD:{pairing.APPROVALS}")),
                         {"version": 1, "approvals": [{**ENTRY, "approvedBy": self.by}]})
        # The program is the hub's own, of the pinned image, and reaches nothing.
        (command,) = self.ran
        image, issuer = pairing.hub(self.root)
        self.assertEqual(command[command.index("--network") + 1], "none")
        self.assertEqual(command[command.index(image):], [image, "node", pairing.PROGRAM, "propose", "/work/approvals.json",
                                                          "/work/request.json", self.by, issuer])
        self.assertNotIn(TOKEN, " ".join(command))
        # The next run changes nothing.
        self.assertIn("unchanged", self.review(report(ENTRY))[1])
        self.assertEqual(len(self.fake.pulls), 1)

    def test_the_approval_says_that_the_agents_have_no_token_limit(self):
        """Whoever merges it is the last one who can ask what is behind the word `local`."""
        for release, said in (({}, False), ({"localModel": {"statement": "s", "model": "sample-route", "startsPerDay": 7}}, True)):
            body = pairing.body_of(ENTRY, self.by, [], release.get("localModel"))
            self.assertEqual("NO TOKEN LIMIT" in body, said)
        for word in ("`sample-route`", "start 7 agents", "puts `local` on a paid account removes the limit"):
            self.assertIn(word, body)
        (self.root / pairing.SITE_FILE).write_text(json.dumps({"release": release}), encoding="utf-8", newline="\n")
        self.commit()
        self.assertEqual(self.review(report(ENTRY))[0], 0)
        self.assertIn("`sample-route`", next(iter(self.fake.pulls.values()))["body"])

    def test_an_entry_replaces_the_one_of_the_same_site_and_keeps_the_rest(self):
        other = {**ENTRY, "name": "other-site", "publicKey": "o" * 43, "approvedBy": self.by}
        self.approvals({**ENTRY, "publicKey": "p" * 43, "approvedBy": self.by}, other)
        self.commit()
        self.assertEqual(self.review(report(ENTRY))[0], 0)
        self.git("fetch", "-q", "origin", pairing.BRANCH)
        self.assertEqual(json.loads(self.git("show", f"FETCH_HEAD:{pairing.APPROVALS}"))["approvals"], [{**ENTRY, "approvedBy": self.by}, other])
        self.assertIn("p" * 43, next(iter(self.fake.pulls.values()))["body"])

    def test_what_nobody_asks_for_any_more_is_closed(self):
        self.review(report(ENTRY))
        self.assertEqual(self.review(report(None))[0], 0)
        self.assertEqual(self.fake.open_branches(), [])
        self.review(report(ENTRY))
        self.approvals({**ENTRY, "approvedBy": self.by})
        self.commit()
        self.assertIn("in the file already", self.review(report(ENTRY))[1])
        self.assertEqual(self.fake.open_branches(), [])

    def test_a_report_that_does_not_say_closes_and_fails(self):
        for given in (report(ENTRY, updated_at="2026-01-02T11:00:00Z"), report(ENTRY, updated_at="2026-01-02T13:00:00Z"),
                      report(None, refused="slots is not of its form"), report({**ENTRY, "slots": 99}), {"version": 1},
                      [report_api.Problem("it could not be read")]):
            with self.subTest(given=str(given)[:60]):
                self.review(report(ENTRY))
                self.assertEqual(self.fake.open_branches(), [pairing.BRANCH])
                self.assertEqual(self.review(given)[0], 1)
                self.assertEqual(self.fake.open_branches(), [])

    def test_a_program_that_does_something_else_is_not_believed(self):
        def second(document):
            document["approvals"].append({**ENTRY, "name": "second", "publicKey": "s" * 43, "approvedBy": self.by})

        def another_person(document):
            document["approvals"][0]["approvedBy"] = self.by + "x"
        for run in (self.program(second), self.program(another_person), self.program(lambda d: d.update(note=1)),
                    self.program(lambda d: d["approvals"].clear()), self.program(refuse="entry"),
                    lambda command, **_: subprocess.CompletedProcess(command, 125, "", "no basic auth credentials"),
                    mock.Mock(side_effect=FileNotFoundError())):
            self.assertEqual(self.review(report(ENTRY), run)[0], 1)
            self.assertEqual(self.fake.open_branches(), [])

    def test_an_approval_that_does_not_fit_the_rest_is_not_proposed(self):
        self.left = ["two sites are one too many"]
        code, said = self.review(report(ENTRY))
        self.assertEqual((code, self.fake.open_branches()), (1, []))
        self.assertIn("one too many", said)

    def test_the_policy_for_a_new_key_comes_with_the_key_or_nothing_is_proposed(self):
        """Main's policy is for the key before, and the proposal brings the one for the new key. One that is not for it is no second half."""
        self.late, self.fits = ["policy-request.json is not for the site"], False
        code, said = self.review(report(ENTRY))
        self.assertEqual((code, self.fake.open_branches()), (1, []))
        self.assertIn("policy-request.json is not for the site", said)
        self.fits = True
        code, said = self.review(report(ENTRY))
        self.assertEqual((code, self.fake.open_branches()), (0, [pairing.BRANCH]), said)
        self.git("fetch", "-q", "origin", pairing.BRANCH)
        self.git("merge", "-q", "FETCH_HEAD")
        self.commit()
        self.assertIn("in the file already", self.review(report(ENTRY))[1])
        self.assertEqual(self.fake.open_branches(), [])

    def test_off_means_that_nothing_is_read(self):
        self.edit(pairing.SWITCH, ("  suspend: false\n", "  suspend: true\n"))
        self.assertEqual(self.review([AssertionError("it read the report")]), (0, "relay_agent_pairing: pairing by a commit is off: nothing was "
                                                                                  "read and nothing is proposed\n"))
        self.assertEqual((self.fake.calls, self.ran), ([], []))

    def test_a_dry_run_opens_nothing(self):
        code, said = self.review(report(ENTRY), None, "--dry-run")
        self.assertEqual((code, self.fake.calls, self.ran), (0, [], []))
        self.assertIn("would open relay-agent/site-approval", said)


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class Check(Clone):
    def check(self, *args, run=None, **overlay):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = pairing.main(["check", *args], root=self.root, run=self.with_the_overlay(run or self.program(), **overlay))
        return code, out.getvalue() + err.getvalue()

    def test_a_component_after_ours_cannot_give_the_hub_something_else(self):
        """No file of the owner's list changes then, and the reviewed file is still right."""
        def reader(hub):
            return next(c for c in hub["spec"]["template"]["spec"]["containers"] if c["name"] == "relay")

        def another_volume(config, hub, filled):
            for volume in hub["spec"]["template"]["spec"]["volumes"]:
                if volume["name"] == "vm-site-approvals":
                    volume["secret"]["secretName"] = "another"

        def maker(filled):
            return next(d for d in filled if d["kind"] == "ExternalSecret")

        def second(kind, name, **spec):
            return {"kind": kind, "metadata": {"name": name, "namespace": "relay"}, **spec}
        for what, change, words in (
                ("another text", lambda config, hub, filled: config["data"].update({"approvals.json": '{"version": 1, "approvals": [1]}'}), "changes the ConfigMap"),
                ("a second file", lambda config, hub, filled: config["data"].update(x="y"), "changes the ConfigMap"),
                ("a binary one", lambda config, hub, filled: config.update(binaryData={"approvals.json": "e30="}), "changes the ConfigMap"),
                ("no such object", lambda config, hub, filled: config["metadata"].update(name="another"), "makes 0 ConfigMap"),
                ("another ConfigMap filled in", lambda config, hub, filled: maker(filled)["spec"]["target"]["template"]["templateFrom"][0]["configMap"].update(
                    name="another"), "changes the ExternalSecret"),
                ("another approver", lambda config, hub, filled: filled[-1]["stringData"].update({pairing.SUBJECT_KEY: "ENC[another]"}), "changes the Secret"),
                ("another account", lambda config, hub, filled: next(d for d in filled if d["kind"] == "RoleBinding")["subjects"][0].update(
                    name="another"), "changes the RoleBinding"),
                ("nobody who fills it", lambda config, hub, filled: filled.remove(maker(filled)), "makes 0 ExternalSecret"),
                ("the Secret itself", lambda config, hub, filled: filled.append(second("Secret", "relay-vm-site-approvals")), "a second time: Secret relay"),
                ("a second one who fills it", lambda config, hub, filled: filled.append(second(
                    "ExternalSecret", "x", spec={"target": {"name": "relay-vm-site-approvals"}})), "a second time: ExternalSecret x"),
                ("another volume", another_volume, "changes the Deployment"),
                ("another path", lambda config, hub, filled: reader(hub)["env"].append(
                    {"name": "RELAY_VM_SITE_APPROVALS_FILE", "value": "/x"}), "changes the Deployment"),
                ("a mount on top", lambda config, hub, filled: reader(hub)["volumeMounts"].append(
                    {"name": "x", "mountPath": "/etc/relay/vm-site-approvals/approvals.json", "subPath": "x"}), "changes the Deployment"),
                ("another image", lambda config, hub, filled: reader(hub).update(image="x"), "changes the Deployment")):
            with self.subTest(what):
                code, said = self.check("--with-the-hub", change=change)
                self.assertEqual((code, self.ran), (1, []), "the hub's reader is not asked about a file it would not get")
                self.assertIn(words, said)
        self.assertIn("gets this file from the tree that Flux builds", self.check("--with-the-hub")[1])

    def test_an_overlay_that_does_not_build_is_no_answer(self):
        for run in (lambda command, **_: subprocess.CompletedProcess(command, 1, "", "no such file"),
                    lambda command, **_: subprocess.CompletedProcess(command, 0, "", ""), mock.Mock(side_effect=FileNotFoundError())):
            with self.assertRaisesRegex(pairing.Problem, "built|build"):
                pairing.check_as_built(self.root, run)

    @unittest.skipUnless(KUSTOMIZE, NO_KUSTOMIZE)
    def test_with_the_real_kustomize_a_later_component_that_patches_the_file_is_seen(self):
        """And a patch in the kustomization above the hub's: that one is what Flux builds."""
        for name in ("apps/apps", "components"):
            shutil.copytree(ROOT / "kubernetes" / name, self.root / "kubernetes" / name, dirs_exist_ok=True)
        self.turn_on()

        def run(command, **options):  # with the image the tool's own command
            return subprocess.run(command if KUSTOMIZE == ["docker"] else [*KUSTOMIZE, str(self.root / command[-1])], **options)
        pairing.check_as_built(self.root, run)
        patch = ("patches:\n- patch: |\n    apiVersion: v1\n    kind: ConfigMap\n    metadata: {name: relay-vm-site-approvals, namespace: relay}\n"
                 "    data: {approvals.json: '{}'}\n")
        above = self.root / pairing.HUB_BUILT / "kustomization.yaml"
        before = above.read_bytes()
        self.assertNotIn(b"\npatches:", before)
        above.write_bytes(before.rstrip(b"\n") + b"\n" + patch.encode())
        self.assertEqual(pairing.problems(self.root), [], "the files alone do not show it")
        with self.assertRaisesRegex(pairing.Problem, "changes the ConfigMap"):
            pairing.check_as_built(self.root, run)
        above.write_bytes(before)
        later = self.root / "kubernetes/components/later"
        later.mkdir()
        (later / "kustomization.yaml").write_text("apiVersion: kustomize.config.k8s.io/v1alpha1\nkind: Component\n" + patch, encoding="utf-8")
        self.edit(pairing.HUB_OVERLAY, ("- ../../../components/relay-vm-site-approvals\n",
                                        "- ../../../components/relay-vm-site-approvals\n- ../../../components/later\n"))
        self.assertEqual(pairing.problems(self.root), [], "the files alone do not show it")
        with self.assertRaisesRegex(pairing.Problem, "changes the ConfigMap"):
            pairing.check_as_built(self.root, run)

    def test_every_subject_that_is_taken_reads_back_as_itself(self):
        """External Secrets writes it into the file as it is, so a quote or a backslash would make another text of it, or none."""
        template = json.dumps({"version": 1, "approvals": [{**ENTRY, "approvedBy": BY}]})
        self.assertIn(pairing.STAND_IN, template)
        taken = [chr(code) for code in range(0x20, 0x7f) if pairing.SUBJECT.fullmatch(chr(code))]
        self.assertEqual([chr(code) for code in range(0x20, 0x7f) if chr(code) not in taken], [" ", '"', "\\", "|"])
        for subject in (*taken, "".join(taken)):
            row, = json.loads(template.replace(pairing.STAND_IN, subject))["approvals"]
            self.assertEqual(row["approvedBy"].rpartition("|")[2], subject)

    def test_the_hubs_program_does_not_outlive_its_time(self):
        ran = []

        def run(command, **more):
            ran.append((command, more["timeout"]))
            if command[1] == "run":
                raise subprocess.TimeoutExpired(command, more["timeout"])
        with self.assertRaisesRegex(pairing.Problem, "did not run: TimeoutExpired"):
            pairing.run_program(self.root, self.root, "check", "/work/approvals.json", run=run)
        (started, limit), (removed, _) = ran
        self.assertEqual((limit, removed), (600, ["docker", "rm", "--force", started[started.index("--name") + 1]]))

    def test_the_hubs_own_reader_is_asked_when_it_is_on(self):
        self.assertEqual((self.check()[0], self.ran), (0, []), "offline without the option")
        self.assertEqual(self.check("--with-the-hub")[0], 0)
        self.assertEqual([command[-3:-1] for command in self.ran], [["check", "/work/approvals.json"]])
        self.assertEqual(self.check("--with-the-hub", run=self.program(refuse="approvals_file"))[0], 1)

    def test_on_needs_an_approver_and_the_hubs_overlay(self):
        for rel, change, words in (
                (pairing.KUSTOMIZATION, ("resources: [approver.yaml, approver.sops.yaml]", "resources: [approver.yaml]"), "together, or none"),
                (pairing.HUB_OVERLAY, ("- ../../../components/relay-vm-site-approvals\n", ""), "does not include"),
                (pairing.SWITCH, ("suspend: false", "suspend: maybe"), "neither true nor false")):
            with self.subTest(words=words):
                before = (self.root / rel).read_bytes()
                self.edit(rel, change)
                code, said = self.check()
                self.assertEqual(code, 1)
                self.assertIn(words, said)
                (self.root / rel).write_bytes(before)
        self.assertEqual(self.check()[0], 0)

    def test_a_file_the_hub_could_not_use_or_nobody_approved(self):
        good = {**ENTRY, "approvedBy": self.by}
        self.approvals(good)
        self.assertEqual(self.check(), (0, "relay_agent_pairing: OK (the hub's own reader was not asked)\n"))
        for what, rows in (("the key twice", (good, {**good, "name": "b"})), ("the name twice", (good, {**good, "publicKey": "b" * 43})),
                           ("nobody", (ENTRY,)), ("a subject written out", ({**good, "approvedBy": self.by.replace(pairing.STAND_IN, SUBJECT)},)),
                           ("another issuer", ({**good, "approvedBy": "https://id.example.com|" + SUBJECT},)),
                           ("another member", ({**good, "note": "x"},)), ("no entry", ("x",))):
            with self.subTest(what=what):
                self.approvals(*rows)
                self.assertEqual(self.check()[0], 1)
        for text in ("", "{}", '{"version": 2, "approvals": []}', '{"version": 1, "approvals": [], "approvals": []}'):
            (self.root / pairing.APPROVALS).write_text(text, encoding="utf-8")
            self.assertEqual(self.check()[0], 1, text)
        # An entry while nobody is named, on or off.
        self.approvals(good)
        self.no_approver()
        self.edit(pairing.SWITCH, ("suspend: false", "suspend: true"))
        self.assertIn("nobody is named who may", self.check()[1])

    def no_approver(self):
        (self.root / pairing.APPROVER).unlink()
        self.edit(pairing.KUSTOMIZATION, ("\nresources: [approver.yaml, approver.sops.yaml]\n", "\nresources: []\n"))

    def test_the_approver_is_named_encrypted_or_not_at_all(self):
        for over in ({"stringData": {pairing.SUBJECT_KEY: SUBJECT}}, {"sops": {}}, {"kind": "ConfigMap"}, {"stringData": {}}, {"data": {}, "metadata": {}}):
            self.approver(**over)
            code, said = self.check()
            self.assertEqual(code, 1)
            self.assertIn("not the encrypted Secret", said)
            self.assertNotIn(SUBJECT, said)
        self.no_approver()
        self.assertIn("there is no approver", self.check()[1])

    def test_the_owners_one_command(self):
        """It reads the subject from the terminal and never from the command line, and writes it encrypted."""
        def sops(command, **_):
            text = pathlib.Path(command[-1]).read_text(encoding="utf-8")
            self.assertNotIn(SUBJECT, " ".join(command))
            self.assertEqual(yaml.safe_load(text)["stringData"], {pairing.SUBJECT_KEY: SUBJECT})
            self.assertEqual(command[command.index("--filename-override") + 1], pairing.APPROVER)
            return subprocess.CompletedProcess(command, 0, yaml.safe_dump(ENCRYPTED), "")
        self.no_approver()
        for asked, run, fine in ((f" {SUBJECT}\n", sops, True), ("https://id.example.com|" + SUBJECT, sops, False), ("", sops, False),
                                 (SUBJECT, lambda command, **_: subprocess.CompletedProcess(command, 1, "", SUBJECT), False),
                                 (SUBJECT, lambda command, **_: subprocess.CompletedProcess(command, 0, pathlib.Path(command[-1]).read_text(), ""), False),
                                 (SUBJECT, mock.Mock(side_effect=FileNotFoundError()), False)):
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                code = pairing.main(["approver"], root=self.root, run=run, ask=lambda _: asked)
            self.assertEqual(code == 0, fine, err.getvalue())
            self.assertNotIn(SUBJECT, out.getvalue() + err.getvalue())
        self.assertEqual(self.check()[0], 0)
        self.assertEqual(yaml.safe_load((self.root / pairing.KUSTOMIZATION).read_text(encoding="utf-8"))["resources"], ["approver.yaml", "approver.sops.yaml"])

    def test_what_is_not_encrypted_gets_into_no_file_not_even_for_a_moment(self):
        self.no_approver()
        plain = {**ENCRYPTED, "stringData": {pairing.SUBJECT_KEY: "in another form"}}
        for said in ("", "a: [", yaml.safe_dump(plain), yaml.safe_dump({k: v for k, v in ENCRYPTED.items() if k != "sops"}), yaml.safe_dump(ENCRYPTED) + f"# {SUBJECT}\n"):
            with self.subTest(said=said), mock.patch.object(pathlib.Path, "write_bytes") as wrote:
                with self.assertRaisesRegex(pairing.Problem, "^sops did not encrypt the subject. Nothing was written$"):
                    pairing.name_approver(self.root, SUBJECT, lambda command, **_: subprocess.CompletedProcess(command, 0, said, ""))
                self.assertEqual(wrote.call_count, 0)
        self.assertFalse((self.root / pairing.APPROVER).exists())

    @unittest.skipUnless(shutil.which("sops"), "sops is not installed")
    def test_the_real_sops_encrypts_it_for_the_cluster(self):
        (self.root / ".sops.yaml").write_bytes((ROOT / ".sops.yaml").read_bytes())
        self.no_approver()
        pairing.name_approver(self.root, SUBJECT)
        text = (self.root / pairing.APPROVER).read_text(encoding="utf-8")
        self.assertNotIn(SUBJECT, text)
        self.assertEqual(self.check()[0], 0)


if __name__ == "__main__":
    unittest.main()
