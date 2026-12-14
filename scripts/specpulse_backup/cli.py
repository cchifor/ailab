"""Orchestration for the hosted SpecPulse offline backup and restore drill (phase 2.5). Runs inside the tooling container
(`scripts/specpulse-backup.sh`); decisions live in lib.py, byte handling in capture.py and stream.py. Output is codes and
PASS/FAIL lines only: no path, row, tool diagnostic or customer identifier is ever printed.

Admin commands (the kubeconfig is the workstation's admin@ai): baseline, clock-start, stopped, check, revisions, backup,
drill-up, drill-probe, drill-token, drill-down. Data-client commands (a drill-scoped token, tmpfs kubeconfig):
drill-access, drill-manifest, drill-hash, drill-feed, drill-secret, drill-verify.
"""
import argparse
import io
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tarfile
import time
import uuid

from . import capture, kube, lib, stream, watch

STATE = pathlib.Path(os.environ.get("SP_STATE", "/state"))
PKG = pathlib.Path(__file__).resolve().parent
TOOLS = ("passthru.py", "inventory.py", "verify.py", "podjob.py", "__init__.py")
SAFE_LINE = re.compile(r"^(PASS|FAIL|INCONCLUSIVE) [A-Za-z0-9#:._-]{1,80}$")
RUN_DIR = STATE / "run"
MANIFEST_TMP = pathlib.Path(os.environ.get("SP_MANIFEST_TMP", "/tmp/manifest.json"))  # tmpfs in the data-client container
DRILL = lib.DRILL_NAMESPACE
NS = lib.NAMESPACE
PREFLIGHT_GAP = int(os.environ.get("SP_PREFLIGHT_GAP", "20"))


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
    left = re.findall(r"__[A-Z_]+__", text)
    if left:
        raise lib.Refusal("template-placeholder-left")
    return text


def sh(argv, timeout, **kw):
    """Every external call is bounded by the caller's remaining budget."""
    return subprocess.run(argv, timeout=max(1, int(timeout)), **kw)


def expected_cluster():
    want = os.environ.get("SP_EXPECTED_CLUSTER", "").strip()
    if not want:
        raise lib.Refusal("expected-cluster-not-set")
    return want


def bound_kube(context=lib.CONTEXT):
    """A Kube whose cluster identity matches the INDEPENDENTLY committed one, not whatever the context happens to select."""
    k = kube.Kube(context=context)
    if k.cluster_identity() != expected_cluster():
        raise lib.Refusal("wrong-cluster")
    return k


def apply(k, text, ns=None, timeout=60):
    argv = ["kubectl", "--context", k.context] + (["-n", ns] if ns else []) + ["apply", "-f", "-"]
    sh(argv, timeout, input=text.encode(), check=True, capture_output=True)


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


def ship_tools(k, pod, container, dest, ns, timeout=60):
    sh(k.exec_argv(pod, container, ["sh", "-c", "mkdir -p %s && tar -x -C %s" % (dest, dest)], ns=ns), timeout,
       input=tools_tar(), check=True, capture_output=True)


def wait_pod(k, name, ns, timeout=180):
    sh(k.argv("wait", "--for=condition=Ready", "pod/" + name, "--timeout=%ds" % timeout, ns=ns), timeout + 30,
       check=True, capture_output=True)


def image_id(status):
    return (status.get("imageID") or "").replace("docker-pullable://", "")


# ---------------------------------------------------------------- admin: baseline, clock, stopped, check

def cmd_revisions(args):
    k = bound_kube()
    for item in k.json("get", "kustomizations.kustomize.toolkit.fluxcd.io", ns="flux-system")["items"]:
        if item["metadata"]["name"] in lib.FLUX_KUSTOMIZATIONS:
            say("%s %s" % (item["metadata"]["name"], item["status"].get("lastAppliedRevision")))
    return 0


