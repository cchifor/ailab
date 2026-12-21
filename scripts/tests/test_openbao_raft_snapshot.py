"""The nightly OpenBao raft snapshot, its off-site verifier and its restore drill (security/openbao/raft-snapshot.yaml,
backup-offsite/rclone-openbao-cronjob.yaml, ADR 0010).

Two halves.

Manifests: the recipient is the owner's escrow recipient, the CA is versitygw's, the CronJob's hardening and its one
projected token, the uploader keeps to its write-only key, the drill is suspended and isolated, the egress policies,
the provision Job's policy and role, the verifier's shape (01:00Z, the read-only key as files, never deletes), the
four alerts, the Renovate hold and the deployment, both SOPS Secrets included.

Runtime (needs docker, and fails rather than skips without it): the ConfigMaps' own scripts, under the manifests' own
image pins, against disposable OpenBao 2.6.2 servers holding synthetic data only:
  * raft-snapshot-provision-job.yaml's provision.sh provisions the role twice and refuses a drifted policy; a batch
    token carrying the policy saves a snapshot and is denied a restore, a forced restore, an af/ read and a lookup;
  * check.sh accepts a real snapshot and refuses an extra member, a bad digest and an empty SHA256SUMS;
  * encrypt.sh encrypts to exactly the given recipient (decrypts with that identity only, back to the same bytes and
    the recorded digest), names each run uniquely and removes the plaintext even when it fails; upload.sh makes two
    PUTs and nothing else, the ciphertext first, against a local endpoint that answers the write-only key as
    versitygw does (PUT only; Content-MD5 enforced; If-None-Match: * on an existing name is 412), and a bad digest or
    a replayed name fails it and replaces nothing;
  * the verifier (rclone-openbao), against local stand-in remotes and a real rclone crypt remote: it copies a verified
    pair once, refuses a digest mismatch before anything reaches the destination, fails without tonight's pair, on a
    sidecar missing past the grace period, on a failed listing, copy or cryptcheck, and only logs older orphans; it
    repairs a verified pair missing a file off-site, counted when the repair closes, and signals a verified pair it
    cannot repair (LOST) once: a `.lost-<id>` marker and one failed Job, then acknowledged until a repair closes it;
  * drill.sh, the `restore -force` proof: it inventories a "live" vault, snapshots it, restores it into a throwaway
    server with different keys, unseals that with the live key and prints MATCH; with another vault's unseal key, or
    a cluster_id that is not the live vault's, it prints MISMATCH and exits 1; no key, token, value or path name
    reaches its output.
"""
import base64
import gzip
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.parse
import uuid

import yaml

ROOT = Path(__file__).resolve().parents[2]
OB = ROOT / "kubernetes/apps/infrastructure/security/openbao"
SNAP = OB / "raft-snapshot.yaml"
PROV = OB / "raft-snapshot-provision-job.yaml"
OFFSITE_DIR = ROOT / "kubernetes/apps/backup/backup-offsite"
OFFSITE = OFFSITE_DIR / "rclone-cronjob.yaml"
VERIFY = OFFSITE_DIR / "rclone-openbao-cronjob.yaml"
RULES = ROOT / "kubernetes/apps/infrastructure/monitoring/backup-rules.yaml"
RCLONE_PIN = "rclone/rclone:1.76.1"  # the versitygw probe's pin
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
NAME_RE = r"openbao-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.snap\.sops"


def verifier():
    return doc(VERIFY, "CronJob", "rclone-openbao")


def verifier_script():
    return pod(verifier())["containers"][0]["args"][0]


