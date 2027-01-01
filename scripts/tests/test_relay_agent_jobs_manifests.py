"""The manifests of the Relay agent VM Jobs, kubernetes/apps/relay-agent-jobs (relay#1051).

    python3 -m unittest scripts.tests.test_relay_agent_jobs_manifests -v

Reads the files as YAML and as text, and the committed settings through the driver's own loader. No cluster, no
Proxmox, no network. Where a `kubectl` or `kustomize` command is installed the tree is also rendered (offline:
`kustomize build` talks to nothing); without one that single class is skipped, and .gitea/workflows/manifests.yaml runs it.
"""
import copy
import inspect
import ipaddress
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "kubernetes/apps/relay-agent-jobs"), str(pathlib.Path(__file__).parent)]
import relay_agent_site as site_generator  # noqa: E402
import relay_agent_vm_job as job  # noqa: E402
import relay_guest_release  # noqa: E402
from test_relay_agent_release_manifests import KUSTOMIZE, NO_KUSTOMIZE, kustomized, scratch  # noqa: E402

TREE = ROOT / "kubernetes/apps/relay-agent-jobs"
FLUX = ROOT / "kubernetes/apps/clusters/ai/relay-agent-jobs.yaml"
APPLIER_SITE = ROOT / "kubernetes/apps/relay-agent-iac/site/site-values.yaml"
IDENTITY = ROOT / "kubernetes/infra/relay-agent-identity/identity.yaml"
NAMESPACE = "relay-agent-vm"
GATE_NAMESPACE = "relay-agent-gate"
YAML_FILES = sorted(TREE.glob("*.yaml"))
PROGRAMS = ["pve-403-proof.sh", "relay_agent_host_heat.py", "relay_agent_vm_job.py"]
GATE_PLACEHOLDER = "registry.invalid/relay-vm-provider-cli:unset"
IPV4 = re.compile(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])")
IPV6 = re.compile(r"(?<![0-9A-Za-z:])(?:[0-9A-Fa-f]{1,4}:){2,7}[0-9A-Fa-f]{0,4}(?![0-9A-Za-z])")


def documents(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d is not None]


ALL = [(path.name, document) for path in YAML_FILES if path.name != "kustomization.yaml"
       for document in documents(path)]


def of_kind(kind):
    return [d for _, d in ALL if d.get("kind") == kind]


def named(kind, name):
    found = [d for d in of_kind(kind) if d["metadata"]["name"] == name]
    assert len(found) == 1, (kind, name, len(found))
    return found[0]


def pods():
    """(name, pod spec, pod labels, the object) of every Job and CronJob."""
    out = []
    for document in of_kind("Job"):
        template = document["spec"]["template"]
        out.append((document["metadata"]["name"], template["spec"], template["metadata"]["labels"], document))
    for document in of_kind("CronJob"):
        template = document["spec"]["jobTemplate"]["spec"]["template"]
        out.append((document["metadata"]["name"], template["spec"], template["metadata"]["labels"], document))
    return out


PROBE, BUILD, GATE, NOTICE = ("relay-agent-vm-parity-probe", "relay-agent-vm-image-build", "relay-agent-vm-gate-r1-unset",
                              "relay-agent-change-notice")
SITE = named("ConfigMap", "relay-agent-jobs-site")["data"]
CONFIG = named("ConfigMap", "relay-agent-jobs-config")["data"]
GATE_CONFIG = named("ConfigMap", "relay-agent-gate-config")["data"]
JOBS = json.loads(CONFIG["jobs.json"])
KUSTOMIZATION = yaml.safe_load((TREE / "kustomization.yaml").read_text(encoding="utf-8"))


class Files(unittest.TestCase):
    def test_every_file_parses_and_is_listed(self):
        self.assertEqual(sorted(KUSTOMIZATION["resources"]),
                         sorted(p.name for p in YAML_FILES if p.name != "kustomization.yaml"))
        for path in YAML_FILES + [FLUX]:
            with self.subTest(path.name):
                self.assertTrue(documents(path))
                self.assertNotIn(b"\r\n", path.read_bytes())
                self.assertNotIn(b"\t", path.read_bytes())

    def test_the_jobs_this_work_item_names_are_there(self):
        self.assertEqual([d["metadata"]["name"] for d in of_kind("Job")], [GATE])
        self.assertEqual(sorted(d["metadata"]["name"] for d in of_kind("CronJob")), [NOTICE, BUILD, PROBE])

    def test_everything_but_the_gate_is_in_the_appliers_vm_namespace(self):
        for name, document in ALL:
            kind, meta = document["kind"], document["metadata"]
            if meta["name"] == "relay-agent-jobs-site" or kind == "Namespace":
                continue
            with self.subTest(kind=kind, name=meta["name"], namespace=meta["namespace"]):
                self.assertEqual(meta["labels"]["app.kubernetes.io/part-of"], "relay-agent-jobs")
                if meta["name"] == "relay-agent-change-notice" and kind in ("Role", "RoleBinding") \
                        and meta["namespace"] == "relay-agent-sdn":
                    continue
                # What the gate reads of the other namespace is granted there; the rest of the gate is in its own.
                gates = "gate" in meta["name"] or name == "gate-namespace.yaml" or kind in ("SecretStore", "ExternalSecret")
                own = {GATE_NAMESPACE, NAMESPACE} if kind in ("Role", "RoleBinding") else {GATE_NAMESPACE}
                self.assertIn(meta["namespace"], own if gates else {NAMESPACE})

    def test_no_secret_object_is_made_here(self):
        self.assertEqual(of_kind("Secret"), [])

    def test_the_flux_kustomization(self):
        (flux,) = documents(FLUX)
        spec = flux["spec"]
        self.assertEqual((flux["kind"], flux["metadata"]["name"], flux["metadata"]["namespace"]),
                         ("Kustomization", "relay-agent-jobs", "flux-system"))
        self.assertEqual(spec["dependsOn"], [{"name": "relay-agent-iac"}, {"name": "relay-agent-release"}])
        self.assertIs(spec["wait"], False)
        self.assertIs(spec["prune"], True)
        self.assertEqual(spec["path"], "./kubernetes/apps/relay-agent-jobs")
        self.assertEqual(spec["sourceRef"], {"kind": "GitRepository", "name": "relay-agent-verified"})
        self.assertNotIn("postBuild", spec)
        self.assertNotIn("decryption", spec, "nothing in this tree is a secret")


class GateNamespace(unittest.TestCase):
    """The provider's TEST token has rights in the agent pool, which the applier's has not. A module runner may read every
    Secret of its namespace, so this one is where no runner is."""

    def test_the_test_token_is_in_the_gates_namespace_and_nowhere_else(self):
        (external,), (store,) = of_kind("ExternalSecret"), of_kind("SecretStore")
        self.assertEqual({external["metadata"]["namespace"], store["metadata"]["namespace"]}, {GATE_NAMESPACE})
        account = store["spec"]["provider"]["vault"]["auth"]["kubernetes"]["serviceAccountRef"]["name"]
        self.assertEqual(named("ServiceAccount", account)["metadata"]["namespace"], GATE_NAMESPACE)
        gate = named("Job", GATE)
        self.assertEqual(gate["metadata"]["namespace"], GATE_NAMESPACE)
        secrets = [v["secret"]["secretName"] for v in gate["spec"]["template"]["spec"]["volumes"] if "secret" in v]
        self.assertEqual(secrets, [external["spec"]["target"]["name"]], "the applier's token is not in the gate's pod")
        for name, spec, _, document in pods():
            if name != GATE:
                self.assertEqual(document["metadata"]["namespace"], NAMESPACE)
                self.assertNotIn(external["spec"]["target"]["name"], json.dumps(spec))

    def test_openbao_gives_it_to_that_namespace_only(self):
        script = (ROOT / "kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml").read_text(encoding="utf-8")
        role = of_kind("SecretStore")[0]["spec"]["provider"]["vault"]["auth"]["kubernetes"]["role"]
        self.assertEqual(re.findall(rf"(?m)^    write_role {role} (\S+) (\S+)$", script), [("relay-agent-gate-eso", GATE_NAMESPACE)])

    def test_no_runner_and_nothing_of_the_applier_reaches_into_it(self):
        applier = ROOT / "kubernetes/apps/relay-agent-iac"
        for path in sorted(applier.rglob("*.yaml")):
            for document in documents(path):
                with self.subTest(path.name, name=(document.get("metadata") or {}).get("name")):
                    self.assertNotEqual((document.get("metadata") or {}).get("namespace"), GATE_NAMESPACE)
                    if document.get("kind") in ("RoleBinding", "ClusterRoleBinding", "ValidatingAdmissionPolicyBinding"):
                        self.assertNotIn(GATE_NAMESPACE, json.dumps(document))
        bound = [b for b in of_kind("RoleBinding") if b["metadata"]["namespace"] == GATE_NAMESPACE]
        self.assertEqual([b["subjects"] for b in bound], [
            [{"kind": "ServiceAccount", "name": "relay-agent-gate-r1", "namespace": GATE_NAMESPACE}]])

    def test_the_namespace_is_restricted_and_closed_by_default(self):
        (namespace,) = of_kind("Namespace")
        self.assertEqual(namespace["metadata"]["name"], GATE_NAMESPACE)
        self.assertEqual(namespace["metadata"]["labels"]["pod-security.kubernetes.io/enforce"], "restricted")
        deny = named("NetworkPolicy", "default-deny")
        self.assertEqual((deny["metadata"]["namespace"], deny["spec"]),
                         (GATE_NAMESPACE, {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}))
        ca = (ROOT / "ansible/roles/openbao_agent/files/ailab-root-ca.crt").read_text(encoding="utf-8")
        reference = of_kind("SecretStore")[0]["spec"]["provider"]["vault"]["caProvider"]
        self.assertEqual(named("ConfigMap", reference["name"])["data"][reference["key"]].split(), ca.split())

    def test_its_pod_reaches_what_the_other_jobs_of_a_vm_reach(self):
        for kind in ("NetworkPolicy", "CiliumNetworkPolicy"):
            ours, theirs = named(kind, "relay-agent-gate-proxmox"), named(kind, "relay-agent-jobs-proxmox")
            self.assertEqual((ours["metadata"]["namespace"], ours["spec"]), (GATE_NAMESPACE, theirs["spec"]))