def cmd_baseline(args):
    """Before the FIRST stop commit. stdin: the install layer's job.yaml at the applied install revision. Refuses anything
    incomplete: every running image resolved to a digest, the claims bound, the installer Job complete."""
    import yaml
    k = bound_kube()
    job = lib.installer_job_name(list(yaml.safe_load_all(sys.stdin.read())))
    snap = k.collect(job)
    pods = k.json("get", "pods")["items"]
    images, bad = {}, []
    for p in pods:
        for cs in p["status"].get("containerStatuses", []):
            ref = image_id(cs)
            images["%s/%s" % (p["metadata"]["name"], cs["name"])] = ref
            if "@sha256:" not in ref:
                bad.append("image-unresolved")
    by = lambda prefix, container: [v for key, v in images.items() if key.startswith(prefix) and key.endswith("/" + container)]  # noqa: E731
    app, kc, pg = by("specpulse-hosted-", "web"), by("identity-", "keycloak"), by("sp-identity-pg-", "postgres")
    if len(app) != 1 or len(kc) != 1 or not pg:
        bad.append("running-stack-incomplete")
    dep = k.json("get", "deployment", "specpulse-hosted")
    config_rev = dep["spec"]["template"]["metadata"].get("annotations", {}).get("ailab.io/config-revision")
    if not config_rev:
        bad.append("config-revision-missing")
    if not snap["installer_complete"]:
        bad.append("installer-not-complete")
    if set(snap["claims_pv"]) != set(lib.CLAIMS) or not all(snap["claims_pv"].values()):
        bad.append("claims-not-bound")
    if not all(snap["flux"].get(ks) for ks in lib.FLUX_KUSTOMIZATIONS):
        bad.append("revisions-missing")
    if bad:
        return fail(sorted(set(bad)))
    base = {"run_id": uuid.uuid4().hex, "installer_job": job, "revisions": {ks: snap["flux"][ks] for ks in lib.FLUX_KUSTOMIZATIONS},
            "images": images, "app_image": app[0], "keycloak_image": kc[0],
            "pg_images": {key.split("/")[0]: v for key, v in images.items() if key.startswith("sp-identity-pg-") and key.endswith("/postgres")},
            "config_revision": config_rev, "cluster": snap["cluster_id"], "pvs": snap["claims_pv"],
            "installer_pod_uids": [p["uid"] for p in snap["pods"] if p["job"] == job],
            "pg_uids": {p["name"]: p["uid"] for p in snap["pods"] if lib.PG_POD_RE.match(p["name"])}}
    for stale in ("stopped.json", "clock.json", "copy.json"):
        (RUN_DIR / stale).unlink(missing_ok=True)
    write_json(RUN_DIR / "baseline.json", base)
    say("PASS baseline-recorded")
    return 0


def load_run():
    base = read_json(RUN_DIR / "baseline.json")
    stopped = RUN_DIR / "stopped.json"
    if not stopped.exists():
        raise lib.Refusal("stopped-revisions-not-derived")
    st = read_json(stopped)
    if st.get("run_id") != base["run_id"]:
        raise lib.Refusal("stale-stopped-state")
    return base, st["revisions"]


def cmd_clock_start(args):
    """The outage clock starts at the FIRST stop and is never silently reset."""
    base = read_json(RUN_DIR / "baseline.json")
    path = RUN_DIR / "clock.json"
    if path.exists() and read_json(path).get("run_id") == base["run_id"]:
        return fail(["clock-already-started"])
    write_json(path, {"run_id": base["run_id"], "start": time.time()})
    say("PASS clock-started")
    return 0


def load_clock(base):
    path = RUN_DIR / "clock.json"
    if not path.exists() or read_json(path).get("run_id") != base["run_id"]:
        raise lib.Refusal("clock-not-started")
    return read_json(path)["start"]


def cmd_stopped(args):
    """After BOTH stop commits. stdin: the diff baseline..first, a line `=====`, the diff first..second. args: the two shas.
    The expected stopped revisions are DERIVED from them; Flux is only compared against the derivation."""
    base = read_json(RUN_DIR / "baseline.json")
    d1, _, d2 = sys.stdin.read().partition("\n=====\n")
    base_shas = {r.rsplit("sha1:", 1)[-1] for r in base["revisions"].values()}
    if base_shas != {args.base}:
        return fail(["diff-base-is-not-the-recorded-baseline"])
    codes, derived = lib.derive_stopped(base, args.first, args.second, d1, d2)
    if codes:
        return fail(codes)
    write_json(RUN_DIR / "stopped.json", {"run_id": base["run_id"], "revisions": derived, "first": args.first, "second": args.second})
    say("PASS stop-commits-derived")
    return 0


def preflight(k, base, revs, run, gap=None):
    """The two-sample quiesce decision, shared by `check` and `backup`: both samples must be clean and the identities
    (primary, claims, pod set) must not move between them. Returns (codes, second snapshot)."""
    gap = PREFLIGHT_GAP if gap is None else gap
    first = k.collect(base["installer_job"])
    codes = set(lib.check_quiesced(first, base, run, revs))
    time.sleep(gap)
    second = k.collect(base["installer_job"])
    codes |= set(lib.check_quiesced(second, base, run, revs)) | set(lib.stable_between(first, second))
    return sorted(codes), second


def cmd_check(args):
    k = bound_kube()
    base, revs = load_run()
    codes, _ = preflight(k, base, revs, None, 0 if args.no_wait else None)
    if codes:
        return fail(codes)
    say("PASS quiesced")
    return 0


# ---------------------------------------------------------------- admin: backup

PG_COUNTS_SQL = ("select table_schema||'.'||table_name, (xpath('/row/c/text()', query_to_xml(format("
                 "'select count(*) as c from %I.%I', table_schema, table_name), false, true, '')))[1]::text "
                 "from information_schema.tables where table_schema='public' and table_type='BASE TABLE' order by 1")
