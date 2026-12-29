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
import shutil
import signal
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
STAGE_LIMIT = int(os.environ.get("SP_STAGE_LIMIT", "540"))
# The two bulk streams carry a whole archive and have no fixed duration. kubectl exec authenticates ONCE at connect, so a stream
# that outlives the ten-minute token is not interrupted by it; they are bounded by the drill pod's own deadline instead.
STREAM_LIMIT = int(os.environ.get("SP_STREAM_LIMIT", "7200"))
STREAM_CMDS = {"drill-hash", "drill-feed"}


def alarm_limit(cmd):
    """Seconds after which a data-client command is cut (None: not a data-client command)."""
    if cmd not in DC_CMDS:
        return None
    return STREAM_LIMIT if cmd in STREAM_CMDS else STAGE_LIMIT
DC_CMDS = {"drill-access", "drill-hash", "drill-feed", "drill-secret", "drill-verify", "drill-nonempty"}
DC_POD_CMDS = {"drill-feed", "drill-secret", "drill-verify"}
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


_BUDGET = {"deadline": None}


def remaining():
    """Seconds left in the outage budget, or None when no budget is running."""
    d = _BUDGET["deadline"]
    return None if d is None else d - time.time()


def sh(argv, timeout, budget=True, **kw):
    """Every external call is bounded by its own limit AND the one remaining-deadline calculation (cleanup passes
    budget=False: it runs inside the resume reserve)."""
    left = remaining() if budget else None
    if left is not None:
        if left <= 0:
            raise lib.Refusal("outage-budget-exhausted")
        timeout = min(timeout, left)
    return subprocess.run(argv, timeout=max(1, int(timeout)), **kw)


def expected_cluster():
    want = os.environ.get("SP_EXPECTED_CLUSTER", "").strip()
    if not want:
        raise lib.Refusal("expected-cluster-not-set")
    return want


def bound_kube(context=lib.CONTEXT):
    """A Kube whose cluster identity matches the INDEPENDENTLY committed one, and whose kubeconfig verifies TLS over HTTPS.
    Checked before anything is read or written."""
    k = kube.Kube(context=context, remaining=remaining)
    codes = lib.check_kubeconfig(k.kubeconfig())
    if codes:
        raise lib.Refusal(codes[0])
    if k.cluster_identity() != expected_cluster():
        raise lib.Refusal("wrong-cluster")
    return k


def delete_by_uid(k, path, uid, ns=None):
    """DELETE with a UID precondition: removes only the object this run created."""
    opts = RUN_DIR / ("delete-%s.json" % uuid.uuid4().hex)
    opts.parent.mkdir(parents=True, exist_ok=True)
    opts.write_text(json.dumps({"kind": "DeleteOptions", "apiVersion": "v1", "preconditions": {"uid": uid}}))
    try:
        return sh(["kubectl", "--context", k.context, "delete", "--raw", path, "-f", str(opts)], 60, budget=False,
                  capture_output=True)
    finally:
        opts.unlink(missing_ok=True)


def apply(k, text, ns=None, timeout=60):
    argv = ["kubectl", "--context", k.context] + (["-n", ns] if ns else []) + ["apply", "-f", "-"]
    sh(argv, timeout, input=text.encode(), check=True, capture_output=True)


def create_exclusive(k, text, ns=None, timeout=60):
    """`create` (never apply): an existing object of that name is an error, never adopted. Returns the created object."""
    argv = ["kubectl", "--context", k.context] + (["-n", ns] if ns else []) + ["create", "-f", "-", "-o", "json"]
    made = sh(argv, timeout, input=text.encode(), capture_output=True)
    if made.returncode:
        raise lib.Refusal("already-exists" if b"AlreadyExists" in made.stderr else "create-failed")
    return json.loads(made.stdout)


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


def _ready(pod):
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in pod["status"].get("conditions", []))


def _settled(dep):
    st, md = dep.get("status", {}), dep["metadata"]
    want = dep["spec"].get("replicas")
    return (st.get("observedGeneration") == md.get("generation") and want is not None and
            st.get("replicas") == want and st.get("readyReplicas") == want and st.get("updatedReplicas") == want)


CYCLE_FILES = ("baseline.json", "stopped.json", "clock.json")


def retire_cycle(k):
    """Archive the finished (or abandoned) cycle's records so the next baseline can start. It refuses while a capture or a
    drill is active, judged by BOTH the recorded state and the cluster, and it never touches drill.json: a live drill
    namespace keeps its ownership record until `drill-down` removes both. Returns refusal codes."""
    if (RUN_DIR / "copy.json").exists():
        return ["capture-active (a killed capture: `just sp-backup-recover-capture`)"]
    if (RUN_DIR / "drill.json").exists():
        return ["drill-active (run drill-down first)"]
    for kind, name, ns, code in (("namespace", DRILL, None, "drill-namespace-present-or-unknown"),
                                 ("pod", "sp-backup-copy", NS, "copy-pod-present-or-unknown")):
        got = sh(k.argv("get", kind, name), 30, budget=False, capture_output=True)
        if not (got.returncode != 0 and b"NotFound" in got.stderr):  # absence is PROVEN, a failed GET is not absence
            return [code]
    base = read_json(RUN_DIR / "baseline.json")
    dest = RUN_DIR / "archive" / base["run_id"]
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in CYCLE_FILES:
        if (RUN_DIR / name).exists():
            os.replace(RUN_DIR / name, dest / name)
    return []