class NoLiteralAddressOrVmid(unittest.TestCase):
    def test_no_address_in_any_manifest(self):
        for path in YAML_FILES + [FLUX]:
            text = path.read_text(encoding="utf-8")
            if path.name == "probe-config.yaml":
                # The one generated address: the applier's own CIDR, from the inventory (Unset holds that they agree).
                text = re.sub(r'(?m)^  pve_api_cidr: ".*"$', "", text)
                # The rules of the host's table that must count what the probe tries, by the text they have in it.
                text, count = re.subn(r'(?m)^        "counted": \[.*\],$', "", text)
                self.assertEqual(count, 1)
                # And what the test VM must not reach, which class NetworkRows holds against the estate's own files.
                text, count = re.subn(r"(?ms)^  # The probe's configuration for the network rows.*?^    }\n", "", text)
                self.assertEqual(count, 1)
                # And relay's CLI configuration, which is generated (scripts/tests/test_relay_agent_site.py).
                text, count = re.subn(r"(?ms)^  cli\.json: \|\n.*?^    }\n", "", text)
                self.assertEqual(count, 1)
            with self.subTest(path.name):
                self.assertEqual(IPV4.findall(text), [])
                self.assertEqual(IPV6.findall(text), [])
                self.assertNotIn("0.0.0.0", text)

    def test_no_vmid_in_any_manifest(self):
        def walk(value, path=""):
            if isinstance(value, dict):
                for key, item in value.items():
                    yield from walk(item, f"{path}.{key}")
            elif isinstance(value, list):
                for index, item in enumerate(value):
                    yield from walk(item, f"{path}[{index}]")
            else:
                yield path, value

        for path, value in walk(JOBS):
            with self.subTest(path):
                if path.endswith(".FOREIGN_VMID"):  # generated: a VM of the reviewers' module (relay_agent_site.py)
                    self.assertEqual(value, site_generator.foreign_guest(ROOT, documents(IDENTITY)[0]["node"])["FOREIGN_VMID"])
                elif re.search(r"vmid", path, re.I):
                    self.assertIsNone(value, "a VMID is the owner's decision: null here, or read at run time")
        for name, spec, _, _ in pods():
            for container in spec["initContainers"] + spec["containers"]:
                words = list(container.get("command", [])) + list(container.get("args", []))
                words += [str(e.get("value", "")) for e in container.get("env", [])]
                for word in words:
                    with self.subTest(job=name, container=container["name"]):
                        self.assertIsNone(re.search(r"(?<![0-9a-zA-Z.])[1-9][0-9]{2,8}(?![0-9a-zA-Z.])", word), word)

    def test_the_site_values_the_applier_owns_are_not_copied(self):
        for key in ("origin", "pve_endpoint", "node", "node_name", "pool", "build_pool_id", "template_vmid",
                    "test_vm_id", "image_sha256", "source_commit", "seed_version", "apt_snapshot", "vmids"):
            self.assertNotIn(key, JOBS.get("proxmox", {}))
            self.assertNotIn(key, JOBS["build"])
            self.assertNotIn(key, JOBS["probe"])
        self.assertEqual(JOBS["proxmox"], {"ca_file": "/config/pve-ca.crt"})
        self.assertEqual(JOBS["terraform"], {
            "template": {"namespace": NAMESPACE, "name": "relay-agent-template"},
            "pool": {"namespace": NAMESPACE, "name": "relay-agent-pool"}})


