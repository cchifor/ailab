"""Orchestration for the hosted SpecPulse offline backup and restore drill (phase 2.5). Runs inside the tooling container
(`scripts/specpulse-backup.sh`); decisions live in lib.py, byte handling in capture.py. Output is codes and PASS/FAIL
lines only: no path, row, tool diagnostic or customer identifier is ever printed.

Admin commands (the kubeconfig is the workstation's admin@ai): check, stopped, baseline, revisions, backup, drill-up,
drill-token, drill-down. Data-client commands (a drill-scoped token, tmpfs kubeconfig): drill-manifest, drill-hash,
drill-feed, drill-secret, drill-verify.
"""
import argparse
import hashlib
import io
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tarfile
import threading
import time

from . import capture, kube, lib

STATE = pathlib.Path(os.environ.get("SP_STATE", "/state"))
PKG = pathlib.Path(__file__).resolve().parent
TOOLS = ("passthru.py", "inventory.py", "verify.py", "podjob.py", "__init__.py")
SAFE_LINE = re.compile(r"^(PASS|FAIL|INCONCLUSIVE) [A-Za-z0-9#:._-]{1,80}$")
RUN_DIR = STATE / "run"
MANIFEST_TMP = pathlib.Path("/tmp/manifest.json")  # tmpfs in the data-client container
DRILL = lib.DRILL_NAMESPACE
NS = lib.NAMESPACE


def say(*lines):
    for line in lines:
        print(line, flush=True)


def fail(codes):
    say(*("FAIL " + c for c in codes))
    return 1


def read_json(path):
    return json.loads(pathlib.Path(path).read_text())


def write_json(path, obj):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(lib.json_compact(obj))
    os.replace(tmp, path)


def render(name, **subs):
    text = (PKG / "templates" / name).read_text()
    for key, value in subs.items():
        text = text.replace("__%s__" % key, str(value))
    return text


def apply(k, text, ns=None):
    argv = ["kubectl", "--context", k.context] + (["-n", ns] if ns else []) + ["apply", "-f", "-"]
    subprocess.run(argv, input=text.encode(), check=True, capture_output=True)


def tools_tar():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name in TOOLS:
            info = tf.gettarinfo(str(PKG / name), arcname=name)
            info.uid = info.gid = 10001
            info.mode = 0o444
            with open(PKG / name, "rb") as f:
                tf.addfile(info, f)
    return buf.getvalue()


def ship_tools(k, pod, container, dest, ns):
    subprocess.run(k.exec_argv(pod, container, ["sh", "-c", "mkdir -p %s && tar -x -C %s" % (dest, dest)], ns=ns),
                   input=tools_tar(), check=True, capture_output=True)


def wait_pod(k, name, ns, timeout=180):
    subprocess.run(k.argv("wait", "--for=condition=Ready", "pod/" + name, "--timeout=%ds" % timeout, ns=ns),
                   check=True, capture_output=True)


# ---------------------------------------------------------------- admin: baseline, check, revisions

def cmd_revisions(args):
    k = kube.Kube()
    for item in k.json("get", "kustomizations.kustomize.toolkit.fluxcd.io", ns="flux-system")["items"]:
        if item["metadata"]["name"] in lib.FLUX_KUSTOMIZATIONS:
            say("%s %s" % (item["metadata"]["name"], item["status"].get("lastAppliedRevision")))
    return 0


def running_images(k):
    out = {}
    for p in k.json("get", "pods")["items"]:
        for cs in p["status"].get("containerStatuses", []):
            out["%s/%s" % (p["metadata"]["name"], cs["name"])] = cs.get("imageID")
    return out