def cmd_recover_capture(args):
    """Clear the records a HARD-KILLED capture leaves behind: `sets/.lock` and `run/copy.json`. The wrapper calls this only
    after taking the run lock (so no capture of this workstation is alive). Here the old capture's cluster resources must be
    PROVEN gone (copy pod, deny policy), and the two records must belong to the same capture (matching token)."""
    k = bound_kube()
    copy, lockfile = RUN_DIR / "copy.json", STATE / "sets" / ".lock"
    if not copy.exists() and not lockfile.exists():
        return fail(["no-capture-records"])
    rec = read_json(copy) if copy.exists() else {}
    token = lockfile.read_text().strip() if lockfile.exists() else ""
    if rec and token and rec.get("capture_id") != token:
        return fail(["capture-records-disagree"])  # not one capture's records: never guess
    for kind, name, code in (("pod", "sp-backup-copy", "copy-pod-still-present-or-unknown"),
                             ("networkpolicy", "sp-backup-copy-deny", "copy-netpol-still-present-or-unknown")):
        got = sh(k.argv("get", kind, name), 30, budget=False, capture_output=True)
        if not (got.returncode != 0 and b"NotFound" in got.stderr):  # absence is PROVEN, a failed GET is not absence
            return fail([code])
    for staged in sorted((STATE / "sets").glob(".staging-*")):  # the dead capture's partial ciphertext
        shutil.rmtree(staged, ignore_errors=True)
    copy.unlink(missing_ok=True)
    lockfile.unlink(missing_ok=True)
    say("PASS capture-records-cleared")
    return 0


def cmd_finalize(args):
    k = bound_kube()
    if not (RUN_DIR / "baseline.json").exists():
        return fail(["no-cycle-to-finalize"])
    codes = retire_cycle(k)
    if codes:
        return fail(codes)
    say("PASS cycle-finalized")
    return 0


def cmd_baseline(args):
    """Before the FIRST stop commit. stdin: the install layer's job.yaml at the applied install revision. Refuses anything
    incomplete or rolling: the full ready stack (web AND provision, Keycloak, the CNPG instances) with controller-owned,
    Ready pods, settled Deployments whose desired and running configuration revisions agree, digest-pinned images, the
    claims bound, the installer Job Complete. It never supersedes a run that is in progress."""
    import yaml
    k = bound_kube()
    if (RUN_DIR / "baseline.json").exists():
        if not args.supersede:
            return fail(["run-in-progress (finish the cycle with `just sp-backup-finalize`, or pass --supersede to finalize and "
                         "start over; both refuse while a capture or a drill is active)"])
        codes = retire_cycle(k)
        if codes:
            return fail(codes)
    kcfg = lib.check_kubeconfig(k.kubeconfig())
    if kcfg:
        return fail(kcfg)
    job = lib.installer_job_name(list(yaml.safe_load_all(sys.stdin.read())))
    snap = k.collect(job)
    pods = k.json("get", "pods")["items"]
    deps = {d["metadata"]["name"]: d for d in k.json("get", "deployments")["items"]}
    images, bad = {}, []
    for p in pods:
        if p["status"].get("phase") != "Running":
            continue
        if not _ready(p):
            bad.append("pod-not-ready")
        if not p["metadata"].get("ownerReferences"):
            bad.append("pod-not-controller-owned")
        for cs in p["status"].get("containerStatuses", []):
            ref = image_id(cs)
            images["%s/%s" % (p["metadata"]["name"], cs["name"])] = ref
            if not re.search(r"@sha256:[0-9a-f]{64}$", ref):
                bad.append("image-unresolved")
    def by(prefix, container):
        return [v for key, v in images.items() if key.startswith(prefix) and key.endswith("/" + container)]
    app, prov = by("specpulse-hosted-", "web"), by("specpulse-hosted-", "provision")
    kc, pg = by("identity-", "keycloak"), by("sp-identity-pg-", "postgres")
    if len(app) != 1 or len(prov) != 1 or len(kc) != 1 or len(pg) < 1:
        bad.append("running-stack-incomplete")
    for name in ("specpulse-hosted", "identity"):
        if name not in deps or not _settled(deps[name]):
            bad.append("rollout-not-settled:" + name)
    config_rev = None
    if "specpulse-hosted" in deps:
        want = deps["specpulse-hosted"]["spec"]["template"]["metadata"].get("annotations", {}).get("ailab.io/config-revision")
        config_rev = want
        running = {p["metadata"].get("annotations", {}).get("ailab.io/config-revision") for p in pods
                   if p["metadata"]["name"].startswith("specpulse-hosted-") and p["status"].get("phase") == "Running"}
        if not want or running != {want}:
            bad.append("config-revision-mismatch")
    if not snap["job"]["complete"]:
        bad.append("installer-not-complete")
    if set(snap["claims"]) != set(lib.CLAIMS) or any(c["phase"] != "Bound" or c["claim_ref_uid"] != c["pvc_uid"]
                                                      for c in snap["claims"].values()):
        bad.append("claims-not-bound")
    if not all(snap["flux"].get(ks) for ks in lib.FLUX_KUSTOMIZATIONS):
        bad.append("revisions-missing")
    if bad:
        return fail(sorted(set(bad)))
    pg_images = {key.split("/")[0]: v for key, v in images.items()
                 if key.startswith("sp-identity-pg-") and key.endswith("/postgres")}
    base = {"run_id": uuid.uuid4().hex, "installer_job": job, "installer_job_uid": snap["job"]["uid"],
            "revisions": {ks: snap["flux"][ks] for ks in lib.FLUX_KUSTOMIZATIONS},
            "images": images, "app_image": app[0], "keycloak_image": kc[0], "pg_images": pg_images,
            "config_revision": config_rev, "cluster": snap["cluster_id"], "cluster_uid": snap["cluster"]["uid"],
            "claims": {n: {key: c[key] for key in ("pvc_uid", "pv", "pv_uid")} for n, c in snap["claims"].items()},
            "installer_pod_uids": [p["uid"] for p in snap["pods"] if p["job"] == job],
            "pg_uids": {p["name"]: p["uid"] for p in snap["pods"] if lib.PG_POD_RE.match(p["name"])}}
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
    "brokers": "select r.name||'/'||i.provider_alias||' '||i.provider_id||' '||i.enabled from identity_provider i "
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
    size = psql_lines(k, pod, container, "select pg_database_size('identity')", extra, ns, timeout)
    facts["pg_bytes"] = int(size[0]) if size else 0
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