class Manifests(unittest.TestCase):
    def test_the_recipient_is_the_owner_escrow_recipient(self):
        env = {e["name"]: e.get("value") for e in containers(pod(NIGHTLY))["encrypt"]["env"]}
        self.assertEqual(env["RECIPIENT"], (ROOT / "scripts/escrow/recipient.txt").read_text().strip())

    def test_openbao_has_its_own_copy_of_the_versitygw_ca(self):
        # as backup-offsite and talos-backup each have theirs: ConfigMap versitygw-ca in its own file, deployed
        ours = doc(OB / "versitygw-ca.yaml", "ConfigMap", "versitygw-ca")
        self.assertEqual(ours["metadata"]["namespace"], "openbao")
        for ns in ("talos-backup", "backup-offsite"):
            theirs = doc(ROOT / f"kubernetes/apps/backup/{ns}/versitygw-ca.yaml", "ConfigMap", "versitygw-ca")
            self.assertEqual(ours["data"]["ca.pem"], theirs["data"]["ca.pem"], ns)
        (vol,) = [v for v in pod(NIGHTLY)["volumes"] if v["name"] == "versitygw-ca"]
        self.assertEqual(vol["configMap"]["name"], "versitygw-ca")
        self.assertIn("versitygw-ca.yaml", yaml.safe_load((OB / "kustomization.yaml").read_text())["resources"])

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
        self.assertEqual(containers(p)["upload"]["image"], RCLONE_PIN)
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

    def test_upload_keeps_to_the_write_only_key(self):
        # Secret openbao-snapshots-uploader may PutObject and AbortMultipartUpload only: no List, Get or Head. So
        # every rclone call is a copyto from the volume to the bucket with the key's three flags, and none is
        # --immutable (that HEADs the destination) or a read-back.
        calls = [ln.strip() for ln in SCRIPTS["upload.sh"].splitlines() if ln.strip().startswith("rclone ")]
        self.assertEqual(len(calls), 2, calls)
        for c in calls:
            self.assertRegex(c, r'^rclone copyto "\$W/\$NAME(\.sha256)?" "\$DEST/\$NAME(\.sha256)?" ')
            for flag in ("--s3-no-check-bucket", "--s3-no-head", "--no-check-dest"):
                self.assertIn(flag, c)
            self.assertNotIn("--immutable", c)
            # If-None-Match: * on both (a replay or collision gets 412); Content-MD5 is rclone's own on a single-part
            # upload, so nothing may turn it off; no other header, metadata or tag (a tagged PUT is refused)
            self.assertIn('--header-upload "If-None-Match: *"', c)
            rest = c.replace('--header-upload "If-None-Match: *"', "")
            for banned in ("--header", "--metadata", " -M", "tagging", "--s3-disable-checksum", "--s3-upload-cutoff",
                           "--s3-chunk-size"):
                self.assertNotIn(banned, rest)
        self.assertTrue(calls[0].startswith('rclone copyto "$W/$NAME" '), "the ciphertext first, its sidecar last")

    def test_the_nightly_offsite_job_has_no_openbao_leg(self):
        # the verifier and copy is its own CronJob (rclone-openbao): the 04:00 job's 22h deadline and 48h staleness
        # bound are too slow for it, and its failure must not hide behind BackupOffsiteSyncStale
        self.assertFalse("openbao" in OFFSITE.read_text().lower(), "rclone-cronjob.yaml still mentions openbao")

    def test_the_verifier_runs_at_01z_with_the_reader_key_as_files(self):
        cj = verifier()
        self.assertEqual(cj["metadata"]["namespace"], "backup-offsite")
        spec = cj["spec"]
        self.assertEqual((spec["schedule"], spec["timeZone"], spec["concurrencyPolicy"]), ("0 1 * * *", "Etc/UTC", "Forbid"))
        self.assertFalse(spec.get("suspend", False))
        job = spec["jobTemplate"]["spec"]
        self.assertEqual(job["activeDeadlineSeconds"], 900)
        self.assertNotIn("ttlSecondsAfterFinished", job)  # a failed Job must outlive the alert that reads it
        p = pod(cj)
        self.assertEqual(p["restartPolicy"], "Never")
        self.assertIs(p["automountServiceAccountToken"], False)
        self.assertIs(p["securityContext"]["runAsNonRoot"], True)
        (c,) = p["containers"]
        self.assertEqual(c["image"], RCLONE_PIN)
        self.assertEqual(c["command"], ["/bin/sh", "-c"])
        # no key in the environment: the one value from the API is the Job's name (a lost pair signals once per Job)
        self.assertEqual([(e["name"], e["valueFrom"]) for e in c.get("env", []) if "valueFrom" in e],
                         [("OB_JOB", {"fieldRef": {"fieldPath": "metadata.labels['batch.kubernetes.io/job-name']"}})])
        self.assertIs(c["securityContext"]["readOnlyRootFilesystem"], True)
        vols = {v["name"]: v for v in p["volumes"]}
        (reader,) = [v for v in vols.values() if v.get("secret", {}).get("secretName") == "openbao-snapshots-reader"]
        self.assertNotIn("optional", reader["secret"])  # wired: without the key the run fails, it is not skipped
        mounts = {m["name"]: m for m in c["volumeMounts"]}
        self.assertIs(mounts[reader["name"]]["readOnly"], True)
        self.assertEqual(vols[mounts["cache"]["name"]]["emptyDir"]["medium"], "Memory")
        self.assertEqual(mounts["cache"]["mountPath"], "/tmp")

    def test_the_verifier_checks_before_it_copies_and_never_deletes(self):
        s = verifier_script()
        for banned in ("rclone sync", "rclone delete", "rclone purge", "rclone move", "--delete", "--ca-cert",
                       "--max-delete"):
            self.assertNotIn(banned, s)
        self.assertIn("export RCLONE_CA_CERT=/tmp/ca-bundle.pem", s)  # the combined bundle, as the other legs
        digest = s.index('sha256sum "$V/$c"')
        copy = s.index('rclone copyto "$V/$c" "$DST/$c" $FLAGS')
        sidecar = s.index('rclone copyto "$V/$c.sha256" "$DST/$c.sha256" $FLAGS')
        check = s.index('rclone cryptcheck "$V" "$DST" --one-way --files-from')
        marker = s.index('rclone copyto "$V/$c.verified" "$DST/$c.verified" $FLAGS')
        self.assertLess(digest, copy)
        self.assertLess(copy, sidecar)
        self.assertLess(sidecar, check)
        self.assertLess(check, marker)
        self.assertIn('grep -qxF "$c.verified" /tmp/dst.list', s)  # done = the marker, never the names alone
        self.assertIn('FLAGS="--immutable ', s)
        writes = re.findall(r'rclone copyto (\S+) "\$DST/(\S+)"([^;|}]*)', s)
        self.assertEqual(sorted(d for _, d, _ in writes),  # ciphertext, sidecar, .verified, repair, repaired, lost, restored
                         sorted(['$c', '$c.sha256', '$c.verified', '$R', '$c.repaired-${r#"$c".repair-}', '$1.lost-$JOB',
                                 '$c.restored-${l#"$c".lost-}']))
        for src, dst, rest in writes:
            self.assertIn("$FLAGS", rest, f"every write off-site is --immutable: {dst}")
        for ln in s.splitlines():
            if "rclone " in ln and not ln.strip().startswith("#"):
                self.assertNotIn("|", ln.replace("||", ""), ln)  # a pipe would hide rclone's exit status

    def test_alerts_watch_the_nightly_and_the_verifier_and_not_the_drill(self):
        rules = {r["alert"]: r for g in doc(RULES, "PrometheusRule")["spec"]["groups"] for r in g["rules"] if "alert" in r}
        for name in ("OpenBaoSnapshotStale", "OpenBaoSnapshotFailed"):
            self.assertIn('namespace="openbao", cronjob="openbao-snapshot"', rules[name]["expr"])
        for name in ("OpenBaoSnapshotVerifyFailed", "OpenBaoSnapshotUnverified"):
            self.assertIn('namespace="backup-offsite", cronjob="rclone-openbao"', rules[name]["expr"])
        for name in ("OpenBaoSnapshotStale", "OpenBaoSnapshotUnverified"):
            self.assertIn("absent(", rules[name]["expr"])
            self.assertIn("> 93600", rules[name]["expr"])  # 26h
        self.assertIn('job_name=~"openbao-snapshot-[0-9]+"', rules["OpenBaoSnapshotFailed"]["expr"])
        self.assertIn('job_name=~"rclone-openbao-[0-9]+"', rules["OpenBaoSnapshotVerifyFailed"]["expr"])
        self.assertEqual(rules["OpenBaoSnapshotVerifyFailed"].get("for", "0m"), "0m")  # immediate
        for name in ("OpenBaoSnapshotFailed", "OpenBaoSnapshotVerifyFailed"):
            self.assertIn(") or vector(0))", rules[name]["expr"])  # a run that fails before any success still pages

    def test_renovate_holds_the_server_image(self):
        rules = json.loads((ROOT / "renovate.json").read_text())["packageRules"]
        hold = [r for r in rules if r.get("matchFileNames") == [str(SNAP.relative_to(ROOT))]]
        self.assertEqual(len(hold), 1)
        self.assertEqual((hold[0]["matchPackageNames"], hold[0]["enabled"]), (["quay.io/openbao/openbao"], False))

    def test_deployed(self):
        k = yaml.safe_load((OB / "kustomization.yaml").read_text())["resources"]
        for name in (SNAP.name, PROV.name, "openbao-snapshots-uploader.sops.yaml"):
            self.assertIn(name, k)
        k = yaml.safe_load((OFFSITE_DIR / "kustomization.yaml").read_text())["resources"]
        for name in (VERIFY.name, "openbao-snapshots-reader.sops.yaml"):
            self.assertIn(name, k)


# ---------------------------------------------------------------------------------------------------- runtime
SOPS_IMAGE = containers(pod(NIGHTLY))["encrypt"]["image"]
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