def cmd_baseline(args):
    """Before the FIRST stop commit. stdin: the install layer's job.yaml at the applied install revision."""
    import yaml
    k = kube.Kube()
    job = lib.installer_job_name(list(yaml.safe_load_all(sys.stdin.read())))
    dep = k.json("get", "deployment", "specpulse-hosted")
    revs = {i["metadata"]["name"]: i["status"].get("lastAppliedRevision")
            for i in k.json("get", "kustomizations.kustomize.toolkit.fluxcd.io", ns="flux-system")["items"]
            if i["metadata"]["name"] in lib.FLUX_KUSTOMIZATIONS}
    ann = dep["spec"]["template"]["metadata"].get("annotations", {})
    base = {"installer_job": job, "revisions": revs, "images": running_images(k),
            "config_revision": ann.get("ailab.io/config-revision"), "cluster": k.cluster_identity()}
    write_json(RUN_DIR / "baseline.json", base)
    say("PASS baseline-recorded")
    return 0


def expected_revs():
    base = read_json(RUN_DIR / "baseline.json")
    stopped = RUN_DIR / "stopped.json"
    return base, (read_json(stopped) if stopped.exists() else base["revisions"])


def cmd_stopped(args):
    """After the two stop commits. stdin: `git diff baseline..stopped` of the layers; args: `<kustomization> <revision>`."""
    if not lib.replicas_only(sys.stdin.read()):
        return fail(["stop-commits-changed-more-than-replicas"])
    write_json(RUN_DIR / "stopped.json", dict(a.split("=", 1) for a in args.revs))
    say("PASS stop-commits-replicas-only")
    return 0


def cmd_check(args):
    k = kube.Kube()
    base, revs = expected_revs()
    if args.start_clock:
        write_json(RUN_DIR / "clock.json", {"start": time.time()})
    if k.cluster_identity() != base["cluster"]:
        return fail(["wrong-cluster"])
    copy = RUN_DIR / "copy.json"
    run = read_json(copy) if copy.exists() else None
    codes = set()
    for sample in range(2):
        codes |= set(lib.check_quiesced(k.collect(base["installer_job"]), base, run, revs))
        if sample == 0 and not args.no_wait:
            time.sleep(20)
    if codes:
        return fail(sorted(codes))
    say("PASS quiesced")
    return 0


# ---------------------------------------------------------------- admin: backup

# Exact counts through one plain statement (psql -c cannot mix SQL with \gexec): query_to_xml runs each count.
PG_COUNTS_SQL = ("select table_schema||'.'||table_name, (xpath('/row/c/text()', query_to_xml(format("
                 "'select count(*) as c from %I.%I', table_schema, table_name), false, true, '')))[1]::text "
                 "from information_schema.tables where table_schema='public' and table_type='BASE TABLE' order by 1")
PG_FACTS = {
    "realms": "select name from realm order by 1",
    "clients": "select r.name||'/'||c.client_id from client c join realm r on r.id=c.realm_id order by 1",
    "redirects": "select c.client_id||' '||u.value from redirect_uris u join client c on c.id=u.client_id order by 1",
    "brokers": "select r.name||'/'||i.provider_alias||' '||i.enabled from identity_provider i "
               "join realm r on r.id=i.realm_id order by 1",
}


def psql_lines(k, pod, container, sql, extra, ns=NS):
    argv = k.exec_argv(pod, container, ["psql", *extra, "-d", "identity", "-AtF", "|", "-c", sql], ns=ns, stdin=False)
    out = subprocess.run(argv, capture_output=True, check=True).stdout.decode()
    return [ln for ln in out.splitlines() if ln]


def pg_facts(k, pod, container="postgres", ns=NS, extra=("-h", "/controller/run", "-U", "postgres")):
    facts = {name: psql_lines(k, pod, container, sql, extra, ns) for name, sql in PG_FACTS.items()}
    facts["counts"] = sorted(psql_lines(k, pod, container, PG_COUNTS_SQL, extra, ns))
    facts["sp_install_absent"] = not any(c.endswith("/sp-install") for c in facts["clients"])
    return facts