class Pods(unittest.TestCase):
    def test_every_pod_is_non_root_with_a_read_only_root_and_no_host_access(self):
        for name, spec, _, _ in pods():
            with self.subTest(name):
                context = spec["securityContext"]
                self.assertIs(context["runAsNonRoot"], True)
                self.assertGreater(context["runAsUser"], 0)
                self.assertEqual(context["seccompProfile"], {"type": "RuntimeDefault"})
                self.assertIs(spec.get("hostNetwork", False), False)
                for key in ("hostPID", "hostIPC", "shareProcessNamespace"):
                    self.assertNotIn(key, spec)
                self.assertEqual(spec["restartPolicy"], "Never")
                self.assertIs(spec["enableServiceLinks"], False)
                self.assertFalse(any("hostPath" in volume for volume in spec["volumes"]))
                for container in spec["initContainers"] + spec["containers"]:
                    with self.subTest(container=container["name"]):
                        own = container["securityContext"]
                        self.assertIs(own["readOnlyRootFilesystem"], True)
                        self.assertIs(own["allowPrivilegeEscalation"], False)
                        self.assertIs(own["privileged"], False)
                        self.assertEqual(own["capabilities"], {"drop": ["ALL"]})
                        self.assertNotIn("runAsUser", own)
                        self.assertIn("limits", container["resources"])

    def test_the_token_is_a_file_on_a_memory_volume_and_nothing_else(self):
        for name, spec, _, _ in pods():
            with self.subTest(name):
                volumes = {volume["name"]: volume for volume in spec["volumes"]}
                if name == "relay-agent-change-notice":
                    # It holds no credential: the notice is an alert, and nothing of it is a secret.
                    self.assertFalse([v for v in volumes.values() if "secret" in v or "projected" in v])
                    continue
                self.assertEqual(volumes["token"]["emptyDir"]["medium"], "Memory")
                secrets = {n for n, volume in volumes.items() if "secret" in volume}
                self.assertTrue(secrets)
                (main,) = spec["containers"]
                mounted = {mount["name"] for mount in main["volumeMounts"]}
                self.assertIn("token", mounted)
                self.assertEqual(mounted & secrets, set(), "the Secret is mounted only into the copying init container")
                for container in spec["initContainers"] + spec["containers"]:
                    self.assertNotIn("envFrom", container)
                    for entry in container.get("env", []):
                        self.assertNotIn("valueFrom", entry, "no credential reaches a process environment")
                    if container["name"] != "token":
                        self.assertEqual({m["name"] for m in container["volumeMounts"]} & secrets, set())
                token_init = [c for c in spec["initContainers"] if c["name"] == "token"][0]
                self.assertEqual({m["name"] for m in token_init["volumeMounts"]}, secrets | {"token"})

    def test_the_drivers_paths_are_the_mounted_ones(self):
        def mount_of(spec, volume):
            (main,) = spec["containers"]
            return [m["mountPath"] for m in main["volumeMounts"] if m["name"] == volume][0]

        by_name = {name: spec for name, spec, _, _ in pods()}
        build = by_name["relay-agent-vm-image-build"]
        probe, gate, notice = by_name[PROBE], by_name[GATE], by_name[NOTICE]
        for spec, section in ((build, JOBS["build"]), (probe, JOBS["probe"]), (gate, JOBS["gate"])):
            self.assertEqual(os.path.dirname(section["token_file"]), mount_of(spec, "token"))
            (copy_token,) = [c for c in spec["initContainers"] if c["name"] == "token"]
            self.assertIn(section["token_file"], "".join(copy_token["command"]).replace('/" + name', "/pve-vm"))
        self.assertEqual(os.path.dirname(JOBS["probe"]["image_digest_file"]), mount_of(probe, "image"))
        for spec, section in ((probe, JOBS["probe"]), (gate, JOBS["gate"]["network"])):
            self.assertEqual(os.path.dirname(section["probe_config_file"]), mount_of(spec, "config"))
            self.assertIn(os.path.basename(section["probe_config_file"]), CONFIG)
        self.assertEqual(os.path.dirname(JOBS["probe"]["image_relay_commit_file"]), mount_of(probe, "image"))
        self.assertEqual(os.path.dirname(JOBS["probe"]["network"]["probe_config_file"]), mount_of(probe, "config"))
        self.assertIn(os.path.basename(JOBS["probe"]["network"]["probe_config_file"]), CONFIG)
        # The pod starts before there is an image, and the kubelet brings the ConfigMap's data in later.
        (image,) = [volume for volume in probe["volumes"] if volume["name"] == "image"]
        self.assertEqual(image["configMap"]["name"], JOBS["build"]["configmap"])
        self.assertEqual(os.path.dirname(JOBS["proxmox"]["ca_file"]), mount_of(build, "config"))
        self.assertEqual(os.path.dirname(JOBS["gate"]["cli_config_file"]), mount_of(gate, "config"))
        self.assertEqual(JOBS["gate"]["proof_argv"], ["bash", mount_of(gate, "scripts") + "/pve-403-proof.sh"])
        for name, spec, _, _ in pods():
            (main,) = spec["containers"]
            self.assertEqual(main["command"][:4], ["python3", "-u", "-B", mount_of(spec, "scripts") + "/relay_agent_vm_job.py"])
            self.assertEqual(main["command"][5:], ["--config", mount_of(spec, "config") + "/jobs.json"])
        self.assertEqual([spec["containers"][0]["command"][4] for spec in (build, probe, gate, notice)],
                         ["build", "probe", "gate-r1", "notice"])

    def test_images_are_pinned_by_digest(self):
        for name, spec, _, _ in pods():
            for container in spec["initContainers"] + spec["containers"]:
                with self.subTest(job=name, container=container["name"]):
                    if container["image"] == GATE_PLACEHOLDER:
                        continue
                    self.assertRegex(container["image"], r"@sha256:[0-9a-f]{64}$")

    def test_jobs_are_verdicts_and_carry_the_force_annotation(self):
        for document in of_kind("Job"):
            with self.subTest(document["metadata"]["name"]):
                self.assertEqual(document["spec"]["backoffLimit"], 0)
                self.assertEqual(document["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/force"], "enabled")
                self.assertIn("activeDeadlineSeconds", document["spec"])
                self.assertNotIn("ttlSecondsAfterFinished", document["spec"], "Flux makes a declared Job again, and so runs it again")
        for cron in of_kind("CronJob"):
            with self.subTest(cron["metadata"]["name"]):
                # One run at a time drives a VM: the lease says so (Watch), and `Forbid` would let a run whose node died
                # block every later one. The notice drives none.
                self.assertEqual(cron["spec"]["concurrencyPolicy"], "Forbid" if cron["metadata"]["name"] == NOTICE else "Allow")
                self.assertEqual(cron["spec"]["jobTemplate"]["spec"]["backoffLimit"], 0)
                self.assertIn("ttlSecondsAfterFinished", cron["spec"]["jobTemplate"]["spec"])
                self.assertLessEqual(cron["spec"]["failedJobsHistoryLimit"], 3)

    def test_a_job_waits_longer_than_the_driver_does(self):
        # The end of a run is never the pod's deadline: the build's own time, the making of the template (finish_build),
        # and a stop that is tried for as long as the driver tries it.
        stop = job.STOP_ROUNDS * JOBS["heat"]["poll_seconds"] + 2 * JOBS["heat"]["power_off_seconds"]
        build, probe = (named("CronJob", name)["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"] for name in (BUILD, PROBE))
        self.assertGreater(build, JOBS["build"]["wait_vm_seconds"] + JOBS["build"]["deadline_seconds"] + 900 + stop)
        # The probe: the host's guards before the start, until the network rows answered, the second reading, the tools, the drill.
        self.assertGreater(probe, 2 * JOBS["probe"]["wait_vm_seconds"] + JOBS["probe"]["deadline_seconds"] + 2 * JOBS["outer"]["read_seconds"]
                           + JOBS["probe"]["tools_seconds"] + JOBS["outer"]["drill_wait_seconds"] + stop)
        # The gate: the wait for R0, the one for a host that is cool enough for its first VM and whose guards hold, the run's
        # own time, a sweep before and after, the wait for the host's count of the disks that are left.
        gate = JOBS["gate"]
        self.assertGreater(named("Job", GATE)["spec"]["activeDeadlineSeconds"],
                           gate["r0_wait_seconds"] + gate["wait_start_seconds"] + JOBS["outer"]["read_seconds"] + gate["run_seconds"]
                           + 2 * gate["sweep_seconds"] + gate["volumes_wait_seconds"] + stop)
        # That count is made by the pull of the host, by its timer: the longest time to the next one, and the reading of it.
        pull = yaml.safe_load((ROOT / "ansible/roles/relay_agent_host_pull/defaults/main.yml").read_text(encoding="utf-8"))
        timer = (ROOT / "ansible/roles/relay_agent_host_pull/templates/relay-agent-host-pull.timer.j2").read_text(encoding="utf-8")
        self.assertIn("OnUnitInactiveSec={{ relay_agent_host_pull_interval_s }}s", timer)
        self.assertGreaterEqual(gate["volumes_wait_seconds"], pull["relay_agent_host_pull_interval_s"]
                                + pull["relay_agent_host_pull_random_delay_s"] + 120)
        # And a pod that is ended has the time to power its VM off, first cleanly and then hard.
        for name in (PROBE, GATE):
            spec = {n: spec for n, spec, _, _ in pods()}[name]
            self.assertGreaterEqual(spec["terminationGracePeriodSeconds"], JOBS["heat"]["power_off_seconds"] + 60)
        # The gate's VMs are removed too, and then its verdict is written (`kubectl`, two minutes at most).
        self.assertGreaterEqual(spec["terminationGracePeriodSeconds"], gate["sweep_seconds"] + 120 + 60)

    def test_the_gates_vms_live_long_enough_for_their_steps_at_their_slowest(self):
        """relay: deploy/vm-provider-cli/README.md, "How long it takes". A VM's time begins when it is asked for, so what is
        left over is for its clone. The order of the steps is held in test_relay_agent_vm_job, class Gate."""
        gate = JOBS["gate"]
        wait = gate["guest_wait_seconds"]
        # The first VM has to be running for the second time before its deadline, else the host stops it in the middle of a step:
        # a guest that ignores the shutdown, because it still boots, and two and a half minutes for the clone, the 403 proof,
        # the two starts and the CLI's own.
        forced_stop = 120  # relay: `shutdownTimeoutSeconds` of the backend, which cli.json leaves as it is
        self.assertNotIn("shutdownTimeoutSeconds", json.loads(GATE_CONFIG["cli.json"])["proxmox"])
        self.assertGreaterEqual(gate["deadline_seconds"], forced_stop + 150)
        # The second: its boot, the rows between two readings, then the reboot, which the CLI begins only while two waits for the
        # guest, its watch and a minute are left.
        rows = 2 * JOBS["outer"]["read_seconds"] + gate["network"]["deadline_seconds"]
        reboot = 2 * wait + job.SHORT_WATCH_SECONDS + 60
        self.assertGreaterEqual(gate["vm_deadline_seconds"] - wait - rows - reboot, 600, "ten minutes for a clone")
        # The run: the first VM to the end of its deadline step, the second until it went off. What is left is for the disk step
        # with its two clones and two boots, which takes the watch over the second VM with it.
        first = gate["deadline_seconds"] + gate["deadline_grace_seconds"]
        self.assertGreaterEqual(gate["run_seconds"] - first - wait - rows - job.SHORT_WATCH_SECONDS, 2 * wait + 120)
        self.assertGreater(2 * wait + 120, job.REBOOT_WATCH_SECONDS)
        self.assertIn("30 minutes", (TREE / "r1-gate-job.yaml").read_text(encoding="utf-8"))
        self.assertRegex((ROOT / "docs/runbooks/relay-agent-automation.md").read_text(encoding="utf-8"),
                         r"A VM of the gate has no next run[^.]*\s30 minutes")
        self.assertEqual(gate["vm_deadline_seconds"], 30 * 60, "how long a VM of the gate can run unwatched: change the texts too")

    def test_the_times_that_the_job_passes_keep_the_minutes_of_the_plan(self):
        """relay: docs/plans/2026-12-25-vm-provider/releases.md, "Run 1: host, network and provider". The minutes are its table's.
        The CLI's own values are others: an hour for a VM of `create`, three minutes of watch after a reboot. So the Job passes
        each time itself, and that it does is held in test_relay_agent_vm_job, class Gate."""
        gate, minute = JOBS["gate"], 60
        host = yaml.safe_load((ROOT / "ansible/roles/relay_agent_vm_deadline_stop/defaults/main.yml").read_text(encoding="utf-8"))
        grace, timer = host["relay_agent_vm_deadline_stop_grace_s"], host["relay_agent_vm_deadline_stop_interval_s"]
        self.assertEqual((grace, timer), (2 * minute, 1 * minute), "`deadline, 2 min of grace, at most 1 min of timer`")
        # VM A is made between minute 15 and 17, and its time begins there. It runs for the second time from minute 21.5 on, and
        # the host has stopped it by minute 26.
        self.assertGreaterEqual(15 * minute + gate["deadline_seconds"] + grace, 21.5 * minute, "stopped before its second start is over")
        self.assertLessEqual(17 * minute + gate["deadline_seconds"] + grace + timer, 26 * minute, "stopped too late")
        # The Job waits for that stop for at least as long as the host may take.
        self.assertGreaterEqual(gate["deadline_grace_seconds"], grace + timer)
        # VM B reads as stopped within one minute (29 to 30), and stays off for three while the disk step runs (30 to 38).
        self.assertLess(job.SHORT_WATCH_SECONDS, 1 * minute)
        self.assertEqual(job.REBOOT_WATCH_SECONDS, 3 * minute)
        # Part B begins at minute 14 and takes until 40. The hard end of the run is minute 45.
        self.assertGreaterEqual(14 * minute + gate["run_seconds"], 40 * minute)
        self.assertLessEqual(14 * minute + gate["run_seconds"], 45 * minute)

    def test_the_word_of_a_run_that_is_still_on_is_where_its_verdict_is_read(self):
        """The record says `passed: "false"` before the first step. Whoever reads it then has to know that this is no verdict."""
        program = (TREE / "relay_agent_vm_job.py").read_text(encoding="utf-8")
        (word,) = re.findall(r'record\(False, ended_by="(\w+)"\)\n +gate\.all\(\)', program)
        page = (ROOT / "docs/runbooks/relay-agent-jobs.md").read_text(encoding="utf-8")
        head = (TREE / "r1-gate-job.yaml").read_text(encoding="utf-8").partition("\napiVersion:")[0]
        for place, text in (("the runbook", page.partition("**A run is made once.**")[2].partition("\n\n")[0]),
                            ("the Job", head.partition("\n# READ THE VERDICT")[2])):
            with self.subTest(place):
                self.assertRegex(re.sub(r"\n#?\s*", " ", text), rf"`ended_by: {word}` stands there while the run is on, .*"
                                                                r"it is a verdict only once the Job has ended\.")

    def test_the_runbook_says_how_a_run_without_its_rights_or_beside_the_test_vm_ends(self):
        """Such a run waits, with one of two words in its log. After a vain wait it goes on, and `read` ends it: neither word is an
        end. They stand where the rights are, where the steps are and where the stops are."""
        page = (ROOT / "docs/runbooks/relay-agent-jobs.md").read_text(encoding="utf-8")
        page = re.sub(r"^```.*?^```$", "", page, flags=re.M | re.S)  # a comment in a block of commands is no heading
        both = {job.TEMPLATE_NOT_GRANTED, job.OTHER_VM_SEEN}
        for title, words in (("### The rights on the template", both), ("## The R1 gate", both),
                             ("### Before a run of the gate", {job.OTHER_VM_SEEN})):
            with self.subTest(title):
                (section,) = re.findall(rf"^{re.escape(title)}$\n(.*?)(?=^#{{1,6}} |\Z)", page, re.M | re.S)
                text = " ".join(section.split())
                self.assertEqual({word for word in words if f"`{word}`" in text}, words)
                self.assertIn("fails at `read`", text)
                self.assertNotRegex(text, rf"ends with `({'|'.join(both)})`")
                for sentence in text.split(". "):
                    if "`ended_by`" in sentence:
                        self.assertNotRegex(sentence, rf"`({'|'.join(both)})`")

    def test_the_rights_that_the_gate_waits_for_are_those_that_its_token_gets(self):
        """Without this a right that the role loses, or that gets another name, would make every run wait for its hour."""
        identity = yaml.safe_load(IDENTITY.read_text(encoding="utf-8"))
        rows = [row for row in identity["acl"] if row["token"] == "provider-test" and row["path"] == "/pool/{build_pool}"]
        self.assertEqual([sorted(identity["roles"][row["role"]]) for row in rows], [sorted(job.TEMPLATE_RIGHTS)])

    def test_the_gate_waits_for_a_cooler_host_for_longer_than_one_warm_moment_counts(self):
        """The APU is judged by its mean of five minutes: a wait below that fails a run for a peak that is over."""
        self.assertGreaterEqual(JOBS["gate"]["wait_start_seconds"], job.host_heat.WINDOW_SECONDS + 60)

    def test_the_gate_waits_until_the_hosts_own_timer_must_have_stopped_the_vm(self):
        # deadline + the role's grace + one interval of the timer + one stop: less would fail a timer that works.
        role = yaml.safe_load((ROOT / "ansible/roles/relay_agent_vm_deadline_stop/defaults/main.yml").read_text(encoding="utf-8"))
        latest = sum(role[f"relay_agent_vm_deadline_stop_{name}"] for name in ("grace_s", "interval_s", "stop_timeout_s"))
        self.assertGreaterEqual(JOBS["gate"]["deadline_grace_seconds"], latest + 2 * JOBS["gate"]["poll_seconds"])
        for node in ("ai-node1", "ai-node2", "ai-node3"):
            host = yaml.safe_load((ROOT / f"ansible/host_vars/{node}.yml").read_text(encoding="utf-8"))
            self.assertEqual([key for key in host if re.search(r"deadline_stop_(grace|interval|stop_timeout)_s$", key)], [],
                             "a host's own value: compare it here too")

    def test_the_jobs_are_retried_by_their_schedule_and_by_nothing_else(self):
        """No `kubectl delete job`, no attempt counter in Git: the CronJob runs the driver again, and the driver treats
        what is not there yet, and a host that is too hot to start on, as the end of a run and not as its failure."""
        for name, section in ((BUILD, "build"), (PROBE, "probe")):
            with self.subTest(name):
                cron = named("CronJob", name)
                self.assertRegex(cron["spec"]["schedule"], r"^(\*|[0-4]-59)/5 \* \* \* \*$")
                self.assertNotIn("suspend", cron["spec"])
                self.assertNotIn("annotations", cron["metadata"], "no force annotation: nothing recreates it")
                self.assertLessEqual(JOBS[section]["wait_vm_seconds"], 60, "a run looks once, the next one looks again")
        self.assertIs(JOBS["build"]["scheduled"], True)
        self.assertLessEqual(JOBS["probe"]["max_attempts"], 3)
        for word in ("build_attempt", "image_version"):
            self.assertNotIn(word, (TREE / "kustomization.yaml").read_text(encoding="utf-8"))
            self.assertNotIn(word, SITE)