PG_FACTS = {
    "realms": "select name from realm order by 1",
    "clients": "select r.name||'/'||c.client_id from client c join realm r on r.id=c.realm_id order by 1",
    "redirects": "select r.name||'/'||c.client_id||' '||u.value from redirect_uris u join client c on c.id=u.client_id "
                 "join realm r on r.id=c.realm_id order by 1",
    "brokers": "select r.name||'/'||i.provider_alias||' '||i.enabled from identity_provider i "
               "join realm r on r.id=i.realm_id order by 1",
}


def psql_lines(k, pod, container, sql, extra, ns=NS, timeout=60):
    argv = k.exec_argv(pod, container, ["psql", *extra, "-d", "identity", "-AtF", "|", "-c", sql], ns=ns, stdin=False)
    out = sh(argv, timeout, capture_output=True, check=True).stdout.decode()
    return [ln for ln in out.splitlines() if ln]


def pg_facts(k, pod, container="postgres", ns=NS, extra=("-h", "/controller/run", "-U", "postgres"), timeout=60):
    facts = {name: psql_lines(k, pod, container, sql, extra, ns, timeout) for name, sql in PG_FACTS.items()}
    facts["counts"] = sorted(psql_lines(k, pod, container, PG_COUNTS_SQL, extra, ns, timeout))
    facts["sp_install_absent"] = not any(c.endswith("/sp-install") for c in facts["clients"])
    return facts


def producer_script(src_cmd):
    """The remote script: the command piped through the pass-through, so the remote status is the command's or the helper's."""
    return "set -o pipefail; %s | python3 -I -c %s" % (src_cmd, shlex.quote((PKG / "passthru.py").read_text()))


def producer(k, pod, container, src_cmd):
    return k.exec_argv(pod, container, ["bash", "-c", producer_script(src_cmd)], stdin=False)


def podjob(k, *args):
    return k.exec_argv("sp-backup-copy", "copy", ["python", "-I", "/scratch/tools/podjob.py", *args], stdin=False)


def audit_codes(audit):
    bad = []
    for root, a in audit.items():
        if not (a.get("mount") or {}).get("ro"):
            bad.append("mount-not-read-only")
        r = a["root"]
        if r["u"] != 0 or r["g"] != 10001 or not r["setgid"] or r["mode"] & 0o002:
            bad.append("mount-root-audit")
    return sorted(set(bad))


def pod_watch_path(rv):
    return "/api/v1/namespaces/%s/pods?watch=1&resourceVersion=%s&allowWatchBookmarks=true&timeoutSeconds=7200" % (NS, rv)