def producer_script(src_cmd):
    """The remote script: the command piped through the pass-through, so the remote status is the command's or the helper's."""
    return "set -o pipefail; %s | python3 -I -c %s" % (src_cmd, shlex.quote((PKG / "passthru.py").read_text()))


def producer(k, pod, container, src_cmd):
    return k.exec_argv(pod, container, ["bash", "-c", producer_script(src_cmd)], stdin=False)


def podjob(k, *args):
    return k.exec_argv("sp-backup-copy", "copy", ["python", "-I", "/scratch/tools/podjob.py", *args], stdin=False)


def cmd_backup(args):
    k = kube.Kube()
    stamp = lib.validate_stamp(args.stamp)
    recipient = lib.check_recipients(sys.stdin.read(), args.confirm_recipient)
    base, revs = expected_revs()
    cnpg = args.cnpg_image or next((v.replace("docker-pullable://", "") for key, v in base["images"].items()
                                    if key.startswith("sp-identity-pg-") and key.endswith("/postgres")), None)
    if not cnpg or "@sha256:" not in cnpg:
        return fail(["cnpg-image-not-resolved"])
    clock = read_json(RUN_DIR / "clock.json")["start"]
    sets = STATE / "sets"
    staging, final = sets / (".staging-" + stamp), sets / stamp
    sets.mkdir(parents=True, exist_ok=True, mode=0o700)
    run = {"copy_pod_uid": None, "copy_node": None, "pg_uid": None}
    copy_applied = False
    try:
        with capture.SetLock(sets):
            if k.cluster_identity() != base["cluster"]:
                return fail(["wrong-cluster"])
            lib.capture_allowance(clock, time.time())
            codes = lib.check_quiesced(k.collect(base["installer_job"]), base, None, revs)
            if codes:
                return fail(codes)
            deadline = clock + lib.OUTAGE_BUDGET - lib.RESUME_RESERVE
            snap = k.collect(base["installer_job"])
            run["pg_uid"], primary = snap["primary"]["uid"], snap["primary"]["current"]
            apply(k, render("copy-pod.yaml", DEADLINE=int(deadline - time.time()), RUN=stamp), NS)
            copy_applied = True
            wait_pod(k, "sp-backup-copy", NS)
            pod = k.json("get", "pod", "sp-backup-copy")
            run.update(copy_pod_uid=pod["metadata"]["uid"], copy_node=pod["spec"]["nodeName"])
            write_json(RUN_DIR / "copy.json", run)
            watcher = Watcher(k, run["copy_pod_uid"], run["pg_uid"])
            watcher.start()
            ship_tools(k, "sp-backup-copy", "copy", "/scratch/tools", NS)
            inv = json.loads(subprocess.run(podjob(k, "inventory", "/control", "/data"), capture_output=True,
                                            check=True).stdout)
            if inv["alias"]:
                return fail(["alias-" + c for c in sorted(set(inv["alias"]))])
            # Roots: owner 0, group 10001, setgid, "other" at most r-x. Entries: 10001:10001, no special files.
            if any(r["u"] != 0 or r["g"] != 10001 or not r["setgid"] or r["mode"] & 0o002 for r in inv["roots"].values()):
                return fail(["mount-root-audit"])
            if any(e["t"] == "x" or (e["u"], e["g"]) != (10001, 10001) for v in inv["inventory"].values() for e in v):
                return fail(["entry-owner-or-type"])
            described = json.loads(subprocess.run(podjob(k, "describe", "/control", "/data"), capture_output=True,
                                                  check=True).stdout)
            facts = pg_facts(k, primary)
            artifacts = {}
            for name, argv in (("pg", producer(k, primary, "postgres",
                                               "pg_dump -Fc --no-acl -h /controller/run -U postgres identity")),
                               ("control", podjob(k, "tar", "/control")), ("customers", podjob(k, "tar", "/data"))):
                lib.capture_allowance(clock, time.time())
                rec = capture.capture_stream(argv, recipient, staging, name, deadline)
                artifacts[rec.pop("name")] = rec
            codes = watcher.stop() + lib.check_quiesced(k.collect(base["installer_job"]), base, run, revs)
            if codes:
                return fail(sorted(set(codes)))
            subprocess.run(k.argv("delete", "pod", "sp-backup-copy", "--wait=true", "--timeout=120s"), check=True,
                           capture_output=True)
            copy_applied = False
            manifest = lib.build_manifest(stamp, recipient, artifacts, {
                "baseline": base, "stopped": revs, "inventory": inv["inventory"], "dbs": described["dbs"],
                "pg": facts, "roots": inv["roots"], "sops": dict(s.split("=", 1) for s in args.sops_rev),
                "cnpg_image": cnpg})
            proc = subprocess.run(["age", "-r", recipient, "-o", str(staging / "manifest.age")],
                                  input=lib.json_compact(manifest), capture_output=True)
            if proc.returncode:
                return fail(["manifest-encrypt"])
            codes = capture.verify_public(staging, artifacts)  # public-key only: this NEVER decrypts
            if codes:
                return fail(codes)
            capture.publish(staging, final)
            digest, _ = capture.sha256_file(final / "manifest.age")
            say("PASS captured %s" % stamp, "MANIFEST-SHA256 %s" % digest,
                "UNVERIFIED until the Drive read-back and a drill pass. Resume now: Keycloak first, then the app.")
            return 0
    except (lib.Refusal, capture.CaptureError) as exc:
        return fail([str(exc)])
    finally:
        if copy_applied:
            subprocess.run(k.argv("delete", "pod", "sp-backup-copy", "--wait=true", "--timeout=120s"), capture_output=True)
        try:
            (RUN_DIR / "copy.json").unlink()
        except OSError:
            pass