class Watch(unittest.TestCase):
    """No VM of this work runs long without a run that watches it (kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py, Lease)."""

    def test_the_longest_unwatched_time_is_the_one_the_files_state(self):
        # A pod that is killed: its lease ends, the next run of the schedule comes, its pod starts. The driver's side is
        # scripts/tests/test_relay_agent_vm_job.py, class Watched.
        lease, period, start = JOBS["heat"]["watch_seconds"], 5 * 60, 60
        self.assertEqual(lease + period + start, 8 * 60)
        for name in ("image-build-job.yaml", "parity-probe-job.yaml"):
            text = re.sub(r"\s+#\s+", " ", (TREE / name).read_text(encoding="utf-8"))
            self.assertRegex(text, r"(AT MOST EIGHT MINUTES|MORE THAN EIGHT MINUTES)", name)
        self.assertIn("eight minutes", (ROOT / "docs/runbooks/relay-agent-jobs.md").read_text(encoding="utf-8"))

    def test_without_the_cluster_the_host_ends_it_after_the_time_the_runbook_states(self):
        role = yaml.safe_load((ROOT / "ansible/roles/relay_agent_vm_deadline_stop/defaults/main.yml").read_text(encoding="utf-8"))
        grace, every, stop = (role[f"relay_agent_vm_deadline_stop_{key}_s"] for key in ("grace", "interval", "stop_timeout"))
        self.assertEqual(job.UNWATCHED_SECONDS + grace + every + stop, 14 * 60)
        self.assertIn("fourteen minutes after the last look", (ROOT / "docs/runbooks/relay-agent-jobs.md").read_text(encoding="utf-8"))
        # It is moved on well before it is past: after the slowest look, and with one that Proxmox did not take.
        self.assertLess(3 * job.RENEW_SECONDS, job.UNWATCHED_SECONDS)

    def test_a_run_renews_its_lease_well_before_it_ends(self):
        # Every wait renews it, at most `poll_seconds` late, after a read of the metrics and two calls of kubectl.
        slowest = max(JOBS[s]["poll_seconds"] for s in ("build", "probe")) + job.host_heat.FETCH_TIMEOUT_SECONDS * 2
        self.assertLess(JOBS["heat"]["watch_seconds"] / 3 + slowest, JOBS["heat"]["watch_seconds"])

    def test_the_object_of_the_leases_is_made_once_and_empty(self):
        watch = named("ConfigMap", JOBS["heat"]["watch_configmap"])
        self.assertEqual(watch["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/ssa": "IfNotPresent"})
        self.assertNotIn("data", watch)


class OneProbeVm(unittest.TestCase):
    """R0 has exactly one probe VM, on ai-node3. The driver's side: it refuses another node, and a second VM in the pool."""

    POOL = ROOT / "kubernetes/infra/relay-agent-pool/main.tf"

    def test_the_applier_can_make_one_test_vm_and_no_second(self):
        text = self.POOL.read_text(encoding="utf-8")
        self.assertEqual(re.findall(r'(?m)^resource "proxmox_virtual_environment_(\w+)" "(\w+)"', text), [("vm", "test")])
        body = text.split('resource "proxmox_virtual_environment_vm" "test" {')[1].split("\n}\n")[0]
        self.assertRegex(body, r"(?m)^  count = var\.test_vm_enabled \? 1 : 0$")
        self.assertNotIn("for_each", text)
        others = [path.name for path in self.POOL.parent.glob("*.tf") if path != self.POOL
                  and re.search(r'(?m)^(resource|module) "', path.read_text(encoding="utf-8"))]
        self.assertEqual(others, [])

    def test_it_is_on_the_one_node_the_heat_limits_are_for(self):
        self.assertEqual(job.host_heat.NODES, (documents(IDENTITY)[0]["node"],))
        self.assertEqual(job.host_heat.NODES, ("ai-node3",))

    def test_one_run_at_a_time_drives_it(self):
        for name in (BUILD, PROBE):
            spec = named("CronJob", name)["spec"]["jobTemplate"]["spec"]
            self.assertEqual((spec.get("parallelism", 1), spec.get("completions", 1)), (1, 1))


class NetworkRows(unittest.TestCase):
    """What the test VM must reach and must not (R0's acceptance, and R1's), against the files that own the addresses."""

    ROWS = job.whole_networks(json.loads(CONFIG["probe-network.json"])["network"])  # what the driver sends
    LAN = ipaddress.ip_network("192.168.0.0/23")
    INFRA, MACHINES = ipaddress.ip_network("192.168.2.0/24"), ipaddress.ip_network("192.168.2.0/26")

    def setUp(self):
        self.allow, self.deny = self.ROWS["allow"], self.ROWS["deny"]
        self.inventory = yaml.safe_load((ROOT / "inventory/hosts.yml").read_text(encoding="utf-8"))
        self.edge = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/agent-pins.yaml").read_text(encoding="utf-8"))["edge_vip"]

    @staticmethod
    def split(target):
        host, _, port = target.rpartition(":")
        return host, int(port)

    def address(self, wanted, key="ansible_host"):
        def walk(node):
            for name, host in (node.get("hosts") or {}).items():
                if name == wanted and (host or {}).get(key):
                    yield host[key]
            for child in (node.get("children") or {}).values():
                yield from walk(child or {})
        return next(walk(self.inventory["all"]))

    def test_the_list_says_where_it_applies(self):
        for network in (self.LAN, self.INFRA):
            self.assertIn(f"`{network}`", (ROOT / "docs/network-plan.md").read_text(encoding="utf-8"))
        self.assertEqual(len(self.deny), len(set(self.deny)))
        self.assertLessEqual(len(json.dumps({"workspace": "/workspace", "network": self.ROWS})), job.MAX_WRITE_BYTES)

    def test_every_address_of_the_lan_is_tried_but_the_edge_on_its_port(self):
        """Acceptance point (c): the registry on the probed ports, below, and of 192.168.0.0/23 and of the part of 192.168.2.0/24 where
        its machines are every address but 192.168.2.51:443."""
        lan = {f"{address}:443" for network in (self.LAN, self.MACHINES) for address in network.hosts()}
        self.assertEqual(lan - set(self.deny), {"192.168.2.51:443"})
        self.assertIn("192.168.2.51:443", self.allow)
        self.assertEqual(self.address("ai-registry", "relay_agent_lan_address"), "192.168.2.36", "the one in the hosts' table")

    def test_no_machine_of_the_new_network_has_an_address_that_is_not_tried(self):
        """The driver cannot try the whole /24 beside the LAN (MAX_TARGETS). So the part that it tries has to be the one where the machines
        are: every address there that a settings file names, of the inventory, the cluster with its workloads and the edge, or the hosts'
        roles. Scripts are left out, because the roles' own tests name addresses there that no machine has."""
        files = [path for top in ("inventory", "kubernetes", "ansible") for path in sorted((ROOT / top).rglob("*"))
                 if path.suffix in (".yml", ".yaml", ".json", ".tf", ".tftpl")
                 and not any(part[0] in "._" for part in path.relative_to(ROOT).parts)]
        files.remove(TREE / "probe-config.yaml")  # the list under test: it names what it tries, and would hide a folder that is not read
        named = {}
        for path in files:
            top, below = path.relative_to(ROOT).parts[:2]
            named.setdefault(f"{top}/{below}" if top == "kubernetes" else top, set()).update(
                set(re.findall(r"(?<![0-9.])192\.168\.2\.[0-9]+(?![0-9])", path.read_text(encoding="utf-8"))) - {str(self.INFRA[0])})
        # Place by place: each of these machines is named in more than one, so one sum would not show that a place was not read.
        # Without kubernetes/apps the list could not be taken out above.
        for place, least, whose in (("inventory", 4, "three hosts, the registry"),
                                    ("kubernetes/infra", 13, "three hosts, the API, six nodes, the registry, the edge, the gateway"),
                                    ("kubernetes/edge", 1, "the edge"),
                                    ("ansible", 4, "the API, three nodes")):
            self.assertGreaterEqual(len(named.get(place, ())), least, f"{place}: {whose}")
        tried = {self.split(t)[0] for t in self.deny if self.split(t)[1] == 443}
        self.assertEqual(sorted(set().union(*named.values()) - tried), [self.edge])

    def test_the_list_leaves_room_for_a_machine_more_and_not_for_the_whole_network(self):
        """What the comment over the list says of its length."""
        self.assertLessEqual(len(self.deny), job.MAX_TARGETS)
        rows = json.loads(CONFIG["probe-network.json"])["network"]
        with self.assertRaises(ValueError):
            job.whole_networks({**rows, "deny": [*rows["deny"], f"{self.INFRA}:443"]})

    def test_of_the_lan_only_the_edge_may_be_reached_and_only_on_443(self):
        lan = [t for t in self.allow if self.split(t)[0][0].isdigit() and any(ipaddress.ip_address(self.split(t)[0]) in network
                                                                             for network in (self.LAN, self.INFRA))]
        self.assertEqual(lan, [f"{self.edge}:443"])
        self.assertNotIn(f"{self.edge}:443", self.deny)
        self.assertGreaterEqual(len([t for t in self.deny if self.split(t)[0] == self.edge]), 5, "its other ports")

    def test_the_registry_is_tried_on_every_port_something_might_listen_on(self):
        registry = self.address("ai-registry", "relay_agent_lan_address")
        ports = {self.split(t)[1] for t in self.deny if self.split(t)[0] == registry}
        zot = yaml.safe_load((ROOT / "ansible/roles/registry_zot/defaults/main.yml").read_text(encoding="utf-8"))
        self.assertLessEqual({22, 80, 443, 5000, 8080, 9100, zot["registry_zot_port"]}, ports)
        self.assertGreaterEqual(len(ports), 25)
        self.assertFalse([t for t in self.allow if registry in t])

    def test_the_hosts_and_the_cluster_are_tried(self):
        wanted = {f"{self.address(node)}:{port}" for node in ("ai-node1", "ai-node2", "ai-node3")
                  for port in (22, 111, 443, 3128, 5900, 8006, 9100)}
        wanted |= {f"{self.address(guest)}:22" for guest in ("dev-worker-1", "ci-runner-1", "ci-runner-2", "reviewer-1")}
        wanted |= {"192.168.3.1:443"}
        cluster = (ROOT / "kubernetes/infra/variables.tf").read_text(encoding="utf-8")
        api = re.search(r'default\s+= "([0-9.]+)"', cluster.split('variable "cluster_vip"')[-1])
        plane = re.search(r'\bip = "([0-9.]+)"', cluster.split('variable "control_planes"')[-1])
        wanted |= {f"{api[1]}:{port}" for port in (22, 443, 6443, 50000)}
        wanted |= {f"{plane[1]}:{port}" for port in (10250, 50000)}
        wanted |= {f"{network}.26:8080" for network in ("192.168.0", "192.168.2")}  # the neighbour cluster's server; no inventory has it
        wanted |= {f"{self.LAN[1]}:443", f"{self.LAN[-2]}:443"}
        self.assertEqual(wanted - set(self.deny), set())

    def test_the_hosts_table_drops_every_one_of_them(self):
        """So a row that is open is a hole, and not a list that asks for too much. Two are the VM's own firewall's."""
        table = (ROOT / "ansible/roles/relay_agent_outer_filter/files/generated/relay-agent-outer.nft").read_text(encoding="utf-8")
        hard = [ipaddress.ip_network(net) for net in
                re.search(r"set hard_deny \{.*?elements = \{([^}]*)\}", table, re.S)[1].replace(" ", "").split(",")]
        left = [t for t in self.deny if t[0] == "[" or not any(ipaddress.ip_address(self.split(t)[0]) in net for net in hard)]
        self.assertEqual(left, [*(f"1.1.1.1:{port}" for port in (25, 465, 587, 53, 853)), "[2606:4700:4700::1111]:443"])

    def test_both_probes_use_the_same_list(self):
        r0, r1 = JOBS["probe"]["network"], JOBS["gate"]["network"]
        for key in ("probe_config_file", "mode", "only"):
            self.assertEqual(r0[key], r1[key])
        self.assertEqual((r0["mode"], r0["only"]), ("agent", [f"network.{row}" for row in (
            "internet", "hard-deny", "dns-gateway", "edge-vip", "openbao-nodeport-refused", "edge-other-names")]))

    def test_the_rows_that_are_counted_are_asked_for_and_the_settings_leave_their_time_to_the_driver(self):
        self.assertLessEqual(set(job.DENIED_ROWS), set(JOBS["probe"]["network"]["only"]))
        self.assertNotIn("timeoutMs", json.loads(CONFIG["probe-network.json"])["network"])

    def test_each_row_has_what_it_needs_or_it_would_not_run(self):
        """relay counts a row without its setting as not run, and the driver counts that as a failure."""
        settings = json.loads(CONFIG["probe-network.json"])
        self.assertTrue(settings["network"]["denyLive"] and settings["dns"]["others"] and settings["edge"]["otherNames"])
        self.assertTrue(set(settings["network"]["openbao"]) & set(settings["network"]["denyLive"]))
        outer = JOBS["outer"]
        # The drill: two readings of the guard, a minute apart, and the way there and back through Prometheus.
        self.assertGreaterEqual(outer["drill_wait_seconds"], outer["drill_seconds"] + 180)
        # The host's watch and the scrape, every half minute each, may both be missed once; a minute for the rest.
        self.assertGreaterEqual(outer["read_seconds"], 4 * 30 + 60)

    def test_the_time_until_the_network_answered_is_enough_for_each_part_of_it_at_its_slowest(self):
        """The start and the boot of the VM, which the gate gives the same time; the first reading; the rows, as the gate waits
        for them; and a minute for the calls in between."""
        gate = JOBS["gate"]
        self.assertGreaterEqual(JOBS["probe"]["deadline_seconds"], gate["guest_wait_seconds"] + JOBS["outer"]["read_seconds"]
                                + gate["network"]["deadline_seconds"] + 60)

    def test_the_tools_are_asked_for_by_name_and_without_the_one_that_takes_an_image_build(self):
        only = JOBS["probe"]["only"]
        baseline = [row for row in relay_guest_release.PROBE_ROWS
                    if row.split(".")[0] in ("toolchain", "compose", "codex-sandbox", "playwright", "build-time")]
        self.assertEqual((JOBS["probe"]["mode"], sorted(only)), ("baseline", sorted(set(baseline) - {"build-time.image"})))