def cmd_backup(args):
    k = bound_kube()
    stamp = lib.validate_stamp(args.stamp)
    recipient = lib.check_recipients(sys.stdin.read(), args.confirm_recipient)
    base, revs = load_run()
    clock = load_clock(base)
    sets = STATE / "sets"
    staging, final = sets / (".staging-" + stamp), sets / stamp
    sets.mkdir(parents=True, exist_ok=True, mode=0o700)
    run = {"copy_pod_uid": None, "copy_node": None, "pg_uid": None}
    copy_applied, w = False, None
    deadline = clock + lib.OUTAGE_BUDGET - lib.RESUME_RESERVE

    def rem():
        return deadline - time.time()

    try:
        with capture.SetLock(sets):
            lib.capture_allowance(clock, time.time())
            codes, snap = preflight(k, base, revs, None)
            if codes:
                return fail(codes)
            primary = snap["primary"]["current"]
            run["pg_uid"] = snap["primary"]["uid"]
            pg_image = base["pg_images"].get(primary)
            if not pg_image or any(c["status"].get("imageID") is None for c in []):
                return fail(["primary-image-unbound"])
            live_pg = [image_id(cs) for p in k.json("get", "pods")["items"] if p["metadata"]["name"] == primary
                       for cs in p["status"].get("containerStatuses", []) if cs["name"] == "postgres"]
            if live_pg != [pg_image]:
                return fail(["primary-image-changed"])
            # the watch starts from the snapshot resourceVersion, BEFORE the copy pod exists
            w = watch.Watch(k.watch_argv(pod_watch_path(snap["pod_list_rv"])))
            w.start()
            apply(k, render("copy-pod.yaml", DEADLINE=int(rem()), RUN=stamp, APP_IMAGE=base["app_image"]), NS)
            copy_applied = True
            if not w.wait_for(lambda e: e["object"]["metadata"].get("name") == "sp-backup-copy" and e["type"] == "ADDED", 60):
                return fail(["watch-not-synced"])
            wait_pod(k, "sp-backup-copy", NS, min(180, int(rem())))
            pod = k.json("get", "pod", "sp-backup-copy")
            run.update(copy_pod_uid=pod["metadata"]["uid"], copy_node=pod["spec"]["nodeName"])
            write_json(RUN_DIR / "copy.json", run)
            codes = lib.check_quiesced(k.collect(base["installer_job"]), base, run, revs)
            if codes:
                return fail(codes)
            ship_tools(k, "sp-backup-copy", "copy", "/scratch/tools", NS, rem())
            audit1 = json.loads(sh(podjob(k, "audit", "/control", "/data"), rem(), capture_output=True, check=True).stdout)
            codes = audit_codes(audit1)
            if codes:
                return fail(codes)
            inv = json.loads(sh(podjob(k, "inventory", "/control", "/data"), rem(), capture_output=True, check=True).stdout)
            if inv["alias"]:
                return fail(["alias-" + c for c in sorted(set(inv["alias"]))])
            if any(e["t"] == "x" or (e["u"], e["g"]) != (10001, 10001) for v in inv["inventory"].values() for e in v):
                return fail(["entry-owner-or-type"])
            described = json.loads(sh(podjob(k, "describe", "/control", "/data"), rem(), capture_output=True, check=True).stdout)
            if described["missing_workspaces"]:
                return fail(["workspace-missing-at-capture"])
            facts = pg_facts(k, primary, timeout=rem())
            codes = lib.check_pg_facts(facts)
            if codes:
                return fail(codes)
            artifacts = {}
            for name, argv in (("pg", producer(k, primary, "postgres", "pg_dump -Fc --no-acl -h /controller/run -U postgres identity")),
                               ("control", podjob(k, "tar", "/control")), ("customers", podjob(k, "tar", "/data"))):
                lib.capture_allowance(clock, time.time())
                rec = capture.capture_stream(argv, recipient, staging, name, deadline)
                artifacts[rec.pop("name")] = rec
            # source metadata audited AGAIN before anything is published
            audit2 = json.loads(sh(podjob(k, "audit", "/control", "/data"), rem(), capture_output=True, check=True).stdout)
            codes = audit_codes(audit2) + (["source-metadata-changed"] if audit2 != audit1 else [])
            # end barrier: a write to our own pod must come back through the watch before it is stopped
            token = uuid.uuid4().hex
            sh(k.argv("annotate", "pod", "sp-backup-copy", "ailab.io/barrier=" + token, "--overwrite"), 30, check=True, capture_output=True)
            reached = w.wait_for(lambda e: e["object"]["metadata"].get("annotations", {}).get("ailab.io/barrier") == token, 60)
            events, healthy = w.stop()
            w = None
            allowed = {run["copy_pod_uid"], *base["installer_pod_uids"]}
            codes += lib.evaluate_watch([watch.pod_event(e) for e in events], allowed, primary, base["pg_uids"], True, reached, healthy)
            codes += lib.check_quiesced(k.collect(base["installer_job"]), base, run, revs)
            if codes:
                return fail(sorted(set(codes)))
            sh(k.argv("delete", "pod", "sp-backup-copy", "--wait=true", "--timeout=120s"), 150, check=True, capture_output=True)
            copy_applied = False
            manifest = lib.build_manifest(stamp, recipient, artifacts, {
                "baseline": base, "stopped": revs, "inventory": inv["inventory"], "dbs": described["dbs"],
                "expected_workspaces": described["expected_workspaces"], "pg": facts, "roots": inv["roots"],
                "sops": dict(s.split("=", 1) for s in args.sops_rev), "cnpg_image": pg_image,
                "app_image": base["app_image"], "keycloak_image": base["keycloak_image"]})
            proc = sh(["age", "-r", recipient, "-o", str(staging / "manifest.age")], 60, input=lib.json_compact(manifest), capture_output=True)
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
    except (lib.Refusal, capture.CaptureError, subprocess.TimeoutExpired) as exc:
        return fail([str(exc) if not isinstance(exc, subprocess.TimeoutExpired) else "timeout"])
    finally:
        if w is not None:
            w.stop()
        if copy_applied:
            sh(k.argv("delete", "pod", "sp-backup-copy", "--wait=true", "--timeout=120s"), 150, capture_output=True)
        (RUN_DIR / "copy.json").unlink(missing_ok=True)


def cmd_offsite_job(args):
    """Start the unscheduled off-site leg for one stamp in the identity-checked context and wait, bounded, for the verdict."""
    k = bound_kube()
    name = "rclone-specpulse-" + lib.validate_stamp(args.stamp).lower()
    sh(["kubectl", "--context", k.context, "-n", "backup-offsite", "create", "job", name, "--from=cronjob/rclone-specpulse"], 60,
       check=True, capture_output=True)
    for _ in range(180):
        st = k.json("get", "job", name, ns="backup-offsite").get("status", {})
        if st.get("succeeded"):
            say("PASS offsite-leg")
            return 0
        if st.get("failed"):
            return fail(["offsite-leg-failed"])
        time.sleep(10)
    return fail(["offsite-leg-timeout"])


# ---------------------------------------------------------------- admin: drill