class EnforcingS3:
    """A local S3 endpoint that answers the uploader key as versitygw does (the operator's live checks and probes,
    2026-12-20): a PUT of an object is the only call allowed (a GET, HEAD, listing, delete, bucket call or tagged PUT
    is 403); Content-MD5 is enforced (a wrong one is 400 BadDigest and stores nothing); `If-None-Match: *` on an
    existing name is 412 PreconditionFailed and keeps the first body. It also REQUIRES both headers on every PUT, so
    a client that stops sending either fails here. `corrupt` makes every digest check fail, as bytes changed on the
    way would. Plain HTTP on 127.0.0.1; every request is recorded."""

    def __init__(self):
        self.objects, self.requests, self.corrupt = {}, [], False
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def reply(self, code, err=None, etag=None):
                body = (f'<?xml version="1.0" encoding="UTF-8"?><Error><Code>{err}</Code><Message>{err}</Message>'
                        f'</Error>').encode() if err else b""
                self.send_response(code)
                if etag:
                    self.send_header("ETag", f'"{etag}"')
                if body:
                    self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def deny(self):
                self.body()
                outer.requests.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}))
                self.reply(403, "AccessDenied")

            do_GET = do_HEAD = do_DELETE = do_POST = deny

            def do_PUT(self):
                data = self.body()
                h = {k.lower(): v for k, v in self.headers.items()}
                outer.requests.append(("PUT", self.path, h))
                url = urllib.parse.urlsplit(self.path)
                bucket, _, key = url.path.lstrip("/").partition("/")
                if not key or url.query not in ("", "x-id=PutObject") or "x-amz-tagging" in h:
                    return self.reply(403, "AccessDenied")
                md5 = hashlib.md5(data + (b"!" if outer.corrupt else b""))
                if h.get("content-md5") != base64.b64encode(md5.digest()).decode():
                    return self.reply(400, "BadDigest")
                if h.get("if-none-match") != "*":
                    return self.reply(400, "StandInRequiresIfNoneMatch")
                if url.path in outer.objects:
                    return self.reply(412, "PreconditionFailed")
                outer.objects[url.path] = data
                self.reply(200, etag=md5.hexdigest())

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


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

    def transit_fp(self, key_json, version):
        w = self.workdir()
        (w / "k.json").write_text(key_json)
        return docker("run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}", *HARDENED,
                      "-v", f"{w}:/work", "-v", f"{self.scripts}:/scripts:ro", "--entrypoint", "/bin/sh", SERVER_IMAGE,
                      "-c", f'. /scripts/check.sh; transit_fp /work/k.json {version}', check=False)

    def test_transit_fingerprint_is_the_latest_versions_own_public_key(self):
        # the drill compares these; a fingerprint of nothing, or of another version's key, must never be produced
        js = self.live.bao("read", "-format=json", "transit/keys/sign-a").stdout  # ecdsa-p256, rotated: versions 1, 2
        lines = js.splitlines()
        pk = [ln for ln in lines if '"public_key": "' in ln]
        self.assertEqual(len(pk), 2)
        for version, line in ((2, pk[1]), (1, pk[0])):
            r = self.transit_fp(js, version)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(r.stdout.strip(), hashlib.sha256((line + "\n").encode()).hexdigest(), version)
        without = "\n".join(ln for ln in lines if ln != pk[1]) + "\n"  # version 2 lost its public key
        for label, doc_, version in (("no public key in the latest version", without, 2),
                                     ("the latest version is not there", js, 3)):
            r = self.transit_fp(doc_, version)
            self.assertNotEqual(r.returncode, 0, label + ": " + r.stdout)
            self.assertEqual(r.stdout.strip(), "", label)
        # a symmetric key has no public key: its type stands in, and the latest version is compared beside it
        if "transit-fp/" not in self.live.bao("secrets", "list").stdout:
            self.live.bao("secrets", "enable", "-path=transit-fp", "transit")
        self.live.bao("write", "-f", "transit-fp/keys/sym", "type=aes256-gcm96")
        r = self.transit_fp(self.live.bao("read", "-format=json", "transit-fp/keys/sym").stdout, 1)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "symmetric-aes256-gcm96"), r.stderr)
        r = self.transit_fp(js.replace('"type": "ecdsa-p256"', '"type": "something-new"'), 2)
        self.assertNotEqual(r.returncode, 0, "an unknown key type fails closed")

    # ------------------------------------------------------------------ encrypt.sh + upload.sh
    def encrypt(self, w, recipient):
        return run_script("none", containers(pod(NIGHTLY))["encrypt"], "encrypt.sh", w,
                          [(str(self.scripts), "/scripts")], [f"RECIPIENT={recipient}"])

    def upload(self, w, store):
        """upload.sh under the manifest's own env and remote (obs:openbao-snapshots), pointed at `store`."""
        return run_script("host", containers(pod(NIGHTLY))["upload"], "upload.sh", w, [(str(self.scripts), "/scripts")],
                          [f"RCLONE_CONFIG_OBS_ENDPOINT=http://127.0.0.1:{store.port}", "RCLONE_CA_CERT=",
                           "RCLONE_CONFIG_OBS_ACCESS_KEY_ID=stand-in", "RCLONE_CONFIG_OBS_SECRET_ACCESS_KEY=stand-in"])

    def store(self):
        st = EnforcingS3()
        self.addCleanup(st.stop)
        return st

    def encrypted(self, stamp="20261220T003002Z"):
        w = self.workdir()
        (w / "openbao.snap").write_bytes(self.snapshot_bytes())
        (w / "stamp").write_text(stamp + "\n")
        self.assertEqual(self.encrypt(w, age_keypair()[1]).returncode, 0)
        return w, (w / "name").read_text().strip()

    def decrypt(self, w, name, identity):
        idf = w / "id.txt"
        idf.write_text(identity + "\n")
        r = subprocess.run(["docker", "run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
                            *HARDENED, "-v", f"{w}:/work", "-e", "SOPS_AGE_KEY_FILE=/work/id.txt", "--entrypoint",
                            "sops", SOPS_IMAGE, "decrypt", "--input-type", "json", "--output-type", "binary",
                            f"/work/{name}"], capture_output=True, timeout=120)
        idf.unlink()
        return r

    def test_encrypt_to_the_recipient_only_then_upload_write_only(self):
        identity, recipient = age_keypair()
        other_identity, _ = age_keypair()
        plain = self.snapshot_bytes()
        w = self.workdir()
        (w / "openbao.snap").write_bytes(plain)
        (w / "stamp").write_text("20261220T003001Z\n")
        r = self.encrypt(w, recipient)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((w / "openbao.snap").exists(), "the plaintext must be gone")
        name = (w / "name").read_text().strip()
        self.assertRegex(name, "^" + NAME_RE + "$")
        self.assertTrue(name.startswith("openbao-20261220T003001Z-"), name)
        envelope = json.loads((w / name).read_text())
        self.assertEqual([a["recipient"] for a in envelope["sops"]["age"]], [recipient])
        for kind in ("kms", "gcp_kms", "azure_kv", "hc_vault", "pgp"):
            self.assertFalse(envelope["sops"].get(kind), kind)
        sums = dict(reversed(line.split("  ")) for line in (w / f"{name}.sha256").read_text().splitlines())
        self.assertEqual(list(sums), [name[:-len(".sops")], name])
        self.assertEqual(sums[name[:-len(".sops")]], hashlib.sha256(plain).hexdigest())
        self.assertEqual(sums[name], hashlib.sha256((w / name).read_bytes()).hexdigest())
        ok = self.decrypt(w, name, identity)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(ok.stdout, plain)
        self.assertNotEqual(self.decrypt(w, name, other_identity).returncode, 0, "another identity must not decrypt")

        st = self.store()
        cipher = (w / name).read_bytes()
        sha = (w / f"{name}.sha256").read_bytes()
        r = self.upload(w, st)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # its remote is in the environment: rclone keeps its config in memory and prints no missing-file notice
        self.assertNotIn("Config file", r.stdout + r.stderr)
        # two PUTs, the ciphertext first, each with its Content-MD5 and If-None-Match: *, and nothing else: no
        # bucket check, no HEAD, no listing, no read-back, no tags
        self.assertEqual([(m, urllib.parse.urlsplit(p).path) for m, p, _ in st.requests],
                         [("PUT", f"/openbao-snapshots/{name}"), ("PUT", f"/openbao-snapshots/{name}.sha256")])
        for (_, _, h), body in zip(st.requests, (cipher, sha)):
            self.assertEqual(h["content-md5"], base64.b64encode(hashlib.md5(body).digest()).decode())
            self.assertEqual(h["if-none-match"], "*")
            self.assertNotIn("x-amz-tagging", h)
        self.assertEqual(st.objects, {f"/openbao-snapshots/{name}": cipher, f"/openbao-snapshots/{name}.sha256": sha})
        # the log carries both local digests (the operator's comparison point)
        self.assertIn(f"uploaded {name} ({len(cipher)} bytes, plaintext sha256 {sums[name[:-5]]}, "
                      f"ciphertext sha256 {sums[name]}) and {name}.sha256", r.stdout)
        self.assertEqual(sorted(p.name for p in w.iterdir()), ["name", "stamp"], "the volume is emptied after upload")

    def test_each_run_gets_its_own_name(self):
        # two runs never ask for the same name, even within one second (If-None-Match would refuse the second: 412)
        names = []
        for _ in range(2):
            w = self.workdir()
            (w / "openbao.snap").write_bytes(b"x" * 64)
            (w / "stamp").write_text("20261220T003001Z\n")
            r = self.encrypt(w, age_keypair()[1])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            names.append((w / "name").read_text().strip())
        self.assertNotEqual(names[0], names[1])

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

    def test_a_bad_digest_fails_the_job_and_publishes_no_sidecar(self):
        # bytes changed on the way: the store refuses the ciphertext with 400 BadDigest and keeps nothing; the Job
        # fails (OpenBaoSnapshotFailed) and the sidecar, the completion marker, is never sent
        w, name = self.encrypted()
        st = self.store()
        st.corrupt = True
        r = self.upload(w, st)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("BadDigest", r.stdout + r.stderr)
        self.assertEqual(st.objects, {})
        self.assertEqual({urllib.parse.urlsplit(p).path for _, p, _ in st.requests}, {f"/openbao-snapshots/{name}"})

    def test_a_replayed_name_gets_412_and_replaces_nothing(self):
        # a replay or a name collision: If-None-Match: * makes the store keep the first body, and the Job fails
        w, name = self.encrypted()
        st = self.store()
        first = (w / name).read_bytes()
        self.assertEqual(self.upload(w, st).returncode, 0)
        sidecar = st.objects[f"/openbao-snapshots/{name}.sha256"]
        # other bytes under the same name, with a sidecar that matches them, so upload.sh's own check passes
        other = b'{"other": "ciphertext"}\n'
        (w / name).write_bytes(other)
        (w / f"{name}.sha256").write_text(f"{'0' * 64}  {name[:-5]}\n{hashlib.sha256(other).hexdigest()}  {name}\n")
        r = self.upload(w, st)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PreconditionFailed", r.stdout + r.stderr)
        self.assertEqual(st.objects, {f"/openbao-snapshots/{name}": first, f"/openbao-snapshots/{name}.sha256": sidecar})

    def test_upload_refuses_while_the_plaintext_is_present(self):
        w = self.workdir()
        name = "openbao-20261220T003001Z-0a1b2c3d.snap.sops"
        (w / "name").write_text(name + "\n")
        (w / name).write_text("{}")
        (w / f"{name}.sha256").write_text("x")
        (w / "openbao.snap").write_bytes(b"x")
        st = self.store()
        r = self.upload(w, st)
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL the plaintext snapshot is still in the volume", r.stdout)
        self.assertEqual(st.requests, [])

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