def cluster_watch_path():
    # no resourceVersion: the stream OPENS with the current state (an ADDED event), which is the synchronisation proof
    return ("/apis/postgresql.cnpg.io/v1/namespaces/%s/clusters?watch=1&fieldSelector=metadata.name%%3D%s"
            "&allowWatchBookmarks=true&timeoutSeconds=7200" % (NS, lib.CLUSTER_NAME))


def release_copy_pod(k, uid, pvs):
    """UID-preconditioned delete of OUR copy pod, then confirmation that it is gone and both claims are released."""
    if not uid:
        return True
    delete_by_uid(k, "/api/v1/namespaces/%s/pods/sp-backup-copy" % NS, uid)
    for _ in range(60):
        gone = sh(k.argv("get", "pod", "sp-backup-copy", "-o", "jsonpath={.metadata.uid}"), 30, budget=False, capture_output=True)
        held = [a for a in k.json("get", "volumeattachments.storage.k8s.io", ns=NS)["items"]
                if a["spec"]["source"].get("persistentVolumeName") in pvs]
        absent = ((gone.returncode != 0 and b"NotFound" in gone.stderr)
                  or (gone.returncode == 0 and gone.stdout.decode().strip() != uid))  # a failed GET is not absence
        if absent and not held:
            return True
        time.sleep(2)
    return False


NETPOL_PATH = "/apis/networking.k8s.io/v1/namespaces/%s/networkpolicies/sp-backup-copy-deny" % NS


def drop_netpol(k, uid):
    """UID-preconditioned delete of the deny policy THIS run created; True when it is gone (or never was ours)."""
    if not uid:
        return True
    got = delete_by_uid(k, NETPOL_PATH, uid)
    return got.returncode == 0 or b"NotFound" in got.stderr