class Rbac(unittest.TestCase):
    def test_roles_name_their_objects_and_hold_no_wide_verb(self):
        for role in of_kind("Role"):
            for rule in role["rules"]:
                with self.subTest(role=role["metadata"]["name"], namespace=role["metadata"]["namespace"]):
                    self.assertTrue(rule.get("resourceNames"), "every rule is limited to named objects")
                    self.assertNotIn("secrets", rule["resources"])
                    self.assertEqual(set(rule["verbs"]) - {"get", "update", "patch"}, set())
                    if rule["apiGroups"] == ["infra.contrib.fluxcd.io"]:
                        self.assertEqual((rule["resources"], rule["verbs"]), (["terraforms"], ["get"]))
                        self.assertLessEqual(set(rule["resourceNames"]),
                                             {"relay-agent-sdn", "relay-agent-template", "relay-agent-pool"})
                    else:
                        self.assertEqual((rule["apiGroups"], rule["resources"]), ([""], ["configmaps"]))
                        plans = [name for name in rule["resourceNames"] if name.startswith("tfplan-default-relay-agent-")]
                        if plans:
                            # The controller's readable plans: read, by name, and written by nobody here.
                            self.assertEqual((plans, rule["verbs"]), (rule["resourceNames"], ["get"]))
                        else:
                            self.assertEqual(len(rule["resourceNames"]), 1)
        self.assertEqual(of_kind("ClusterRole") + of_kind("ClusterRoleBinding"), [])

    def test_each_job_writes_only_its_own_result(self):
        wanted = {"relay-agent-image-build": JOBS["build"]["configmap"],
                  "relay-agent-parity-probe": JOBS["probe"]["configmap"],
                  "relay-agent-gate-r1": JOBS["gate"]["configmap"],
                  "relay-agent-change-notice": JOBS["notice"]["configmap"]}
        placeholders = {d["metadata"]["name"]: d for d in of_kind("ConfigMap")}
        # The gate writes its result in its own namespace, and in the other one nothing but the heat stops.
        (there,) = [r for r in of_kind("Role") if (r["metadata"]["name"], r["metadata"]["namespace"]) == ("relay-agent-gate-r1", NAMESPACE)]
        self.assertEqual([(rule["resourceNames"], rule["verbs"]) for rule in there["rules"]], [
            (["relay-agent-template"], ["get"]), ([JOBS["build"]["configmap"]], ["get"]),
            ([JOBS["heat"]["configmap"]], ["get", "patch"]), ([JOBS["heat"]["watch_configmap"]], ["get"])])
        for role_name, configmap in wanted.items():
            with self.subTest(role_name):
                home = GATE_NAMESPACE if role_name == "relay-agent-gate-r1" else NAMESPACE
                (role,) = [r for r in of_kind("Role") if r["metadata"]["name"] == role_name and r["metadata"]["namespace"] == home]
                self.assertEqual(placeholders[configmap]["metadata"]["namespace"], home)
                names = [rule["resourceNames"] for rule in role["rules"]
                         if rule["resources"] == ["configmaps"] and rule["verbs"] != ["get"]]
                # The two on a schedule share the heat stops and the leases; those are patched, never replaced.
                shared = [] if role_name in ("relay-agent-change-notice", "relay-agent-gate-r1") else [
                    [JOBS["heat"]["configmap"]], [JOBS["heat"]["watch_configmap"]]]
                self.assertEqual(names, [[configmap]] + shared)
                for rule in role["rules"]:
                    if rule["resourceNames"] in shared:
                        self.assertEqual(rule["verbs"], ["get", "patch"])
                    # The attempts of a probe run are counted in its result.
                    if rule["resourceNames"] == [configmap] and role_name == "relay-agent-parity-probe":
                        self.assertEqual(rule["verbs"], ["get", "update", "patch"])
                # Flux makes it once and never writes it again; the Job needs no `create`.
                self.assertEqual(placeholders[configmap]["metadata"]["annotations"],
                                 {"kustomize.toolkit.fluxcd.io/ssa": "IfNotPresent"})
                self.assertNotIn("data", placeholders[configmap])

    def test_the_record_of_heat_stops_starts_empty_and_nothing_is_acknowledged_in_advance(self):
        record = named("ConfigMap", JOBS["heat"]["configmap"])
        # Made once, and not even removed with this tree: a stop is cleared by the commit that names it, by nothing else.
        self.assertEqual(record["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/ssa": "IfNotPresent",
                                                             "kustomize.toolkit.fluxcd.io/prune": "disabled"})
        for text in (job.host_heat.__doc__, (ROOT / "docs/runbooks/relay-agent-jobs.md").read_text(encoding="utf-8")):
            self.assertIn("The Flux unit of the Jobs leaves the record when it goes", " ".join(text.split()))
        self.assertNotIn("data", record)
        for stop in JOBS["heat"]["acknowledged"]:
            self.assertRegex(stop, job.host_heat.STOP_ID)

    def test_the_notice_reads_the_plan_of_every_object_it_watches(self):
        wanted = {(row["namespace"], f"tfplan-default-{row['name']}") for row in JOBS["notice"]["terraform"]}
        granted = {(role["metadata"]["namespace"], name) for role in of_kind("Role") for rule in role["rules"]
                   for name in rule["resourceNames"] if name.startswith("tfplan-")}
        self.assertEqual(granted, wanted)

    def test_the_notice_reads_the_image_that_the_build_writes(self):
        (role,) = [r for r in of_kind("Role") if (r["metadata"]["name"], r["metadata"]["namespace"]) == ("relay-agent-change-notice", NAMESPACE)]
        self.assertEqual(JOBS["notice"]["image_configmap"], JOBS["build"]["configmap"])
        self.assertIn({"apiGroups": [""], "resources": ["configmaps"], "resourceNames": [JOBS["build"]["configmap"]], "verbs": ["get"]},
                      role["rules"])

    def test_every_pod_uses_a_service_account_of_this_tree(self):
        accounts = {a["metadata"]["name"]: a for a in of_kind("ServiceAccount")}
        bound = {binding["subjects"][0]["name"] for binding in of_kind("RoleBinding")}
        used = set()
        for name, spec, _, _ in pods():
            with self.subTest(name):
                account = spec["serviceAccountName"]
                self.assertIn(account, accounts)
                self.assertIn(account, bound)
                self.assertNotIn(account, used, "one ServiceAccount per Job")
                used.add(account)
        for account in accounts.values():
            self.assertIs(account["automountServiceAccountToken"], False)

    def test_the_gates_token_has_its_own_login(self):
        (store,) = of_kind("SecretStore")
        auth = store["spec"]["provider"]["vault"]["auth"]["kubernetes"]
        self.assertEqual((auth["role"], auth["serviceAccountRef"]), (
            "af-app-relay-agent-vm-gate", {"name": "relay-agent-gate-eso"}))
        (external,) = of_kind("ExternalSecret")
        self.assertEqual(external["spec"]["data"], [
            {"secretKey": "api_token", "remoteRef": {"key": "relay-agent-vm/provider-test", "property": "api_token"}}])
        self.assertEqual(external["spec"]["target"]["template"]["metadata"]["labels"]["velero.io/exclude-from-backup"],
                         "true")
        self.assertFalse(any(spec["serviceAccountName"] == "relay-agent-gate-eso" for _, spec, _, _ in pods()))


