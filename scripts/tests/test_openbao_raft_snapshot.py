"""The nightly OpenBao raft snapshot and its restore drill (security/openbao/raft-snapshot.yaml, ADR 0010).

Two halves.

Manifests: the recipient is the owner's escrow recipient, the CA is versitygw's, the CronJob's hardening and its one
projected token, the drill is suspended and isolated, the egress policies, the provision Job's policy and role, the
off-site copy leg, the Renovate hold and the deployment.

Runtime (needs docker, and fails rather than skips without it): the ConfigMaps' own scripts, under the manifests' own
image pins, against disposable OpenBao 2.6.2 servers holding synthetic data only:
  * raft-snapshot-provision-job.yaml's provision.sh provisions the role twice and refuses a drifted policy; a batch
    token carrying the policy saves a snapshot and is denied a restore, a forced restore, an af/ read and a lookup;
  * check.sh accepts a real snapshot and refuses an extra member, a bad digest and an empty SHA256SUMS;
  * encrypt.sh encrypts to exactly the given recipient (decrypts with that identity only, back to the same bytes and
    the recorded digest) and removes the plaintext even when it fails; upload.sh uploads, reads back and never
    replaces an object;
  * drill.sh, the `restore -force` proof: it inventories a "live" vault, snapshots it, restores it into a throwaway
    server with different keys, unseals that with the live key and prints MATCH; with another vault's unseal key, or
    a cluster_id that is not the live vault's, it prints MISMATCH and exits 1; no key, token, value or path name
    reaches its output.
"""
import gzip
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import unittest
import uuid

import yaml

ROOT = Path(__file__).resolve().parents[2]
OB = ROOT / "kubernetes/apps/infrastructure/security/openbao"
SNAP = OB / "raft-snapshot.yaml"
PROV = OB / "raft-snapshot-provision-job.yaml"
OFFSITE = ROOT / "kubernetes/apps/backup/backup-offsite/rclone-cronjob.yaml"
RULES = ROOT / "kubernetes/apps/infrastructure/monitoring/backup-rules.yaml"
SERVER_IMAGE = "quay.io/openbao/openbao:2.6.2@sha256:11fd73a2102cda9c55d5d881a8c3210303146a7ec1e8ac76f526e175c6d24641"


def docs(path):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def doc(path, kind, name=None):
    found = [d for d in docs(path) if d["kind"] == kind and (name is None or d["metadata"]["name"] == name)]
    assert len(found) == 1, (path.name, kind, name, len(found))
    return found[0]


def pod(cronjob):
    return cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]


def containers(p):
    return {c["name"]: c for c in p.get("initContainers", []) + p["containers"]}


SCRIPTS = doc(SNAP, "ConfigMap", "openbao-snapshot-script")["data"]
NIGHTLY = doc(SNAP, "CronJob", "openbao-snapshot")
DRILL = doc(SNAP, "CronJob", "openbao-snapshot-drill")