def cmd_backup(args):
    k = bound_kube()
    stamp = lib.validate_stamp(args.stamp)
    recipient = lib.check_recipients(sys.stdin.read(), args.confirm_recipient)
    base, revs = load_run()
    stopped = read_json(RUN_DIR / "stopped.json")
    sops = dict(x.split("=", 1) for x in args.sops_rev)
    codes = lib.check_sops_records(sops, stopped["second"])
    if codes:
        return fail(codes)
    clock = load_clock(base)
    sets = STATE / "sets"
    staging, final = sets / (".staging-" + stamp), sets / stamp
    sets.mkdir(parents=True, exist_ok=True, mode=0o700)
    run = {"copy_pod_uid": None, "copy_node": None, "pg_uid": None, "netpol_uid": None}
    w = cw = None
    pvs = {c["pv"] for c in base["claims"].values()}
    deadline = clock + lib.OUTAGE_BUDGET - lib.RESUME_RESERVE
    _BUDGET["deadline"] = deadline
    rem = lambda: deadline - time.time()  # noqa: E731

    try:
        with capture.SetLock(sets) as setlock:
            try:
                lib.capture_allowance(clock, time.time())
                codes, snap = preflight(k, base, revs, None)
                if codes:
                    return fail(codes)
                primary = snap["primary"]["current"]
                run["pg_uid"] = snap["primary"]["uid"]
                pg_image = base["pg_images"].get(primary)
                live_pg = [image_id(cs) for p in k.json("get", "pods")["items"] if p["metadata"]["name"] == primary
                           for cs in p["status"].get("containerStatuses", []) if cs["name"] == "postgres"]
                if not pg_image or live_pg != [pg_image]:
                    return fail(["primary-image-changed"])
                # both watches are live and SYNCHRONISED before the copy pod exists
                cw = watch.Watch(k.watch_argv(cluster_watch_path()))
                cw.start()
                if not cw.wait_for(lambda e: e.get("type") == "ADDED", 60):
                    return fail(["cluster-watch-not-synced"])
                w = watch.Watch(k.watch_argv(pod_watch_path(snap["pod_list_rv"])))
                w.start()
                # the deny policy FIRST, then the pod, created exclusively; its UID is persisted at once
                pod_text, netpol_text = render("copy-pod.yaml", DEADLINE=int(rem()), RUN=stamp, APP_IMAGE=base["app_image"]).split("\n---\n", 1)
                run["netpol_uid"] = create_exclusive(k, netpol_text, NS)["metadata"]["uid"]
                made = create_exclusive(k, pod_text, NS)
                run["copy_pod_uid"] = made["metadata"]["uid"]
                write_json(RUN_DIR / "copy.json", {"capture_id": setlock.token, "pod_uid": run["copy_pod_uid"], "netpol_uid": run["netpol_uid"], "pvs": sorted(pvs)})
                uid = run["copy_pod_uid"]
                if not w.wait_for(lambda e: e["type"] == "ADDED" and e["object"]["metadata"].get("uid") == uid, 60):
                    return fail(["watch-not-synced"])
                wait_pod(k, "sp-backup-copy", NS, min(180, int(rem())))
                run["copy_node"] = k.json("get", "pod", "sp-backup-copy")["spec"]["nodeName"]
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
                    return fail(["entry-owner-type-or-hardlink"])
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
                # source metadata audited AGAIN before anything is published: roots AND every entry
                audit2 = json.loads(sh(podjob(k, "audit", "/control", "/data"), rem(), capture_output=True, check=True).stdout)
                inv2 = json.loads(sh(podjob(k, "inventory", "/control", "/data"), rem(), capture_output=True, check=True).stdout)
                codes = audit_codes(audit2) + (["source-metadata-changed"] if audit2 != audit1 or inv2["inventory"] != inv["inventory"] else [])
                # end barrier: a write to our own pod must come back through the pod watch before it is stopped
                token = uuid.uuid4().hex
                sh(k.argv("annotate", "pod", "sp-backup-copy", "ailab.io/barrier=" + token, "--overwrite"), 30, check=True, capture_output=True)
                reached = w.wait_for(lambda e: e["object"]["metadata"].get("annotations", {}).get("ailab.io/barrier") == token, 60)
                # the Cluster watch has its OWN end barrier, with no write to the Cluster: its final resourceVersion is read
                # AFTER the pod barrier, and the stream must have delivered an event carrying exactly that version (an
                # unchanged object keeps the version of its last event), so every change up to now has been delivered
                crv = k.json("get", "cluster.postgresql.cnpg.io", lib.CLUSTER_NAME)["metadata"]["resourceVersion"]
                creached = cw.wait_for(lambda e: e.get("object", {}).get("metadata", {}).get("resourceVersion") == crv, 60)
                events, healthy = w.stop()
                w = None
                cevents, chealthy = cw.stop()
                cw = None
                allowed = {run["copy_pod_uid"], *base["installer_pod_uids"],
                           *(p["uid"] for p in snap["pods"]
                             if lib.is_idle_dump_pod(p) or lib.is_data_server_pod(p)
                             or lib.is_registry_copy_pod(p))}  # as the preflight saw them
                codes += lib.evaluate_watch([watch.pod_event(e) for e in events], allowed, primary, base["pg_uids"], True, reached, healthy)
                codes += lib.evaluate_cluster_watch([watch.cluster_event(e) for e in cevents], base["cluster_uid"], primary, True, chealthy, creached)
                codes += lib.check_quiesced(k.collect(base["installer_job"]), base, run, revs)
                if codes:
                    return fail(sorted(set(codes)))
                if not release_copy_pod(k, run["copy_pod_uid"], pvs):
                    return fail(["copy-pod-cleanup-unconfirmed"])
                run["copy_pod_uid"] = None
                manifest = lib.build_manifest(stamp, recipient, artifacts, {
                    "baseline": base, "stopped": revs, "inventory": inv["inventory"], "dbs": described["dbs"],
                    "expected_workspaces": described["expected_workspaces"], "pg": facts, "roots": inv["roots"],
                    "sops": sops, "cnpg_image": pg_image, "app_image": base["app_image"],
                    "keycloak_image": base["keycloak_image"]})
                codes = lib.validate_manifest(manifest)
                if codes:
                    return fail(codes)
                proc = sh(["age", "-r", recipient, "-o", str(staging / "manifest.age")], 60, input=lib.json_compact(manifest), capture_output=True)
                if proc.returncode:
                    return fail(["manifest-encrypt"])
                codes = capture.verify_public(staging, artifacts, deadline)  # public-key only: this NEVER decrypts
                if codes:
                    return fail(codes)
                digest, _ = capture.sha256_file(staging / "manifest.age", deadline)  # read under the deadline, BEFORE publication
                capture.publish(staging, final, deadline)
                say("PASS captured %s" % stamp, "MANIFEST-SHA256 %s" % digest,
                    "UNVERIFIED until the Drive read-back and a drill pass. Resume now: Keycloak first, then the app.")
                return 0
            finally:
                # cleanup keeps the run lock and runs outside the budget (it is inside the resume reserve)
                for watcher in (w, cw):
                    if watcher is not None:
                        watcher.stop()
                _BUDGET["deadline"] = None
                if run["copy_pod_uid"] and not release_copy_pod(k, run["copy_pod_uid"], pvs):
                    say("FAIL copy-pod-cleanup-unconfirmed")
                if run["netpol_uid"] and not drop_netpol(k, run["netpol_uid"]):  # the policy must not outlive the run
                    say("FAIL copy-netpol-cleanup-unconfirmed")
                (RUN_DIR / "copy.json").unlink(missing_ok=True)
    except (lib.Refusal, capture.CaptureError, subprocess.TimeoutExpired) as exc:
        return fail([str(exc) if not isinstance(exc, subprocess.TimeoutExpired) else "timeout"])
    finally:
        _BUDGET["deadline"] = None


