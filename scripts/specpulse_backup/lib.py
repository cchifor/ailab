"""Pure decision logic for the SpecPulse hosted offline backup and restore drill.

Everything here takes plain data (snapshots of cluster state, manifests, tar listings) and returns violation codes, never
paths or content, so the callers can print the codes safely. The orchestration scripts feed it from kubectl; the tests
feed it fixtures. See plans/2026-12-14-specpulse-hosted-phase25-backup-plan.md.
"""
import hashlib
import json
import re

NAMESPACE = "specpulse-hosted"
DRILL_NAMESPACE = "sp-restore-drill"
CONTEXT = "admin@ai"
CLUSTER_NAME = "sp-identity-pg"
STAMP_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z$")
AGE_RE = re.compile(r"^age1[a-z0-9]{58}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
OUTAGE_BUDGET = 90 * 60
RESUME_RESERVE = 15 * 60
CAPTURE_FLOOR = 20 * 60
# The layers whose applied revision must be the stop commit's. Only compared: nothing here suspends a layer. NOT
# `specpulse-hosted-identity-dump`, `specpulse-hosted-registry-copy` and `specpulse-hosted-data`: nothing of them is
# captured or stopped, their pods are judged one by one (is_idle_dump_pod, is_registry_copy_pod, is_data_server_pod), and
# one of these layers that is stuck must not make this backup impossible. All six layers have the same source, so a
# commit merged meanwhile shows as drift in these three.
FLUX_KUSTOMIZATIONS = ("specpulse-hosted-identity", "specpulse-hosted-install", "specpulse-hosted-app")
PG_POD_RE = re.compile(r"^sp-identity-pg-[0-9]+$")
COPY_LABEL = {"ailab.io/purpose": "specpulse-backup-copy"}
CLAIMS = ("control", "customers")
# The nightly dump of the identity database (specpulse-hosted/identity-dump/pg-dump-cronjob.yaml): its volume and pods.
DUMP_CLAIM = "sp-identity-pg-dumps"
DUMP_HOLDER_RE = re.compile(r"^sp-identity-pg-dumps-holder-[0-9a-z]+$")
DUMP_JOB_RE = re.compile(r"^sp-identity-pg-dump-(hand-)?[0-9]+$")
# The PostgreSQL server for the workspace's data (specpulse-hosted/data): its one instance, and its dumps as above.
DATA_CLUSTER = "sp-data-pg"
DATA_PG_POD_RE = re.compile(r"^sp-data-pg-[0-9]+$")
DATA_DUMP_CLAIM = "sp-data-pg-dumps"
DATA_DUMP_HOLDER_RE = re.compile(r"^sp-data-pg-dumps-holder-[0-9a-z]+$")
DATA_DUMP_JOB_RE = re.compile(r"^sp-data-pg-dump-(hand-)?[0-9]+$")
# The nightly encrypted copy of the registry (specpulse-hosted/registry-copy/cronjob.yaml): its volume and pods. A copy's
# pod names `control` too, which it mounts read-only.
REGISTRY_COPY_CLAIM = "sp-registry-copies"
REGISTRY_COPY_HOLDER_RE = re.compile(r"^sp-registry-copies-holder-[0-9a-z]+$")
REGISTRY_COPY_JOB_RE = re.compile(r"^sp-registry-copy-(hand-)?[0-9]+$")
# The staged restore (specpulse-hosted/data/pg-restore-job.yaml): its Job has no TTL and stays until a pull request ends it.
DATA_RESTORE_JOB_RE = re.compile(r"^sp-data-pg-restore-r[0-9]+$")
# The two stop commits may change exactly these Deployments' replica counts, in this order.
STOP_FILES = ("kubernetes/apps/specpulse-hosted/app/deployment.yaml", "kubernetes/apps/specpulse-hosted/identity/keycloak.yaml")
CALLBACK = "https://specpulse.ai/auth/callback"
SOPS_FILES = {"keys": ("specpulse-hosted-install", "kubernetes/apps/specpulse-hosted/install/specpulse-hosted-keys.sops.yaml"),
              "install": ("specpulse-hosted-identity", "kubernetes/apps/specpulse-hosted/identity/specpulse-hosted-install.sops.yaml"),
              "google": ("specpulse-hosted-app", "kubernetes/apps/specpulse-hosted/app/specpulse-hosted-google.sops.yaml")}
SOPS_FIELDS = {"keys": ("policy", "clients", "root", "provision"), "install": ("install",),
               "google": ("google_id", "google_secret")}


class Refusal(Exception):
    """A precondition failed; the message is a code, safe to print."""


def validate_stamp(stamp):
    if not isinstance(stamp, str) or not STAMP_RE.match(stamp):
        raise Refusal("bad-stamp")
    return stamp


def check_recipients(text, confirmed):
    """EXACTLY one recipient, equal to the independently confirmed public key. Comments and blank lines are ignored."""
    if not AGE_RE.match(confirmed or ""):
        raise Refusal("no-confirmed-recipient")
    keys = [ln.strip() for ln in (text or "").splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not keys:
        raise Refusal("no-recipient")
    if len(keys) != 1:
        raise Refusal("recipient-count")
    if not AGE_RE.match(keys[0]):
        raise Refusal("recipient-malformed")
    if keys[0] != confirmed:
        raise Refusal("recipient-mismatch")
    return keys[0]


def recipients_file_state(text):
    """CI: an absent file is the initial state; a present file must hold exactly one well-formed public recipient."""
    if text is None:
        return []
    keys = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if len(keys) != 1:
        return ["recipient-count"]
    return [] if AGE_RE.match(keys[0]) else ["recipient-malformed"]


def capture_allowance(started_epoch, now_epoch):
    """Seconds the capture may use: the budget minus elapsed time minus the cleanup and resume reserve."""
    allowance = OUTAGE_BUDGET - (now_epoch - started_epoch) - RESUME_RESERVE
    if allowance < CAPTURE_FLOOR:
        raise Refusal("clock-below-floor")
    return allowance


def installer_job_name(job_yaml_docs):
    """The Job name in the install layer at the APPLIED revision (a list of parsed YAML documents)."""
    names = [d["metadata"]["name"] for d in job_yaml_docs if isinstance(d, dict) and d.get("kind") == "Job"]
    if len(names) != 1:
        raise Refusal("installer-job-count")
    return names[0]


def _diff_changes(diff_text):
    """{file: [changed lines]} of a unified diff."""
    out, cur = {}, None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            cur = line[4:].strip()
            cur = cur[2:] if cur.startswith("b/") else cur
            out.setdefault(cur, [])
        elif line.startswith(("--- ", "diff ", "index ", "@@", "new file", "deleted file", "similarity", "rename ")):
            continue
        elif line[:1] in "+-" and cur is not None:
            out[cur].append(line)
        elif line[:1] in "+-":
            out.setdefault("?", []).append(line)
    return out


PATCH_MARK = "\n--PATCH--\n"
RAW_RE = re.compile(r"^:(\d{6}) (\d{6}) [0-9a-f]{40} [0-9a-f]{40} M\t(.+)$")


def stop_diff_valid(diff_text, expected_file):
    """One stop commit. diff_text = `git diff --raw` of the WHOLE tree, the marker, then the patch. Exactly one changed path
    in the whole repository, a plain modification (no rename, mode change, binary or other type), and in the patch ONLY
    `replicas: 1 -> 0`."""
    raw, _, patch = diff_text.partition(PATCH_MARK)
    rows = [ln for ln in raw.splitlines() if ln.strip()]
    if len(rows) != 1:
        return False
    m = RAW_RE.match(rows[0])
    if not m or m.group(1) != m.group(2) or m.group(3) != expected_file:
        return False
    if "Binary files" in patch or "GIT binary patch" in patch:
        return False
    changes = {f: c for f, c in _diff_changes(patch).items() if c}
    if list(changes) != [expected_file]:
        return False
    lines = changes[expected_file]
    minus = [ln for ln in lines if ln.startswith("-")]
    plus = [ln for ln in lines if ln.startswith("+")]
    pat = r"^[+-]\s*replicas:\s*%s\s*(#.*)?$"
    return len(minus) == 1 and len(plus) == 1 and re.match(pat % "1", minus[0]) and re.match(pat % "0", plus[0]) is not None


def derive_stopped(baseline, first_sha, second_sha, diff1, diff2):
    """Expected applied revisions after BOTH stop commits, derived from Git (never observed). Codes + the derived map."""
    bad = []
    base_shas = {r.rsplit("sha1:", 1)[-1] for r in baseline["revisions"].values()}
    if len(base_shas) != 1 or not all(SHA_RE.match(s) for s in base_shas):
        bad.append("baseline-revisions-unusable")
    if not (SHA_RE.match(first_sha or "") and SHA_RE.match(second_sha or "")) or first_sha == second_sha:
        bad.append("stop-shas")
    if not stop_diff_valid(diff1, STOP_FILES[0]):
        bad.append("first-stop-not-app-replicas-only")
    if not stop_diff_valid(diff2, STOP_FILES[1]):
        bad.append("second-stop-not-keycloak-replicas-only")
    if bad:
        return sorted(bad), None
    return [], {ks: "main@sha1:" + second_sha for ks in FLUX_KUSTOMIZATIONS}


def sops_revisions(applied):
    """The recorded Git commit per encrypted Secret: the commit of the Kustomization that APPLIES that file, never the latest
    local change. applied: {kustomization: revision}. Returns {name: (commit, path)}."""
    out = {}
    for name, (ks, path) in SOPS_FILES.items():
        rev = (applied.get(ks) or "").rsplit("sha1:", 1)[-1]
        if not SHA_RE.match(rev):
            raise Refusal("sops-revision-unresolved:" + name)
        out[name] = (rev, path)
    return out


def _claim_codes(snap, baseline, bad):
    claims = snap.get("claims") or {}
    if set(claims) != set(CLAIMS):
        bad.append("claims-not-exactly-two")
        return
    for name, c in claims.items():
        if c.get("phase") != "Bound" or not c.get("pv") or not c.get("pvc_uid") or not c.get("pv_uid"):
            bad.append("claim-not-bound")
        elif c.get("claim_ref_uid") != c["pvc_uid"]:
            bad.append("claim-binding-stale")
    want = baseline.get("claims")
    if want:
        got = {n: {k: c.get(k) for k in ("pvc_uid", "pv", "pv_uid")} for n, c in claims.items()}
        if got != want:
            bad.append("claim-pv-changed")


def is_idle_dump_pod(pod):
    """The pod that holds the dumps' volume, or the pod of a dump that has ENDED. Neither can write anything of the set:
    the only volume is the dumps' own. A dump that still runs is no exception, because it holds a database session."""
    if pod.get("claims") != [DUMP_CLAIM] or len(pod.get("owner_refs", [])) != 1:
        return False
    kind, name = pod["owner_refs"][0][:2]
    if kind == "ReplicaSet":
        return bool(DUMP_HOLDER_RE.match(name))
    return kind == "Job" and bool(DUMP_JOB_RE.match(name)) and pod["phase"] in ("Succeeded", "Failed")


def is_data_server_pod(pod):
    """A pod of the PostgreSQL server for the workspace's data: its instance, the holder of its dumps, or a dump or a
    staged restore that has ENDED. Each has one volume, its own, so none can write anything of the set.

    THE SET HAS NOTHING OF THAT SERVER. Today it needs nothing: no program uses the server. Once a workspace has moved
    there, its app.db is gone from `customers`, and the capture refuses with workspace-missing-at-capture."""
    claims, refs = pod.get("claims", []), pod.get("owner_refs", [])
    if len(claims) != 1 or len(refs) != 1:
        return False
    kind, name = refs[0][:2]
    if kind == "Cluster":
        return name == DATA_CLUSTER and claims == [pod["name"]] and bool(DATA_PG_POD_RE.match(pod["name"]))
    if claims != [DATA_DUMP_CLAIM]:
        return False
    if kind == "ReplicaSet":
        return bool(DATA_DUMP_HOLDER_RE.match(name))
    return (kind == "Job" and bool(DATA_DUMP_JOB_RE.match(name) or DATA_RESTORE_JOB_RE.match(name))
            and pod["phase"] in ("Succeeded", "Failed"))


def is_registry_copy_pod(pod):
    """The pod that holds the volume of the registry's copies, or the pod of a copy that has ENDED. The holder has that one
    volume. A copy names `control` beside it, which it mounts read-only, and an ended pod writes nothing. A copy that still
    runs or waits is no exception: it reads the registry, and it keeps `control` on its node."""
    claims, refs = pod.get("claims", []), pod.get("owner_refs", [])
    if len(refs) != 1:
        return False
    kind, name = refs[0][:2]
    if kind == "ReplicaSet":
        return claims == [REGISTRY_COPY_CLAIM] and bool(REGISTRY_COPY_HOLDER_RE.match(name))
    return (kind == "Job" and sorted(claims) == sorted((CLAIMS[0], REGISTRY_COPY_CLAIM))
            and bool(REGISTRY_COPY_JOB_RE.match(name)) and pod["phase"] in ("Succeeded", "Failed"))


def check_quiesced(snap, baseline, run, expected_revs):
    """Violation codes for a cluster snapshot; empty means quiesced.

    snap: {"context","cluster_id","deployments","flux","claims": {name: {pvc_uid, pv, pv_uid, phase, claim_ref_uid}},
           "pods": [{"uid","name","phase","terminating","labels","claims","job","node","owner_refs":[(kind,name,uid)]}],
           "attachments": [{"pv","node","attached","terminating"}], "cluster": {"uid","current","target"},
           "primary": {"current","target","uid","in_recovery"}, "sessions", "job": {"uid","complete"}}
    baseline: {"installer_job","installer_job_uid","installer_pod_uids","claims","cluster","cluster_uid","pg_uids"}
    run: None before the copy pod exists, else {"copy_pod_uid","copy_node","pg_uid"}.
    """
    bad = []
    if snap.get("context") != CONTEXT:
        bad.append("wrong-context")
    if snap.get("cluster_id") != baseline.get("cluster"):
        bad.append("wrong-cluster")
    for name in ("specpulse-hosted", "identity"):
        if snap["deployments"].get(name) != 0:
            bad.append("deployment-not-zero:" + name)
    for ks in FLUX_KUSTOMIZATIONS:
        if not expected_revs.get(ks) or snap["flux"].get(ks) != expected_revs[ks]:
            bad.append("revision-drift:" + ks)
    _claim_codes(snap, baseline, bad)
    cl = snap.get("cluster") or {}
    if not cl.get("uid") or (baseline.get("cluster_uid") and cl["uid"] != baseline["cluster_uid"]):
        bad.append("cnpg-cluster-unverified")
    job = snap.get("job") or {}
    if not job.get("complete") or not job.get("uid") or job["uid"] != baseline.get("installer_job_uid"):
        bad.append("installer-not-complete")
    claims = set(CLAIMS)
    copy_uid = run.get("copy_pod_uid") if run else None
    copy_seen = False
    for pod in snap["pods"]:
        uid, labels, names = pod["uid"], pod.get("labels", {}), set(pod.get("claims", []))
        if copy_uid and uid == copy_uid:
            copy_seen = True
            if any(labels.get(k) != v for k, v in COPY_LABEL.items()):
                bad.append("copy-pod-label")
            if pod.get("node") != run.get("copy_node"):
                bad.append("copy-pod-moved")
            if names != claims:
                bad.append("copy-pod-claims")
            if pod["phase"] != "Running":
                bad.append("copy-pod-not-running")
            continue
        if is_registry_copy_pod(pod):  # before the next line: an ended copy names `control`, which it only read
            continue
        if names & claims:
            bad.append("writer-names-claim")
        refs = pod.get("owner_refs", [])
        if (PG_POD_RE.match(pod["name"]) and labels.get("cnpg.io/cluster") == CLUSTER_NAME
                and ("Cluster", CLUSTER_NAME, cl.get("uid")) in [tuple(r) for r in refs]
                and baseline.get("pg_uids", {}).get(pod["name"]) == uid):
            continue
        if (pod.get("job") == baseline["installer_job"] and pod["phase"] == "Succeeded"
                and ("Job", baseline["installer_job"], job.get("uid")) in [tuple(r) for r in refs]
                and uid in baseline.get("installer_pod_uids", [])):
            continue
        if is_idle_dump_pod(pod) or is_data_server_pod(pod):
            continue
        bad.append("unexpected-pod")
    pg = snap["primary"]
    if not (pg["current"] and pg["current"] == pg["target"] and pg["in_recovery"] is False and pg.get("uid")):
        bad.append("primary-unsettled")
    if run and run.get("pg_uid") and pg["uid"] != run["pg_uid"]:
        bad.append("primary-replaced")
    if baseline.get("pg_uids") and baseline["pg_uids"].get(pg["current"]) != pg.get("uid"):
        bad.append("primary-not-recorded")
    if snap.get("sessions", 0) != 0:
        bad.append("foreign-identity-session")
    pvs = {c.get("pv") for c in (snap.get("claims") or {}).values()}
    mine = [a for a in snap["attachments"] if a["pv"] in pvs]
    if not run or not copy_uid:
        if mine:
            bad.append("attachment-before-copy-pod")
    else:
        if not copy_seen:
            bad.append("copy-pod-missing")
        if {a["pv"] for a in mine} != pvs or len(mine) != len(pvs):
            bad.append("attachments-not-exactly-two")
        if any(not a.get("attached") or a.get("terminating") for a in mine):
            bad.append("attachment-not-attached")
        if any(a["node"] != run.get("copy_node") for a in mine):
            bad.append("attachment-other-node")
    return sorted(set(bad))


def stable_between(first, second):
    """Identities that must not move between the two preflight samples."""
    bad = []
    if first["primary"]["uid"] != second["primary"]["uid"] or first.get("cluster") != second.get("cluster"):
        bad.append("primary-changed-between-samples")
    if first.get("claims") != second.get("claims"):
        bad.append("claims-changed-between-samples")
    if sorted(p["uid"] for p in first["pods"]) != sorted(p["uid"] for p in second["pods"]):
        bad.append("pod-set-changed-between-samples")
    return bad


def evaluate_cluster_watch(events, cluster_uid, primary, synced, stream_ok, barrier_reached=True):
    """The CNPG Cluster watch, from its initial state (the first ADDED) to the end barrier. Every event must carry the
    recorded Cluster UID and show currentPrimary == targetPrimary == the recorded primary, whatever the pod labels say."""
    bad = []
    if not synced:
        bad.append("cluster-watch-not-synced")
    if not barrier_reached:  # the stream must have DELIVERED the Cluster's final resourceVersion before it is judged
        bad.append("cluster-watch-barrier-not-reached")
    if not stream_ok:
        bad.append("cluster-watch-gap")
    for ev in events:
        if ev.get("uid") != cluster_uid:
            bad.append("cluster-replaced")
        elif ev.get("current") != primary or ev.get("target") != primary:
            bad.append("primary-transition")
    return sorted(set(bad))


def evaluate_watch(events, allowed_uids, primary_name, pg_uids, synced, barrier_reached, stream_ok):
    """Codes from the pod watch kept from a snapshot resourceVersion to an end barrier.

    events: [{"uid","name","role","owners"}] for every ADDED, MODIFIED or DELETED pod event. A pod UID outside the allowance
    fails even if the pod is gone by the final sample. The CNPG instances are admitted only with the UIDs recorded at the
    snapshot, and their role label is the primary evidence: CNPG relabels instances on every switchover, so a failover and a
    failback both show up as a role that differs from the primary recorded at the snapshot.
    """
    bad = []
    if not synced:
        bad.append("watch-not-synced")
    if not barrier_reached:
        bad.append("watch-barrier-missing")
    if not stream_ok:
        bad.append("watch-gap")
    for ev in events:
        if ev["uid"] in allowed_uids:
            continue
        if PG_POD_RE.match(ev["name"]):
            if pg_uids.get(ev["name"]) != ev["uid"]:
                bad.append("pg-pod-replaced")
            elif (ev.get("role") == "primary") != (ev["name"] == primary_name):
                bad.append("primary-transition")
            continue
        bad.append("transient-writer")
    return sorted(set(bad))


def verify_stream(frame, received_sha256, received_bytes, remote_status):
    """Compare the producer's frame with what the workstation received BEFORE age. frame: (hex, count) or None."""
    bad = []
    if remote_status != 0:
        bad.append("remote-status")
    if frame is None:
        bad.append("no-frame")
    else:
        if frame[1] != received_bytes:
            bad.append("byte-count")
        if frame[0] != received_sha256:
            bad.append("sha256")
    return bad


def _parts(name):
    return [p for p in name.split("/") if p not in ("", ".")]


def check_tar_members(members):
    """members: [{"name","type","linkname","uid","gid"}] from a listing. Codes; run BEFORE extraction.

    type: f file, d dir, l symlink, h hardlink, other. Names are canonicalised (`.` and empty components dropped). Symlink
    targets are resolved COMPONENT-WISE through the archive's own link graph, so a chain such as a -> `.` and
    b -> `a/../outside` is caught; cycles, absolute targets and escapes are rejected, and no member may sit below a symlink.
    """
    bad, seen, links = [], set(), {}
    for m in members:
        parts = _parts(m["name"])
        if m["name"].startswith("/") or ".." in parts:
            bad.append("path-escape")
        key = tuple(parts)
        if key in seen:
            bad.append("duplicate")
        seen.add(key)
        if m["type"] not in ("f", "d", "l"):
            bad.append("special-or-hardlink" if m["type"] == "h" else "special-file")
        # The archived mount root is audited separately at capture (owner 0, group 10001, setgid, other not writable).
        if parts and (m["uid"], m["gid"]) != (10001, 10001):
            bad.append("foreign-owner")
        if not parts and m["type"] != "d":
            bad.append("special-file")
        if m["type"] == "l":
            links[key] = m.get("linkname") or ""

    def resolve(base, target, depth):
        """The resolved component list of `target` relative to directory `base`, or an error string."""
        if depth > 40:
            return "link-cycle"
        if target.startswith("/"):
            return "link-escape"
        stack = list(base)
        for comp in target.split("/"):
            if comp in ("", "."):
                continue
            if comp == "..":
                if not stack:
                    return "link-escape"
                stack.pop()
                continue
            stack.append(comp)
            if tuple(stack) in links:
                res = resolve(stack[:-1], links[tuple(stack)], depth + 1)
                if isinstance(res, str):
                    return res
                stack = res
        return stack

    for key, target in links.items():
        res = resolve(list(key[:-1]), target, 0)
        if isinstance(res, str):
            bad.append(res)
    for key in seen:
        for i in range(1, len(key)):
            if key[:i] in links:
                bad.append("symlinked-ancestor")
    return sorted(set(bad))


def compare_inventory(captured, extracted, audited_roots=()):
    """Exact filesystem equality before any WAL recovery. Returns codes with counts, never names."""
    cap = {e["p"]: e for e in captured}
    got = {e["p"]: e for e in extracted}
    bad = []
    if set(cap) - set(got):
        bad.append("missing:%d" % len(set(cap) - set(got)))
    if set(got) - set(cap):
        bad.append("extra:%d" % len(set(got) - set(cap)))
    mismatch = 0
    for p in set(cap) & set(got):
        a, b = cap[p], got[p]
        if p in audited_roots:
            continue
        keys = ("t", "m", "u", "g", "x")
        if a["t"] == "f":
            keys += ("s", "h")
        elif a["t"] == "l":
            keys += ("l",)
        if any(a.get(k) != b.get(k) for k in keys):
            mismatch += 1
    if mismatch:
        bad.append("mismatch:%d" % mismatch)
    return bad


def check_pg_facts(facts):
    """Required Keycloak facts, enforced on their own at capture AND restore (equality with the source would accept the same
    defect on both sides). facts: {"realms","clients","redirects","brokers"} as `psql -At` lines; brokers are
    `realm/alias provider enabled`."""
    bad = []
    realms, clients = set(facts["realms"]), set(facts["clients"])
    if not {"master", "sp-login"} <= realms:
        bad.append("required-realm-missing")
    if "master/sp-provision" not in clients:
        bad.append("sp-provision-missing")
    if "master/sp-install" in clients or any(c.endswith("/sp-install") for c in clients):
        bad.append("sp-install-present")
    if "sp-login/sp-login" not in clients:
        bad.append("sp-login-client-missing")
    if sorted(r for r in facts["redirects"] if r.startswith("sp-login/sp-login ")) != ["sp-login/sp-login " + CALLBACK]:
        bad.append("callback-list")
    google = [b for b in facts["brokers"] if b.startswith("sp-login/google ")]
    if google != ["sp-login/google google true"]:
        bad.append("google-broker-not-enabled" if not google or google[0].endswith(" false") else "google-broker-wrong-provider")
    return sorted(set(bad))


def build_manifest(stamp, recipient, artifacts, baseline):
    """artifacts: {name: {"bytes", "sha256", ...}} of CIPHERTEXT. baseline: inventory, counts, migrations, revisions, images."""
    validate_stamp(stamp)
    return {"stamp": stamp, "recipient": recipient, "artifacts": artifacts, **baseline}


def manifest_digest(manifest_bytes):
    return hashlib.sha256(manifest_bytes).hexdigest()


READBACK_SET = {"manifest.age", "pg.age", "control.age", "customers.age", "COMPLETE"}


def check_readback_listing(names):
    """The fresh Drive read-back directory must be exactly one complete generation."""
    names = set(names)
    bad = []
    if "COMPLETE" not in names:
        bad.append("readback-no-marker")
    if names - READBACK_SET:
        bad.append("readback-unexpected-object")
    if READBACK_SET - names - {"COMPLETE"}:
        bad.append("readback-missing-object")
    return sorted(set(bad))


def check_downloaded(manifest, files):
    """files: {name: (bytes, sha256)}. Every downloaded object must equal the manifest before use."""
    bad = []
    for name, want in manifest["artifacts"].items():
        got = files.get(name)
        if got is None:
            bad.append("missing-artifact")
        elif got[0] != want["bytes"] or got[1] != want["sha256"]:
            bad.append("artifact-mismatch")
    if set(files) - set(manifest["artifacts"]):
        bad.append("unexpected-artifact")
    return sorted(set(bad))


def check_drill_role(role):
    """The data client's Role in the drill namespace: get/list pods and create pods/exec, nothing else."""
    allowed = {("pods", "get"), ("pods", "list"), ("pods/exec", "create")}
    got = set()
    for rule in role.get("rules", []):
        if rule.get("apiGroups") != [""]:
            return ["role-apigroup"]
        for res in rule.get("resources", []):
            for verb in rule.get("verbs", []):
                got.add((res, verb))
    return [] if got == allowed else ["role-verbs"]


def check_access_answers(drill_exec, live_exec):
    """SelfSubjectAccessReview answers from the REAL token: drill exec allowed, live exec forbidden. Anything else (errors,
    empty or ambiguous output) fails."""
    bad = []
    if drill_exec != "yes":
        bad.append("drill-exec-not-allowed")
    if live_exec != "no":
        bad.append("live-exec-not-forbidden")
    return bad


def json_compact(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


_QTY = re.compile(r"^([0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:([KMGTPE]i)|([numkMGTPE])|[eE]([+-]?[0-9]+))?$")
_BIN = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50, "Ei": 2**60}
_DEC = {"n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "E": 1e18}


def parse_quantity(text):
    """A Kubernetes resource quantity in base units (bytes for storage and memory). Raises Refusal on anything else."""
    m = _QTY.match(str(text).strip())
    if not m:
        raise Refusal("bad-quantity")
    num = float(m.group(1))
    if m.group(2):
        return int(num * _BIN[m.group(2)])
    if m.group(3):
        return int(num * _DEC[m.group(3)])
    if m.group(4):
        return int(num * 10 ** int(m.group(4)))
    return int(num)


# The drill pod is ALWAYS memory-backed (decrypted repositories and SQLite never touch node-local storage), so its size is bounded
# by memory. A drill that would need more than this ceiling is REFUSED, never moved to disk. Override: SP_DRILL_MEM_CEILING_MIB.
DRILL_MEMORY_CEILING_MIB = 32768


def drill_sizing(customers_bytes, control_bytes, pg_bytes, ceiling_mib=DRILL_MEMORY_CEILING_MIB):
    """(sizes in MiB, refusal codes). Every volume is memory-backed with a sizeLimit from the inventory, and the memory limits
    are the sum of what the containers and their volumes hold."""
    mib = 2**20
    pg = max(512, int(pg_bytes * 3 / mib) + 512)  # database, indexes and WAL headroom
    cust = max(256, int(customers_bytes * 2 / mib) + 256)
    ctl = max(64, int(control_bytes * 2 / mib) + 64)
    verify = 512 + ctl + 64 + cust  # the customers volume is memory: it counts against the verify container
    pg_mem = pg + 1024
    total = pg_mem + verify + (2048 + 256) + 1024 + 128 + 64 + 256 + 8
    sizes = {"pg": pg, "customers": cust, "control": ctl, "verify": verify, "pg_mem": pg_mem, "total": total}
    return sizes, (["drill-exceeds-memory-ceiling"] if total > ceiling_mib else [])


def check_resources(nodes, need_memory, need_ephemeral):
    """nodes: [{"memory","ephemeral","schedulable"}] allocatable quantities. Some one schedulable node must fit the whole
    drill pod; otherwise refuse before creating anything."""
    for n in nodes:
        if n.get("schedulable", True) and parse_quantity(n["memory"]) >= need_memory and \
                parse_quantity(n.get("ephemeral", "0")) >= need_ephemeral:
            return []
    return ["no-node-fits-the-drill-pod"]


def check_source_cluster(manifest_cluster, current, accepted):
    """(codes, PASS line). A set is drilled only if it came from THIS cluster or from one an owner commit listed in
    `accepted-source-cluster-ids` (a rebuilt cluster has a new kube-system UID, so no earlier set could otherwise be drilled)."""
    if manifest_cluster == current:
        return [], "PASS source-cluster-current"
    if manifest_cluster in accepted:
        return [], "PASS source-cluster-accepted:" + manifest_cluster
    return ["manifest-cluster-mismatch"], ""


def parse_accepted_clusters(text):
    """One UID per line, `#` comments and blank lines ignored; anything else is malformed (None), never guessed at."""
    out = []
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if not re.fullmatch(r"[A-Za-z0-9-]{8,64}", line):
            return None
        out.append(line)
    return out


def check_sops_records(records, stopped_sha):
    """The exact three SOPS records, each `commit:blob`, at the verified stopped revision."""
    bad = []
    if not isinstance(records, dict) or set(records) != set(SOPS_FILES):
        return ["sops-records-not-exactly-three"]
    for name, rec in records.items():
        commit, _, blob = str(rec).partition(":")
        if not (SHA_RE.match(commit) and SHA_RE.match(blob)):
            bad.append("sops-record-malformed:" + name)
        elif stopped_sha and commit != stopped_sha:
            bad.append("sops-record-not-at-stopped-revision:" + name)
    return sorted(set(bad))


_DIGEST_REF = re.compile(r"^[a-z0-9./_-]+(?::[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}$")
_ART = ("pg.age", "control.age", "customers.age")


def validate_manifest(m):
    """The complete schema of the decrypted manifest, before ANY field is used."""
    bad = []
    if not isinstance(m, dict):
        return ["manifest-not-an-object"]
    try:
        validate_stamp(m.get("stamp"))
    except Refusal:
        bad.append("manifest-stamp")
    if not AGE_RE.match(str(m.get("recipient", ""))):
        bad.append("manifest-recipient")
    arts = m.get("artifacts")
    if not isinstance(arts, dict) or set(arts) != set(_ART):
        bad.append("manifest-artifacts")
    else:
        for rec in arts.values():
            ok = (isinstance(rec, dict) and re.match(r"^[0-9a-f]{64}$", str(rec.get("sha256", ""))) and
                  re.match(r"^[0-9a-f]{64}$", str(rec.get("plain_sha256", ""))) and
                  all(isinstance(rec.get(k), int) and rec[k] >= 0 for k in ("bytes", "plain_bytes")))
            if not ok:
                bad.append("manifest-artifact-record")
    for key in ("cnpg_image", "app_image", "keycloak_image"):
        if not _DIGEST_REF.match(str(m.get(key, ""))):
            bad.append("manifest-image:" + key)
    inv = m.get("inventory")
    if not isinstance(inv, dict) or set(inv) != {"control", "customers"} or not all(isinstance(v, list) for v in inv.values()):
        bad.append("manifest-inventory")
    if not isinstance(m.get("dbs"), dict) or not isinstance(m.get("expected_workspaces"), list):
        bad.append("manifest-databases")
    pg = m.get("pg")
    if not isinstance(pg, dict) or not {"realms", "clients", "redirects", "brokers", "counts"} <= set(pg):
        bad.append("manifest-pg")
    base = m.get("baseline")
    if not isinstance(base, dict) or not base.get("cluster"):
        bad.append("manifest-baseline")
    sops = m.get("sops")
    if not isinstance(sops, dict) or set(sops) != set(SOPS_FILES):
        bad.append("manifest-sops")
    else:
        bad += check_sops_records(sops, None)
    return sorted(set(bad))


def check_kubeconfig(view):
    """The minified kubeconfig (`kubectl config view --minify -o json`): a verified HTTPS API server only."""
    try:
        cluster = view["clusters"][0]["cluster"]
    except (KeyError, IndexError, TypeError):
        return ["kubeconfig-unreadable"]
    bad = []
    if not str(cluster.get("server", "")).startswith("https://"):
        bad.append("kubeconfig-not-https")
    if cluster.get("insecure-skip-tls-verify"):
        bad.append("kubeconfig-tls-verification-disabled")
    return bad


PROBE_TARGETS = ("live-identity", "apiserver", "dns-tcp", "public", "dns-udp")


def isolation_verdicts(data, control, data_rc, control_rc):
    """PASS/FAIL/INCONCLUSIVE lines from the probe run inside the gated data pod and inside a control pod that policy allows
    to reach the same targets. A timeout is a denial ONLY where the control reached the target (positive control); a failed
    probe exec, a missing loopback control or an unreachable target is INCONCLUSIVE, never a pass."""
    def parse(text):
        return {p[0]: p[1] for p in (ln.split() for ln in text.splitlines()) if len(p) == 2}

    d, c = parse(data), parse(control)
    out = []
    ok_probe = data_rc == 0 and control_rc == 0 and d.get("control-loopback") == "PASS" and c.get("control-loopback") == "PASS"
    out.append("%s isolation:probes-ran" % ("PASS" if ok_probe else "INCONCLUSIVE"))
    for t in PROBE_TARGETS:
        if d.get(t) in ("OPEN", "REACHED"):
            verdict = "FAIL"  # the data pod reached it: a failure whatever the control (or the probe status) says
        elif not ok_probe or c.get(t) != "OPEN":
            verdict = "INCONCLUSIVE"  # no positive control: a timeout could be anything
        elif d.get(t) == "BLOCKED":
            verdict = "PASS"
        else:
            verdict = "INCONCLUSIVE"
        out.append("%s isolation:%s" % (verdict, t))
    # live-identity cannot be positively controlled (the live namespace's own default-deny ingress refuses the control pod
    # too), so it may stay INCONCLUSIVE; that half is the live namespace's ingress policy, checked in the runbook. Every
    # other target must be PASS, and any FAIL anywhere fails the whole.
    verdicts = {ln.split()[1]: ln.split()[0] for ln in out}
    if "FAIL" in verdicts.values():
        overall = "FAIL"
    elif verdicts["isolation:probes-ran"] == "PASS" and all(verdicts["isolation:" + t] == "PASS" for t in PROBE_TARGETS if t != "live-identity"):
        overall = "PASS"
    else:
        overall = "INCONCLUSIVE"
    out.append("%s isolation" % overall)
    return out