class Manifests(unittest.TestCase):
    def test_the_recipient_is_the_owner_escrow_recipient(self):
        env = {e["name"]: e.get("value") for e in containers(pod(NIGHTLY))["encrypt"]["env"]}
        self.assertEqual(env["RECIPIENT"], (ROOT / "scripts/escrow/recipient.txt").read_text().strip())

    def test_the_versitygw_ca_is_talos_backups_copy(self):
        ours = doc(SNAP, "ConfigMap", "openbao-snapshot-versitygw-ca")["data"]["ca.pem"]
        theirs = doc(ROOT / "kubernetes/apps/backup/talos-backup/versitygw-ca.yaml", "ConfigMap")["data"]["ca.pem"]
        self.assertEqual(ours, theirs)

    def test_nightly_schedule_and_hardening(self):
        spec = NIGHTLY["spec"]
        self.assertEqual((spec["schedule"], spec["timeZone"], spec["concurrencyPolicy"]), ("30 0 * * *", "Etc/UTC", "Forbid"))
        job = spec["jobTemplate"]["spec"]
        self.assertEqual((job["backoffLimit"], job["activeDeadlineSeconds"]), (1, 600))
        self.assertNotIn("ttlSecondsAfterFinished", job)  # a failed Job must outlive the alert that reads it
        p = pod(NIGHTLY)
        self.assertEqual(p["serviceAccountName"], "openbao-snapshot")
        self.assertIs(p["automountServiceAccountToken"], False)
        self.assertEqual([c["name"] for c in p["initContainers"]], ["snapshot", "encrypt"])
        self.assertEqual([c["name"] for c in p["containers"]], ["upload"])
        for c in containers(p).values():
            sc = c["securityContext"]
            self.assertIs(sc["readOnlyRootFilesystem"], True, c["name"])
            self.assertIs(sc["allowPrivilegeEscalation"], False, c["name"])
            self.assertEqual(sc["capabilities"], {"drop": ["ALL"]}, c["name"])
        self.assertEqual(containers(p)["snapshot"]["image"], SERVER_IMAGE)
        self.assertEqual(containers(p)["encrypt"]["image"], re.search(
            r'SOPS_IMAGE="([^"]+)"', (ROOT / "scripts/specpulse-backup.sh").read_text()).group(1))
        self.assertEqual(containers(p)["upload"]["image"], "rclone/rclone:1.76.1")
        work = next(v for v in p["volumes"] if v["name"] == "work")
        self.assertEqual(work["emptyDir"]["medium"], "Memory")

    def test_every_container_writes_only_to_its_memory_volume(self):
        # read-only root filesystems: temp files and HOME go to /work (the drill's restore stages its upload in
        # os.TempDir()); the runtime tests run each script with exactly these env values and no /tmp
        for cj in (NIGHTLY, DRILL):
            for c in containers(pod(cj)).values():
                env = {e["name"]: e.get("value") for e in c["env"]}
                self.assertEqual((env.get("TMPDIR"), env.get("HOME")), ("/work", "/work"), c["name"])
                self.assertIn({"name": "work", "mountPath": "/work"}, c["volumeMounts"], c["name"])

    def test_the_projected_token_reaches_the_snapshot_container_only(self):
        p = pod(NIGHTLY)
        (vol,) = [v for v in p["volumes"] if "projected" in v]
        self.assertEqual(vol["projected"]["sources"], [{"serviceAccountToken": {"path": "token", "expirationSeconds": 600}}])
        users = [c["name"] for c in containers(p).values() if any(m["name"] == vol["name"] for m in c["volumeMounts"])]
        self.assertEqual(users, ["snapshot"])
        sa = doc(SNAP, "ServiceAccount", "openbao-snapshot")
        self.assertIs(sa["automountServiceAccountToken"], False)
        # the uploader key is the upload container's alone
        for c in containers(p).values():
            refs = {e["valueFrom"]["secretKeyRef"]["name"] for e in c.get("env", []) if "valueFrom" in e}
            self.assertEqual(refs, {"openbao-snapshots-uploader"} if c["name"] == "upload" else set(), c["name"])

    def test_the_drill_is_suspended_isolated_and_operator_only(self):
        spec = DRILL["spec"]
        self.assertIs(spec["suspend"], True)
        self.assertEqual(spec["schedule"], "0 0 31 2 *")
        p = pod(DRILL)
        self.assertIs(p["automountServiceAccountToken"], False)
        self.assertIs(doc(SNAP, "ServiceAccount", "openbao-snapshot-drill")["automountServiceAccountToken"], False)
        (c,) = p["containers"]
        self.assertEqual(c["image"], SERVER_IMAGE)
        self.assertEqual(c["command"], ["/bin/sh", "/scripts/drill.sh"])
        secrets = {v["secret"]["secretName"] for v in p["volumes"] if "secret" in v}
        self.assertEqual(secrets, {"openbao-tls", "openbao-keys", "openbao-breakglass-token"})
        work = next(v for v in p["volumes"] if v["name"] == "work")
        self.assertEqual(work["emptyDir"]["medium"], "Memory")
        hcl = SCRIPTS["drill.sh"]
        self.assertIn('address         = "127.0.0.1:$PORT"', hcl)
        self.assertNotIn("service_registration", hcl)

    def egress(self, name):
        cnp = doc(SNAP, "CiliumNetworkPolicy", name)
        self.assertEqual(cnp["spec"]["endpointSelector"], {"matchLabels": {"app.kubernetes.io/name": name}})
        self.assertEqual(cnp["spec"]["ingressDeny"], [{"fromEntities": ["all"]}])
        egress = cnp["spec"]["egress"]
        self.assertEqual(egress[0]["toEndpoints"], [{"matchLabels": {"k8s:io.kubernetes.pod.namespace": "kube-system",
                                                                     "k8s-app": "kube-dns"}}])
        return cnp, egress[1:]

    def test_nightly_egress_is_dns_openbao_and_versitygw_only(self):
        cnp, rest = self.egress("openbao-snapshot")
        self.assertEqual(rest[0]["toEndpoints"][0]["matchLabels"]["app.kubernetes.io/name"], "openbao")
        self.assertEqual(rest[0]["toPorts"], [{"ports": [{"port": "8200", "protocol": "TCP"}]}])
        self.assertEqual(rest[1], {"toCIDRSet": [{"cidr": "192.168.1.225/32"}],
                                   "toPorts": [{"ports": [{"port": "7070", "protocol": "TCP"}]}]})
        self.assertEqual(len(rest), 2)
        # a `world` deny would override the versitygw allow (an egressDeny wins over an egress allow)
        self.assertNotIn("toEntities", json.dumps(cnp["spec"]["egressDeny"]))

    def test_drill_egress_is_dns_and_openbao_0_only(self):
        _, rest = self.egress("openbao-snapshot-drill")
        self.assertEqual(len(rest), 1)
        self.assertEqual(rest[0]["toEndpoints"][0]["matchLabels"]["statefulset.kubernetes.io/pod-name"], "openbao-0")
        self.assertEqual(rest[0]["toPorts"], [{"ports": [{"port": "8200", "protocol": "TCP"}]}])

    def test_provision_policy_is_the_snapshot_save_only(self):
        src = doc(PROV, "ConfigMap")["data"]["provision.sh"]
        heredoc = re.search(r"bao policy write \"\$POLICY\" - <<'EOF'\n(.*?)\nEOF", src, re.S).group(1)
        norm = re.sub(r"\s", "", re.sub(r"(?m)^\s*#.*$", "", heredoc))
        self.assertEqual(norm, 'path"sys/storage/raft/snapshot"{capabilities=["read"]}')
        self.assertIn(f"BASELINE='{norm}'", src)
        self.assertIn('DESIRED="$BASELINE"', src)
        for field in ("token_type=batch", "token_ttl=5m", "token_max_ttl=5m", "token_no_default_policy=true",
                      'bound_service_account_names="$SA"', 'bound_service_account_namespaces="$NS"'):
            self.assertIn(field, src)
        job = doc(PROV, "Job")
        self.assertEqual(job["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/force"], "enabled")
        self.assertEqual(job["spec"]["ttlSecondsAfterFinished"], 86400)

    def test_offsite_leg_copies_immutably_with_the_reader_key(self):
        cj = doc(OFFSITE, "CronJob")
        script = pod(cj)["containers"][0]["args"][0]
        leg = re.search(r"openbao_leg\(\) \{(.*?)\n\s*\}\n", script, re.S).group(1)
        self.assertIn("rclone copy obsrc:openbao-snapshots gdrive-crypt:openbao-snapshots --immutable", leg)
        self.assertEqual(re.findall(r"\brclone (\w+)", leg), ["copy"])  # never sync, move, purge or delete
        self.assertNotIn("--delete", leg)
        self.assertIn("openbao_leg || RC=1", script)
        (vol,) = [v for v in pod(cj)["volumes"] if v["name"] == "openbao-snapshots-reader"]
        self.assertEqual(vol["secret"]["secretName"], "openbao-snapshots-reader")
        self.assertIs(vol["secret"]["optional"], True)

    def test_offsite_leg_fails_closed_without_its_key_or_its_ca(self):
        if not shutil.which("docker"):
            raise AssertionError("docker is required")
        script = pod(doc(OFFSITE, "CronJob"))["containers"][0]["args"][0]
        fn = re.search(r"(openbao_leg\(\) \{.*?\n\s*\}\n)", script, re.S).group(1)
        with tempfile.TemporaryDirectory() as d:
            k = Path(d) / "k"
            k.mkdir()
            (k / "access_key_id").write_text("id")
            (k / "secret_access_key").write_text("secret")

            def leg(mount, env):
                return docker("run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}", *HARDENED,
                              *(["-v", f"{k}:/etc/openbao-snapshots-reader:ro"] if mount else []),
                              *[x for e in env for x in ("-e", e)], "--entrypoint", "/bin/sh", RCLONE_IMAGE, "-c",
                              fn + "openbao_leg", check=False, timeout=120)
            r = leg(False, ["RCLONE_CA_CERT=/etc/ssl/certs/ca-certificates.crt"])
            self.assertEqual(r.returncode, 1)
            self.assertIn("FATAL: Secret openbao-snapshots-reader is not mounted", r.stdout)
            r = leg(True, [])
            self.assertEqual(r.returncode, 1)
            self.assertIn("FATAL: no CA bundle", r.stdout)

    def test_alerts_watch_the_nightly_and_not_the_drill(self):
        rules = {r["alert"]: r for g in doc(RULES, "PrometheusRule")["spec"]["groups"] for r in g["rules"] if "alert" in r}
        for name in ("OpenBaoSnapshotStale", "OpenBaoSnapshotFailed"):
            self.assertIn('cronjob="openbao-snapshot"', rules[name]["expr"])
        self.assertIn("absent(", rules["OpenBaoSnapshotStale"]["expr"])
        self.assertIn('job_name=~"openbao-snapshot-[0-9]+"', rules["OpenBaoSnapshotFailed"]["expr"])

    def test_renovate_holds_the_server_image(self):
        rules = json.loads((ROOT / "renovate.json").read_text())["packageRules"]
        hold = [r for r in rules if r.get("matchFileNames") == [str(SNAP.relative_to(ROOT))]]
        self.assertEqual(len(hold), 1)
        self.assertEqual((hold[0]["matchPackageNames"], hold[0]["enabled"]), (["quay.io/openbao/openbao"], False))

    def test_deployed(self):
        k = yaml.safe_load((OB / "kustomization.yaml").read_text())["resources"]
        self.assertIn(SNAP.name, k)
        self.assertIn(PROV.name, k)