OFFSITE_NS = "backup-offsite"
OFFSITE_WAIT = 14400 + 300  # the leg's own activeDeadlineSeconds plus slack: one consistent deadline


def cmd_offsite_job(args):
    """Start the unscheduled off-site leg for EXACTLY this stamp (SP_STAMP in the Job's environment: the leg refuses unless
    that generation is eligible and present at the destination) and wait for the Job's own terminal conditions. A retry gets
    a new Job name; the Job's UID is tracked so another run's Job is never mistaken for ours."""
    k = bound_kube()
    stamp = lib.validate_stamp(args.stamp)
    cron = k.json("get", "cronjob", "rclone-specpulse", ns=OFFSITE_NS)
    tmpl = json.loads(json.dumps(cron["spec"]["jobTemplate"]))
    for c in tmpl["spec"]["template"]["spec"]["containers"]:
        c.setdefault("env", []).append({"name": "SP_STAMP", "value": stamp})
    name = "rclone-specpulse-%s-%s" % (stamp.lower(), uuid.uuid4().hex[:6])
    job = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name, "namespace": OFFSITE_NS,
           "labels": {"ailab.io/purpose": "specpulse-offsite"}}, "spec": tmpl["spec"]}
    made = create_exclusive(k, json.dumps(job), OFFSITE_NS)
    uid = made["metadata"]["uid"]
    end = time.time() + OFFSITE_WAIT
    while time.time() < end:
        cur = k.json("get", "job", name, ns=OFFSITE_NS)
        if cur["metadata"]["uid"] != uid:
            return fail(["offsite-job-replaced"])
        conds = {c["type"]: c["status"] for c in cur.get("status", {}).get("conditions", [])}
        if conds.get("Complete") == "True":
            say("PASS offsite-leg %s" % stamp)
            return 0
        if conds.get("Failed") == "True":  # the Job's own terminal verdict, not a failed-pod count
            return fail(["offsite-leg-failed (retry: run the recipe again; it creates a new Job)"])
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
            ("dns-tcp", dns, 53), ("public", "1.1.1.1", 443)], dns


def run_probe(k, pod, container, targets, dns):
    out = sh(k.exec_argv(pod, container, ["python", "-I", "-c", PROBE_SCRIPT % (targets, dns)], ns=DRILL, stdin=False), 120,
             capture_output=True)
    return out.returncode, out.stdout.decode()