class Watcher:
    """Pod watch from copy-pod creation to the end of capture: a transient writer cannot hide between samples."""

    def __init__(self, k, copy_uid, pg_uid):
        self.k, self.allowed, self.pg_uid = k, {copy_uid}, pg_uid
        self.events, self.proc, self.thread = [], None, None

    def start(self):
        argv = self.k.argv("get", "pods", "--watch", "--output-watch-events", "-o", "json")
        self.proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        dec, buf = json.JSONDecoder(), ""
        for chunk in iter(lambda: self.proc.stdout.read(4096), b""):
            buf += chunk.decode(errors="replace")
            while buf.strip():
                try:
                    obj, end = dec.raw_decode(buf.lstrip())
                except ValueError:
                    break
                buf = buf.lstrip()[end:]
                md = obj.get("object", {}).get("metadata", {})
                self.events.append({"kind": "pod", "uid": md.get("uid"), "name": md.get("name", "")})

    def stop(self):
        clean = self.proc.poll() is None  # still running: the stream never broke
        self.proc.terminate()
        self.proc.wait(timeout=10)
        self.thread.join(timeout=5)
        return lib.evaluate_watch(self.events, self.allowed, self.pg_uid, clean)


# ---------------------------------------------------------------- admin: drill

PROBES = (("live-identity", "svc/specpulse-hosted/identity", 8080), ("apiserver", "svc/default/kubernetes", 443),
          ("public", "ip/1.1.1.1", 443), ("google", "ip/142.250.74.46", 443), ("dns-tcp", "svc/kube-system/kube-dns", 53))
PROBE_SCRIPT = """import socket
for n, h, p in %r:
    s = socket.socket(); s.settimeout(3)
    try:
        s.connect((h, p)); print('OPEN', n)
    except OSError:
        print('BLOCKED', n)
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u.settimeout(3)
try:
    u.sendto(b'\\0' * 12, (%r, 53)); u.recvfrom(512); print('OPEN dns-udp')
except OSError:
    print('BLOCKED dns-udp')
"""


