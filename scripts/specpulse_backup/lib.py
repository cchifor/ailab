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
FLUX_KUSTOMIZATIONS = ("specpulse-hosted-identity", "specpulse-hosted-install", "specpulse-hosted-app")
PG_POD_RE = re.compile(r"^sp-identity-pg-[0-9]+$")
COPY_LABEL = {"ailab.io/purpose": "specpulse-backup-copy"}
CLAIMS = ("control", "customers")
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


def stop_diff_valid(diff_text, expected_file):
    """One stop commit: ONLY `replicas: 1 -> 0` on the one expected Deployment file."""
    changes = {f: c for f, c in _diff_changes(diff_text).items() if c}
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


def check_quiesced(snap, baseline, run, expected_revs):
    """Violation codes for a cluster snapshot; empty means quiesced.

    snap: {"context","cluster_id","deployments","flux","claims_pv": {claim: pv},
           "pods": [{"uid","name","phase","terminating","labels","claims","job","node","owners":[kind/name]}],
           "attachments": [{"pv","node"}], "primary": {"current","target","uid","in_recovery"}, "sessions", "installer_complete"}
    baseline: {"installer_job","installer_pod_uids","pvs": {claim: pv}, "cluster","pg_uids": {name: uid}}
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
    # exactly the two source claims, bound to the PVs recorded at baseline
    if set(snap["claims_pv"]) != set(CLAIMS) or not all(snap["claims_pv"].values()):
        bad.append("claims-not-exactly-two")
    elif baseline.get("pvs") and snap["claims_pv"] != baseline["pvs"]:
        bad.append("claim-pv-changed")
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
        if names & claims:
            bad.append("writer-names-claim")
        owned_pg = (PG_POD_RE.match(pod["name"]) and ("Cluster/" + CLUSTER_NAME) in pod.get("owners", [])
                    and labels.get("cnpg.io/cluster") == CLUSTER_NAME
                    and baseline.get("pg_uids", {}).get(pod["name"]) in (None, uid))
        if owned_pg:
            continue
        if (pod.get("job") == baseline["installer_job"] and pod["phase"] == "Succeeded" and snap.get("installer_complete")
                and uid in baseline.get("installer_pod_uids", [])):
            continue
        bad.append("unexpected-pod")
    pg = snap["primary"]
    if not (pg["current"] and pg["current"] == pg["target"] and pg["in_recovery"] is False):
        bad.append("primary-unsettled")
    if run and run.get("pg_uid") and pg["uid"] != run["pg_uid"]:
        bad.append("primary-replaced")
    if snap.get("sessions", 0) != 0:
        bad.append("foreign-identity-session")
    pvs = set(snap["claims_pv"].values())
    mine = [a for a in snap["attachments"] if a["pv"] in pvs]
    if not run or not copy_uid:
        if mine:
            bad.append("attachment-before-copy-pod")
    else:
        if not copy_seen:
            bad.append("copy-pod-missing")
        if {a["pv"] for a in mine} != pvs or len(mine) != len(pvs):
            bad.append("attachments-not-exactly-two")
        if any(a["node"] != run.get("copy_node") for a in mine):
            bad.append("attachment-other-node")
    return sorted(set(bad))


def stable_between(first, second):
    """Identities that must not move between the two preflight samples."""
    bad = []
    if first["primary"]["uid"] != second["primary"]["uid"]:
        bad.append("primary-changed-between-samples")
    if first["claims_pv"] != second["claims_pv"]:
        bad.append("claims-changed-between-samples")
    if sorted(p["uid"] for p in first["pods"]) != sorted(p["uid"] for p in second["pods"]):
        bad.append("pod-set-changed-between-samples")
    return bad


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
        keys = ("t", "m", "u", "g")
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
    defect on both sides). facts: {"realms","clients","redirects","brokers"} as `psql -At` lines."""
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
    if "sp-login/google true" not in facts["brokers"]:
        bad.append("google-broker-not-enabled")
    if [b for b in facts["brokers"] if b.startswith("sp-login/google ")] != ["sp-login/google true"]:
        bad.append("google-broker-ambiguous")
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