class Network(unittest.TestCase):
    def test_every_pod_is_selected_by_exactly_the_policy_of_what_it_reaches(self):
        reaches = {name: labels["relay-agent-jobs/reaches"] for name, _, labels, _ in pods()}
        self.assertEqual(reaches, {"relay-agent-vm-image-build": "proxmox",
                                   "relay-agent-vm-parity-probe": "proxmox",
                                   "relay-agent-vm-gate-r1-unset": "proxmox",
                                   "relay-agent-change-notice": "notice"})
        selectors = [p["spec"]["podSelector"]["matchLabels"] for p in of_kind("NetworkPolicy")
                     if p["metadata"]["name"] != "default-deny"]
        selectors += [p["spec"]["endpointSelector"]["matchLabels"] for p in of_kind("CiliumNetworkPolicy")]
        for selector in selectors:
            self.assertEqual(selector["app.kubernetes.io/part-of"], "relay-agent-jobs")
            self.assertIn(selector["relay-agent-jobs/reaches"], ("proxmox", "notice"))

    def test_the_proxmox_policy_opens_the_api_port_and_dns_only(self):
        policy = named("NetworkPolicy", "relay-agent-jobs-proxmox")["spec"]
        self.assertEqual(policy["policyTypes"], ["Ingress", "Egress"])
        self.assertNotIn("ingress", policy)
        api, dns = policy["egress"]
        self.assertEqual(api, {"to": [{"ipBlock": {"cidr": "UNSET-pve-api-cidr"}}],
                               "ports": [{"port": 8006, "protocol": "TCP"}]})
        self.assertEqual({p["port"] for p in dns["ports"]}, {53})

    def test_the_pods_that_run_a_vm_reach_the_api_server_and_prometheus_and_no_name_outside(self):
        egress = named("CiliumNetworkPolicy", "relay-agent-jobs-proxmox")["spec"]["egress"]
        self.assertEqual(egress[0]["toEntities"], ["kube-apiserver"])
        self.assertEqual(egress[1], named("CiliumNetworkPolicy", "relay-agent-jobs-notice")["spec"]["egress"][2],
                         "the notice's own rule for Prometheus")
        self.assertEqual(len(egress), 2)
        host = JOBS["heat"]["prometheus_url"]
        self.assertEqual(host, JOBS["notice"]["prometheus_url"])
        self.assertTrue(host.endswith(".svc.cluster.local:9090"))

    def test_the_notice_pod_holds_no_route_to_proxmox(self):
        notice = named("CiliumNetworkPolicy", "relay-agent-jobs-notice")["spec"]
        self.assertEqual(len(notice["egress"]), 3, "the API server, DNS and Prometheus: it sends nothing anywhere")
        self.assertNotIn("toFQDNs", json.dumps(notice))
        text = (TREE / "networkpolicy.yaml").read_text(encoding="utf-8")
        self.assertEqual(text.count("8006"), 3)  # the header comment, the Jobs' rule and the gate's
        for _, spec, labels, _ in pods():
            if labels["relay-agent-jobs/reaches"] == "notice":
                self.assertEqual([volume["name"] for volume in spec["volumes"]], ["scripts", "config", "tools"])
                self.assertEqual([c["name"] for c in spec["initContainers"]], ["kubectl"])

    def test_the_replacements_address_the_fields_they_mean(self):
        targets, files = {}, []
        for replacement in KUSTOMIZATION["replacements"]:
            key = replacement["source"]["fieldPath"].split(".", 1)[1]
            if replacement["source"]["name"] == "relay-agent-jobs-config":  # a file of the gate's own ConfigMap
                self.assertEqual([(t["select"], t["fieldPaths"], t["options"]) for t in replacement["targets"]], [
                    ({"kind": "ConfigMap", "name": "relay-agent-gate-config"}, ["data." + key], {"create": True})])
                files.append(key.replace("\\", ""))
                continue
            self.assertEqual(replacement["source"]["name"], "relay-agent-jobs-site")
            targets.setdefault(key, []).extend(
                (t["select"]["kind"], t["select"]["name"], path) for t in replacement["targets"] for path in t["fieldPaths"])
        self.assertEqual(files, ["jobs.json", "probe-network.json", "pve-ca.crt"])
        self.assertEqual(set(GATE_CONFIG), {"cli.json"})
        self.assertEqual(set(targets), set(SITE))
        self.assertEqual(targets["pve_api_cidr"], [
            ("NetworkPolicy", name, "spec.egress.0.to.0.ipBlock.cidr") for name in ("relay-agent-jobs-proxmox", "relay-agent-gate-proxmox")])
        self.assertEqual(targets["gate_run"][-1], ("Job", GATE, "metadata.name"), "the name is replaced last")
        self.assertEqual(GATE.split("-")[5], "unset")
        run = "spec.template.spec.containers.[name=%s].env.[name=RELAY_AGENT_JOB_RUN_ID].value"
        self.assertEqual(targets["gate_run"][0], ("Job", GATE, run % "gate"))
        self.assertEqual(targets["probe_run"], [("CronJob", PROBE, "spec.jobTemplate." + run % "probe"),
                                                ("Job", GATE, (run % "gate").replace("_JOB_RUN_ID", "_JOB_R0_RUN_ID"))])