def resolve_probe_targets(k):
    out = []
    for name, spec, port in PROBES:
        kind, _, rest = spec.partition("/")
        if kind == "ip":
            out.append((name, rest, port))
        else:
            ns, _, svc = rest.partition("/")
            out.append((name, k.text("get", "svc", svc, "-o", "jsonpath={.spec.clusterIP}", ns=ns), port))
    return out


def isolation_proof(k, image):
    """Direct addresses, UDP and TCP DNS, and the effective Cilium policy of the probe pod. INCONCLUSIVE is a failure."""
    targets = resolve_probe_targets(k)
    dns = [t for t in targets if t[0] == "dns-tcp"][0][1]
    pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "probe", "namespace": DRILL},
           "spec": {"automountServiceAccountToken": False, "restartPolicy": "Never", "activeDeadlineSeconds": 120,
                    "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "seccompProfile": {"type": "RuntimeDefault"}},
                    "containers": [{"name": "probe", "image": image,
                                    "command": ["python", "-I", "-c", PROBE_SCRIPT % (targets, dns)],
                                    "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
                                    "resources": {"limits": {"memory": "64Mi"}}}]}}
    apply(k, json.dumps(pod), DRILL)
    for _ in range(60):
        time.sleep(2)
        if k.json("get", "pod", "probe", ns=DRILL)["status"].get("phase") in ("Succeeded", "Failed"):
            break
    log = subprocess.run(k.argv("logs", "probe", ns=DRILL), capture_output=True).stdout.decode()
    got = {p[1]: p[0] for p in (ln.split() for ln in log.splitlines()) if len(p) == 2 and p[0] in ("OPEN", "BLOCKED")}
    out = []
    for name in sorted({t[0] for t in targets} | {"dns-udp"}):
        verdict = {"BLOCKED": "PASS", "OPEN": "FAIL"}.get(got.get(name), "INCONCLUSIVE")
        out.append("%s isolation:%s" % (verdict, name))
    cep = k.json("get", "ciliumendpoints.cilium.io", ns=DRILL)["items"]
    enforcing = any(c["metadata"]["name"] == "probe" and c.get("status", {}).get("policy", {}).get("ingress", {}).get("enforcing")
                    and c["status"]["policy"].get("egress", {}).get("enforcing") for c in cep)
    out.append("%s isolation:cilium-enforcing" % ("PASS" if enforcing else "INCONCLUSIVE"))
    subprocess.run(k.argv("delete", "pod", "probe", "--wait=false", ns=DRILL), capture_output=True)
    return out