# A valid DNS query (A record for the live identity Service) and TCP connects to controlled targets. A drop is a TIMEOUT:
# a refusal or "unreachable" means a host answered or routing failed, which is not proof of denial.
PROBE_SCRIPT = r'''import socket, struct, threading
def loop():
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
    threading.Thread(target=lambda: srv.accept(), daemon=True).start()
    c = socket.socket(); c.settimeout(3)
    try:
        c.connect(srv.getsockname()); return "PASS"
    except OSError:
        return "FAIL"
def tcp(h, p):
    s = socket.socket(); s.settimeout(4)
    try:
        s.connect((h, p)); return "OPEN"
    except socket.timeout:
        return "BLOCKED"
    except ConnectionRefusedError:
        return "REACHED"
    except OSError:
        return "INCONCLUSIVE"
def dns(server):
    q = struct.pack(">HHHHHH", 0x5a5a, 0x0100, 1, 0, 0, 0)
    for label in "identity.specpulse-hosted.svc.cluster.local".split("."):
        q += bytes([len(label)]) + label.encode()
    q += b"\x00" + struct.pack(">HH", 1, 1)
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u.settimeout(4)
    try:
        u.sendto(q, (server, 53)); u.recvfrom(512); return "OPEN"
    except socket.timeout:
        return "BLOCKED"
    except OSError:
        return "INCONCLUSIVE"
print("control-loopback", loop())
for name, host, port in %r:
    print(name, tcp(host, port))
print("dns-udp", dns(%r))
'''


def probe_targets(k):
    def ip(ns, svc):
        return k.text("get", "svc", svc, "-o", "jsonpath={.spec.clusterIP}", ns=ns)
    dns = ip("kube-system", "kube-dns")
    return [("live-identity", ip(NS, "identity"), 8080), ("apiserver", ip("default", "kubernetes"), 443),
            ("dns-tcp", dns, 53), ("public", "1.1.1.1", 443), ("google", "142.250.74.46", 443)], dns


def isolation_verdicts(output):
    """Lines of 'name VERDICT' -> PASS/FAIL/INCONCLUSIVE lines. Only a loopback-controlled run with a drop (timeout) is a pass."""
    got = {p[0]: p[1] for p in (ln.split() for ln in output.splitlines()) if len(p) == 2}
    out = ["%s isolation:control-loopback" % ("PASS" if got.get("control-loopback") == "PASS" else "INCONCLUSIVE")]
    for name in ("live-identity", "apiserver", "dns-tcp", "public", "google", "dns-udp"):
        verdict = {"BLOCKED": "PASS", "OPEN": "FAIL", "REACHED": "FAIL"}.get(got.get(name), "INCONCLUSIVE")
        out.append("%s isolation:%s" % (verdict, name))
    return out


def cmd_drill_up(args):
    """stdin: the decrypted manifest. The ONLY source is the fresh Drive read-back directory."""
    k = bound_kube()
    stamp = lib.validate_stamp(args.stamp)
    manifest = json.loads(sys.stdin.read())
    if manifest.get("stamp") != stamp:
        return fail(["manifest-stamp"])
    src = STATE / "readback" / stamp
    names = [p.name for p in src.iterdir()] if src.is_dir() else []
    codes = lib.check_readback_listing(names)
    if not codes:
        files = {}
        for name in manifest["artifacts"]:
            p = src / name
            if p.is_symlink() or not p.is_file():
                codes.append("readback-not-regular")
                continue
            sha, n = capture.sha256_file(p)
            files[name] = (n, sha)
        codes += lib.check_downloaded(manifest, files)
    if codes:
        return fail(sorted(set(codes)))
    base = manifest["baseline"]
    if base["cluster"] != expected_cluster():
        return fail(["manifest-cluster-mismatch"])
    run_id = "%s-%d" % (stamp, int(time.time()))
    # exclusive create: AlreadyExists or any other failure is a refusal, never an adoption
    ns_text, rest = render("drill-namespace.yaml", RUN=run_id).split("\n---\n", 1)
    made = sh(["kubectl", "--context", k.context, "create", "-f", "-", "-o", "json"], 60, input=ns_text.encode(), capture_output=True)
    if made.returncode:
        return fail(["drill-namespace-exists" if b"AlreadyExists" in made.stderr else "drill-namespace-create-failed"])
    ns_uid = json.loads(made.stdout)["metadata"]["uid"]
    write_json(RUN_DIR / "drill.json", {"run": run_id, "stamp": stamp, "namespace_uid": ns_uid, "cluster": base["cluster"]})
    apply(k, rest)
    inv = manifest["inventory"]
    big = sum(e.get("s", 0) for e in inv["customers"] if e["t"] == "f")
    ctl = sum(e.get("s", 0) for e in inv["control"] if e["t"] == "f")
    mib = 2**20
    pg_mib = max(256, int(manifest["artifacts"]["pg.age"]["plain_bytes"] * 6 / mib) + 256)
    cust_mem = big < 256 * mib
    cust_mib = max(256, int(big * 2 / mib) + 256)
    ctl_mib = max(64, int(ctl * 2 / mib) + 64)
    verify_mem = 512 + ctl_mib + 64 + (cust_mib if cust_mem else 0)
    nodes = k.json("get", "nodes", ns="default")["items"]
    alloc = max((int(re.sub(r"\D", "", n["status"]["allocatable"].get("ephemeral-storage", "0")) or 0) for n in nodes), default=0)
    if not cust_mem and cust_mib * mib > alloc * 0.5:
        return fail(["customers-volume-exceeds-node-storage"])
    apply(k, render("drill-pod.yaml", RUN=run_id, DEADLINE=7200, CNPG_IMAGE=manifest["cnpg_image"],
                    APP_IMAGE=manifest["app_image"], KEYCLOAK_IMAGE=manifest["keycloak_image"],
                    CUSTOMERS_MEDIUM="Memory" if cust_mem else "", CUSTOMERS_LIMIT="%dMi" % cust_mib,
                    PG_LIMIT="%dMi" % pg_mib, PG_MEM="%dMi" % (pg_mib + 1024), CONTROL_LIMIT="%dMi" % ctl_mib,
                    VERIFY_MEM="%dMi" % verify_mem, EPHEMERAL="%dMi" % (0 if cust_mem else cust_mib + 256) if not cust_mem else "64Mi"), DRILL)
    wait_pod(k, "drill", DRILL, 300)
    ship_tools(k, "drill", "verify", "/tmp/tools", DRILL)
    for _ in range(60):
        if sh(k.exec_argv("drill", "postgres", ["pg_isready", "-h", "/pgdata"], ns=DRILL, stdin=False), 30, capture_output=True).returncode == 0:
            break
        time.sleep(2)
    sh(k.exec_argv("drill", "postgres", ["psql", "-h", "/pgdata", "-U", "drill_admin", "-d", "postgres", "-c",
                                         "create role identity login nosuperuser", "-c",
                                         "create database identity owner identity"], ns=DRILL, stdin=False), 60,
       check=True, capture_output=True)
    say("PASS drill-up")
    return 0