# ---------------------------------------------------------------------------------------------------- runtime
SOPS_IMAGE = containers(pod(NIGHTLY))["encrypt"]["image"]
RCLONE_IMAGE = containers(pod(NIGHTLY))["upload"]["image"]
HARDENED = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
_B32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _bech32(hrp, data):
    def polymod(values):
        chk = 1
        for v in values:
            top = chk >> 25
            chk = (chk & 0x1FFFFFF) << 5 ^ v
            for i, g in enumerate((0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)):
                chk ^= g if (top >> i) & 1 else 0
        return chk
    acc = bits = 0
    five = []
    for b in data:
        acc, bits = (acc << 8) | b, bits + 8
        while bits >= 5:
            bits -= 5
            five.append((acc >> bits) & 31)
    if bits:
        five.append((acc << (5 - bits)) & 31)
    expand = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]
    pm = polymod(expand + five + [0] * 6) ^ 1
    return hrp + "1" + "".join(_B32[x] for x in five + [(pm >> 5 * (5 - i)) & 31 for i in range(6)])


def age_keypair():
    """(identity, recipient) of a fresh age X25519 key: the cryptography package, else age-keygen."""
    try:
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
    except ImportError:
        exe = shutil.which("age-keygen")
        if not exe:
            raise AssertionError("an age key needs the cryptography package or age-keygen; neither is here")
        out = subprocess.run([exe], capture_output=True, text=True, check=True)
        ident = next(line for line in out.stdout.splitlines() if line.startswith("AGE-SECRET-KEY-"))
        recip = re.search(r"age1[0-9a-z]+", out.stdout + out.stderr).group(0)
        return ident, recip
    key = X25519PrivateKey.generate()
    raw = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pub = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return _bech32("age-secret-key-", raw).upper(), _bech32("age", pub)