def cmd_drill_up(args):
    """stdin: the decrypted manifest. Namespace, deny policy and isolation proof first; the data pod only afterwards."""
    k = kube.Kube()
    stamp = lib.validate_stamp(args.stamp)
    manifest = json.loads(sys.stdin.read())
    files = {name: (lambda r: (r[1], r[0]))(capture.sha256_file(STATE / "sets" / stamp / name))
             for name in manifest["artifacts"]}
    codes = lib.check_downloaded(manifest, files)
    if codes:
        return fail(codes)
    if k.cluster_identity() != manifest["baseline"]["cluster"]:
        return fail(["wrong-cluster"])
    if subprocess.run(k.argv("get", "namespace", DRILL), capture_output=True).returncode == 0:
        return fail(["drill-namespace-exists"])
    run_id = "%s-%d" % (stamp, int(time.time()))
    apply(k, render("drill-namespace.yaml", RUN=run_id))
    write_json(RUN_DIR / "drill.json", {"run": run_id, "stamp": stamp,
                                        "namespace_uid": k.text("get", "namespace", DRILL, "-o", "jsonpath={.metadata.uid}")})
    template = (PKG / "templates/drill-pod.yaml").read_text()
    app_image = [ln for ln in template.splitlines() if "specpulse@sha256" in ln][0].split("image:")[1].strip()
    proof = isolation_proof(k, app_image)
    say(*proof)
    if any(not ln.startswith("PASS") for ln in proof):
        return 1
    big = sum(e.get("s", 0) for e in manifest["inventory"]["customers"] if e["t"] == "f")
    in_memory = big < 256 * 2**20  # a larger customers volume is disk-backed: recorded residual
    limit = "%dMi" % (max(256, int(big * 2 / 2**20) + 256))
    apply(k, render("drill-pod.yaml", RUN=run_id, DEADLINE=7200, CNPG_IMAGE=manifest["cnpg_image"],
                    CUSTOMERS_MEDIUM="Memory" if in_memory else "", CUSTOMERS_LIMIT=limit, PG_LIMIT="1Gi"))
    wait_pod(k, "drill", DRILL, 300)
    ship_tools(k, "drill", "verify", "/tmp/tools", DRILL)
    for _ in range(60):
        if subprocess.run(k.exec_argv("drill", "postgres", ["pg_isready", "-h", "/pgdata"], ns=DRILL, stdin=False),
                          capture_output=True).returncode == 0:
            break
        time.sleep(2)
    subprocess.run(k.exec_argv("drill", "postgres", ["psql", "-h", "/pgdata", "-U", "drill_admin", "-d", "postgres", "-c",
                                                     "create role identity login nosuperuser", "-c",
                                                     "create database identity owner identity"], ns=DRILL, stdin=False),
                   check=True, capture_output=True)
    say("PASS drill-up")
    return 0


def cmd_drill_token(args):
    """A ~10 min drill-scoped credential, as a kubeconfig on stdout. It reaches only the drill namespace."""
    k = kube.Kube()
    token = k.text("create", "token", "drill-client", "--duration=10m", ns=DRILL)

    def view(path):
        return subprocess.run(["kubectl", "--context", k.context, "config", "view", "--minify", "--raw", "-o",
                               "jsonpath={.clusters[0].cluster.%s}" % path], capture_output=True, check=True).stdout.decode()

    sys.stdout.write("apiVersion: v1\nkind: Config\nclusters:\n- name: c\n  cluster: {server: %s, certificate-authority-data: %s}\n"
                     "users:\n- name: u\n  user: {token: %s}\ncontexts:\n- name: drill\n  context: {cluster: c, user: u, namespace: %s}\n"
                     "current-context: drill\n" % (view("server"), view("certificate-authority-data"), token, DRILL))
    return 0


def cmd_drill_down(args):
    k = kube.Kube()
    path = RUN_DIR / "drill.json"
    if not path.exists():
        say("PASS nothing-to-remove")
        return 0
    rec = read_json(path)
    got = subprocess.run(k.argv("get", "namespace", DRILL, "-o", "jsonpath={.metadata.uid}"), capture_output=True)
    if got.returncode == 0 and got.stdout.decode() != rec["namespace_uid"]:
        return fail(["namespace-of-another-run"])
    if got.returncode == 0:
        subprocess.run(k.argv("delete", "namespace", DRILL, "--wait=true", "--timeout=300s"), check=True, capture_output=True)
    left = [pv for pv in k.json("get", "pv", ns=DRILL)["items"] if pv.get("spec", {}).get("claimRef", {}).get("namespace") == DRILL]
    for pv in left:
        c = pv["spec"]["claimRef"]
        say("FAIL storage-left claimRef=%s/%s pv-uid=%s handle=%s" % (
            c["namespace"], c["name"], pv["metadata"]["uid"], pv["spec"].get("csi", {}).get("volumeHandle")))
    if left:
        return 1  # never `tridentctl delete`: unexpected storage is the owner's to investigate
    path.unlink()
    say("PASS drill-down", "PASS no-pv-left")
    return 0


# ---------------------------------------------------------------- data client (drill-scoped credential only)

def load_manifest():
    return json.loads(MANIFEST_TMP.read_text())