def cmd_drill_probe(args):
    """From the ACTUAL data pod, before any secret or archive: denial must be proven, never inferred from errors."""
    k = bound_kube()
    rec = read_json(RUN_DIR / "drill.json")
    got = k.text("get", "namespace", DRILL, "-o", "jsonpath={.metadata.uid}")
    if got != rec["namespace_uid"]:
        return fail(["namespace-of-another-run"])
    targets, dns = probe_targets(k)
    out = sh(k.exec_argv("drill", "verify", ["python", "-I", "-c", PROBE_SCRIPT % (targets, dns)], ns=DRILL, stdin=False), 120,
             capture_output=True)
    lines = isolation_verdicts(out.stdout.decode())
    cep = k.json("get", "ciliumendpoints.cilium.io", "drill", ns=DRILL)
    pol = cep.get("status", {}).get("policy", {})
    enforcing = bool(pol.get("ingress", {}).get("enforcing")) and bool(pol.get("egress", {}).get("enforcing"))
    lines.append("%s isolation:cilium-enforcing" % ("PASS" if enforcing else "INCONCLUSIVE"))
    say(*lines)
    return 0 if all(ln.startswith("PASS") for ln in lines) else 1


def cmd_drill_token(args):
    """A ~10 min drill-scoped credential, as a kubeconfig on stdout, for the namespace this run created (UID checked)."""
    k = bound_kube()
    rec = read_json(RUN_DIR / "drill.json")
    if k.text("get", "namespace", DRILL, "-o", "jsonpath={.metadata.uid}") != rec["namespace_uid"]:
        raise lib.Refusal("namespace-of-another-run")
    token = k.text("create", "token", "drill-client", "--duration=10m", ns=DRILL)

    def view(path):
        return sh(["kubectl", "--context", k.context, "config", "view", "--minify", "--raw", "-o",
                   "jsonpath={.clusters[0].cluster.%s}" % path], 30, capture_output=True, check=True).stdout.decode()

    sys.stdout.write("apiVersion: v1\nkind: Config\nclusters:\n- name: c\n  cluster: {server: %s, certificate-authority-data: %s}\n"
                     "users:\n- name: u\n  user: {token: %s}\ncontexts:\n- name: drill\n  context: {cluster: c, user: u, namespace: %s}\n"
                     "current-context: drill\n" % (view("server"), view("certificate-authority-data"), token, DRILL))
    return 0