class OffsiteVerifier(unittest.TestCase):
    """rclone-openbao's own script against local stand-ins: the source bucket is a read-only directory, the
    destination a real rclone crypt remote over a directory (gdrive-crypt is one over Drive). OB_NOW pins the clock
    to 2026-12-22T00:40:00Z, ten minutes after the 00:30Z run."""
    NOW = 1797900000
    # logs every call, then runs the real rclone; FAIL=cryptcheck makes that one call fail, FAILON=<text> every call
    # naming it; DUP=<name> lists that destination name twice, as Drive can hold two files under one name
    LOGGING = ('#!/bin/sh\necho "$*" >> /tmp/calls\n'
               '[ "${FAIL:-}" != "$1" ] || { echo "stand-in: $1 failed"; exit 1; }\n'
               'case "$*" in *"${FAILON:-//none//}"*) echo "stand-in: ${FAILON} failed"; exit 1;; esac\n'
               'if [ -n "${DUP:-}" ] && [ "$1" = lsf ] && [ "$2" = tcrypt:openbao-snapshots ]; then\n'
               '  /usr/local/bin/rclone "$@" || exit $?; echo "$DUP"; exit 0; fi\n'
               'exec /usr/local/bin/rclone "$@"\n')

    @classmethod
    def setUpClass(cls):
        if not shutil.which("docker"):
            raise AssertionError("docker is required: the verifier is proven against real rclone")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.password = docker("run", "--rm", "--network", "none", "--entrypoint", "rclone", RCLONE_PIN, "obscure",
                              uuid.uuid4().hex).stdout.strip()
        cls.fake = cls.dir / "fake"
        cls.fake.mkdir()
        (cls.fake / "rclone").write_text(cls.LOGGING)
        (cls.fake / "rclone").chmod(0o755)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def box(self):
        d = Path(tempfile.mkdtemp(dir=self.dir))
        d.chmod(0o700)
        return d

    def bucket(self):
        b = self.box() / "openbao-snapshots"
        b.mkdir()
        return b

    def put(self, src, ago, sidecar=True, corrupt=False):
        """A pair as upload.sh leaves it, stamped `ago` seconds before NOW; corrupt = the stored ciphertext differs
        from its sidecar's digest."""
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.NOW - ago))
        name = f"openbao-{stamp}-{uuid.uuid4().hex[:8]}.snap.sops"
        data = os.urandom(4096)
        (src / name).write_bytes(data + (b"x" if corrupt else b""))
        if sidecar:
            (src / f"{name}.sha256").write_text(f"{'0' * 64}  {name[:-5]}\n{hashlib.sha256(data).hexdigest()}  {name}\n")
        return name

    def env(self):
        return ["-e", "HOME=/tmp", "-e", "OB_SRC=/src/openbao-snapshots", "-e", "OB_DST=tcrypt:openbao-snapshots",
                "-e", f"OB_NOW={self.NOW}", "-e", "RCLONE_CONFIG_TCRYPT_TYPE=crypt",
                "-e", "RCLONE_CONFIG_TCRYPT_REMOTE=/dst", "-e", f"RCLONE_CONFIG_TCRYPT_PASSWORD={self.password}"]

    def verify(self, src, dst, dst_ro=False, env=(), fake=False):
        """One run; each call is its own Job unless env names one (OB_JOB=<the same name> is that Job's retry)."""
        tmp = self.box()
        args = ["run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}", *HARDENED,
                "-v", f"{tmp}:/tmp", "-v", f"{src.parent}:/src:ro", "-v", f"{dst}:/dst" + (":ro" if dst_ro else ""),
                *self.env(), "-e", f"OB_JOB={self.job()}", *[x for e in env for x in ("-e", e)]]
        if fake:
            args += ["-v", f"{self.fake}:/fake:ro",
                     "-e", "PATH=/fake:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"]
        r = docker(*args, "--entrypoint", "/bin/sh", RCLONE_PIN, "-c", verifier_script(), check=False, timeout=180)
        calls = (tmp / "calls").read_text().splitlines() if (tmp / "calls").exists() else []
        return r, calls

    def offsite(self, dst):
        """The destination's names, decrypted through the crypt remote."""
        r = docker("run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}", *HARDENED,
                   "-v", f"{dst}:/dst:ro", "--tmpfs", "/tmp", *self.env(), "--entrypoint", "rclone", RCLONE_PIN,
                   "lsf", "-R", "--files-only", "tcrypt:openbao-snapshots", check=False)
        return sorted(r.stdout.split()) if r.returncode == 0 else []

    @staticmethod
    def job():
        """A Job name as the CronJob controller or the runbook's `create job` gives it, the ones the alert watches."""
        return f"rclone-openbao-{uuid.uuid4().int % 10**10}"

    def cat(self, dst, name):
        """One destination file's content, decrypted through the crypt remote."""
        return docker("run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}", *HARDENED,
                      "-v", f"{dst}:/dst:ro", "--tmpfs", "/tmp", *self.env(), "--entrypoint", "rclone", RCLONE_PIN,
                      "cat", f"tcrypt:openbao-snapshots/{name}").stdout

    def restore(self, dst, name, data):
        """Writes one file back to the destination through the crypt remote, as a file restored from Drive's trash."""
        box = self.box()
        (box / name).write_bytes(data)
        docker("run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}", *HARDENED,
               "-v", f"{dst}:/dst", "-v", f"{box}:/in:ro", "--tmpfs", "/tmp", *self.env(), "--entrypoint", "rclone",
               RCLONE_PIN, "copyto", f"/in/{name}", f"tcrypt:openbao-snapshots/{name}")

    def drop(self, dst, name):
        """Deletes one file of the destination through the crypt remote, as a lost or removed Drive file."""
        docker("run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}", *HARDENED,
               "-v", f"{dst}:/dst", "--tmpfs", "/tmp", *self.env(), "--entrypoint", "rclone", RCLONE_PIN,
               "deletefile", f"tcrypt:openbao-snapshots/{name}")

    def test_tonights_pair_is_verified_copied_and_checked_once(self):
        src, dst = self.bucket(), self.box()
        old = self.put(src, 2 * 86400)
        new = self.put(src, 10 * 60)
        r, calls = self.verify(src, dst, fake=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.offsite(dst), sorted([old, f"{old}.sha256", f"{old}.verified",
                                                    new, f"{new}.sha256", f"{new}.verified"]))
        self.assertNotIn(new, "".join(p.name for p in dst.rglob("*")), "the destination holds only crypt names")
        # per pair: download both, then (after the local digest check) the ciphertext, the sidecar, the cryptcheck,
        # and the marker last
        self.assertEqual([c.split()[0] for c in calls], ["lsf", "lsf"] + (["copyto"] * 4 + ["cryptcheck", "copyto"]) * 2)
        self.assertEqual(calls[7].split()[1:3], [f"/tmp/verify/{old}.verified", f"tcrypt:openbao-snapshots/{old}.verified"])
        self.assertEqual(calls[2].split()[1:3], [f"/src/openbao-snapshots/{old}", f"/tmp/verify/{old}"])
        self.assertEqual(calls[4].split()[1:3], [f"/tmp/verify/{old}", f"tcrypt:openbao-snapshots/{old}"])
        self.assertIn("--immutable", calls[4].split())
        self.assertIn(f"verified and copied: {new}", r.stdout)
        # a second run finds both pairs off-site and touches neither
        r, calls = self.verify(src, dst, fake=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([c.split()[0] for c in calls], ["lsf", "lsf"])
        self.assertIn("0 new", r.stdout)

    def test_a_digest_mismatch_fails_before_anything_reaches_the_destination(self):
        src, dst = self.bucket(), self.box()
        good = self.put(src, 10 * 60)
        bad = self.put(src, 2 * 3600, corrupt=True)
        r, calls = self.verify(src, dst, fake=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"MISMATCH {bad}: the ciphertext's sha256 is not its sidecar's; nothing copied", r.stdout)
        self.assertEqual(self.offsite(dst), [good, f"{good}.sha256", f"{good}.verified"])  # the good pair still goes
        self.assertFalse([c for c in calls if f"tcrypt:openbao-snapshots/{bad}" in c], calls)

    def test_an_older_mismatch_is_logged_but_does_not_keep_the_verifier_red(self):
        # only the admin key could delete it: failing on it every night would hide every later good night
        src, dst = self.bucket(), self.box()
        bad = self.put(src, 2 * 86400, corrupt=True)
        good = self.put(src, 10 * 60)
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"MISMATCH {bad} (older than", r.stdout)
        self.assertIn("older mismatches 1", r.stdout)
        self.assertEqual(self.offsite(dst), [good, f"{good}.sha256", f"{good}.verified"])

    def test_no_pair_from_tonight_fails(self):
        src, dst = self.bucket(), self.box()
        last = self.put(src, 86400 + 600)  # yesterday's 00:30Z: tonight's never came
        ahead = self.put(src, -2 * 86400)  # a complete pair stamped in the future must not stand in for it
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("FAIL no complete snapshot newer than", r.stdout)
        self.assertIn(f"future: {ahead}", r.stdout)
        self.assertEqual(self.offsite(dst), [last, f"{last}.sha256", f"{last}.verified"])  # what there is still goes
        r, _ = self.verify(self.bucket(), self.box())
        self.assertEqual(r.returncode, 1, "an empty bucket: " + r.stdout + r.stderr)

    def test_the_newest_ciphertext_without_its_sidecar_fails_after_the_grace_period(self):
        src = self.bucket()
        self.put(src, 2 * 3600)
        late = self.put(src, 40 * 60, sidecar=False)
        r, _ = self.verify(src, self.box())
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"FAIL the newest snapshot {late} has no sidecar after 1800s", r.stdout)
        # within the grace period it is an upload in progress: not copied, not a failure
        src, dst = self.bucket(), self.box()
        done = self.put(src, 2 * 3600)
        busy = self.put(src, 5 * 60, sidecar=False)
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"in progress: {busy}", r.stdout)
        self.assertEqual(self.offsite(dst), [done, f"{done}.sha256", f"{done}.verified"])

    def test_older_orphans_and_foreign_objects_are_counted_not_copied_and_do_not_fail(self):
        src, dst = self.bucket(), self.box()
        orphan = self.put(src, 3 * 86400, sidecar=False)
        lone = self.put(src, 4 * 86400)
        (src / lone).unlink()  # a sidecar whose ciphertext is gone
        (src / "notes.txt").write_text("x")
        good = self.put(src, 10 * 60)
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("orphans 2 (left in place: only the admin key deletes)", r.stdout)
        self.assertIn("foreign 1", r.stdout)
        self.assertEqual(self.offsite(dst), [good, f"{good}.sha256", f"{good}.verified"])
        self.assertNotIn(orphan, r.stdout.replace(f"orphan: {orphan}", ""))

    def test_a_failed_listing_copy_or_check_fails_the_run(self):
        src = self.bucket()
        self.put(src, 10 * 60)
        r, _ = self.verify(src, self.box(), env=["OB_SRC=/src/no-such-bucket"])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("FATAL: cannot list /src/no-such-bucket", r.stdout)
        r, _ = self.verify(src, self.box(), dst_ro=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("FAIL copy", r.stdout)
    def test_a_failed_cryptcheck_is_checked_again_until_it_passes(self):
        # both copies land, then the check fails: the pair has no marker, so the Job's retry and every later run check
        # it again (and fail) instead of skipping it by its names; once a check passes the marker lands
        src, dst = self.bucket(), self.box()
        name = self.put(src, 10 * 60)
        for attempt in (1, 2):
            r, calls = self.verify(src, dst, env=["FAIL=cryptcheck"], fake=True)
            self.assertEqual(r.returncode, 1, f"attempt {attempt}: {r.stdout}{r.stderr}")
            self.assertIn(f"FAIL cryptcheck {name}", r.stdout)
            self.assertIn("cryptcheck", [c.split()[0] for c in calls])
            self.assertEqual(self.offsite(dst), [name, f"{name}.sha256"], "no marker without a passed check")
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.offsite(dst), [name, f"{name}.sha256", f"{name}.verified"])

    def test_a_verified_pair_missing_a_file_offsite_is_copied_and_checked_again(self):
        # a pair is done only while its ciphertext, its sidecar AND its marker are all off-site: what is gone after a
        # verified run is copied again and cryptchecked under a repair marker, closed only by that check; the verified
        # marker is kept, never rewritten, and the run says, apart from routine progress, what was lost
        for gone in ([".sha256"], [""], ["", ".sha256"]):
            src, dst = self.bucket(), self.box()
            name = self.put(src, 10 * 60)
            r, _ = self.verify(src, dst)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            for suffix in gone:
                self.drop(dst, name + suffix)
            r, calls = self.verify(src, dst, fake=True)
            self.assertEqual(r.returncode, 0, f"{gone}: {r.stdout}{r.stderr}")
            core, repairs, repaired = self.split(dst, name)
            self.assertEqual(core, [name, f"{name}.sha256", f"{name}.verified"], gone)
            self.assertEqual((len(repairs), repaired), (1, repairs), f"{gone}: one repair, closed")
            self.assertIn("cryptcheck", [c.split()[0] for c in calls], gone)
            self.assertFalse([c for c in calls if c.split()[0] == "copyto" and c.split()[2].endswith(".verified")],
                             f"{gone}: the marker is not rewritten: {calls}")
            self.assertIn(f"WARN lost off-site after verification: {' '.join(name + s for s in gone)}", r.stdout)
            self.assertIn(f"copied again and checked: {name} (its marker kept)", r.stdout)
            self.assertIn("repaired 1", r.stdout)
            r, calls = self.verify(src, dst, fake=True)
            self.assertEqual([c.split()[0] for c in calls], ["lsf", "lsf"], f"{gone}: whole again, skipped")

    def test_a_repair_whose_cryptcheck_fails_is_checked_again_until_it_passes(self):
        # the repair marker, written before the copy, keeps the pair from being skipped by its names until a check
        # passes: a failed check of a re-copied file is never covered by the old marker
        src, dst = self.bucket(), self.box()
        name = self.put(src, 10 * 60)
        self.assertEqual(self.verify(src, dst)[0].returncode, 0)
        self.drop(dst, f"{name}.sha256")
        r, _ = self.verify(src, dst, env=["FAIL=cryptcheck"], fake=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"FAIL cryptcheck {name}", r.stdout)
        self.assertIn(f"WARN lost off-site after verification: {name}.sha256", r.stdout)
        self.assertIn("; repaired 0;", r.stdout, "a repair is counted when it closes, not when it is found")
        core, repairs, repaired = self.split(dst, name)
        self.assertEqual((core, len(repairs), repaired), ([name, f"{name}.sha256", f"{name}.verified"], 1, []))
        r, calls = self.verify(src, dst, fake=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("cryptcheck", [c.split()[0] for c in calls], "all three names are there, yet it is checked")
        self.assertEqual(self.split(dst, name)[1:], (repairs, repairs), "the pending repair is closed")
        self.assertIn(f"copied again and checked: {name}", r.stdout)
        self.assertIn("; repaired 1;", r.stdout, "the closing run counts it")

    def test_a_kept_marker_attesting_other_bytes_fails_and_copies_nothing(self):
        # both files gone off-site, and the bucket's pair rewritten (only the admin key could): the kept marker attests
        # other bytes, so nothing is copied under it
        src, dst = self.bucket(), self.box()
        name = self.put(src, 10 * 60)
        self.assertEqual(self.verify(src, dst)[0].returncode, 0)
        self.drop(dst, name)
        self.drop(dst, f"{name}.sha256")
        data = os.urandom(4096)
        (src / name).write_bytes(data)
        (src / f"{name}.sha256").write_text(f"{'0' * 64}  {name[:-5]}\n{hashlib.sha256(data).hexdigest()}  {name}\n")
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"FAIL marker hash mismatch {name}", r.stdout)
        self.assertEqual(self.offsite(dst), [f"{name}.verified"])

    def lost_once(self, src, dst, name, found):
        """A new loss: this Job fails, writes ONE <name>.lost-<id> attesting `found`, and so does its retry (the same
        Job: the alert reads the Job, which fails only when both attempts do); the next Job logs it as acknowledged,
        counts it and passes. Returns the lost marker's content."""
        job = self.job()
        before = self.ids(self.offsite(dst), name, "lost")
        for attempt in (1, 2):
            r, _ = self.verify(src, dst, env=[f"OB_JOB={job}"])
            self.assertEqual(r.returncode, 1, f"attempt {attempt}: {r.stdout}{r.stderr}")
            self.assertIn(f"FAIL LOST off-site after verification: {name}", r.stdout)
            self.assertIn("; lost 1 (acknowledged 0);", r.stdout)
            self.assertEqual([i for i in self.ids(self.offsite(dst), name, "lost") if i not in before], [job])
        lid = job
        body = self.cat(dst, f"{name}.lost-{lid}")
        self.assertIn(found, body)
        self.assertIn(f"job {job}\n", body)
        for night in (1, 2):
            r, calls = self.verify(src, dst, fake=True)
            self.assertEqual(r.returncode, 0, f"night {night}: {r.stdout}{r.stderr}")
            self.assertIn(f"LOST (acknowledged): {name}", r.stdout)
            self.assertIn("; lost 1 (acknowledged 1);", r.stdout, "never silently absorbed: counted every night")
            self.assertEqual(self.ids(self.offsite(dst), name, "lost"), sorted(before + [lid]), "one signal, one marker")
            self.assertFalse([c for c in calls if c.split()[0] == "copyto" and f"tcrypt:openbao-snapshots/{name}" in c],
                             f"nothing written for an acknowledged loss: {calls}")
        return body

    def gone(self, src, dst, ago=2 * 86400):
        """A verified pair whose sidecar is lost off-site and whose pair left the bucket: (its name, its bucket bytes)."""
        name = self.put(src, ago)
        self.put(src, 10 * 60)
        self.assertEqual(self.verify(src, dst)[0].returncode, 0)
        saved = {n: (src / n).read_bytes() for n in (name, f"{name}.sha256")}
        self.drop(dst, f"{name}.sha256")
        for n in saved:
            (src / n).unlink()
        return name, saved

    def test_a_retry_that_repairs_the_pair_still_fails_the_job_that_signalled(self):
        # the pair comes back between the two attempts: the retry repairs it and closes the loss, but its Job signalled
        # the loss, so it fails too: a Job that succeeds on retry would never reach the alert
        src, dst = self.bucket(), self.box()
        name, saved = self.gone(src, dst)
        job = self.job()
        self.assertEqual(self.verify(src, dst, env=[f"OB_JOB={job}"])[0].returncode, 1)
        for n, b in saved.items():
            (src / n).write_bytes(b)
        r, _ = self.verify(src, dst, env=[f"OB_JOB={job}"])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"copied again and checked: {name}", r.stdout)
        self.assertIn(f"FAIL this Job ({job}) signalled a loss in an earlier attempt: {name}.lost-{job}", r.stdout)
        self.assertEqual(self.ids(self.offsite(dst), name, "restored"), [job])
        r, calls = self.verify(src, dst, fake=True)
        self.assertEqual((r.returncode, [c.split()[0] for c in calls]), (0, ["lsf", "lsf"]), r.stdout)

    def test_overlapping_jobs_that_both_signal_both_fail(self):
        # a manual Job overlapping the scheduled one: both list before either writes, both write; neither retry may
        # acknowledge the other's marker into a success, so both Jobs fail (two signals, never none)
        src, dst = self.bucket(), self.box()
        name, _ = self.gone(src, dst)
        a, b = self.job(), self.job()
        self.assertEqual(self.verify(src, dst, env=[f"OB_JOB={a}"])[0].returncode, 1)
        self.restore(dst, f"{name}.lost-{b}", self.cat(dst, f"{name}.lost-{a}").replace(a, b).encode())
        for job in (a, b):
            r, _ = self.verify(src, dst, env=[f"OB_JOB={job}"])
            self.assertEqual(r.returncode, 1, f"{job}: {r.stdout}{r.stderr}")
            self.assertIn(f"FAIL this Job ({job}) signalled", r.stdout)
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("; lost 1 (acknowledged 1);", r.stdout)

    def test_a_run_the_alert_does_not_watch_signals_nothing_for_a_watched_job(self):
        # a run without a Job name, or one whose name the alert does not match, fails on a new loss and writes no
        # marker: its failure pages nobody, so it must not use up the signal; a hand-made marker with another id counts
        # for nothing either; the next watched Job signals
        src, dst = self.bucket(), self.box()
        name, _ = self.gone(src, dst)
        self.restore(dst, f"{name}.lost-manual", b"lost by hand\njob manual\n")
        for job in ("", "rclone-openbao-manual"):
            r, _ = self.verify(src, dst, env=[f"OB_JOB={job}"])
            self.assertEqual(r.returncode, 1, f"{job!r}: {r.stdout}{r.stderr}")
            self.assertIn("is not a watched Job: no marker", r.stdout)
            self.assertEqual(self.ids(self.offsite(dst), name, "lost"), ["manual"])
        self.lost_once(src, dst, name, "gone from the bucket")

    def test_a_marker_that_cannot_be_written_signals_again_next_night(self):
        src, dst = self.bucket(), self.box()
        name, _ = self.gone(src, dst)
        r, _ = self.verify(src, dst, env=["FAILON=.lost-"], fake=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"FAIL lost marker {name}", r.stdout)
        self.assertEqual(self.ids(self.offsite(dst), name, "lost"), [])
        self.lost_once(src, dst, name, "gone from the bucket")

    def test_a_lost_pair_whose_verified_marker_is_gone_too_stays_lost_until_verified_again(self):
        # its .verified lost off-site as well: the open loss still counts it, and holds the hash the bucket's bytes must
        # match; other bytes under its name stay lost, the verified ones are verified again and close the loss
        src, dst = self.bucket(), self.box()
        name, saved = self.gone(src, dst)
        self.lost_once(src, dst, name, "gone from the bucket")
        self.drop(dst, f"{name}.verified")
        self.drop(dst, name)  # nothing left off-site for a cryptcheck to catch other bytes with: only the loss's hash
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"LOST (acknowledged): {name}: gone from the bucket; off-site it lacks {name} {name}.sha256 "
                      f"{name}.verified", r.stdout)
        data = os.urandom(4096)
        (src / name).write_bytes(data)
        (src / f"{name}.sha256").write_text(f"{'0' * 64}  {name[:-5]}\n{hashlib.sha256(data).hexdigest()}  {name}\n")
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"LOST (acknowledged): {name}: its loss attests other bytes", r.stdout)
        self.assertNotIn(f"{name}.verified", self.offsite(dst))
        (src / f"{name}.sha256").write_bytes(saved[f"{name}.sha256"])  # other bytes under the original sidecar
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"LOST (acknowledged): {name}: its bucket pair mismatches its sidecar", r.stdout)
        self.assertIn("; lost 1 (acknowledged 1);", r.stdout, "the open loss stays counted, not an older mismatch")
        for n, b in saved.items():
            (src / n).write_bytes(b)
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"verified and copied: {name} (ciphertext sha256 {hashlib.sha256(saved[name]).hexdigest()}), its loss closed",
                      r.stdout)
        self.assertIn("; repaired 1; lost 0 (acknowledged 0);", r.stdout)
        names = self.offsite(dst)
        self.assertIn(f"{name}.verified", names)
        self.assertEqual(self.ids(names, name, "restored"), self.ids(names, name, "lost"))

    def test_a_recent_lost_pair_with_other_bytes_fails_every_run_within_24h(self):
        # within 24h a pair whose bucket bytes are not the verified ones fails nightly, as a kept marker's mismatch does:
        # an acknowledged loss must not let a recent pair pass unverified
        src, dst = self.bucket(), self.box()
        name, _ = self.gone(src, dst, ago=2 * 3600)
        self.lost_once(src, dst, name, "gone from the bucket")
        self.drop(dst, f"{name}.verified")
        data = os.urandom(4096)
        (src / name).write_bytes(data)
        (src / f"{name}.sha256").write_text(f"{'0' * 64}  {name[:-5]}\n{hashlib.sha256(data).hexdigest()}  {name}\n")
        for night in (1, 2):
            r, _ = self.verify(src, dst)
            self.assertEqual(r.returncode, 1, f"night {night}: {r.stdout}{r.stderr}")
            self.assertIn(f"FAIL loss hash mismatch {name}", r.stdout)
            self.assertNotIn(f"{name}.verified", self.offsite(dst))

    def test_a_failed_verified_write_keeps_the_loss_open(self):
        # a lost pair whose .verified is gone too is verified again: its new .verified lands before the loss closes, so
        # a failed write leaves the loss open (and its hash in force) for the next run, never an untracked pair
        src, dst = self.bucket(), self.box()
        name, saved = self.gone(src, dst)
        self.lost_once(src, dst, name, "gone from the bucket")
        (lid,) = self.ids(self.offsite(dst), name, "lost")
        self.drop(dst, f"{name}.verified")
        for n, b in saved.items():
            (src / n).write_bytes(b)
        r, _ = self.verify(src, dst, env=[f"FAILON={name}.verified"], fake=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.ids(self.offsite(dst), name, "restored"), [], "the loss stays open")
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.ids(self.offsite(dst), name, "restored"), [lid])

    def test_a_restored_pair_that_is_lost_again_without_its_verified_signals_with_the_recorded_hash(self):
        # a loss closed once, then the .verified and a file are lost off-site and the pair leaves the bucket: the new
        # loss is signalled once (not a nightly marker-read failure), carrying the hash the closed loss recorded
        src, dst = self.bucket(), self.box()
        name, saved = self.gone(src, dst)
        sha = hashlib.sha256(saved[name]).hexdigest()
        self.lost_once(src, dst, name, "gone from the bucket")
        for n, b in saved.items():
            (src / n).write_bytes(b)
        self.assertEqual(self.verify(src, dst)[0].returncode, 0)
        self.drop(dst, f"{name}.verified")
        self.drop(dst, f"{name}.sha256")
        for n in saved:
            (src / n).unlink()
        body = self.lost_once(src, dst, name, "gone from the bucket")
        self.assertIn(f"ciphertext sha256 {sha}, cryptcheck OK", body)

    def test_a_closed_loss_still_holds_the_hash_when_the_verified_marker_is_gone(self):
        # restored once, then its .verified and both files are lost off-site while the bucket holds other, consistent
        # bytes under its name: the closed loss's recorded hash still rules, so they are a new loss, never verified afresh
        src, dst = self.bucket(), self.box()
        name, saved = self.gone(src, dst)
        self.lost_once(src, dst, name, "gone from the bucket")
        for n, b in saved.items():
            (src / n).write_bytes(b)
        self.assertEqual(self.verify(src, dst)[0].returncode, 0)
        for n in (name, f"{name}.sha256", f"{name}.verified"):
            self.drop(dst, n)
        data = os.urandom(4096)
        (src / name).write_bytes(data)
        (src / f"{name}.sha256").write_text(f"{'0' * 64}  {name[:-5]}\n{hashlib.sha256(data).hexdigest()}  {name}\n")
        body = self.lost_once(src, dst, name, f"its loss attests other bytes: the bucket's ciphertext sha256 "
                                              f"{hashlib.sha256(data).hexdigest()}")
        self.assertIn(f"ciphertext sha256 {hashlib.sha256(saved[name]).hexdigest()}, cryptcheck OK", body)
        self.assertNotIn(f"{name}.verified", self.offsite(dst))

    def test_verifying_a_lost_pair_again_closes_its_open_repair_too(self):
        # a repair whose check failed, then the pair left the bucket (LOST, open repair) and its .verified was lost too;
        # the original bytes come back: the new verification closes the loss AND the repair, counted once
        src, dst = self.bucket(), self.box()
        name = self.put(src, 2 * 86400)
        self.put(src, 10 * 60)
        self.assertEqual(self.verify(src, dst)[0].returncode, 0)
        saved = {n: (src / n).read_bytes() for n in (name, f"{name}.sha256")}
        self.drop(dst, f"{name}.sha256")
        self.assertEqual(self.verify(src, dst, env=["FAIL=cryptcheck"], fake=True)[0].returncode, 1)
        for n in saved:
            (src / n).unlink()
        self.lost_once(src, dst, name, "gone from the bucket")
        self.drop(dst, f"{name}.verified")
        for n, b in saved.items():
            (src / n).write_bytes(b)
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("; repaired 1;", r.stdout)
        names = self.offsite(dst)
        self.assertEqual(self.ids(names, name, "repaired"), self.ids(names, name, "repair"), "the repair is closed")
        self.assertEqual(self.ids(names, name, "restored"), self.ids(names, name, "lost"))
        r, calls = self.verify(src, dst, fake=True)
        self.assertEqual((r.returncode, [c.split()[0] for c in calls]), (0, ["lsf", "lsf"]), r.stdout)

    def test_the_loss_closes_before_the_repair_so_a_failed_close_leaves_an_open_repair(self):
        src, dst = self.bucket(), self.box()
        name, saved = self.gone(src, dst)
        self.lost_once(src, dst, name, "gone from the bucket")
        for n, b in saved.items():
            (src / n).write_bytes(b)
        r, _ = self.verify(src, dst, env=["FAILON=.repaired-"], fake=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("; repaired 0;", r.stdout)
        names = self.offsite(dst)
        self.assertEqual(self.ids(names, name, "restored"), self.ids(names, name, "lost"))
        self.assertEqual((len(self.ids(names, name, "repair")), self.ids(names, name, "repaired")), (1, []))
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("; repaired 1;", r.stdout)

    def test_a_duplicated_name_offsite_fails_and_nothing_is_trusted_or_closed(self):
        # Drive can hold two files under one name; a check would pass against one of them while the other stays
        src, dst = self.bucket(), self.box()
        name = self.put(src, 10 * 60)
        self.assertEqual(self.verify(src, dst)[0].returncode, 0)
        r, calls = self.verify(src, dst, env=[f"DUP={name}"], fake=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"FAIL duplicate names off-site for {name}", r.stdout)
        self.assertEqual([c.split()[0] for c in calls], ["lsf", "lsf"])
        # most of all once the pair has left the bucket, where nothing can check it again
        self.put(src, 5 * 60)
        (src / name).unlink()
        (src / f"{name}.sha256").unlink()
        r, _ = self.verify(src, dst, env=[f"DUP={name}.sha256"], fake=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"FAIL duplicate names off-site for {name}", r.stdout)
        r, _ = self.verify(src, dst, env=[f"DUP=sub/{name}\nsub/{name}"], fake=True)  # listed twice, in a subdirectory
        self.assertEqual(r.returncode, 0, f"a name elsewhere is not this pair's: {r.stdout}{r.stderr}")

    def test_a_lost_file_whose_pair_left_the_bucket_signals_once(self):
        src, dst = self.bucket(), self.box()
        old = self.put(src, 2 * 86400)
        new = self.put(src, 10 * 60)
        sha = hashlib.sha256((src / old).read_bytes()).hexdigest()
        self.assertEqual(self.verify(src, dst)[0].returncode, 0)
        self.drop(dst, f"{old}.sha256")
        (src / old).unlink()
        (src / f"{old}.sha256").unlink()
        body = self.lost_once(src, dst, old, f"gone from the bucket; off-site it lacks {old}.sha256")
        self.assertIn(f"ciphertext sha256 {sha}, cryptcheck OK", body, "the kept marker's hash is attested")
        self.assertNotIn(new, self.verify(src, dst)[0].stdout)

    def test_an_open_repair_whose_pair_left_the_bucket_signals_once(self):
        # a re-copied file whose check failed stays unverified: once its pair has left the bucket nothing can check it,
        # and all three names off-site must not pass for a verified pair
        src, dst = self.bucket(), self.box()
        name = self.put(src, 2 * 86400)
        self.put(src, 10 * 60)
        self.assertEqual(self.verify(src, dst)[0].returncode, 0)
        self.drop(dst, f"{name}.sha256")
        self.assertEqual(self.verify(src, dst, env=["FAIL=cryptcheck"], fake=True)[0].returncode, 1)
        (rid,) = self.split(dst, name)[1]
        (src / name).unlink()
        (src / f"{name}.sha256").unlink()
        self.lost_once(src, dst, name, f"gone from the bucket; off-site it lacks nothing; open repair {name}.repair-{rid}")

    def test_an_older_verified_pair_that_cannot_be_repaired_signals_once(self):
        # older than 24h, what only the admin key could undo fails ONE Job, never every night: a kept marker attesting
        # other bytes, or a bucket pair that no longer matches its own sidecar; the lost marker names both hashes
        for rewrite in (True, False):
            src, dst = self.bucket(), self.box()
            name = self.put(src, 2 * 86400)
            self.put(src, 10 * 60)
            kept = hashlib.sha256((src / name).read_bytes()).hexdigest()
            self.assertEqual(self.verify(src, dst)[0].returncode, 0)
            self.drop(dst, name)
            data = os.urandom(4096)
            (src / name).write_bytes(data)
            got = hashlib.sha256(data).hexdigest()
            if rewrite:
                (src / f"{name}.sha256").write_text(f"{'0' * 64}  {name[:-5]}\n{got}  {name}\n")
                found = f"its kept marker attests other bytes: the bucket's ciphertext sha256 {got}"
            else:
                found = f"its bucket pair mismatches its sidecar: ciphertext sha256 {got}, sidecar {kept}"
            body = self.lost_once(src, dst, name, found)
            self.assertIn(f"ciphertext sha256 {kept}, cryptcheck OK", body, f"rewrite={rewrite}")
            self.assertNotIn(name, self.offsite(dst), "nothing copied under the kept marker")

    def test_a_repair_closes_the_loss_and_a_new_loss_signals_again(self):
        # the pair comes back to the bucket (the admin key restored it): the repair that closes the pair closes the loss
        # too, so a later loss of the same pair is a new loss with its own signal, never covered by the first
        src, dst = self.bucket(), self.box()
        name = self.put(src, 2 * 86400)
        self.put(src, 10 * 60)
        self.assertEqual(self.verify(src, dst)[0].returncode, 0)
        saved = {n: (src / n).read_bytes() for n in (name, f"{name}.sha256")}
        self.drop(dst, f"{name}.sha256")
        for n in saved:
            (src / n).unlink()
        self.lost_once(src, dst, name, "gone from the bucket")
        (first,) = self.ids(self.offsite(dst), name, "lost")
        for n, b in saved.items():
            (src / n).write_bytes(b)  # the same bytes under a new modtime, as a re-upload leaves them
        r, calls = self.verify(src, dst, fake=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse([c for c in calls if c.split()[0] == "copyto" and c.split()[2] == f"tcrypt:openbao-snapshots/{name}"],
                         f"the ciphertext still off-site is checked, never copied over: {calls}")
        self.assertIn(f"copied again and checked: {name}", r.stdout)
        self.assertIn("; repaired 1; lost 0 (acknowledged 0);", r.stdout)
        names = self.offsite(dst)
        self.assertEqual((self.ids(names, name, "lost"), self.ids(names, name, "restored")), ([first], [first]))
        self.assertIn(f"{name}.sha256", names)
        r, calls = self.verify(src, dst, fake=True)
        self.assertEqual([c.split()[0] for c in calls], ["lsf", "lsf"], "whole, verified, nothing open: skipped")
        self.drop(dst, f"{name}.sha256")
        for n in saved:
            (src / n).unlink()
        self.lost_once(src, dst, name, "gone from the bucket")
        names = self.offsite(dst)
        lids = self.ids(names, name, "lost")
        self.assertEqual((len(lids), self.ids(names, name, "restored")), (2, [first]), "a second marker, open")

    def test_a_pair_whole_again_offsite_stays_lost_until_a_repair_closes_it(self):
        # the lost file comes back off-site (Drive's trash) while the bucket pair is still gone: its names alone do not
        # close the loss, which stays counted; only the repair that checks the pair against the bucket again closes it
        src, dst = self.bucket(), self.box()
        name = self.put(src, 2 * 86400)
        self.put(src, 10 * 60)
        self.assertEqual(self.verify(src, dst)[0].returncode, 0)
        saved = {n: (src / n).read_bytes() for n in (name, f"{name}.sha256")}
        self.drop(dst, f"{name}.sha256")
        for n in saved:
            (src / n).unlink()
        self.lost_once(src, dst, name, "gone from the bucket")
        (lid,) = self.ids(self.offsite(dst), name, "lost")
        self.restore(dst, f"{name}.sha256", saved[f"{name}.sha256"])
        r, _ = self.verify(src, dst)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"LOST (acknowledged): {name}: gone from the bucket; off-site it lacks nothing", r.stdout)
        self.assertIn("; lost 1 (acknowledged 1);", r.stdout)
        for n, b in saved.items():
            (src / n).write_bytes(b)
        r, calls = self.verify(src, dst, fake=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("cryptcheck", [c.split()[0] for c in calls], "whole by its names, yet checked while its loss is open")
        self.assertIn("; repaired 1; lost 0 (acknowledged 0);", r.stdout)
        self.assertEqual(self.ids(self.offsite(dst), name, "restored"), [lid])

    def split(self, dst, name):
        """(the pair's files and verified marker, its repair markers' ids, the ids of those closed) off-site."""
        names = self.offsite(dst)
        return ([n for n in names if n in (name, f"{name}.sha256", f"{name}.verified")],
                self.ids(names, name, "repair"), self.ids(names, name, "repaired"))

    @staticmethod
    def ids(names, name, kind):
        """The ids of the pair's <kind>-<id> markers among the destination's names."""
        return sorted(n[len(f"{name}.{kind}-"):] for n in names if n.startswith(f"{name}.{kind}-"))

if __name__ == "__main__":
    unittest.main()