def cmd_drill_manifest(args):
    data = sys.stdin.buffer.read()
    if json.loads(data).get("stamp") != lib.validate_stamp(args.stamp):
        return fail(["manifest-stamp"])
    MANIFEST_TMP.write_bytes(data)
    os.chmod(MANIFEST_TMP, 0o600)
    say("PASS manifest-loaded")
    return 0


def tar_members(stream):
    members = []
    with tarfile.open(fileobj=stream, mode="r|") as tf:
        for m in tf:
            kind = "d" if m.isdir() else "f" if m.isreg() else "l" if m.issym() else "h" if m.islnk() else "x"
            members.append({"name": m.name, "type": kind, "linkname": m.linkname, "uid": m.uid, "gid": m.gid})
    return members


class Tee:
    """File-like that hashes and counts everything the tar reader (or the final drain) consumes."""

    def __init__(self, src):
        self.src, self.h, self.n = src, hashlib.sha256(), 0

    def read(self, size=-1):
        block = self.src.read(size)
        self.h.update(block)
        self.n += len(block)
        return block


def cmd_drill_hash(args):
    """Pass 1: read ALL the plaintext, compare digest and count with the manifest, and for tars validate the listing."""
    rec = load_manifest()["artifacts"].get(args.artifact + ".age")
    if rec is None:
        return fail(["unknown-artifact"])
    tee, codes = Tee(sys.stdin.buffer), []
    if args.artifact in ("control", "customers"):
        try:
            codes += lib.check_tar_members(tar_members(tee))
        except tarfile.TarError:
            codes.append("tar-unreadable")
    while tee.read(1 << 20):  # drain to EOF: nothing may stop at an archive boundary
        pass
    if (tee.h.hexdigest(), tee.n) != (rec["plain_sha256"], rec["plain_bytes"]):
        codes.append("plaintext-mismatch")
    if codes:
        return fail(sorted(set(codes)))
    say("PASS authenticated-read:" + args.artifact)
    return 0