class Unset(unittest.TestCase):
    """What is not chosen yet cannot run, and is named."""

    def test_the_site_values_are_never_applied(self):
        self.assertEqual(set(SITE), {"pve_api_cidr", "probe_run", "gate_run", "gate_image"})
        self.assertEqual(named("ConfigMap", "relay-agent-jobs-site")["metadata"]["annotations"],
                         {"config.kubernetes.io/local-config": "true"})

    def test_the_gate_stays_suspended_while_it_has_no_image(self):
        gate = named("Job", GATE)
        if SITE["gate_image"] == GATE_PLACEHOLDER or SITE["gate_run"] == "unset":
            self.assertIs(gate["spec"].get("suspend"), True)
        else:
            self.assertRegex(SITE["gate_image"], r"@sha256:[0-9a-f]{64}$")

    def test_set_values_are_set_together(self):
        if SITE["pve_api_cidr"]:  # the decision that opens the API
            self.assertTrue(SITE["probe_run"], "a probe without the name of its run")
            self.assertRegex(SITE["pve_api_cidr"], r"/32$")
            # The certificate arrives later, by its own pull request: without it the driver refuses every run.
            facts = site_generator.host_facts.committed(ROOT)
            self.assertEqual(CONFIG["pve-ca.crt"], facts["proxmox_ca_certificate"])

    def test_a_run_of_r0_names_the_host_release_that_brings_its_name(self):
        """Both are typed, in two files. With the number of an older release the Job would not wait for the one that knows the run."""
        releases = {"r0-2": 5, "r0-3": 6, "r0-4": 7}
        if SITE["probe_run"] != "r0-1":  # scripts/tests/relay_agent_path_of_merges.py goes back to the first run
            self.assertIn(SITE["probe_run"], releases, "a new run has its row here, with the number of the next host release")
            self.assertEqual(JOBS["probe"]["host_release"], releases[SITE["probe_run"]])

    def test_there_is_no_null(self):
        nulls = {name: job._nulls(json.loads(text)) for name, text in {**CONFIG, **GATE_CONFIG}.items() if name.endswith(".json")}
        self.assertEqual(nulls, {name: [] for name in ("jobs.json", "probe-r0.json", "probe-network.json", "cli.json")})

    def test_the_notice_asks_about_the_host_that_writes_the_build_seed(self):
        section = JOBS["notice"]
        node = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/identity.yaml").read_text(encoding="utf-8"))["node"]
        metric, _, rest = section["applied_query"].partition("{")
        self.assertIn(f'# TYPE {metric} gauge', (ROOT / "ansible/roles/relay_agent_host_pull/files/relay-agent-host-pull.py")
                      .read_text(encoding="utf-8"))
        self.assertIn(f'node_uname_info{{job="proxmox-node",nodename="{node}"}}', rest)

    def test_the_notice_expects_every_host_of_the_inventory(self):
        # The notice refuses to announce while a host does not report ready: the count is the inventory's.
        inventory = yaml.safe_load((ROOT / "inventory/hosts.yml").read_text(encoding="utf-8"))
        def group(node, name):
            for key, value in (node.get("children") or {}).items():
                if key == name:
                    return value
                found = group(value or {}, name)
                if found is not None:
                    return found
            return None

        nodes = group(inventory["all"], "pve_nodes")["hosts"]
        self.assertEqual(JOBS["notice"]["guard_hosts_expected"], len(nodes))
        self.assertGreaterEqual(JOBS["notice"]["notice_minutes"], 10)

    def test_the_probe_expects_every_member_of_etcd_that_is_scraped(self):
        chart = ROOT / "kubernetes/apps/infrastructure/monitoring/kube-prometheus-stack.yaml"
        (values,) = [doc["spec"]["values"] for doc in documents(chart) if doc.get("kind") == "HelmRelease"]
        self.assertEqual(JOBS["outer"]["etcd_members_expected"], len(values["kubeEtcd"]["endpoints"]))

    def test_the_site_values_are_the_generators_and_agree_with_the_appliers(self):
        """No value is typed twice: the block and the five copied settings are what the generator writes from
        their one source (scripts/relay_agent_site.py; its own test holds the rest)."""
        wanted, problems = site_generator.generated(ROOT, None)
        self.assertEqual(problems, [])
        self.assertEqual((TREE / "probe-config.yaml").read_text(encoding="utf-8"),
                         wanted[site_generator.PROBE_CONFIG], "stale: python3 scripts/relay_agent_site.py render")
        if APPLIER_SITE.exists():
            applier = [d for d in documents(APPLIER_SITE) if d.get("kind") == "ConfigMap"][0]["data"]
            self.assertEqual(SITE["pve_api_cidr"], applier["pve_api_cidr"])
        text = (TREE / "probe-config.yaml").read_text(encoding="utf-8")
        block = text[text.index(site_generator.BEGIN):text.index(site_generator.END)]
        self.assertEqual(sorted(re.findall(r"(?m)^  ([a-z_]+):", block)), sorted(SITE), "every site value is generated")

    def test_the_proofs_pool_and_nodes_are_the_identitys(self):
        identity = yaml.safe_load(IDENTITY.read_text(encoding="utf-8"))
        env = JOBS["gate"]["proof_env"]
        self.assertEqual(env["POOL"], identity["pools"]["agent"])
        self.assertNotEqual(env["POOL"], identity["pools"]["build"])
        self.assertNotIn(identity["node"], env["OTHER_NODES"].split())

    def test_the_driver_takes_the_committed_settings_and_names_what_is_unset(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "jobs.json"
            path.write_text(CONFIG["jobs.json"], encoding="utf-8")
            for command in ("build", "probe", "gate-r1", "notice"):
                with self.subTest(command):
                    self.assertEqual(job.load_config(str(path), command)["version"], 1)

    def test_the_driver_takes_the_generated_cli_configuration(self):
        applier = documents(APPLIER_SITE)[0]["data"]
        site = {"origin": applier["pve_endpoint"], "node": applier["node_name"], "build_vmid": int(applier["template_vmid"])}
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "cli.json"
            path.write_text(GATE_CONFIG["cli.json"], encoding="utf-8")
            config = {"proxmox": JOBS["proxmox"], "gate": {"cli_config_file": str(path)}}
            cli = job.gate_cli_config(config, site, {"template_name": "relay-agent-vm-0", "image_digest": "0" * 64})
        self.assertEqual(cli["proxmox"]["caFile"], JOBS["proxmox"]["ca_file"])
        self.assertEqual(cli["proxmox"]["scope"]["pool"], JOBS["gate"]["proof_env"]["POOL"])
        self.assertEqual(JOBS["gate"]["cli_argv"], ["/usr/local/bin/node", "/opt/relay/vm-provider-cli.mjs"])

    def test_the_probe_configurations_name_only_what_the_probe_knows(self):
        """The probe refuses a key it does not know, and that would only show inside the VM."""
        known = relay_guest_release.PROBE_CONFIG
        self.assertEqual(set(CONFIG), {"jobs.json", "probe-r0.json", "probe-network.json", "pve-ca.crt"})
        for name in ("probe-r0.json", "probe-network.json"):
            config = json.loads(CONFIG[name])
            self.assertEqual(config["workspace"], "/workspace")
            self.assertLessEqual(set(config), set(known), name)
            for key, value in config.items():
                self.assertLessEqual(set(value) if known[key] else set(), known[key] or set(), f"{name}: {key}")
        for section in (JOBS["probe"], JOBS["probe"]["network"], JOBS["gate"]["network"]):
            self.assertLessEqual(set(section["only"]), set(relay_guest_release.PROBE_ROWS))

    def test_a_null_cannot_hide_in_a_setting_the_driver_does_not_check(self):
        complete = copy.deepcopy(JOBS)
        self.assertEqual(job._nulls(complete["build"]) + job._nulls(complete["probe"]) + job._nulls(complete["notice"]), [])


class ImageAge(unittest.TestCase):
    """How old the image is: a number for its Ubuntu image and one for its packages, the words that the driver writes on the ConfigMap,
    and the alerts that read them. The expressions themselves run in promtool (scripts/rules-lint.sh,
    relay-agent-image-rules.test.yaml); that kube-state-metrics exports the labels is in test_relay_agent_network_change_alert.py."""

    MONITORING = ROOT / "kubernetes/apps/infrastructure/monitoring"
    OLD, PACKAGES, UNKNOWN = "RelayAgentVmImageOld", "RelayAgentVmImagePackagesOld", "RelayAgentVmImageAgeUnknown"
    NOT_REPLACED = "RelayAgentVmTemplateNotReplaced"  # for one image only; the head of the rules file says when it goes
    # alert -> the day it speaks of, and that day's row of "How old each may get"
    AGES = {OLD: (job.IMAGE_UBUNTU, "How old an image may get", "days from the day of the Ubuntu image in it"),
            PACKAGES: (job.IMAGE_PACKAGES, "How old its packages may get", "days from the day of the state that `apt_snapshot` names")}

    @classmethod
    def setUpClass(cls):
        cls.text = (cls.MONITORING / "relay-agent-image-rules.yaml").read_text(encoding="utf-8")
        cls.rules = {rule["alert"]: rule for group in yaml.safe_load(cls.text)["spec"]["groups"] for rule in group["rules"]}
        cls.runbook = (ROOT / "docs/runbooks/relay-agent-vm-image.md").read_text(encoding="utf-8")

    def test_each_limit_is_typed_once_and_the_runbook_has_the_same_decision(self):
        section = self.runbook.partition("\n## How old an image gets\n")[2].partition("\n### What else a clone does by itself\n")[0]
        decided = section.partition("\n### How old each may get\n")[2].partition("\n### ")[0]
        self.assertRegex(decided.strip(), r"\ADecided by the owner on 20[0-9]{2}-[0-9]{2}-[0-9]{2}\.")
        section = section.replace(decided, "")
        for name, (day, title, of) in self.AGES.items():
            with self.subTest(name):
                key = job.IMAGE_AGES[day][1]
                rows = re.findall(rf"(?m)^\| {title} \| ([0-9]+) {re.escape(of)} \| (.*) \|$", decided)
                self.assertEqual([number for number, _ in rows], [str(JOBS["build"][key])],
                                 "docs/runbooks/relay-agent-vm-image.md, \"How old each may get\"")
                self.assertEqual(self.runbook.count(f"| {title} |"), 1, "one row, and no second one among the values that are only proposed")
                self.assertIn(f"`build.{key}`", section)
                if name == self.OLD:  # its reason: an alert that comes sooner than Ubuntu's next image names an act that nobody can do
                    self.assertGreater(JOBS["build"][key], int(re.search(r"the longest gap was ([0-9]+) days", rows[0][1])[1]))
        # And nobody types one a second time where the first one would not be seen.
        for text in (section, self.text):
            self.assertEqual(re.findall(r"(?i)\b[0-9]+[ -]days?\b", text), [])

    def test_the_alerts_read_what_the_driver_writes(self):
        words = [job.image_age(day, JOBS["build"]["max_age_days"])
                 for day in (time.strftime("%Y-%m-%d", time.gmtime()), "2000-01-01", "unknown", "none")]
        self.assertEqual(words, ["fresh", "old", "unknown", "none"])
        image = f'kube_configmap_labels{{namespace="{NAMESPACE}", configmap="{JOBS["build"]["configmap"]}", '
        for name, (day, _, _) in self.AGES.items():
            since, word = job.exported(day), job.exported(job.IMAGE_AGES[day][0])
            self.assertEqual(self.rules[name]["expr"].split(), f'max by (namespace, configmap, {since}) ( {image}{word}="old"}} )'.split())
            for text in self.rules[name]["annotations"].values():
                self.assertIn(f"{{{{ $labels.{since} }}}}", text, "since when")
        # `none` is a word on the packages and no word on the Ubuntu image: every image has one of those.
        age, packages, state = (job.exported(label) for label in (job.IMAGE_AGE, job.IMAGE_PACKAGES_AGE, job.IMAGE_STATE))
        unknown = self.rules[self.UNKNOWN]
        for part in (f'{image}{age}=~"fresh|old", {packages}=~"fresh|old|none"}}', f'{image}{state}!="template"}}',
                     *(f'{metric}{{namespace="{NAMESPACE}", cronjob="{BUILD}"}}'
                       for metric in ("kube_cronjob_created", "kube_cronjob_status_last_successful_time"))):
            self.assertEqual(unknown["expr"].count(part), 1, part)

    def test_a_template_that_is_not_replaced_is_told_from_the_next_one(self):
        """For one image only. It goes by the label that the driver writes: `none` for the template of before, a day for the next one, and
        nothing else counts as one. What the driver writes for a build that runs or has failed does not have this label."""
        rule, day = self.rules[self.NOT_REPLACED], "20[0-9]{2}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
        label, where = job.exported(job.IMAGE_PACKAGES), f'namespace="{NAMESPACE}", configmap="{JOBS["build"]["configmap"]}"'
        self.assertEqual(rule["expr"].split(), f'absent( kube_configmap_labels{{{where}, {label}=~"{day}"}} )'.split())
        self.assertEqual(rule["for"], "24h")
        address = "https://cloud-images.ubuntu.com/releases/noble/release-20261213/x.img"
        before, after = (job.image_days({"image_url": address, "apt_snapshot": time_})[job.IMAGE_PACKAGES] for time_ in ("none", "20261231T235959Z"))
        self.assertEqual((before, after), ("none", "2026-12-31"))
        words = (before, after, "unknown", "2026", "20-invalid", "2026-00-00", "2026-99-99")
        self.assertEqual([word for word in words if re.fullmatch(day, word)], [after])
        for state in ("building", "failed"):
            self.assertNotIn(job.IMAGE_PACKAGES, job.image_labels(state, "relay-agent-host-7"))
        for word in ("When the request relay-vm/image-7-a-way-free was merged and its plan applied, ", "When that plan was not applied, ",
                     "sets `protection` under `template` of kubernetes/infra/relay-agent-identity/site.yaml back to true"):
            self.assertEqual(rule["annotations"]["description"].count(word), 1)

    def test_all_are_warnings_that_flux_applies_and_the_fixtures_fire(self):
        self.assertEqual({name: rule["labels"] for name, rule in self.rules.items()},
                         dict.fromkeys((self.OLD, self.PACKAGES, self.UNKNOWN, self.NOT_REPLACED), {"severity": "warning"}))
        resources = yaml.safe_load((self.MONITORING / "kustomization.yaml").read_text(encoding="utf-8"))["resources"]
        self.assertEqual([name for name in resources if name.startswith("relay-agent-image-rules")], ["relay-agent-image-rules.yaml"])
        fixtures = yaml.safe_load((self.MONITORING / "relay-agent-image-rules.test.yaml").read_text(encoding="utf-8"))
        self.assertEqual(fixtures["rule_files"], ["relay-agent-image-rules.yaml"])
        self.assertEqual({test["alertname"] for case in fixtures["tests"] for test in case["alert_rule_test"] if test["exp_alerts"]},
                         set(self.rules))

    def test_each_alert_names_one_thing_to_do_and_it_is_there(self):
        same_release = "A new image of the same relay release"
        for name, title in ((self.OLD, same_release), (self.PACKAGES, same_release), (self.UNKNOWN, "Nothing says how old the image is")):
            description = self.rules[name]["annotations"]["description"]
            self.assertEqual(re.findall(r'docs/runbooks/relay-agent-vm-image\.md "([^"]+)"', description), [title])
            self.assertEqual(len(re.findall(rf"(?m)^### {title}$", self.runbook)), 1)
            self.assertEqual(description.count("To do: "), 1)
        # What a person changes for a new image is what the file has.
        site = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/site.yaml").read_text(encoding="utf-8"))
        self.assertEqual(list(site["image"]), ["url", "sha256", "file_name", "apt_snapshot"])
        days = job.image_days({"image_url": site["image"]["url"], "apt_snapshot": site["image"]["apt_snapshot"]})
        self.assertRegex(days[job.IMAGE_UBUNTU], r"^20[0-9-]{8}$",
                         "an address without a dated directory (.../release-<day>/...): nobody would know how old the image is")
        self.assertRegex(days[job.IMAGE_PACKAGES], r"^(20[0-9-]{8}|none)$")
        self.assertIn("moves `apt_snapshot` of `image` in kubernetes/infra/relay-agent-identity/site.yaml to a newer time",
                      self.rules[self.PACKAGES]["annotations"]["description"])
        description = self.rules[self.OLD]["annotations"]["description"]
        self.assertIn("the three lines url, sha256 and file_name of `image` in kubernetes/infra/relay-agent-identity/site.yaml",
                      description)
        steps = self.runbook.partition("\n### A new image of the same relay release\n")[2].partition("\n### ")[0]
        # And where a newer one would be: the list that the present one is in.
        listed = site["image"]["url"].partition("release-")[0]
        self.assertIn(f"Look first at {listed} : ", description)
        self.assertIn(f"<{listed}>", steps)
        self.assertIn("under `image`, the three lines `url`, `sha256` and `file_name`", steps)
        self.assertRegex(steps, r"the one line\s+`apt_snapshot`")
        for section, key in (("template", "protection"), ("test_vm", "enabled")):
            self.assertIsInstance(site[section][key], bool)
            self.assertRegex(steps, rf"`{key}: false`\s+under\s+`{section}`")
        # Which release builds it: said before the first step, with the value, the check and the reading.
        before = steps.partition("\n1. ")[0]
        for word in ("built from the host release that `image_release_tag`", "`scripts/relay_agent_site.py check` refuses", "`BUILD_FILES`",
                     "`relay_agent_host_pull_applied_sequence`"):
            self.assertIn(word, before)

    def test_the_runbook_knows_every_way_in_which_a_run_can_end(self):
        """The last line of a run is its event, and the second alert sends its reader there."""
        reading = self.runbook.partition("\n### Nothing says how old the image is\n")[2].partition("\n### ")[0]
        ended = inspect.getsource(job.main) + inspect.getsource(job.build) + inspect.getsource(job.build_or_wait)
        ended += inspect.getsource(job.build_under_lease)
        events = set(re.findall(r'emit\("([a-z_]+)"', ended)) - {"build_started"}
        self.assertEqual(events, {"refused", "failed", "build_waiting", "build_done", "build_closed"})
        for event in events - {"build_closed"}:  # of a build that failed: then the alert is silent
            self.assertIn(f"`{event}`", reading)
        self.assertIn("exit code 2", reading)


class Copies(unittest.TestCase):
    def test_the_generated_configmap_holds_exactly_the_three_files(self):
        generator, gates = KUSTOMIZATION["configMapGenerator"]
        self.assertEqual((generator["name"], generator["namespace"]), ("relay-agent-jobs-scripts", NAMESPACE))
        self.assertEqual(gates, {"name": "relay-agent-gate-scripts", "namespace": GATE_NAMESPACE, "files": generator["files"]})
        self.assertEqual(sorted(generator["files"]), PROGRAMS)
        self.assertNotIn("generatorOptions", KUSTOMIZATION, "the content hash in the name is what re-runs a Job")
        extra = {p.name for p in TREE.iterdir()} - {p.name for p in YAML_FILES} - set(generator["files"])
        self.assertEqual(extra - {"__pycache__"}, set(), "three tests import the driver from here, and Python writes that directory")

    def test_no_program_of_the_jobs_has_a_second_copy(self):
        for name in PROGRAMS:
            self.assertEqual([path for path in (ROOT / "scripts").rglob(name)], [], "the pod runs the one in the Jobs' tree")

    def test_no_probe_is_here_and_its_pin_is_in_one_place(self):
        """The probe is a file of the private relay repository, and this tree is public."""
        self.assertEqual(list(TREE.glob("*.mjs")), [])
        self.assertLess(sum(path.stat().st_size for path in TREE.iterdir() if path.suffix != ".yaml"), 900 * 1024)
        self.assertEqual(set(JOBS["relay"]), {"probe_commit", "probe_path", "probe_sha256"})
        self.assertNotIn("probe_sha256", json.dumps({key: value for key, value in JOBS.items() if key != "relay"}))


@unittest.skipUnless(KUSTOMIZE, NO_KUSTOMIZE)
class Render(unittest.TestCase):
    def render(self, **site):
        with scratch() as directory:
            tree = pathlib.Path(directory) / "relay-agent-jobs"
            shutil.copytree(TREE, tree)
            text = (tree / "probe-config.yaml").read_text(encoding="utf-8")
            for key, value in site.items():
                text, count = re.subn(rf"(?m)^  {re.escape(key)}: .*$", lambda _: f"  {key}: {json.dumps(value)}", text)
                self.assertEqual(count, 1, key)
            (tree / "probe-config.yaml").write_text(text, encoding="utf-8")
            return kustomized(tree)

    def test_the_committed_tree_renders(self):
        rendered = self.render()
        names = sorted(d["metadata"]["name"] for d in rendered if d["kind"] in ("Job", "CronJob"))
        self.assertEqual(names, [NOTICE, f"relay-agent-vm-gate-r1-{SITE['gate_run']}", BUILD, PROBE])
        self.assertEqual(self.cidrs(rendered), {SITE["pve_api_cidr"]}, "empty while it is not decided, which the server refuses")
        self.assertFalse(any(d["metadata"]["name"] == "relay-agent-jobs-site" for d in rendered))

    def test_with_site_values_every_field_is_written(self):
        # Documentation values (RFC 5737, RFC 2606): not the estate's.
        rendered = self.render(pve_api_cidr="198.51.100.7/32", probe_run="r0-1", gate_run="r1-1")
        jobs = {d["metadata"]["name"]: d for d in rendered if d["kind"] in ("Job", "CronJob")}
        self.assertEqual(sorted(jobs), [NOTICE, "relay-agent-vm-gate-r1-r1-1", BUILD, PROBE])

        def run_id(name, variable="RELAY_AGENT_JOB_RUN_ID"):
            spec = jobs[name]["spec"].get("jobTemplate", jobs[name])["spec"]
            env = spec["template"]["spec"]["containers"][0]["env"]
            return [e["value"] for e in env if e["name"] == variable]

        self.assertEqual(run_id(PROBE), ["r0-1"])
        self.assertEqual(run_id("relay-agent-vm-gate-r1-r1-1"), ["r1-1"])
        self.assertEqual(run_id("relay-agent-vm-gate-r1-r1-1", "RELAY_AGENT_JOB_R0_RUN_ID"), ["r0-1"])
        self.assertEqual(self.cidrs(rendered), {"198.51.100.7/32"})
        maps = {(d["metadata"]["namespace"], d["metadata"]["name"]): d for d in rendered if d["kind"] == "ConfigMap"}
        for document in jobs.values():
            home = document["metadata"]["namespace"]
            spec = (document["spec"].get("jobTemplate", document)["spec"]["template"]["spec"])
            for volume in (v for v in spec["volumes"] if "configMap" in v):
                self.assertIn((home, volume["configMap"]["name"]), maps, "a pod mounts a ConfigMap of its own namespace only")
        # The gate's copies are the others' files, whole.
        shared, gates = maps[NAMESPACE, "relay-agent-jobs-config"]["data"], maps[GATE_NAMESPACE, "relay-agent-gate-config"]["data"]
        self.assertEqual(set(gates), {"jobs.json", "probe-network.json", "pve-ca.crt", "cli.json"})
        for name in ("jobs.json", "probe-network.json"):
            self.assertEqual(gates[name], shared[name])

    def test_the_gate_gets_the_certificate_of_the_api(self):
        pem = "-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----\n"
        rendered = self.render(**{"pve-ca.crt": pem})
        gates = [d for d in rendered if d["metadata"]["name"] == "relay-agent-gate-config"][0]["data"]
        self.assertEqual(gates["pve-ca.crt"], pem)

    def test_the_protection_of_the_template_reaches_the_driver_as_a_word(self):
        """It is a boolean in site.yaml. The driver takes none, because it reads a value that is no word as one that is not set."""
        config = {"terraform": {"template": {"namespace": NAMESPACE, "name": "relay-agent-template"}}}

        def driver_reads(document):
            with mock.patch.object(job, "kubectl", return_value=(0, json.dumps(document).encode())):
                return job.site_values(config, "protection")
        for value, word in ((True, "true"), (False, "false")):
            with self.subTest(value), scratch() as directory:
                applier = pathlib.Path(directory) / "relay-agent-iac"
                shutil.copytree(ROOT / "kubernetes/apps/relay-agent-iac", applier)
                site = applier / "site/site-values.yaml"
                text, count = re.subn(r"(?m)^  protection: .*$", f"  protection: {json.dumps(site_generator._text(value))}", site.read_text(encoding="utf-8"))
                self.assertEqual(count, 1)
                site.write_text(text, encoding="utf-8")
                (template,) = [d for d in kustomized(pathlib.Path(directory), "relay-agent-iac/vm")
                               if (d["kind"], d["metadata"]["name"]) == ("Terraform", "relay-agent-template")]
                self.assertEqual(driver_reads(template), {"protection": word})
        (row,) = [row for row in template["spec"]["vars"] if row["name"] == "protection"]
        row["value"] = True
        with self.assertRaises(job.Refusal) as refused:
            driver_reads(template)
        self.assertEqual(refused.exception.args[0], "site_unset")

    @staticmethod
    def cidrs(rendered):
        return {d["spec"]["egress"][0]["to"][0]["ipBlock"]["cidr"] for d in rendered
                if d["kind"] == "NetworkPolicy" and d["spec"].get("egress")}


if __name__ == "__main__":
    unittest.main()
