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
STAMP_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z$")
AGE_RE = re.compile(r"^age1[a-z0-9]{58}$")
OUTAGE_BUDGET = 90 * 60
RESUME_RESERVE = 15 * 60
CAPTURE_FLOOR = 20 * 60
FLUX_KUSTOMIZATIONS = ("specpulse-hosted-identity", "specpulse-hosted-install", "specpulse-hosted-app")
PG_POD_RE = re.compile(r"^sp-identity-pg-[0-9]+$")
COPY_LABEL = {"ailab.io/purpose": "specpulse-backup-copy"}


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


def replicas_only(diff_text):
    """True if every changed line of a unified diff is a `replicas:` line (the stop commits may change nothing else)."""
    changed = 0
    for line in diff_text.splitlines():
        if line.startswith(("+++", "---", "@@", "diff ", "index ")):
            continue
        if line[:1] in "+-":
            changed += 1
            if not re.match(r"^[+-]\s*replicas:\s*[0-9]+\s*(#.*)?$", line):
                return False
    return changed > 0


def check_quiesced(snap, baseline, run, expected_revs):
    """Violation codes for a cluster snapshot; empty means quiesced.

    snap: {"context", "deployments": {name: replicas}, "pods": [{"uid","name","phase","terminating","labels",
           "claims":[pvc...], "job": owning Job name or None, "node"}], "flux": {ks: revision},
           "attachments": [{"pv","node"}], "claims_pv": {pvc: pv}, "primary": {"current","target","uid","in_recovery"},
           "sessions": other identity sessions, "installer_complete": bool}
    baseline: {"installer_job"}; run: {"copy_pod_uid", "copy_node", "pg_uid"} (None before the copy pod exists).
    """
    bad = []
    if snap.get("context") != CONTEXT:
        bad.append("wrong-context")
    for name in ("specpulse-hosted", "identity"):
        if snap["deployments"].get(name) != 0:
            bad.append("deployment-not-zero:" + name)
    for ks in FLUX_KUSTOMIZATIONS:
        if snap["flux"].get(ks) != expected_revs.get(ks):
            bad.append("revision-drift:" + ks)
    claims = set(snap["claims_pv"])
    for pod in snap["pods"]:
        uid, labels = pod["uid"], pod.get("labels", {})
        if run and uid == run.get("copy_pod_uid"):
            if any(labels.get(k) != v for k, v in COPY_LABEL.items()):
                bad.append("copy-pod-label")
            if pod.get("node") != run.get("copy_node"):
                bad.append("copy-pod-moved")
            continue
        if PG_POD_RE.match(pod["name"]):
            continue
        if (pod.get("job") == baseline["installer_job"] and pod["phase"] == "Succeeded"
                and snap.get("installer_complete")):
            continue
        bad.append("unexpected-pod")
        if claims & set(pod.get("claims", [])):
            bad.append("writer-names-claim")
    pg = snap["primary"]
    if not (pg["current"] == pg["target"] and pg["in_recovery"] is False):
        bad.append("primary-unsettled")
    if run and run.get("pg_uid") and pg["uid"] != run["pg_uid"]:
        bad.append("primary-replaced")
    if snap.get("sessions", 0) != 0:
        bad.append("foreign-identity-session")
    pvs = set(snap["claims_pv"].values())
    for att in snap["attachments"]:
        if att["pv"] not in pvs:
            continue
        if not run or not run.get("copy_pod_uid"):
            bad.append("attachment-before-copy-pod")
        elif att["node"] != run.get("copy_node"):
            bad.append("attachment-other-node")
    return sorted(set(bad))


def evaluate_watch(events, allowed_uids, expect_primary_uid, closed_cleanly):
    """Codes from the pod and CNPG-primary watch kept from copy-pod creation to the end of capture.

    events: [{"kind": "pod"|"primary", "uid", "name", "claims": [...]}] for every ADDED or MODIFIED seen.
    A watch that did not close at our request is a gap. Any pod outside the allowance, even one gone by the final
    sample, fails; only pg instances and the allowed UIDs may appear.
    """
    bad = []
    if not closed_cleanly:
        bad.append("watch-gap")
    for ev in events:
        if ev["kind"] == "pod":
            if ev["uid"] in allowed_uids or PG_POD_RE.match(ev["name"]):
                continue
            bad.append("transient-writer")
        elif ev["kind"] == "primary" and ev["uid"] != expect_primary_uid:
            bad.append("primary-transition")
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


def _norm(name):
    """Collapse slashes and drop leading `./` components only (never `..`, which is what check_tar_members rejects)."""
    name = re.sub(r"/+", "/", name)
    while name.startswith("./"):
        name = name[2:]
    return "" if name == "." else name


def check_tar_members(members):
    """members: [{"name","type","linkname","uid","gid"}] from a listing. Codes; run BEFORE extraction.

    type: f file, d dir, l symlink, h hardlink, other. Rejects escapes, duplicates, special files, foreign owners and
    links that leave the tree or traverse a symlinked ancestor.
    """
    bad, seen, symlinks = [], set(), set()
    for m in members:
        name = m["name"]
        norm = _norm(name)
        parts = [p for p in norm.split("/") if p]
        if name.startswith("/") or ".." in parts:
            bad.append("path-escape")
        if norm in seen:
            bad.append("duplicate")
        seen.add(norm)
        if m["type"] not in ("f", "d", "l"):
            bad.append("special-or-hardlink" if m["type"] == "h" else "special-file")
        # The archived mount root is audited separately at capture (owner 0, group 10001, setgid, other not writable).
        if norm != "" and (m["uid"], m["gid"]) != (10001, 10001):
            bad.append("foreign-owner")
        if norm == "" and m["type"] != "d":
            bad.append("special-file")
        if m["type"] == "l":
            symlinks.add(norm)
            target = m.get("linkname") or ""
            depth = len(parts) - 1
            stack = depth
            for p in target.split("/"):
                if p == "..":
                    stack -= 1
                elif p not in ("", "."):
                    stack += 1
                if stack < 0:
                    bad.append("link-escape")
                    break
            if target.startswith("/"):
                bad.append("link-escape")
    for m in members:
        parts = [p for p in _norm(m["name"]).split("/") if p]
        for i in range(1, len(parts)):
            if "/".join(parts[:i]) in symlinks:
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


def build_manifest(stamp, recipient, artifacts, baseline):
    """artifacts: {name: {"bytes", "sha256"}} of CIPHERTEXT. baseline: inventory, counts, migrations, revisions, images."""
    validate_stamp(stamp)
    return {"stamp": stamp, "recipient": recipient, "artifacts": artifacts, **baseline}


def manifest_digest(manifest_bytes):
    return hashlib.sha256(manifest_bytes).hexdigest()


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
        if rule.get("apiGroups") not in ([""], [""]):
            return ["role-apigroup"]
        for res in rule.get("resources", []):
            for verb in rule.get("verbs", []):
                got.add((res, verb))
    return [] if got == allowed else ["role-verbs"]


def json_compact(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