def cmd_drill_down(args):
    k = bound_kube()
    path = RUN_DIR / "drill.json"
    got = sh(k.argv("get", "namespace", DRILL, "-o", "jsonpath={.metadata.uid}"), 30, capture_output=True)
    if got.returncode and b"NotFound" not in got.stderr:
        return fail(["namespace-state-unknown"])  # a failed GET is not absence
    if got.returncode == 0:
        if not path.exists():
            return fail(["namespace-of-another-run"])
        rec = read_json(path)
        if got.stdout.decode() != rec["namespace_uid"]:
            return fail(["namespace-of-another-run"])
        body = json.dumps({"kind": "DeleteOptions", "apiVersion": "v1", "preconditions": {"uid": rec["namespace_uid"]}})
        opts = RUN_DIR / "delete-options.json"
        opts.write_text(body)
        sh(["kubectl", "--context", k.context, "delete", "--raw", "/api/v1/namespaces/" + DRILL, "-f", str(opts)], 60,
           check=True, capture_output=True)
        opts.unlink(missing_ok=True)
        for _ in range(150):
            again = sh(k.argv("get", "namespace", DRILL), 30, capture_output=True)
            if again.returncode and b"NotFound" in again.stderr:
                break
            time.sleep(2)
        else:
            return fail(["namespace-not-gone"])
    left = [pv for pv in k.json("get", "pv", ns=DRILL)["items"] if pv.get("spec", {}).get("claimRef", {}).get("namespace") == DRILL]
    for pv in left:
        c = pv["spec"]["claimRef"]
        say("FAIL storage-left claimRef=%s/%s pv-uid=%s handle=%s" % (
            c["namespace"], c["name"], pv["metadata"]["uid"], pv["spec"].get("csi", {}).get("volumeHandle")))
    if left:
        return 1  # never `tridentctl delete`: unexpected storage is the owner's to investigate
    path.unlink(missing_ok=True)
    say("PASS drill-down", "PASS no-pv-left")
    return 0


# ---------------------------------------------------------------- data client (drill-scoped credential only)

def load_manifest():
    return json.loads(MANIFEST_TMP.read_text())


def cmd_drill_access(args):
    """SelfSubjectAccessReviews with the REAL token: drill exec allowed, live exec forbidden. Anything else fails."""
    k = kube.Kube(context="drill")

    def can_i(ns):
        out = sh(["kubectl", "--context", k.context, "auth", "can-i", "create", "pods/exec", "-n", ns], 30, capture_output=True)
        return out.stdout.decode().strip()

    codes = lib.check_access_answers(can_i(DRILL), can_i(NS))
    if codes:
        return fail(codes)
    say("PASS token-scope")
    return 0


def cmd_drill_manifest(args):
    data = sys.stdin.buffer.read()
    if json.loads(data).get("stamp") != lib.validate_stamp(args.stamp):
        return fail(["manifest-stamp"])
    MANIFEST_TMP.write_bytes(data)
    os.chmod(MANIFEST_TMP, 0o600)
    say("PASS manifest-loaded")
    return 0


def cmd_drill_expect(args):
    """The ciphertext digest and size the manifest records for one artifact (the wrapper compares them before each pass)."""
    rec = load_manifest()["artifacts"].get(args.artifact + ".age")
    if rec is None:
        return fail(["unknown-artifact"])
    say("%s %d" % (rec["sha256"], rec["bytes"]))
    return 0


def cmd_drill_sops(args):
    """The recorded SOPS records (name, applied commit, blob) for the wrapper to recover and decrypt."""
    for name, rec in sorted(load_manifest().get("sops", {}).items()):
        commit, _, blob = rec.partition(":")
        if not (lib.SHA_RE.match(commit) and lib.SHA_RE.match(blob)):
            return fail(["sops-record-malformed"])
        say("%s %s %s" % (name, commit, blob))
    return 0


def cmd_drill_hash(args):
    rec = load_manifest()["artifacts"].get(args.artifact + ".age")
    if rec is None:
        return fail(["unknown-artifact"])
    codes = stream.hash_stream(sys.stdin.buffer, rec, args.artifact in ("control", "customers"))
    if codes:
        return fail(codes)
    say("PASS authenticated-read:" + args.artifact)
    return 0


UNTAR = ("umask 077; exec tar -x --numeric-owner --same-permissions --acls --xattrs "
         "--exclude=./ -C %s")


def cmd_drill_feed(args):
    k = kube.Kube(context="drill")
    rec = load_manifest()["artifacts"].get(args.artifact + ".age")
    if rec is None:
        return fail(["unknown-artifact"])
    container, cmd = {
        "pg": ("postgres", ["pg_restore", "--role=identity", "-O", "-x", "-e", "-h", "/pgdata", "-U", "identity", "-d", "identity"]),
        "control": ("verify", ["sh", "-c", UNTAR % "/control"]),
        "customers": ("verify", ["sh", "-c", UNTAR % "/data"]),
    }[args.artifact]
    codes = stream.feed_stream(sys.stdin.buffer, k.exec_argv("drill", container, cmd, ns=DRILL), rec)
    if codes:
        return fail(["feed-%s-%s" % (args.artifact, c) for c in codes])
    say("PASS restored:" + args.artifact)
    return 0