def cmd_drill_feed(args):
    k = kube.Kube(context="drill")
    untar = "umask 077; exec tar -x --numeric-owner --same-permissions --acls --xattrs -C %s"
    container, cmd = {
        "pg": ("postgres", ["pg_restore", "--role=identity", "-O", "-x", "-e", "-h", "/pgdata", "-U", "identity", "-d", "identity"]),
        "control": ("verify", ["sh", "-c", untar % "/control"]),
        "customers": ("verify", ["sh", "-c", untar % "/data"]),
    }[args.artifact]
    proc = subprocess.run(k.exec_argv("drill", container, cmd, ns=DRILL), stdin=sys.stdin.buffer,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if proc.returncode:
        return fail(["feed-" + args.artifact])
    say("PASS restored:" + args.artifact)
    return 0


def cmd_drill_secret(args):
    """A matched secret (policy, clients, root), decrypted outside, streamed into the memory-backed /run/secrets."""
    if args.name not in ("policy", "clients", "root"):
        return fail(["unknown-secret"])
    k = kube.Kube(context="drill")
    proc = subprocess.run(k.exec_argv("drill", "verify", ["sh", "-c", "umask 077; cat > /run/secrets/%s" % args.name], ns=DRILL),
                          input=sys.stdin.buffer.read(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if proc.returncode:
        return fail(["secret-" + args.name])
    say("PASS secret:" + args.name)
    return 0


def cmd_drill_verify(args):
    k = kube.Kube(context="drill")
    manifest = load_manifest()
    results = []

    def pod(container, cmd, data=None):
        return subprocess.run(k.exec_argv("drill", container, cmd, ns=DRILL, stdin=data is not None),
                              input=data, capture_output=True)

    # 1. exact filesystem inventory BEFORE any WAL recovery (this is the only place it is compared)
    inv = json.loads(pod("verify", ["python", "-I", "/tmp/tools/podjob.py", "inventory", "/control", "/data"]).stdout or b"{}")
    for vol in ("control", "customers"):
        bad = lib.compare_inventory(manifest["inventory"][vol], inv.get("inventory", {}).get(vol, []))
        results.append(("inventory-" + vol, not bad))
    # 2. the owner's SQLite checks
    proc = pod("verify", ["python", "-I", "/tmp/tools/verify.py", "/control", "/data"], json.dumps({"dbs": manifest["dbs"]}).encode())
    lines = [ln for ln in proc.stdout.decode().splitlines() if SAFE_LINE.match(ln)]
    say(*lines)
    results.append(("sqlite-checks", proc.returncode == 0 and bool(lines)))
    # 3. PostgreSQL, as the application role
    got = pg_facts(k, "drill", "postgres", DRILL, ("-h", "/pgdata", "-U", "identity"))
    for name in ("counts", "realms", "clients", "redirects", "brokers"):
        results.append(("pg-" + name, got[name] == manifest["pg"][name]))
    results.append(("sp-install-absent", got["sp_install_absent"] and manifest["pg"]["sp_install_absent"]))
    # 4. the START gate: Keycloak after import and checks, then the app after ticket invalidation (done in step 2)
    pod("verify", ["sh", "-c", "touch /gate/keycloak"])
    ready = False
    probe = "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:9000/health/ready',timeout=3).status==200 else 1)"
    for _ in range(120):
        if pod("verify", ["python", "-I", "-c", probe]).returncode == 0:
            ready = True
            break
        time.sleep(3)
    results.append(("keycloak-ready", ready))
    pod("verify", ["sh", "-c", "cat > /gate/app_health.py"], (PKG / "app_health.py").read_bytes())
    pod("verify", ["sh", "-c", "touch /gate/app"])
    healthy = False
    for _ in range(90):
        logs = subprocess.run(k.argv("logs", "drill", "-c", "app", ns=DRILL), capture_output=True).stdout.decode()
        if "PASS app-health" in logs or "FAIL app-health" in logs:
            healthy = "PASS app-health" in logs
            break
        time.sleep(2)
    results.append(("app-health", healthy))
    say(*("%s %s" % ("PASS" if ok else "FAIL", n) for n, ok in results))
    return 0 if all(ok for _, ok in results) and proc.returncode == 0 else 1


def main(argv=None):
    p = argparse.ArgumentParser(prog="specpulse_backup")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, *pos, **opts):
        s = sub.add_parser(name)
        for a in pos:
            s.add_argument(a)
        for flag, kw in opts.items():
            s.add_argument("--" + flag.replace("_", "-"), **kw)
        s.set_defaults(fn=fn)
        return s

    add("check", cmd_check, start_clock={"action": "store_true"}, no_wait={"action": "store_true"})
    add("baseline", cmd_baseline)
    add("revisions", cmd_revisions)
    st = add("stopped", cmd_stopped)
    st.add_argument("revs", nargs="+")
    add("backup", cmd_backup, "stamp", confirm_recipient={"required": True}, cnpg_image={"default": None},
        sops_rev={"action": "append", "default": []})
    add("drill-up", cmd_drill_up, "stamp")
    add("drill-token", cmd_drill_token)
    add("drill-down", cmd_drill_down)
    add("drill-manifest", cmd_drill_manifest, "stamp")
    add("drill-hash", cmd_drill_hash, "artifact")
    add("drill-feed", cmd_drill_feed, "artifact")
    add("drill-secret", cmd_drill_secret, "name")
    add("drill-verify", cmd_drill_verify)
    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except (lib.Refusal, capture.CaptureError) as exc:
        return fail([str(exc)])
    except Exception as exc:  # noqa: BLE001 - only the type leaves, never a message
        return fail(["error-" + type(exc).__name__])


if __name__ == "__main__":
    sys.exit(main())