def verify_drill_objects(k, rec, with_pod=True):
    """The namespace is the one THIS run created (UID), and so is the pod (UID and run annotation), before any writable exec."""
    if k.text("get", "namespace", DRILL, "-o", "jsonpath={.metadata.uid}") != rec["namespace_uid"]:
        raise lib.Refusal("namespace-of-another-run")
    if with_pod:
        pod = k.json("get", "pod", "drill", ns=DRILL)
        if (pod["metadata"]["uid"] != rec.get("pod_uid")
                or pod["metadata"].get("annotations", {}).get("ailab.io/backup-run") != rec["run"]):
            raise lib.Refusal("drill-pod-of-another-run")


def cmd_drill_up(args):
    """stdin: the decrypted manifest. The ONLY source is the fresh Drive read-back directory."""
    k = bound_kube()
    stamp = lib.validate_stamp(args.stamp)
    manifest = json.loads(sys.stdin.read())
    codes = lib.validate_manifest(manifest)
    if not codes and manifest.get("stamp") != stamp:
        codes = ["manifest-stamp"]
    if codes:
        return fail(codes)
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
    accepted = lib.parse_accepted_clusters(os.environ.get("SP_ACCEPTED_SOURCE_CLUSTERS", "").replace(",", "\n").replace(" ", "\n"))
    if accepted is None:
        return fail(["accepted-source-clusters-malformed"])
    codes, which = lib.check_source_cluster(base["cluster"], expected_cluster(), accepted)
    if codes:
        return fail(codes)
    say(which)
    # size the WHOLE pod before creating anything: real quantity parsing, some node must fit memory and ephemeral storage
    inv = manifest["inventory"]
    mib = 2**20
    big = sum(e.get("s", 0) for e in inv["customers"] if e["t"] == "f")
    ctl = sum(e.get("s", 0) for e in inv["control"] if e["t"] == "f")
    sizes, codes = lib.drill_sizing(big, ctl, manifest["pg"].get("pg_bytes", 0),
                                    int(os.environ.get("SP_DRILL_MEM_CEILING_MIB", lib.DRILL_MEMORY_CEILING_MIB)))
    if codes:
        return fail(codes)
    need_mem, need_eph = sizes["total"] * mib, 0
    nodes = [{"memory": n["status"]["allocatable"].get("memory", "0"),
              "ephemeral": n["status"]["allocatable"].get("ephemeral-storage", "0"),
              "schedulable": not n["spec"].get("unschedulable")}
             for n in k.json("get", "nodes", ns="default")["items"]]
    codes = lib.check_resources(nodes, need_mem, need_eph)
    if codes:
        return fail(codes)
    run_id = "%s-%d" % (stamp, int(time.time()))
    # exclusive create: AlreadyExists or any other failure is a refusal, never an adoption
    ns_text, rest = render("drill-namespace.yaml", RUN=run_id).split("\n---\n", 1)
    try:
        ns_uid = create_exclusive(k, ns_text)["metadata"]["uid"]
    except lib.Refusal as exc:
        return fail(["drill-namespace-exists" if str(exc) == "already-exists" else "drill-namespace-create-failed"])
    rec = {"run": run_id, "stamp": stamp, "namespace_uid": ns_uid, "cluster": base["cluster"], "pod_uid": None}
    write_json(RUN_DIR / "drill.json", rec)
    apply(k, rest)
    pod_text, control_text = render(
        "drill-pod.yaml", RUN=run_id, DEADLINE=7200, CNPG_IMAGE=manifest["cnpg_image"], APP_IMAGE=manifest["app_image"],
        KEYCLOAK_IMAGE=manifest["keycloak_image"], CUSTOMERS_LIMIT="%dMi" % sizes["customers"],
        PG_LIMIT="%dMi" % sizes["pg"], PG_MEM="%dMi" % sizes["pg_mem"], CONTROL_LIMIT="%dMi" % sizes["control"],
        VERIFY_MEM="%dMi" % sizes["verify"]).split("\n---\n", 1)
    rec["pod_uid"] = create_exclusive(k, pod_text, DRILL)["metadata"]["uid"]
    write_json(RUN_DIR / "drill.json", rec)  # recorded at once: every later writable exec is checked against it
    create_exclusive(k, control_text, DRILL)
    wait_pod(k, "drill", DRILL, 300)
    wait_pod(k, "control", DRILL, 300)
    verify_drill_objects(k, rec)
    ship_tools(k, "drill", "verify", "/tmp/tools", DRILL)
    for _ in range(60):
        if sh(k.exec_argv("drill", "postgres", ["pg_isready", "-h", "/pgdata"], ns=DRILL, stdin=False), 30, capture_output=True).returncode == 0:
            break
        time.sleep(2)
    else:
        return fail(["drill-postgres-not-ready"])
    verify_drill_objects(k, rec)
    sh(k.exec_argv("drill", "postgres", ["psql", "-h", "/pgdata", "-U", "drill_admin", "-d", "postgres", "-c",
                                         "create role identity login nosuperuser", "-c",
                                         "create database identity owner identity"], ns=DRILL, stdin=False), 60,
       check=True, capture_output=True)
    say("PASS drill-up")
    return 0