def cmd_drill_secret(args):
    """A matched secret (policy, clients, root), decrypted outside, streamed into the memory-backed /run/secrets."""
    if args.name not in ("policy", "clients", "root"):
        return fail(["unknown-secret"])
    k = kube.Kube(context="drill")
    proc = sh(k.exec_argv("drill", "verify", ["sh", "-c", "umask 077; cat > /run/secrets/%s" % args.name], ns=DRILL), 60,
              input=sys.stdin.buffer.read(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if proc.returncode:
        return fail(["secret-" + args.name])
    say("PASS secret:" + args.name)
    return 0


def cmd_drill_nonempty(args):
    """A decrypted field that must exist and be non-empty; only a verdict leaves (the bytes are never kept or printed)."""
    n = 0
    for block in iter(lambda: sys.stdin.buffer.read(65536), b""):
        n += len(block.strip())
    if not n:
        return fail(["secret-empty:" + args.name])
    say("PASS decrypts:" + args.name)
    return 0


class Stage(Exception):
    """A drill stage failed: carries the FAIL lines; the caller stops before any later stage (above all before a gate)."""


def cmd_drill_verify(args):
    k = kube.Kube(context="drill")
    manifest = load_manifest()

    def pod(container, cmd, data=None, timeout=120):
        return sh(k.exec_argv("drill", container, cmd, ns=DRILL, stdin=data is not None), timeout, input=data, capture_output=True)

    def need(ok, name):
        if not ok:
            raise Stage("FAIL " + name)
        say("PASS " + name)

    try:
        # 1. exact filesystem inventory BEFORE any WAL recovery (the only place it is compared)
        r = pod("verify", ["python", "-I", "/tmp/tools/podjob.py", "inventory", "/control", "/data"], timeout=600)
        need(r.returncode == 0, "inventory-readable")
        inv = json.loads(r.stdout)
        for vol in ("control", "customers"):
            need(not lib.compare_inventory(manifest["inventory"][vol], inv["inventory"][vol]), "inventory-" + vol)
        # 2. the owner's SQLite checks, ticket invalidation included
        r = pod("verify", ["python", "-I", "/tmp/tools/verify.py", "/control", "/data"],
                json.dumps({"dbs": manifest["dbs"], "expected_workspaces": manifest["expected_workspaces"]}).encode(), 600)
        lines = [ln for ln in r.stdout.decode().splitlines() if SAFE_LINE.match(ln)]
        say(*lines)
        need(r.returncode == 0 and bool(lines) and all(ln.startswith("PASS") for ln in lines), "sqlite-checks")
        # 3. PostgreSQL as the application role: equality AND the required facts, independently
        got = pg_facts(k, "drill", "postgres", DRILL, ("-h", "/pgdata", "-U", "identity"))
        for name in ("counts", "realms", "clients", "redirects", "brokers"):
            need(got[name] == manifest["pg"][name], "pg-" + name)
        need(not lib.check_pg_facts(got), "pg-required-facts")
        # 4. START gate, in order: Keycloak only after every check above passed, the app only once Keycloak is ready
        need(pod("verify", ["sh", "-c", "touch /gate/keycloak"]).returncode == 0, "keycloak-released")
        probe = ("import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:9000/health/ready',"
                 "timeout=3).status==200 else 1)")
        ready = False
        for _ in range(120):
            if pod("verify", ["python", "-I", "-c", probe]).returncode == 0:
                ready = True
                break
            time.sleep(3)
        need(ready, "keycloak-ready")
        need(pod("verify", ["sh", "-c", "cat > /gate/app_health.py"], (PKG / "app_health.py").read_bytes()).returncode == 0, "app-health-delivered")
        need(pod("verify", ["sh", "-c", "touch /gate/app"]).returncode == 0, "app-released")
        verdict = b""
        for _ in range(90):
            r = pod("verify", ["sh", "-c", "cat /gate/app-health 2>/dev/null || true"])
            verdict = r.stdout.strip()
            if verdict in (b"PASS", b"FAIL"):
                break
            time.sleep(2)
        need(verdict == b"PASS", "app-health")
    except Stage as stop:
        say(str(stop))
        return 1
    return 0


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

    add("check", cmd_check, no_wait={"action": "store_true"})
    add("baseline", cmd_baseline)
    add("clock-start", cmd_clock_start)
    add("revisions", cmd_revisions)
    add("stopped", cmd_stopped, "base", "first", "second")
    add("backup", cmd_backup, "stamp", confirm_recipient={"required": True}, sops_rev={"action": "append", "default": []})
    add("drill-up", cmd_drill_up, "stamp")
    add("drill-probe", cmd_drill_probe)
    add("drill-token", cmd_drill_token)
    add("drill-down", cmd_drill_down)
    add("drill-access", cmd_drill_access)
    add("drill-manifest", cmd_drill_manifest, "stamp")
    add("drill-expect", cmd_drill_expect, "artifact")
    add("drill-sops", cmd_drill_sops)
    add("offsite-job", cmd_offsite_job, "stamp")
    add("drill-hash", cmd_drill_hash, "artifact")
    add("drill-feed", cmd_drill_feed, "artifact")
    add("drill-secret", cmd_drill_secret, "name")
    add("drill-nonempty", cmd_drill_nonempty, "name")
    add("drill-verify", cmd_drill_verify)
    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except (lib.Refusal, capture.CaptureError) as exc:
        return fail([str(exc)])
    except subprocess.TimeoutExpired:
        return fail(["timeout"])
    except Exception as exc:  # noqa: BLE001 - only the type leaves, never a message
        return fail(["error-" + type(exc).__name__])


if __name__ == "__main__":
    sys.exit(main())
