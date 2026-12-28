"""The nightly encrypted copy of the hosted site's registry off its volume (kubernetes/apps/specpulse-hosted/registry-copy,
infrastructure issue #2843): what the manifests promise, and the Job's own program on a temporary directory.

The promises: the registry's claim is mounted read-only, by a pod on the node of the site's pod; the copy in the clear is
in memory only; what reaches the volume is for the identity dump's two keys, with that dump's ServiceAccount and its
role that can only encrypt; one image, the site's; nobody reaches the Job and it reaches OpenBao only; Velero takes the
copies' claim and never the registry's; the alerts are the identity dump's with this Job's names.

The program runs here with stand-ins for sops and bao. scripts/tests/test-specpulse-registry-copy.sh runs it in the
Job's images against a real OpenBao and the real sops, with the source mounted read-only.
PyYAML is the runner's system package, as for the other manifest tests.
"""
import base64
import contextlib
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import resource
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_specpulse_hosted_identity as base  # noqa: E402  (a module import: its TestCases are not re-run here)

REPO = base.REPO
ROOT = REPO / "kubernetes/apps/specpulse-hosted"
LAYER = ROOT / "registry-copy"
PROGRAM = LAYER / "copy.py"
MONITORING = REPO / "kubernetes/apps/infrastructure/monitoring"
OTHER_LAYERS = ("identity", "identity-dump", "data", "install", "app")
JOB_LABELS = {"app.kubernetes.io/name": "sp-registry-copy"}
HOLDER_LABELS = {"app.kubernetes.io/name": "sp-registry-copies-holder"}
MI = 2**20
# A table whose name has the form of an identifier, put together here so that no such name stands in this file.
ODD_TABLE = "sp-" + "0123456789abcdef" * 2