def cmd_drill_uid(args):
    """The pod UID this run created, for the data client to check before every exec."""
    bound_kube()
    rec = read_json(RUN_DIR / "drill.json")
    if not rec.get("pod_uid"):
        return fail(["drill-pod-not-recorded"])
    say(rec["pod_uid"])
    return 0


def cmd_drill_probe(args):
    """From the ACTUAL data pod, before any secret or archive: denial must be PROVEN. A timeout counts only where the control
    pod (policy allows it to egress) reached the same target; everything else is INCONCLUSIVE, never a pass."""
    k = bound_kube()
    rec = read_json(RUN_DIR / "drill.json")
    verify_drill_objects(k, rec)
    targets, dns = probe_targets(k)
    d_rc, d_out = run_probe(k, "drill", "verify", targets, dns)
    c_rc, c_out = run_probe(k, "control", "probe", targets, dns)
    lines = lib.isolation_verdicts(d_out, c_out, d_rc, c_rc)
    say(*lines)
    return 0 if lines[-1].startswith("PASS") else 1


def cmd_drill_token(args):
    """A ~10 min drill-scoped credential, as a kubeconfig on stdout, for the namespace AND pod this run created."""
    k = bound_kube()
    rec = read_json(RUN_DIR / "drill.json")
    verify_drill_objects(k, rec, with_pod=bool(rec.get("pod_uid")))
    token = k.text("create", "token", "drill-client", "--duration=10m", ns=DRILL)

    def view(path):
        # --flatten inlines a `certificate-authority: <file>` as certificate-authority-data; --raw keeps it unredacted. The token
        # above is injected separately and is never taken from this (flattened, possibly credential-bearing) view.
        return sh(["kubectl", "--context", k.context, "config", "view", "--minify", "--raw", "--flatten", "-o",
                   "jsonpath={.clusters[0].cluster.%s}" % path], 30, capture_output=True, check=True).stdout.decode()

    server, ca = view("server"), view("certificate-authority-data")
    if not ca.strip():
        return fail(["drill-ca-empty"])  # a credential that cannot verify the API server is never handed to the data client
    sys.stdout.write("apiVersion: v1\nkind: Config\nclusters:\n- name: c\n  cluster: {server: %s, certificate-authority-data: %s}\n"
                     "users:\n- name: u\n  user: {token: %s}\ncontexts:\n- name: drill\n  context: {cluster: c, user: u, namespace: %s}\n"
                     "current-context: drill\n" % (server, ca, token, DRILL))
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


def dc_check_pod():
    """The data client sends plaintext only to the pod THIS run created: its UID comes from the admin side, out of band."""
    want = os.environ.get("SP_DRILL_POD_UID", "")
    if not want:
        raise lib.Refusal("drill-pod-uid-not-set")
    got = sh(["kubectl", "--context", "drill", "-n", DRILL, "get", "pod", "drill", "-o", "jsonpath={.metadata.uid}"], 30,
             capture_output=True)
    if got.returncode or got.stdout.decode().strip() != want:
        raise lib.Refusal("drill-pod-of-another-run")


def cmd_drill_access(args):
    """SelfSubjectAccessReviews with the REAL token: exec on the pods SUBRESOURCE allowed in the drill namespace and
    forbidden in the live one. Anything else, including a failed or ambiguous answer, fails."""
    def can_i(ns):
        out = sh(["kubectl", "--context", "drill", "auth", "can-i", "create", "pods", "--subresource=exec", "-n", ns], 30,
                 capture_output=True)
        return out.stdout.decode().strip()

    codes = lib.check_access_answers(can_i(DRILL), can_i(NS))
    if codes:
        return fail(codes)
    say("PASS token-scope")
    return 0


def cmd_drill_manifest(args):
    data = sys.stdin.buffer.read()
    m = json.loads(data)
    codes = lib.validate_manifest(m)
    if not codes and m.get("stamp") != lib.validate_stamp(args.stamp):
        codes = ["manifest-stamp"]
    if codes:
        return fail(codes)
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
    recs = load_manifest().get("sops", {})
    codes = lib.check_sops_records(recs, None)
    if codes:
        return fail(codes)
    for name, rec in sorted(recs.items()):
        commit, _, blob = rec.partition(":")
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


STAGES = ("inventory", "sqlite", "pg", "keycloak", "keycloak-ready", "app")
KC_PROBE = ("import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:9000/health/ready',"
            "timeout=3).status==200 else 1)")