def docker(*args, check=True, timeout=300, input=None):
    r = subprocess.run(["docker", *args], capture_output=True, text=input is None or isinstance(input, str),
                       timeout=timeout, input=input)
    if check and r.returncode != 0:
        raise AssertionError(f"docker {' '.join(args[:3])}... exit {r.returncode}: {r.stdout}{r.stderr}")
    return r


class Vault:
    """A disposable single-node raft OpenBao on a private docker network, synthetic data only."""

    def __init__(self, net, node_id):
        self.name = f"obsnap-{node_id}-{uuid.uuid4().hex[:10]}"
        hcl = (f'storage "raft" {{\n  path = "/raft"\n  node_id = "{node_id}"\n}}\n'
               'listener "tcp" {\n  address = "0.0.0.0:8200"\n  tls_disable = true\n}\n'
               f'api_addr = "http://{self.name}:8200"\ncluster_addr = "http://{self.name}:8201"\ndisable_mlock = true\n')
        docker("run", "-d", "--rm", "--name", self.name, "--network", net, "--user", "100:1000", *HARDENED,
               "--tmpfs", "/raft:uid=100,gid=1000,mode=0700", "--tmpfs", "/tmp:uid=100,gid=1000",
               "--entrypoint", "sh", SERVER_IMAGE, "-c",
               f"printf '%s' '{hcl}' > /tmp/bao.hcl && exec bao server -config=/tmp/bao.hcl")
        self.token = None
        for _ in range(60):
            if self.bao("status", check=False).returncode == 2:
                break
            time.sleep(1)
        else:
            raise AssertionError("OpenBao did not start: " + docker("logs", self.name, check=False).stderr[-2000:])
        init = json.loads(self.bao("operator", "init", "-key-shares=1", "-key-threshold=1", "-format=json").stdout)
        self.unseal_key, self.token = init["unseal_keys_b64"][0], init["root_token"]
        self.bao("operator", "unseal", self.unseal_key)
        for _ in range(60):
            if '"is_self": true' in self.bao("read", "-format=json", "sys/leader", check=False).stdout:
                break
            time.sleep(1)
        self.cluster_id = json.loads(self.bao("status", "-format=json").stdout)["cluster_id"]

    def bao(self, *args, check=True, token=None, input=None):
        env = ["-e", "BAO_ADDR=http://127.0.0.1:8200"]
        tok = token or self.token
        if tok:
            env += ["-e", f"BAO_TOKEN={tok}"]
        return docker("exec", *(["-i"] if input is not None else []), *env, self.name, "bao", *args,
                      check=check, input=input)

    def stop(self):
        docker("rm", "-fv", self.name, check=False)