def find(objs, kind, name):
    hits = [d for d in objs if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(hits) == 1, f"{kind}/{name}: {len(hits)}"
    return hits[0]


def size(text):
    number, unit = re.fullmatch(r"([0-9]+)(Mi|Gi)", text).groups()
    return int(number) * (MI if unit == "Mi" else 1024 * MI)


def program():
    spec = importlib.util.spec_from_file_location("registry_copy_program", PROGRAM)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Contract(unittest.TestCase):
    def setUp(self):
        self.kust = base.load(LAYER / "kustomization.yaml")[0]
        self.objs = [d for _, d in base.objects(LAYER)[1]]
        self.others = {layer: [d for _, d in base.objects(ROOT / layer)[1]] for layer in OTHER_LAYERS}
        self.everything = self.objs + [d for objs in self.others.values() for d in objs]
        self.cron = find(self.objs, "CronJob", "sp-registry-copy")["spec"]
        self.job = self.cron["jobTemplate"]["spec"]
        self.pod = self.job["template"]["spec"]
        self.box, = self.pod["containers"]
        self.holder = find(self.objs, "Deployment", "sp-registry-copies-holder")["spec"]["template"]
        self.claim = find(self.objs, "PersistentVolumeClaim", "sp-registry-copies")
        self.site = find(self.others["app"], "Deployment", "specpulse-hosted")["spec"]
        self.dump = find(self.others["identity-dump"], "CronJob", "sp-identity-pg-dump")["spec"]
        self.dump_pod = self.dump["jobTemplate"]["spec"]["template"]["spec"]
        self.volumes = {v["name"]: v for v in self.pod["volumes"]}

    def test_the_layer_is_these_four_objects_and_makes_no_account_and_no_secret(self):
        self.assertEqual(sorted((d["kind"], d["metadata"]["name"]) for d in self.objs),
                         [("CronJob", "sp-registry-copy"), ("Deployment", "sp-registry-copies-holder"),
                          ("NetworkPolicy", "sp-registry-copy"), ("PersistentVolumeClaim", "sp-registry-copies")])
        for d in self.objs:
            self.assertEqual(d["metadata"]["namespace"], "specpulse-hosted")

    # --- the source --------------------------------------------------------------------------------------------
    def test_the_registry_s_claim_is_read_only_at_the_mount_only_and_mounted_by_the_copy_alone(self):
        # NOT readOnly on the claim: the driver publishes the device once per pod, and a read-only publish of a device
        # that the site's pod has mounted read-write is refused, so the copy's pod would never start. The mount's flag
        # is what keeps the container from writing, as for the move's Jobs beside the running site.
        self.assertEqual(self.volumes["control"]["persistentVolumeClaim"], {"claimName": "control"})
        mounts = {c["name"]: {m["name"]: m for m in c["volumeMounts"]}
                  for c in self.pod["initContainers"] + self.pod["containers"]}
        self.assertEqual([name for name, m in mounts.items() if "control" in m], ["copy"])
        self.assertEqual(mounts["copy"]["control"], {"name": "control", "mountPath": "/control", "readOnly": True})
        # The site's own claim, as the site declares it: one writer's volume, in no Velero backup.
        control = find(self.others["app"], "PersistentVolumeClaim", "control")
        self.assertEqual(control["spec"]["accessModes"], ["ReadWriteOnce"])
        self.assertEqual(control["metadata"]["labels"]["ailab.io/velero-skip"], "always")
        text = (ROOT / "app/pvc.yaml").read_text(encoding="utf-8")
        self.assertIn("CIPHERTEXT ONLY", text)
        self.assertNotIn("never leaves its volume", text)

    def test_the_pod_runs_on_the_node_of_the_site_s_pod_as_the_site_s_user(self):
        rule, = self.pod["affinity"]["podAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
        self.assertEqual(rule["topologyKey"], "kubernetes.io/hostname")
        self.assertEqual(set(rule), {"labelSelector", "topologyKey"})  # this namespace only
        site_labels = self.site["template"]["metadata"]["labels"]
        self.assertTrue(base.selects(rule["labelSelector"], site_labels))
        self.assertEqual(rule["labelSelector"], {"matchLabels": self.site["selector"]["matchLabels"]})
        # No other pod of the namespace has that label, or the copy could follow the wrong one.
        for d in self.everything:
            if d["kind"] in ("Deployment", "CronJob", "Job") and d["metadata"]["name"] != "specpulse-hosted":
                spec = d["spec"].get("jobTemplate", d)["spec"] if d["kind"] == "CronJob" else d["spec"]
                self.assertFalse(base.selects(rule["labelSelector"], spec["template"]["metadata"].get("labels", {})),
                                 d["metadata"]["name"])
        want = self.site["template"]["spec"]["securityContext"]
        got = self.pod["securityContext"]
        for key in ("runAsNonRoot", "runAsUser", "runAsGroup", "fsGroup", "fsGroupChangePolicy", "seccompProfile"):
            self.assertEqual(got[key], want[key], key)
        self.assertNotIn("nodeName", self.pod)
        self.assertNotIn("nodeSelector", self.pod)

    # --- the copy in the clear ---------------------------------------------------------------------------------
    def test_the_copy_in_the_clear_is_in_memory_and_only_two_volumes_can_be_written(self):
        self.assertEqual(self.volumes["work"]["emptyDir"]["medium"], "Memory")
        writable = [m["name"] for m in self.box["volumeMounts"] if not m.get("readOnly")]
        self.assertEqual(writable, ["registry-copies", "work"])
        sc = self.box["securityContext"]
        self.assertIs(sc["readOnlyRootFilesystem"], True)
        self.assertIs(sc["allowPrivilegeEscalation"], False)
        self.assertEqual(sc["capabilities"]["drop"], ["ALL"])
        env = {e["name"]: e.get("value") for e in self.box["env"]}
        self.assertEqual(env["HOME"], "/work")
        self.assertEqual([e["name"] for e in self.box["env"] if "valueFrom" in e], [])  # it reads no Secret
        self.assertEqual([v["name"] for v in self.pod["volumes"] if "secret" in v], [])
        code = PROGRAM.read_text(encoding="utf-8")
        self.assertIn('WORK = os.environ.get("WORK", "/work")', code)
        self.assertIn('plain = os.path.join(WORK, "registry.db")', code)
        self.assertIn('COPIES = os.environ.get("COPIES", "/copies")', code)
        self.assertIn('SOURCE = os.environ.get("REGISTRY", "/control/identity.db")', code)
        mounts = {m["name"]: m["mountPath"] for m in self.box["volumeMounts"]}
        self.assertEqual((mounts["work"], mounts["registry-copies"], mounts["control"]), ("/work", "/copies", "/control"))

    def test_the_program_s_limit_fits_the_memory_the_scratch_volume_and_the_claim(self):
        made = program()
        self.assertLessEqual(made.LIMIT, size(self.volumes["work"]["emptyDir"]["sizeLimit"]))
        # Measured: sops with no bound took up to 18 times a registry of 32 MiB, and the copy itself is in memory once.
        memory = size(self.box["resources"]["limits"]["memory"])
        self.assertEqual(made.LIMIT, 32 * MI)
        self.assertLessEqual(20 * made.LIMIT + 64 * MI, memory)
        # The bound that sops gets leaves room in the pod for the copy and for this program.
        self.assertLessEqual(size(made.SOPS_MEMORY.removesuffix("B")) + made.LIMIT + 64 * MI, memory)
        # Every kept copy and the one being written, each a third larger than the registry.
        self.assertLessEqual((made.KEEP + 1) * made.LIMIT * 1.4, size(self.claim["spec"]["resources"]["requests"]["storage"]))
        self.assertEqual(made.KEEP, 7)

    def test_the_program_reads_through_connections_that_cannot_write(self):
        code = PROGRAM.read_text(encoding="utf-8")
        opened = [line.strip() for line in code.splitlines() if "sqlite3.connect(" in line]
        self.assertEqual(len(opened), 3)
        self.assertIn('sqlite3.connect(f"file:{quote(SOURCE)}?{query}", uri=True, timeout=5)', opened[0])
        self.assertIn("sqlite3.connect(target)", opened[1])  # the copy in memory, the only file that SQLite writes
        self.assertIn('sqlite3.connect(f"file:{quote(path)}?mode=ro&immutable=1", uri=True)', opened[2])
        self.assertEqual(re.findall(r'online\("([^"]*)"', code), ["mode=ro", "mode=ro&immutable=1"])
        self.assertIn("source.backup(copy)", code)
        self.assertIn('copy.execute("PRAGMA integrity_check")', code)
        # Nothing but the three readers touches the source: no open for writing, no removal, no rename.
        for line in code.splitlines():
            if "SOURCE" in line and not line.lstrip().startswith("#"):
                self.assertNotRegex(line, r"unlink|rename|rmtree|chmod|open\([^)]*\"[wax+]", line)

    # --- the keys ----------------------------------------------------------------------------------------------
    def test_the_two_keys_are_the_identity_dump_s_and_so_are_the_account_and_the_role(self):
        mine = {e["name"]: e.get("value") for e in self.box["env"]}
        dump = {e["name"]: e.get("value") for e in self.dump_pod["containers"][0]["env"]}
        for name in ("TRANSIT_KEY", "ESCROW", "BAO_ADDR", "BAO_CACERT"):
            self.assertEqual(mine[name], dump[name], name)
        self.assertEqual(mine["ESCROW"], (REPO / "scripts/escrow/recipient.txt").read_text(encoding="utf-8").strip())
        self.assertEqual(self.pod["serviceAccountName"], self.dump_pod["serviceAccountName"])
        account = find(self.others["identity-dump"], "ServiceAccount", self.pod["serviceAccountName"])
        self.assertIs(account["automountServiceAccountToken"], False)
        self.assertIs(self.pod["automountServiceAccountToken"], False)
        made = program()
        self.assertIn(f" role={made.ROLE} ", json.dumps(self.dump_pod["containers"][0]))
        provision = (base.OPENBAO / "sp-identity-dump-provision-job.yaml").read_text(encoding="utf-8")
        self.assertIn(f"encrypt) sa={self.pod['serviceAccountName']} ;;", provision)
        self.assertIn('path "transit/encrypt/sp-identity-dump" { capabilities = ["update"] }', provision)
        self.assertTrue(made.ROLE.endswith("-encrypt"))
        # One token, for the login, in the one container that logs in; the CA is the identity dump's ConfigMap.
        holders = [c["name"] for c in self.pod["initContainers"] + self.pod["containers"]
                   if "sa-token" in [m["name"] for m in c["volumeMounts"]]]
        self.assertEqual(holders, ["copy"])
        self.assertEqual(self.volumes["sa-token"], next(v for v in self.dump_pod["volumes"] if v["name"] == "sa-token"))
        self.assertEqual(self.volumes["openbao-ca"], {"name": "openbao-ca", "configMap": {"name": "openbao-ca"}})
        find(self.others["identity-dump"], "ConfigMap", "openbao-ca")

    def test_sops_gets_both_keys_and_the_token_only_in_its_environment(self):
        code = PROGRAM.read_text(encoding="utf-8")
        self.assertIn('[f"{TOOLS}/sops", "encrypt", "--hc-vault-transit", key, "--age", escrow, "--input-type",', code)
        self.assertIn('env = {**os.environ, "VAULT_TOKEN": token,', code)
        for line in code.splitlines():
            if re.search(r"\bsay\(", line):
                self.assertNotRegex(line, r"token|escrow\b|\bkey\b")

    # --- the images --------------------------------------------------------------------------------------------
    def test_no_image_is_new_and_the_program_runs_in_the_site_s(self):
        self.assertEqual(self.box["image"], "REGISTRY_PLACEHOLDER/specpulse/specpulse")
        pin, = self.kust["images"]
        self.assertEqual((pin["name"], pin["newName"]), (self.box["image"], "registry.chifor.me/specpulse/specpulse"))
        site = self.site["template"]["spec"]
        used = {c["image"] for c in site.get("initContainers", []) + site["containers"]}
        self.assertEqual(used, {f"{pin['newName']}@{pin['digest']}"},
                         "registry-copy/kustomization.yaml must carry the digest of app/deployment.yaml: change both "
                         "in one commit")
        tools = self.pod["initContainers"]
        want = [c for c in self.dump_pod["initContainers"] if c["name"] in ("sops", "bao")]
        self.assertEqual(tools, want)  # the same two programs, copied the same way, with the same limits
        self.assertEqual(self.holder["spec"]["containers"][0]["image"],
                         find(self.others["identity-dump"], "Deployment", "sp-identity-pg-dumps-holder")
                         ["spec"]["template"]["spec"]["containers"][0]["image"])
        self.assertEqual(self.box["command"], ["python", "-I", "-B", "/opt/registry-copy/copy.py"])
        generated, = self.kust["configMapGenerator"]
        self.assertEqual((generated["name"], generated["files"], generated["namespace"]),
                         (self.volumes["script"]["configMap"]["name"], ["copy.py"], "specpulse-hosted"))
        mount = next(m for m in self.box["volumeMounts"] if m["name"] == "script")
        self.assertEqual(mount, {"name": "script", "mountPath": "/opt/registry-copy", "readOnly": True})

    # --- who reaches what --------------------------------------------------------------------------------------
    def test_the_copy_reaches_dns_and_openbao_and_nobody_reaches_the_copy_or_the_holder(self):
        self.assertEqual(self.job["template"]["metadata"]["labels"], JOB_LABELS)
        self.assertEqual(self.holder["metadata"]["labels"], HOLDER_LABELS)
        policy = find(self.objs, "NetworkPolicy", "sp-registry-copy")["spec"]
        self.assertEqual(policy["podSelector"], {"matchLabels": JOB_LABELS})
        self.assertEqual(sorted(policy["policyTypes"]), ["Egress", "Ingress"])
        self.assertEqual(policy["ingress"], [])
        dump = find(self.others["identity-dump"], "NetworkPolicy", "sp-identity-pg-dump")["spec"]["egress"]
        self.assertEqual(policy["egress"], [dump[0], dump[2]])  # the dump's, without the database
        self.assertEqual([p["port"] for r in policy["egress"] for p in r["ports"]], [53, 53, 8200])
        for labels in (JOB_LABELS, HOLDER_LABELS):
            self.assertEqual(base.ingress_grants_to(self.everything, labels), [])
            # Beside the namespace's default deny, the copy's own policy is the only one that selects either pod.
            chosen = [d["metadata"]["name"] for d in self.everything if d["kind"] == "NetworkPolicy"
                      and d["spec"].get("podSelector") and base.selects(d["spec"]["podSelector"], labels)]
            self.assertEqual(chosen, ["sp-registry-copy"] if labels == JOB_LABELS else [])
        deny = find(self.others["identity"], "NetworkPolicy", "default-deny")["spec"]
        self.assertEqual(deny["podSelector"], {})
        for d in self.everything:  # and no Service sends traffic to them
            if d["kind"] == "Service":
                for labels in (JOB_LABELS, HOLDER_LABELS):
                    self.assertFalse(d["spec"].get("selector") and
                                     base.selects({"matchLabels": d["spec"]["selector"]}, labels))

    # --- the way off the cluster -------------------------------------------------------------------------------
    def test_the_claim_is_new_small_shared_and_never_pruned(self):
        self.assertEqual(self.claim["spec"]["accessModes"], ["ReadWriteMany"])
        self.assertEqual(self.claim["spec"]["storageClassName"], "nfs-csi")
        self.assertEqual(self.claim["metadata"]["annotations"][base.PRUNE], "disabled")
        self.assertEqual(self.claim["metadata"]["labels"], HOLDER_LABELS)  # and so not ailab.io/velero-skip
        names = [d["metadata"]["name"] for d in self.everything if d["kind"] == "PersistentVolumeClaim"]
        self.assertEqual(names.count("sp-registry-copies"), 1)
        users = [d["metadata"]["name"] for d in self.everything if d["kind"] in ("Deployment", "CronJob", "Job")
                 and "sp-registry-copies" in json.dumps(d)]
        self.assertEqual(sorted(users), ["sp-registry-copies-holder", "sp-registry-copy"])

    def test_velero_takes_the_copies_through_the_holder_and_never_the_registry_s_claim(self):
        spec = base.load(base.VELERO)[-1]["spec"]["values"]["schedules"]["specpulse-identity"]["template"]
        self.assertIn({"matchLabels": HOLDER_LABELS}, spec["orLabelSelectors"])
        volume, = self.holder["spec"]["volumes"]
        self.assertEqual(volume["persistentVolumeClaim"], {"claimName": "sp-registry-copies"})
        self.assertEqual(self.holder["metadata"]["annotations"], {"backup.velero.io/backup-volumes": volume["name"]})
        mount, = self.holder["spec"]["containers"][0]["volumeMounts"]
        self.assertIs(mount["readOnly"], True)
        self.assertIs(self.holder["spec"]["automountServiceAccountToken"], False)
        self.assertEqual(self.holder["spec"]["securityContext"]["runAsUser"], self.pod["securityContext"]["runAsUser"])
        # The alerts tell the three volumes of the schedule apart by this name.
        self.assertNotIn(volume["name"], ("dumps", "data-dumps"))
        self.assertEqual(self.job["template"]["metadata"]["annotations"],
                         {"backup.velero.io/backup-volumes-excludes": f"{volume['name']},control"})
        # No selector of the schedule finds the copy's own pod, the site's pod or the registry's claim.
        control = find(self.others["app"], "PersistentVolumeClaim", "control")["metadata"]["labels"]
        for selector in spec["orLabelSelectors"]:
            for labels in (JOB_LABELS, self.site["template"]["metadata"]["labels"], control):
                self.assertFalse(base.selects(selector, labels), (selector, labels))
        policy = (REPO / "kubernetes/apps/backup/velero/volume-policy.yaml").read_text(encoding="utf-8")
        self.assertIn("ailab.io/velero-skip: always", policy)

    def test_the_night_s_copy_is_over_before_velero_comes_and_after_the_identity_dump_started(self):
        def minute(schedule):  # of the day, for "M H * * *"
            m, h, *rest = schedule.split()
            self.assertEqual(rest, ["*", "*", "*"])
            return int(h) * 60 + int(m)

        velero = base.load(base.VELERO)[-1]["spec"]["values"]["schedules"]["specpulse-identity"]["schedule"]
        start = minute(self.cron["schedule"])
        self.assertGreater(start, minute(self.dump["schedule"]))
        late = start * 60 + self.cron["startingDeadlineSeconds"] + self.job["activeDeadlineSeconds"]
        self.assertLessEqual(late, (24 * 60 + minute(velero)) * 60 - 3600)  # an hour to spare
        self.assertEqual(self.cron["concurrencyPolicy"], "Forbid")
        self.assertNotIn("suspend", self.cron)
        self.assertEqual((self.job["backoffLimit"], self.pod["restartPolicy"]), (1, "Never"))
        self.assertNotIn("ttlSecondsAfterFinished", self.job)  # the alert reads the failed Job
        self.assertLessEqual(self.job["activeDeadlineSeconds"], 900)  # a roll of the site waits no longer for the volume
        book = base.RUNBOOK.read_text(encoding="utf-8")
        self.assertIn("23:15 UTC", book)

    def test_the_copy_is_a_layer_of_its_own_that_nothing_waits_for(self):
        layers = {}
        for path in base.FLUX.parent.glob("*.yaml"):
            layers.update({d["metadata"]["name"]: d["spec"] for d in base.load(path) if d["kind"] == "Kustomization"
                           and d["apiVersion"].startswith("kustomize.toolkit")})
        spec = layers["specpulse-hosted-registry-copy"]
        self.assertEqual(spec["path"], "./kubernetes/apps/specpulse-hosted/registry-copy")
        self.assertEqual([d["name"] for d in spec["dependsOn"]], ["specpulse-hosted-identity"])
        self.assertEqual([n for n, s in layers.items()
                          if "specpulse-hosted-registry-copy" in [d["name"] for d in s.get("dependsOn", [])]], [])
        self.assertIs(spec["wait"], True)
        self.assertIs(spec["prune"], True)
        self.assertNotIn("decryption", spec)  # no SOPS file, so no key of the cluster's
        self.assertGreaterEqual(int(spec["timeout"].rstrip("m")) * 60,
                                find(self.objs, "Deployment", "sp-registry-copies-holder")["spec"]["progressDeadlineSeconds"] + 300)

    # --- the alerts and the offline backup ---------------------------------------------------------------------
    def test_the_alerts_are_the_identity_dump_s_with_this_job_s_names(self):
        rules = {r["alert"]: r for d in base.load(MONITORING / "backup-rules.yaml")
                 for g in d["spec"]["groups"] for r in g["rules"] if "alert" in r}
        volume = self.holder["metadata"]["annotations"]["backup.velero.io/backup-volumes"]
        for model, mine in (("SpecpulseIdentityPgDumpStale", "SpecpulseRegistryCopyStale"),
                            ("SpecpulseIdentityPgDumpMissing", "SpecpulseRegistryCopyMissing"),
                            ("SpecpulseIdentityPgDumpFailed", "SpecpulseRegistryCopyFailed"),
                            ("VeleroSpecpulseIdentityBackupStale", "VeleroSpecpulseRegistryBackupStale")):
            want = rules[model]["expr"].replace("sp-identity-pg-dump", "sp-registry-copy").replace(
                'volume="dumps"', f'volume="{volume}"')
            self.assertEqual(rules[mine]["expr"], want, mine)
            self.assertEqual((rules[mine]["for"], rules[mine]["labels"]), (rules[model]["for"], rules[model]["labels"]))
            if not mine.endswith("Missing") and not mine.startswith("Velero"):
                self.assertIn('"Nightly copy of the registry"', rules[mine]["annotations"]["description"])
        self.assertIn("## Nightly copy of the registry", base.RUNBOOK.read_text(encoding="utf-8"))

    def test_the_offline_backup_knows_these_pods_by_the_names_of_the_manifests(self):
        sys.path.insert(0, str(REPO / "scripts"))
        from specpulse_backup import lib

        self.assertEqual(lib.REGISTRY_COPY_CLAIM, self.claim["metadata"]["name"])
        self.assertTrue(lib.REGISTRY_COPY_HOLDER_RE.match("sp-registry-copies-holder-7c9f8d6b5"))
        self.assertTrue(lib.REGISTRY_COPY_JOB_RE.match("sp-registry-copy-29420115"))
        ended = {"claims": [v["persistentVolumeClaim"]["claimName"] for v in self.pod["volumes"]
                            if "persistentVolumeClaim" in v], "phase": "Succeeded",
                 "owner_refs": [("Job", "sp-registry-copy-29420115", "u")]}
        self.assertTrue(lib.is_registry_copy_pod(ended))
        self.assertFalse(lib.is_registry_copy_pod(dict(ended, phase="Running")))

    def test_the_runbook_says_what_was_not_rehearsed_and_how_a_copy_is_opened(self):
        book = base.RUNBOOK.read_text(encoding="utf-8")
        start = book.index("## Nightly copy of the registry")
        section = book[start:book.index("\n## ", start + 1)]
        self.assertIn("**No restore of a copy has been rehearsed on the cluster.**", section)
        for text in ("sha256sum -c SHA256SUMS", "sops decrypt --input-type json --output-type binary",
                     "PRAGMA integrity_check", "Maintenance scale-down", "identity.db-wal", "DELETE FROM tickets"):
            self.assertIn(text, section, text)


class Program(unittest.TestCase):
    """The Job's program on a temporary directory. sops and bao are stand-ins; the reading of the registry, the staging,
    the manifest, the retention and the exit statuses are the real ones."""

    # "Encrypts" with base64, which the test can undo, and writes the two wrappings as sops does.
    SOPS = """
        echo DIAGNOSTIC-synthetic-sops >&2
        [ "$1 $2 $4" = "encrypt --hc-vault-transit --age" ] || exit 64
        printf '%s\\n' "$*" > "$ROOT/sops.args"
        printf '%s' "${VAULT_TOKEN:-}" > "$ROOT/sops.token"
        printf '%s' "${GOMEMLIMIT:-}" > "$ROOT/sops.memory"
        [ -z "$SOPS_WAITS" ] || { : > "$ROOT/sops.waits"; exec sleep 60; }
        [ -z "$SOPS_FAILS" ] || { head -c 100 > /dev/null; exit 3; }
        printf '{\\n\\t"data": "ENC[AES256_GCM,data:%s,type:str]",\\n\\t"sops": {\\n' "$(base64 -w0)"
        printf '\\t\\t"hc_vault": [{"key_name": "%s", "enc": "v"}],\\n' "${OTHER_KEY:-${3##*/}}"
        printf '\\t\\t"age": [{"recipient": "%s", "enc": "a"}]%s\\n\\t}\\n}\\n' "${OTHER_OWNER:-$5}" "$EXTRA_KEY" """
    BAO = """
        echo DIAGNOSTIC-synthetic-bao >&2
        printf '%s\\n' "$*" >> "$ROOT/bao.args"
        [ -z "$SEALED" ] || exit 2
        echo t0ken-synthetic"""
    # The last is what the stand-ins write to their error stream, on every run: no log may hold it.
    MARKS = ("synthetic.invalid", "Synthetic Customer", "subject-synthetic", "t0ken-synthetic", "DIAGNOSTIC-synthetic")

    def setUp(self):
        self.assertIsNotNone(shutil.which("bash"), "bash is needed for the stand-ins")
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(self.cleanup)
        for name in ("control", "copies", "work", "tools"):
            (self.root / name).mkdir()
        (self.root / "jwt").write_text("jwt-synthetic", encoding="utf-8")
        for name, body in (("sops", self.SOPS), ("bao", self.BAO)):
            stub = self.root / "tools" / name
            stub.write_text("#!/bin/bash\n" + textwrap.dedent(body).strip() + "\n", encoding="utf-8")
            stub.chmod(0o755)
        self.source = self.root / "control/identity.db"
        self.registry()

    def cleanup(self):
        os.chmod(self.root / "control", 0o755)
        shutil.rmtree(self.root)

    def registry(self, customers=2, members=5):
        os.chmod(self.root / "control", 0o755)
        for old in (self.root / "control").iterdir():
            old.unlink()
        with contextlib.closing(sqlite3.connect(self.source)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE customers(id TEXT PRIMARY KEY, domain TEXT, label TEXT)")
            db.execute("CREATE TABLE members(subject TEXT PRIMARY KEY, customer TEXT)")
            db.execute("CREATE TABLE tickets(id TEXT PRIMARY KEY)")
            db.execute(f'CREATE TABLE "{ODD_TABLE}"(x)')
            for i in range(customers):
                db.execute("INSERT INTO customers VALUES (?, ?, ?)", (f"c{i}", f"c{i}.synthetic.invalid", "Synthetic Customer"))
            for i in range(members):
                db.execute("INSERT INTO members VALUES (?, 'c0')", (f"subject-synthetic-{i}",))
            db.execute(f'INSERT INTO "{ODD_TABLE}" VALUES (1)')
            db.commit()
        self.assertEqual([p.name for p in (self.root / "control").iterdir()], ["identity.db"])

    def lock_source(self):
        """As the Job's mount: nothing in the directory can be made or changed. Not for root, whom no mode stops."""
        os.chmod(self.root / "control", 0o555)
        return not os.access(self.root / "control", os.W_OK)

    def environment(self, **env):
        return {"PATH": os.environ["PATH"], "ROOT": str(self.root), "REGISTRY": str(self.source),
               "COPIES": str(self.root / "copies"), "WORK": str(self.root / "work"), "TOOLS": str(self.root / "tools"),
               "LOGIN_TOKEN": str(self.root / "jwt"), "PAUSE": "0", "SOPS_FAILS": "", "SEALED": "", "EXTRA_KEY": "",
               "TRANSIT_KEY": "https://openbao.invalid:8200/v1/transit/keys/sp-identity-dump", "ESCROW": "age1owner",
               "SOPS_WAITS": "", **env}

    def run_copy(self, file_limit=None, **env):
        env = self.environment(**env)
        limit = (lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (file_limit, file_limit))) if file_limit else None
        while time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) in self.names():  # one copy a second, and a run is faster
            time.sleep(0.05)
        done = subprocess.run([sys.executable, "-I", "-B", str(PROGRAM)], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=120, preexec_fn=limit)
        out = done.stdout + done.stderr
        self.assertEqual(list((self.root / "work").iterdir()), [], "the copy in the clear was left behind")
        for mark in self.MARKS + ("0123456789abcdef", "jwt-synthetic"):
            self.assertNotIn(mark, out)
        return done.returncode, out

    def names(self):
        return sorted(p.name for p in (self.root / "copies").iterdir())

    def copies(self):
        return [n for n in self.names() if re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", n)]

    def opened(self, name):
        """The copy as the stand-in's key opens it, with its manifest."""
        directory = self.root / "copies" / name
        manifest = json.loads((directory / "MANIFEST.json").read_text(encoding="utf-8"))
        sealed = (directory / manifest["ciphertext"]["file"]).read_bytes()
        self.assertEqual((len(sealed), hashlib.sha256(sealed).hexdigest()),
                         (manifest["ciphertext"]["bytes"], manifest["ciphertext"]["sha256"]))
        plain = base64.b64decode(json.loads(sealed)["data"][len("ENC[AES256_GCM,data:"):-len(",type:str]")])
        self.assertEqual((len(plain), hashlib.sha256(plain).hexdigest()),
                         (manifest["plaintext"]["bytes"], manifest["plaintext"]["sha256"]))
        for line in (directory / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
            digest, _, file = line.partition("  ./")
            self.assertEqual(hashlib.sha256((directory / file).read_bytes()).hexdigest(), digest, file)
        restored = self.root / "restored.db"
        restored.write_bytes(plain)
        return restored, manifest

    def rows(self, path):
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY 1")]
            return {name: db.execute(f'SELECT * FROM "{name}" ORDER BY 1').fetchall() for name in names}

    def old_copies(self, count):
        for n in range(1, count + 1):
            copy = self.root / f"copies/2020010{n}T000000Z"
            copy.mkdir()
            (copy / "COMPLETE").write_text("", encoding="utf-8")

    def test_a_registry_that_nobody_has_open_is_copied_from_a_directory_that_cannot_be_written(self):
        locked = self.lock_source()
        before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in (self.root / "control").iterdir()}
        code, out = self.run_copy()
        self.assertEqual(code, 0, out)
        name, = self.copies()
        self.assertEqual(out.rstrip().splitlines()[-1], f"COPY_OK {self.root}/copies/{name}")
        if locked:
            self.assertIn("read as a file at rest", out)
        after = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in (self.root / "control").iterdir()}
        self.assertEqual(after["identity.db"], before["identity.db"])
        if locked:  # root can write where no mode allows it, and SQLite then makes its log: the Job is not root
            self.assertEqual(after, before)
        restored, manifest = self.opened(name)
        self.assertEqual(self.rows(restored), self.rows(self.source))
        self.assertEqual(manifest["tables"], {"(other)": 1, "customers": 2, "members": 5, "tickets": 0})
        self.assertEqual(sorted(manifest), ["ciphertext", "format", "plaintext", "read", "tables", "taken"])
        self.assertRegex(manifest["taken"], r"\A20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z\Z")
        directory = self.root / "copies" / name
        self.assertEqual(sorted(p.name for p in directory.iterdir()),
                         ["COMPLETE", "MANIFEST.json", "SHA256SUMS", "identity.db.sops"])
        text = "".join((directory / n).read_text(encoding="utf-8") for n in ("MANIFEST.json", "SHA256SUMS", "COMPLETE"))
        for mark in self.MARKS + ("0123456789abcdef",):
            self.assertNotIn(mark, text)
        # Readable by any user: ciphertext, and the holder or Velero's reader may be another user on NFS.
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o755)
        self.assertEqual({stat.S_IMODE(p.stat().st_mode) for p in directory.iterdir()}, {0o644})
        self.assertEqual(self.names(), [".registry-data", name])

    def test_a_registry_that_the_site_has_open_is_read_with_its_log_and_the_site_is_not_held_up(self):
        with contextlib.closing(sqlite3.connect(self.source, timeout=0, isolation_level=None)) as site:
            site.execute("INSERT INTO members VALUES ('subject-synthetic-in-the-log', 'c0')")
            self.assertTrue((self.root / "control/identity.db-wal").stat().st_size)
            self.lock_source()
            site.execute("BEGIN IMMEDIATE")  # a transaction that is open during the whole copy
            site.execute("INSERT INTO members VALUES ('subject-synthetic-uncommitted', 'c0')")
            code, out = self.run_copy()
            site.execute("COMMIT")  # timeout 0: a lock of the copy's would raise here
            site.execute("INSERT INTO members VALUES ('subject-synthetic-after', 'c0')")
        self.assertEqual(code, 0, out)
        self.assertIn("read through a read-only connection", out)
        restored, manifest = self.opened(self.copies()[0])
        subjects = [r[0] for r in self.rows(restored)["members"]]
        self.assertIn("subject-synthetic-in-the-log", subjects)
        self.assertNotIn("subject-synthetic-uncommitted", subjects)
        self.assertEqual(manifest["tables"]["members"], 6)

    def test_the_login_and_sops_get_the_token_where_no_log_and_no_argument_shows_it(self):
        code, out = self.run_copy()
        self.assertEqual(code, 0, out)
        self.assertEqual((self.root / "bao.args").read_text(encoding="utf-8"),
                         f"write -field=token auth/kubernetes/login role=sp-identity-dump-encrypt jwt=@{self.root}/jwt\n")
        self.assertEqual((self.root / "sops.token").read_text(encoding="utf-8"), "t0ken-synthetic")
        self.assertEqual((self.root / "sops.memory").read_text(encoding="utf-8"), "400MiB")
        self.assertEqual((self.root / "sops.args").read_text(encoding="utf-8"),
                         "encrypt --hc-vault-transit https://openbao.invalid:8200/v1/transit/keys/sp-identity-dump "
                         "--age age1owner --input-type binary --output-type json --filename-override registry\n")

    def test_the_newest_seven_complete_copies_stay(self):
        self.old_copies(8)
        (self.root / "copies/20200109T000000Z").mkdir()  # no marker: not a copy, and not this program's to remove
        killed = self.root / "copies/.staging-20200101T000000Z-killed"
        killed.mkdir()
        os.utime(killed, (0, 0))
        fresh = self.root / "copies/.staging-another-run"
        fresh.mkdir()
        code, out = self.run_copy()
        self.assertEqual(code, 0, out)
        self.assertEqual([n for n in self.names() if n.startswith("2020")],
                         [f"2020010{d}T000000Z" for d in range(3, 10)])
        self.assertEqual(len(self.copies()), 8)
        self.assertEqual([n for n in self.names() if n.startswith(".staging")], [".staging-another-run"])
        self.assertEqual(out.count("    removing "), 2)

    def test_an_empty_registry_does_not_push_out_the_copies_that_hold_customers(self):
        self.old_copies(7)
        code, out = self.run_copy()
        self.assertEqual(code, 0, out)
        self.assertIn(".registry-data", self.names())
        before = self.names()
        self.registry(customers=0)
        code, out = self.run_copy()
        self.assertNotEqual(code, 0)
        self.assertEqual(out.rstrip().splitlines()[-1], "FATAL: this registry holds no customer, and earlier copies do: "
                                                        "nothing published, nothing removed")
        self.assertEqual(self.names(), before)
        self.assertFalse((self.root / "bao.args").read_text(encoding="utf-8").count("\n") > 1, "it logged in first")
        # A registry that never held a customer is copied: a new site's first nights.
        (self.root / "copies/.registry-data").unlink()
        code, out = self.run_copy()
        self.assertEqual(code, 0, out)
        self.assertNotIn(".registry-data", self.names())

    def test_each_failure_ends_the_run_and_publishes_and_removes_nothing(self):
        self.old_copies(9)
        before = self.names()
        cases = (
            ({"SEALED": "1"}, "FATAL: OpenBao gave no token (the login ended with 2)"),
            ({"SOPS_FAILS": "1"}, "FATAL: sops ended with 3"),
            ({"OTHER_OWNER": "age1other"}, "FATAL: what sops wrote is not a sops file for OpenBao and the owner"),
            ({"EXTRA_KEY": ', "pgp": [{"fp": "x"}]'}, "FATAL: what sops wrote is not a sops file for OpenBao and the owner"),
            ({"OTHER_KEY": "another"}, "FATAL: what sops wrote is not a sops file for OpenBao and the owner"),
            ({"REGISTRY": str(self.root / "control/absent.db")}, "FATAL: the registry cannot be read (FileNotFoundError)"),
        )
        for env, want in cases:
            code, out = self.run_copy(**env)
            self.assertNotEqual(code, 0, env)
            self.assertEqual(out.rstrip().splitlines()[-1], f"{want}: nothing published, nothing removed", env)
            self.assertEqual(self.names(), before, env)

    def test_a_run_that_is_ended_from_outside_says_so_and_leaves_nothing(self):
        self.old_copies(9)
        before = self.names()
        with subprocess.Popen([sys.executable, "-I", "-B", str(PROGRAM)], env=self.environment(SOPS_WAITS="1"),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True) as running:
            deadline = time.monotonic() + 60
            while not (self.root / "sops.waits").exists():
                self.assertIsNone(running.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            running.terminate()
            out, _ = running.communicate(timeout=30)
        self.assertEqual(running.returncode, 1, out)
        self.assertEqual(out.rstrip().splitlines()[-1], "FATAL: ended from outside by SIGTERM (the Job's deadline, or a "
                                                        "drain): nothing published, nothing removed")
        self.assertNotIn("DIAGNOSTIC-synthetic", out)
        self.assertEqual(self.names(), before)
        self.assertEqual(list((self.root / "work").iterdir()), [])

    def test_a_copies_volume_that_takes_no_more_is_said_without_a_path(self):
        with contextlib.closing(sqlite3.connect(self.source)) as db:
            db.executemany("INSERT INTO members VALUES (?, 'c0')", ((f"subject-synthetic-more-{i}",) for i in range(3000)))
            db.commit()
        self.old_copies(9)
        before = self.names()
        # No file may grow past a little more than the registry: the copy in the clear fits, what sops writes does not.
        code, out = self.run_copy(file_limit=self.source.stat().st_size + 8192)
        self.assertNotEqual(code, 0)
        self.assertEqual(out.rstrip().splitlines()[-1], "FATAL: the copies' volume is full or cannot be written (EFBIG): "
                                                        "nothing published, nothing removed")
        self.assertEqual(self.names(), before)
        os.chmod(self.root / "copies", 0o555)
        try:
            if os.access(self.root / "copies", os.W_OK):
                return  # root writes where no mode allows it
            code, out = self.run_copy()
        finally:
            os.chmod(self.root / "copies", 0o755)
        self.assertNotEqual(code, 0)
        self.assertEqual(out.rstrip().splitlines()[-1], "FATAL: the copies' volume is full or cannot be written (EACCES): "
                                                        "nothing published, nothing removed")
        self.assertEqual(self.names(), before)

    def test_a_failure_that_is_not_the_volumes_is_not_said_to_be(self):
        self.old_copies(2)
        before = self.names()
        (self.root / "tools/sops").unlink()  # an image without the program: ENOENT, and the volume has room
        code, out = self.run_copy()
        self.assertNotEqual(code, 0)
        self.assertEqual(out.rstrip().splitlines()[-1], "FATAL: a step of the copy failed in the system, and not for a "
                                                        "full volume (ENOENT): nothing published, nothing removed")
        self.assertNotIn("the copies' volume is full", out)
        self.assertNotIn(str(self.root), out)
        self.assertEqual(self.names(), before)

    def test_a_damaged_registry_and_one_beyond_the_limit_are_refused(self):
        with contextlib.closing(sqlite3.connect(self.source)) as db:
            db.executemany("INSERT INTO members VALUES (?, 'c0')", ((f"subject-synthetic-more-{i}",) for i in range(3000)))
            db.commit()
        with open(self.source, "r+b") as file:
            for page in (3, 5, 7, 9):
                file.seek(4096 * page)
                file.write(b"\xff" * 16)
        code, out = self.run_copy()
        self.assertNotEqual(code, 0)
        self.assertRegex(out.rstrip().splitlines()[-1], r"\AFATAL: (SQLite cannot read the copy \(\w+\)|the copy does "
                         r"not pass SQLite's integrity check \([0-9]+ findings\)|no consistent copy of the registry in 20 "
                         r"attempts \(the last: \w+\)): nothing published, nothing removed\Z")
        self.assertEqual(self.names(), [])
        self.registry()
        with open(self.source, "ab") as file:
            file.truncate(program().LIMIT + 4096)
        code, out = self.run_copy()
        self.assertNotEqual(code, 0)
        self.assertIn("more than the", out)
        self.assertEqual(self.names(), [])
        self.assertFalse((self.root / "bao.args").exists())

    def test_a_registry_that_outgrew_the_limit_through_its_log_is_refused_after_the_copy(self):
        limit = program().LIMIT
        with contextlib.closing(sqlite3.connect(self.source, isolation_level=None)) as site:
            site.execute("PRAGMA wal_autocheckpoint=0")
            site.execute("CREATE TABLE filler(x)")
            site.execute("INSERT INTO filler VALUES (zeroblob(?))", (limit + 4 * MI,))
            self.assertLess(self.source.stat().st_size, limit)  # the check before the copy lets it pass
            code, out = self.run_copy()
        self.assertNotEqual(code, 0)
        self.assertRegex(out.rstrip().splitlines()[-1], rf"\AFATAL: the registry has [0-9]+ bytes, more than the {limit} "
                         r"that this Job's memory is sized for: nothing published, nothing removed\Z")
        self.assertNotIn("    registry: ", out)
        self.assertEqual(self.names(), [])
        self.assertFalse((self.root / "bao.args").exists())

    def test_a_registry_that_changes_while_it_is_read_at_rest_is_read_again(self):
        """The check of the file at rest, on its own: a state that differs after the copy is not accepted."""
        made = program()
        made.SOURCE, made.TRIES, made.PAUSE = str(self.source), 3, 0
        if not self.lock_source():
            self.skipTest("root: no mode keeps SQLite from making the log, so the file is never read at rest")
        target = str(self.root / "work/registry.db")
        self.assertEqual(made.snapshot(target), "as a file at rest")
        states = iter([("one",), ("two",)] * 3)
        made.state = lambda: next(states)
        with self.assertRaises(made.Fatal) as refused:
            made.snapshot(target)
        self.assertIn("the registry changed during the copy", str(refused.exception))
        made.beside = lambda: True  # a log appeared: never read as a file at rest
        made.state = lambda: self.fail("read at rest beside a log")
        with self.assertRaises(made.Fatal):
            made.snapshot(target)
        for name in os.listdir(self.root / "work"):
            os.unlink(self.root / "work" / name)


if __name__ == "__main__":
    unittest.main()