def cmd_drill_verify(args):
    """ONE stage per invocation, so the wrapper renews the credential between stages. A stage runs only if the previous one
    left its marker in the pod's memory-backed /gate, and writes its own marker only on success: a failure anywhere means no
    later gate can be released."""
    k = kube.Kube(context="drill")
    manifest = load_manifest()
    stage = args.stage

    def pod(container, cmd, data=None, timeout=120):
        return sh(k.exec_argv("drill", container, cmd, ns=DRILL, stdin=data is not None), timeout, input=data, capture_output=True)

    def need(ok, name):
        if not ok:
            raise Stage("FAIL " + name)
        say("PASS " + name)

    try:
        idx = STAGES.index(stage)
        if idx and pod("verify", ["test", "-e", "/gate/ok-" + STAGES[idx - 1]]).returncode != 0:
            raise Stage("FAIL previous-stage-not-passed:" + STAGES[idx - 1])
        if stage == "inventory":  # exact filesystem inventory BEFORE any WAL recovery (the only place it is compared)
            r = pod("verify", ["python", "-I", "/tmp/tools/podjob.py", "inventory", "/control", "/data"], timeout=480)
            need(r.returncode == 0, "inventory-readable")
            inv = json.loads(r.stdout)
            for vol in ("control", "customers"):
                need(not lib.compare_inventory(manifest["inventory"][vol], inv["inventory"][vol]), "inventory-" + vol)
        elif stage == "sqlite":  # the owner's SQLite checks, ticket invalidation included
            r = pod("verify", ["python", "-I", "/tmp/tools/verify.py", "/control", "/data"],
                    json.dumps({"dbs": manifest["dbs"], "expected_workspaces": manifest["expected_workspaces"]}).encode(), 480)
            lines = [ln for ln in r.stdout.decode().splitlines() if SAFE_LINE.match(ln)]
            say(*lines)
            need(r.returncode == 0 and bool(lines) and all(ln.startswith("PASS") for ln in lines), "sqlite-checks")
        elif stage == "pg":  # PostgreSQL as the application role: equality AND the required facts, independently
            got = pg_facts(k, "drill", "postgres", DRILL, ("-h", "/pgdata", "-U", "identity"), timeout=120)
            for name in ("counts", "realms", "clients", "redirects", "brokers"):
                need(got[name] == manifest["pg"][name], "pg-" + name)
            need(not lib.check_pg_facts(got), "pg-required-facts")
        elif stage == "keycloak":  # Keycloak only after every check above passed
            need(pod("verify", ["sh", "-c", "touch /gate/keycloak"]).returncode == 0, "keycloak-released")
        elif stage == "keycloak-ready":
            ready = False
            for _ in range(100):
                if pod("verify", ["python", "-I", "-c", KC_PROBE]).returncode == 0:
                    ready = True
                    break
                time.sleep(3)
            need(ready, "keycloak-ready")
        elif stage == "app":  # the app only once Keycloak is ready; the verdict comes back by exec, and the exec must succeed
            need(pod("verify", ["sh", "-c", "cat > /gate/app_health.py"], (PKG / "app_health.py").read_bytes()).returncode == 0,
                 "app-health-delivered")
            need(pod("verify", ["sh", "-c", "touch /gate/app"]).returncode == 0, "app-released")
            verdict, rc, broken = b"", 1, 0
            for _ in range(90):
                # an ABSENT verdict file is the normal state while the app starts: it answers PENDING with status 0. Only a
                # failing exec or read counts toward "broken".
                r = pod("verify", ["sh", "-c", "if [ -e /gate/app-health ]; then cat /gate/app-health; else printf PENDING; fi"])
                rc, verdict = r.returncode, r.stdout.strip()
                if rc == 0 and verdict in (b"PASS", b"FAIL"):
                    break
                broken = broken + 1 if rc else 0  # a verdict transport that keeps failing is a failure, not a wait
                if broken >= 3:
                    break
                time.sleep(float(os.environ.get("SP_POLL_SECONDS", "2")))
            need(rc == 0 and verdict == b"PASS", "app-health")
        need(pod("verify", ["sh", "-c", "touch /gate/ok-" + stage]).returncode == 0, "stage-recorded:" + stage)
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
    add("baseline", cmd_baseline, supersede={"action": "store_true"})
    add("finalize", cmd_finalize)
    add("recover-capture", cmd_recover_capture)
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
    add("drill-verify", cmd_drill_verify, "stage")
    add("drill-uid", cmd_drill_uid)
    args = p.parse_args(argv)
    try:
        limit = alarm_limit(args.cmd)
        if limit:
            # a short exec stage is cut and FAILS (the wrapper stops; there is no retry); the bulk streams get the long bound
            signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(subprocess.TimeoutExpired("stage", limit)))
            signal.alarm(limit)
        if args.cmd in DC_POD_CMDS:
            dc_check_pod()
        return args.fn(args)
    except (lib.Refusal, capture.CaptureError) as exc:
        return fail([str(exc)])
    except subprocess.TimeoutExpired:
        return fail(["timeout"])
    except Exception as exc:  # noqa: BLE001 - only the type leaves, never a message
        return fail(["error-" + type(exc).__name__])


if __name__ == "__main__":
    sys.exit(main())