def run_script(net, container, script, work, extra_mounts=(), env=(), rw_mounts=(), timeout=300):
    """Run a script as the manifest's `container` runs it: its image, its plain env values (`env` overrides them),
    a read-only root filesystem and /work as the ONLY writable path, like the pod's memory volume. No /tmp."""
    args = ["run", "--rm", "--network", net, "--user", f"{os.getuid()}:{os.getgid()}", *HARDENED,
            "-v", f"{work}:/work"]
    for host, ctr in extra_mounts:
        args += ["-v", f"{host}:{ctr}:ro"]
    for host, ctr in rw_mounts:
        args += ["-v", f"{host}:{ctr}"]
    over = dict(e.split("=", 1) for e in env)
    for e in container.get("env", []):
        if "value" in e and e["name"] not in over:
            args += ["-e", f"{e['name']}={e['value']}"]
    for k, v in over.items():
        args += ["-e", f"{k}={v}"]
    return docker(*args, "--entrypoint", "/bin/sh", container["image"], f"/scripts/{script}", check=False,
                  timeout=timeout)


class Runtime(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("docker"):
            raise AssertionError("docker is required: the snapshot scripts are proven against real OpenBao servers")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.scripts = cls.dir / "scripts"
        cls.scripts.mkdir()
        for name, body in list(SCRIPTS.items()) + [("provision.sh", doc(PROV, "ConfigMap")["data"]["provision.sh"])]:
            (cls.scripts / name).write_text(body)
            (cls.scripts / name).chmod(0o755)
        cls.net = "obsnap-" + uuid.uuid4().hex[:10]
        docker("network", "create", cls.net)
        cls.vaults = []
        try:
            cls.live = cls.vault("openbao-0")
            cls.populate(cls.live)
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def vault(cls, node_id):
        v = Vault(cls.net, node_id)
        cls.vaults.append(v)
        return v

    @classmethod
    def tearDownClass(cls):
        for v in getattr(cls, "vaults", []):
            v.stop()
        docker("network", "rm", cls.net, check=False)
        cls.tmp.cleanup()

    MARKERS = ("MARKER-VALUE-3c1f", "WITNESS-VALUE-9ab2")

    @classmethod
    def populate(cls, v):
        v.bao("secrets", "enable", "-path=af", "kv-v2")
        for path, val in (("top", "a"), ("estate/proxmox", "b"), ("estate/proxmox", cls.MARKERS[0]),
                          ("deep/x/y/z", "c"), ("relay-budget/witness", "d")):
            field = "witness" if path.endswith("witness") else "v"
            v.bao("kv", "put", "-mount=af", path, f"{field}={val}")
        v.bao("kv", "put", "-mount=af", "relay-budget/witness", f"witness={cls.MARKERS[1]}")
        v.bao("secrets", "enable", "transit")
        v.bao("write", "-f", "transit/keys/sign-a", "type=ecdsa-p256")
        v.bao("write", "-f", "transit/keys/sign-a/rotate")
        v.bao("write", "-f", "transit/keys/sign-b", "type=ed25519")
        v.bao("auth", "enable", "kubernetes")

    def workdir(self):
        d = Path(tempfile.mkdtemp(dir=self.dir))
        d.chmod(0o700)
        return d

    # ------------------------------------------------------------------ the identity
    def test_provision_then_the_policy_saves_and_nothing_else(self):
        v = self.vault("provision")
        v.bao("auth", "enable", "kubernetes")
        v.bao("secrets", "enable", "-path=af", "kv-v2")
        v.bao("kv", "put", "-mount=af", "secret", "v=x")
        mounts = [(str(self.scripts), "/scripts")]
        env = ["BAO_ADDR=http://%s:8200" % v.name, "BAO_CACERT=", f"BAO_TOKEN={v.token}"]
        job = doc(PROV, "Job")["spec"]["template"]["spec"]["containers"][0]
        for attempt in (1, 2):  # idempotent
            r = run_script(self.net, job, "provision.sh", self.workdir(), mounts, env)
            self.assertEqual(r.returncode, 0, f"run {attempt}: {r.stdout}{r.stderr}")
            self.assertIn("raft-snapshot provisioning complete", r.stdout)
        role = json.loads(v.bao("read", "-format=json", "auth/kubernetes/role/openbao-snapshot").stdout)["data"]
        self.assertEqual((role["token_type"], role["token_ttl"], role["token_max_ttl"], role["token_no_default_policy"],
                          role["token_policies"], role["bound_service_account_names"],
                          role["bound_service_account_namespaces"]),
                         ("batch", 300, 300, True, ["openbao-snapshot"], ["openbao-snapshot"], ["openbao"]))
        # a batch token of exactly that shape: the save is allowed, everything else is not
        tok = v.bao("token", "create", "-type=batch", "-policy=openbao-snapshot", "-no-default-policy", "-ttl=5m",
                    "-field=token").stdout.strip()
        self.assertEqual(v.bao("operator", "raft", "snapshot", "save", "/tmp/s.snap", token=tok, check=False).returncode, 0)
        for denied in (("operator", "raft", "snapshot", "restore", "/tmp/s.snap"),
                       ("operator", "raft", "snapshot", "restore", "-force", "/tmp/s.snap"),
                       ("read", "af/data/secret"), ("token", "lookup"),
                       ("read", "sys/storage/raft/configuration")):
            r = v.bao(*denied, token=tok, check=False)
            self.assertNotEqual(r.returncode, 0, denied)
            self.assertIn("permission denied", (r.stdout + r.stderr).lower(), denied)
        # a policy changed by hand is refused, before any write
        v.bao("policy", "write", "openbao-snapshot", "-",
              input='path "sys/storage/raft/snapshot" { capabilities = ["read", "update"] }\n')
        r = run_script(self.net, job, "provision.sh", self.workdir(), mounts, env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("REFUSING: policy openbao-snapshot", r.stderr)
        self.assertIn('"update"', v.bao("policy", "read", "openbao-snapshot").stdout)

    # ------------------------------------------------------------------ check.sh
    def snapshot_bytes(self):
        self.live.bao("operator", "raft", "snapshot", "save", "/tmp/c.snap")
        return subprocess.run(["docker", "exec", self.live.name, "cat", "/tmp/c.snap"], capture_output=True,
                              check=True, timeout=60).stdout

    def check(self, blob):
        w = self.workdir()
        (w / "s.snap").write_bytes(blob)
        return docker("run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}", *HARDENED,
                      "-v", f"{w}:/work", "-v", f"{self.scripts}:/scripts:ro", "--entrypoint", "/bin/sh",
                      SERVER_IMAGE, "-c", ". /scripts/check.sh; check_snapshot /work/s.snap /work/x", check=False)

    @staticmethod
    def retar(members):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            for name, data in members:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    def test_check_accepts_a_real_snapshot_and_refuses_damaged_ones(self):
        blob = self.snapshot_bytes()
        r = self.check(blob)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("snapshot verified: 4 members, SHA256SUMS OK", r.stdout)
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as t:
            members = [(m.name, t.extractfile(m).read()) for m in t.getmembers()]
        bad_state = [(n, d + b"x" if n == "state.bin" else d) for n, d in members]
        no_sums = [(n, b"" if n == "SHA256SUMS" else d) for n, d in members]
        for label, damaged, reason in (
                ("extra member", self.retar(members + [("extra", b"1")]), "FAIL snapshot-members"),
                ("missing member", self.retar(members[:3]), "FAIL snapshot-members"),
                ("altered state.bin", self.retar(bad_state), "FAIL snapshot-sums-verify"),
                ("empty SHA256SUMS", self.retar(no_sums), "FAIL snapshot-sums-names"),
                ("not a tar", gzip.compress(b"nope"), "FAIL snapshot-not-a-gzip-tar")):
            r = self.check(damaged)
            self.assertEqual(r.returncode, 1, label)
            self.assertIn(reason, r.stdout, label)

    # ------------------------------------------------------------------ encrypt.sh + upload.sh
    def encrypt(self, w, recipient):
        return run_script("none", containers(pod(NIGHTLY))["encrypt"], "encrypt.sh", w,
                          [(str(self.scripts), "/scripts")], [f"RECIPIENT={recipient}"])

    def upload(self, w, dest, extra_mounts=(), env=()):
        return run_script("none", containers(pod(NIGHTLY))["upload"], "upload.sh", w,
                          [(str(self.scripts), "/scripts"), *extra_mounts],
                          ["DEST=/dest/openbao-snapshots", "RCLONE_CA_CERT=", *env], rw_mounts=[(str(dest), "/dest")])

    def decrypt(self, w, name, identity):
        idf = w / "id.txt"
        idf.write_text(identity + "\n")
        r = subprocess.run(["docker", "run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
                            *HARDENED, "-v", f"{w}:/work", "-e", "SOPS_AGE_KEY_FILE=/work/id.txt", "--entrypoint",
                            "sops", SOPS_IMAGE, "decrypt", "--input-type", "json", "--output-type", "binary",
                            f"/work/{name}"], capture_output=True, timeout=120)
        idf.unlink()
        return r

    def test_encrypt_to_the_recipient_only_then_upload_immutably(self):
        import hashlib
        identity, recipient = age_keypair()
        other_identity, _ = age_keypair()
        plain = self.snapshot_bytes()
        w = self.workdir()
        (w / "openbao.snap").write_bytes(plain)
        (w / "stamp").write_text("20261220T003001Z\n")
        r = self.encrypt(w, recipient)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        name = "openbao-20261220T003001Z.snap.sops"
        self.assertFalse((w / "openbao.snap").exists(), "the plaintext must be gone")
        self.assertEqual((w / "name").read_text().strip(), name)
        envelope = json.loads((w / name).read_text())
        self.assertEqual([a["recipient"] for a in envelope["sops"]["age"]], [recipient])
        for kind in ("kms", "gcp_kms", "azure_kv", "hc_vault", "pgp"):
            self.assertFalse(envelope["sops"].get(kind), kind)
        sums = dict(reversed(line.split("  ")) for line in (w / f"{name}.sha256").read_text().splitlines())
        self.assertEqual(sums["openbao-20261220T003001Z.snap"], hashlib.sha256(plain).hexdigest())
        self.assertEqual(sums[name], hashlib.sha256((w / name).read_bytes()).hexdigest())
        ok = self.decrypt(w, name, identity)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(ok.stdout, plain)
        self.assertNotEqual(self.decrypt(w, name, other_identity).returncode, 0, "another identity must not decrypt")

        dest = self.workdir()
        cipher = (w / name).read_bytes()
        sha = (w / f"{name}.sha256").read_bytes()
        r = self.upload(w, dest)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"uploaded and read back: {name}", r.stdout)
        self.assertEqual((dest / "openbao-snapshots" / name).read_bytes(), cipher)
        self.assertEqual((dest / "openbao-snapshots" / f"{name}.sha256").read_bytes(), sha)
        self.assertEqual(sorted(p.name for p in w.iterdir()), ["name", "stamp"], "the volume is emptied after upload")
        # the same name with other bytes is never written over
        (w / name).write_bytes(cipher[:-2] + b"}\n")
        (w / f"{name}.sha256").write_text(f"{'0' * 64}  x\n{hashlib.sha256((w / name).read_bytes()).hexdigest()}  {name}\n")
        r = self.upload(w, dest)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((dest / "openbao-snapshots" / name).read_bytes(), cipher)

    def test_encrypt_removes_the_plaintext_when_it_fails(self):
        w = self.workdir()
        (w / "openbao.snap").write_bytes(b"x" * 64)
        (w / "stamp").write_text("20261220T003001Z\n")
        r = self.encrypt(w, "not-a-recipient")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse((w / "openbao.snap").exists())

    def test_encrypt_refuses_an_envelope_with_a_second_recipient(self):
        # sops takes a comma-separated list: the envelope check, not the age1 prefix check, must stop this one
        _, first = age_keypair()
        _, second = age_keypair()
        w = self.workdir()
        (w / "openbao.snap").write_bytes(b"x" * 64)
        (w / "stamp").write_text("20261220T003001Z\n")
        r = self.encrypt(w, f"{first},{second}")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("FAIL the envelope's recipients are not exactly the pinned one", r.stdout)
        self.assertEqual(sorted(p.name for p in w.iterdir()), ["stamp"], "neither the plaintext nor the envelope stays")

    def test_a_failed_read_back_publishes_no_completion_marker(self):
        # the store answers with other bytes than it was given: the Job fails, and no .sha256 says "complete"
        identity, recipient = age_keypair()
        w = self.workdir()
        (w / "openbao.snap").write_bytes(self.snapshot_bytes())
        (w / "stamp").write_text("20261220T003002Z\n")
        self.assertEqual(self.encrypt(w, recipient).returncode, 0)
        fake = self.workdir()
        (fake / "rclone").write_text('#!/bin/sh\n/usr/local/bin/rclone "$@" || exit $?\n'
                                     '[ "$3" != /work/readback ] || printf x >> /work/readback\n')
        (fake / "rclone").chmod(0o755)
        dest = self.workdir()
        r = self.upload(w, dest, [(str(fake), "/fake")],
                        ["PATH=/fake:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("FAIL read-back digest differs", r.stdout)
        name = "openbao-20261220T003002Z.snap.sops"
        self.assertTrue((dest / "openbao-snapshots" / name).exists())
        self.assertFalse((dest / "openbao-snapshots" / f"{name}.sha256").exists(), "the marker must not be published")

    def test_upload_refuses_while_the_plaintext_is_present(self):
        w = self.workdir()
        name = "openbao-20261220T003001Z.snap.sops"
        (w / "name").write_text(name + "\n")
        (w / name).write_text("{}")
        (w / f"{name}.sha256").write_text("x")
        (w / "openbao.snap").write_bytes(b"x")
        r = self.upload(w, self.workdir())
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL the plaintext snapshot is still in the volume", r.stdout)

    # ------------------------------------------------------------------ drill.sh: the restore -force proof
    def drill(self, unseal_key=None, cluster_id=None, token=None):
        keys = self.workdir()
        (keys / "unseal_key").write_text(unseal_key or self.live.unseal_key)
        (keys / "cluster_id").write_text(cluster_id or self.live.cluster_id)
        (keys / "root_token").write_text(token or self.live.token)
        for f in keys.iterdir():
            f.chmod(0o600)
        r = run_script(self.net, pod(DRILL)["containers"][0], "drill.sh", self.workdir(),
                       [(str(self.scripts), "/scripts"), (str(keys), "/keys")],
                       [f"LIVE_ADDR=http://{self.live.name}:8200", "LIVE_CACERT=",
                        "BREAKGLASS_FILE=/keys/root_token"], timeout=600)
        out = r.stdout + r.stderr
        for secret in (self.live.unseal_key, self.live.token, *self.MARKERS, "estate/proxmox", "sign-a"):
            self.assertNotIn(secret, out)
        return r

    def test_drill_restores_with_force_and_matches(self):
        r = self.drill()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("cluster_id: MATCH", r.stdout)
        self.assertIn("af paths: MATCH (live 4, restored 4, missing 0, older 0)", r.stdout)
        self.assertIn("transit keys: MATCH (live 2, restored 2)", r.stdout)
        self.assertIn("relay witness: MATCH (present)", r.stdout)
        self.assertTrue(r.stdout.rstrip().endswith("RESULT: MATCH"), r.stdout)

    def test_drill_with_another_vaults_unseal_key_is_a_mismatch(self):
        other = self.vault("other")
        r = self.drill(unseal_key=other.unseal_key)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("unseal with the live key: MISMATCH", r.stdout)
        self.assertIn("RESULT: MISMATCH", r.stdout)

    def test_drill_fails_when_a_listing_is_refused_instead_of_skipping_it(self):
        # A token that may read everything the drill needs but may not list one subtree: the listing answers 403,
        # which `bao list` reports with the same exit code as an empty folder. Skipping it would compare two
        # inventories that both lack the subtree and print MATCH.
        self.live.bao("policy", "write", "drill-partial", "-", input=(
            'path "af/metadata/*" { capabilities = ["list", "read"] }\n'
            'path "af/metadata/deep/*" { capabilities = ["deny"] }\n'
            'path "af/data/*" { capabilities = ["read"] }\n'
            'path "transit/keys" { capabilities = ["list"] }\n'
            'path "transit/keys/*" { capabilities = ["read"] }\n'
            'path "sys/storage/raft/snapshot" { capabilities = ["read"] }\n'))
        tok = self.live.bao("token", "create", "-policy=drill-partial", "-no-default-policy", "-ttl=1h",
                            "-field=token").stdout.strip()
        r = self.drill(token=tok)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("FAIL live: kv list", r.stdout)
        self.assertNotIn("RESULT: MATCH", r.stdout)

    def test_drill_refuses_a_key_file_of_another_vault(self):
        r = self.drill(cluster_id="00000000-0000-0000-0000-000000000000")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("cluster_id (live vault vs openbao-keys): MISMATCH", r.stdout)


if __name__ == "__main__":
    unittest.main()
