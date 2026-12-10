#!/usr/bin/env python3
"""A bounded e2e validation window on production Relay, for dev-worker-4's Playwright checks of a release.

Two automation accounts, neither holding any Relay membership at rest (docs/runbooks/relay-e2e-window.md):
  relay-e2e-admin@ailab.invalid   ADMIN only inside a window. Its password is in OpenBao af/relay/e2e-admin-oidc,
                                  which dev workers cannot read; only this script uses it (relay-e2e-call.py in a
                                  pinned container). It adds the ONE test agent and removes it again.
  relay-e2e-tester@ailab.invalid  dev-worker-4's Playwright login (`cred get dev-worker-4 relay_tester_user` /
                                  `relay_tester_password`, seeded from devworker-seeds.sops.yaml). OPERATOR only
                                  inside a window: it can watch the agent, open its terminal, take control and
                                  type. It cannot add, stop or remove agents, approve anything or reveal keys.

    python scripts/relay-e2e-window.py provision-admin [--rotate]   Keycloak user + password in OpenBao
    python scripts/relay-e2e-window.py provision-tester              Keycloak user (no password yet; see shim)
    EDITOR="python scripts/relay-e2e-window.py shim" sops edit <devworker-seeds.sops.yaml>
                                     new tester password: written to dev-worker-4.json FIRST, then set in Keycloak
    python scripts/relay-e2e-window.py open --expect-release relay-0.20.1 [--cluster ailab-k8s-2|ailab-k8s-1]
                                                                    [--minutes 45] [--add-delay-s 120]
    python scripts/relay-e2e-window.py close
    python scripts/relay-e2e-window.py status
    python scripts/relay-e2e-window.py revoke                       emergency: both accounts to 0 memberships,
                                                                    0 sessions, Keycloak SSO ended (no Lease check)

open: preflight (release live and rolled out, installation active and unpaused with a free slot, no live agent
of this identity, reaper healthy, both accounts at 0/0) -> take the fenced Lease `relay-e2e-window` until the
deadline -> admin for relay-e2e-admin -> operator for the tester -> after --add-delay-s (dev-worker-4 signs in and
watches) add pw-validate-1 and wait for it to run.
close (also after a crash, any time later): adopt or take the Lease -> tester to 0/0 (its browser sessions die) ->
revoke and remove every live agent this identity added, BY ID (cluster_start_jobs.actor_id), and wait for
deletedAt -> relay-e2e-admin to 0/0 -> Keycloak SSO ended for both -> release the Lease.

If the workstation dies inside a window, the Lease expires at the deadline and the in-cluster reaper
(relay/relay-e2e-reaper, every 5 min) deletes both accounts' memberships and sessions. The agent then loses its
authority (approver_invalid); its row and workspace stay until the next `close`, which removes them.

Exit codes: 0 done; 1 a step failed; 2 refused before any authority; 3 revoke NOT confirmed (an account may still
hold a role: run `revoke` NOW); 7 the Lease is held by someone else.
Secrets travel only through stdin pipes and the file sops manages; nothing is printed or written to disk.
"""
from __future__ import annotations

import argparse
import calendar
import hashlib
import importlib.util
import json
import re
import secrets
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
CTX = ["kubectl", "--context", "admin@ai"]
ISSUER = "https://id.chifor.me/realms/relay"
REALM = "relay"
ADMIN_EMAIL = "relay-e2e-admin@ailab.invalid"  # registrationEmailAsUsername: username == email; .invalid
TESTER_EMAIL = "relay-e2e-tester@ailab.invalid"
ADMIN_NAME = "relay-e2e-admin (automation)"  # relay-e2e-call.py EXPECTED_NAME
TESTER_NAME = "relay-e2e-tester (Playwright)"
BAO_PATH = "relay/e2e-admin-oidc"  # mount af; not under any dev-worker policy
SEED_SCOPE = "dev-worker-4.json"
SEED_FIELDS = ("relay_tester_user", "relay_tester_password")
INSTALLATIONS = {  # relay-e2e-call.py pins the same two; a window uses one (--cluster)
    "ailab-k8s-2": "df04a441-05c6-48ce-99bf-24a253efb9bf",
    "ailab-k8s-1": "581e19fb-34f7-4d7a-83a7-bf6d15651311",
}
AGENT_NAME = "pw-validate-1"  # relay-e2e-call.py pins the same
LEASE = "relay-e2e-window"
REAPER_CRONJOB = "relay-e2e-reaper"
IMAGE = "python:3.13-bookworm@sha256:073ffebb96ae4d0ed73ccad59f08c47bd84af8a79f5258130f8458ac50ad9ff4"
MAX_MINUTES = 45  # the whole window, from the Lease to the deadline; no extensions
CLEANUP_S = 900  # what close may spend: revokes, agent removal (<= 300 s wait), SSO
REVOKED = "0 memberships, 0 sessions"
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
NS = uuid.UUID("6f0c1a52-6a0e-4c1e-9f55-2c3f0e0e2e2e")  # operation ids derived from it are stable on retry
KCADM = (
    'K=/opt/keycloak/bin/kcadm.sh; C=/tmp/kcadm-$$.cfg; trap "rm -f $C" EXIT; '
    '$K config credentials --config $C --server http://localhost:8080 --realm master '
    '--user "$KC_BOOTSTRAP_ADMIN_USERNAME" --password "$KC_BOOTSTRAP_ADMIN_PASSWORD" >/dev/null && '
    '$K "$@" --config $C'
)
BAO = 'read -r t; export BAO_TOKEN="$t" BAO_TLS_SERVER_NAME=openbao.openbao.svc; '


class Refused(Exception):
    """Refused before any authority was granted (rc 2)."""


def log(msg: str) -> None:
    print(f"relay-e2e-window: {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- bounded subprocesses
def run(args, stdin: bytes | None = None, check=True, timeout: float = 120) -> bytes:
    try:
        p = subprocess.run(args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"relay-e2e-window: {' '.join(args[:6])} ... timed out after {timeout:.0f}s")
    if check and p.returncode != 0:
        raise SystemExit(f"relay-e2e-window: {' '.join(args[:6])} ... failed ({p.returncode}): "
                         f"{p.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    return p.stdout


def breakglass() -> bytes:
    import base64
    raw = run(CTX + ["-n", "openbao", "get", "secret", "openbao-breakglass-token", "-o", "jsonpath={.data.root_token}"])
    return base64.b64decode(raw).strip()


def bao(script: str, payload: bytes = b"") -> bytes:
    return run(CTX + ["-n", "openbao", "exec", "-i", "openbao-0", "--", "sh", "-c", BAO + script],
               breakglass() + b"\n" + payload)


def kc(*args, stdin: bytes | None = None) -> bytes:
    return run(CTX + ["-n", "keycloak", "exec", "-i", "deploy/keycloak", "-c", "keycloak", "--",
                      "sh", "-c", KCADM, "kc", *args], stdin)


def psql(sql: str, **params: str) -> str:
    """SQL on stdin; values only as psql variables (`:'name'`), never interpolated into it."""
    var = [a for k, v in params.items() for a in ("-v", f"{k}={v}")]
    return run(CTX + ["-n", "relay", "exec", "-i", "relay-postgres-0", "-c", "postgres", "--",
                      "psql", "-X", "-U", "postgres", "-d", "relay", "-v", "ON_ERROR_STOP=1", *var, "-tA"],
               sql.encode()).decode().strip()


def _json_tail(raw: bytes):
    t = raw.decode()
    return json.loads(t[t.find("{"):])


# ---------------------------------------------------------------- accounts
def kc_user_id(email: str) -> str | None:
    out = kc("get", "users", "-r", REALM, "-q", f"username={email}", "-q", "exact=true", "--fields", "id")
    ids = re.findall(UUID, out.decode())
    if len(ids) > 1:
        raise SystemExit(f"relay-e2e-window: more than one Keycloak user matches {email}")
    return ids[0] if ids else None


def subject_of(uid: str) -> str:
    return f"{ISSUER}|{uid}"


def create_user(email: str, last: str) -> str:
    """Refuses an existing username: realm sign-up is open, so an account found under this name is never adopted."""
    if kc_user_id(email):
        raise SystemExit(f"relay-e2e-window: the Keycloak user {email} already exists; not adopting it")
    u = {"username": email, "email": email, "emailVerified": True, "enabled": True,
         "firstName": "Relay", "lastName": last, "requiredActions": []}
    return re.findall(UUID, kc("create", "users", "-r", REALM, "-f", "-", "-i",
                               stdin=json.dumps(u).encode()).decode())[0]


def set_password(uid: str, pw: str) -> None:
    kc("update", f"users/{uid}/reset-password", "-r", REALM, "-f", "-",
       stdin=json.dumps({"type": "password", "value": pw, "temporary": False}).encode())


def admin_creds() -> dict:
    d = json.loads(bao(f"bao kv get -mount=af -format=json {BAO_PATH}"))["data"]["data"]
    if d.get("username") != ADMIN_EMAIL or not re.fullmatch(re.escape(ISSUER) + r"\|" + UUID, d.get("subject", "")):
        raise SystemExit("relay-e2e-window: the stored e2e-admin username or subject is malformed")
    return d


def provision_admin(rotate: bool) -> int:
    uid = kc_user_id(ADMIN_EMAIL)
    if rotate and not uid:
        raise SystemExit("relay-e2e-window: --rotate, but no Keycloak user exists")
    if not uid:
        uid = create_user(ADMIN_EMAIL, "e2e admin automation")
    elif not rotate:
        raise SystemExit("relay-e2e-window: the e2e-admin user already exists; use --rotate for a new password")
    pw = secrets.token_urlsafe(40)
    set_password(uid, pw)
    subject = subject_of(uid)
    bao(f"bao kv put -mount=af {BAO_PATH} username={ADMIN_EMAIL} subject='{subject}' keycloak_user_id={uid} "
        f"password=- >/dev/null", pw.encode())
    want = hashlib.sha256(pw.encode()).hexdigest()[:12]
    got = hashlib.sha256(admin_creds()["password"].encode()).hexdigest()[:12]
    pw = None
    print(json.dumps({"keycloakUserId": uid, "subject": subject, "openbao": f"af/{BAO_PATH}",
                      "passwordSha256Prefix": {"set": want, "stored": got, "match": want == got}}, indent=1))
    return 0 if want == got else 1


def provision_tester() -> int:
    uid = create_user(TESTER_EMAIL, "e2e tester automation")
    print(json.dumps({"keycloakUserId": uid, "subject": subject_of(uid),
                      "next": "set its password with the shim (sops edit), then merge the seed"}, indent=1))
    return 0


def _viewer_tools():
    spec = importlib.util.spec_from_file_location("relay_viewer_provision", HERE / "relay-viewer-provision.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def shim(path: str) -> int:
    """Run BY `sops edit` as $EDITOR: the seed first, then Keycloak. A Keycloak refusal exits non-zero and sops
    discards the buffer, so nothing changes (the viewer's shim, relay-viewer-provision.py, verified this)."""
    uid = kc_user_id(TESTER_EMAIL)
    if not uid:
        raise SystemExit("relay-e2e-window: no tester user yet; run provision-tester first")
    v = _viewer_tools()
    with open(path, encoding="utf-8") as f:
        text = f.read()
    pw = secrets.token_urlsafe(32)
    text = v.edit_seed(text, SEED_SCOPE, {SEED_FIELDS[0]: TESTER_EMAIL, SEED_FIELDS[1]: pw})
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    text = None
    set_password(uid, pw)
    pw = None
    log("tester seed written, then its password set in Keycloak (not printed); sops saves on exit")
    return 0


# ---------------------------------------------------------------- memberships and sessions
def counts(subject: str) -> str:
    return psql(
        "SELECT (SELECT count(*) FROM memberships m JOIN users u ON u.id=m.user_id WHERE u.subject=:'subject')"
        "||' memberships, '||(SELECT count(*) FROM sessions s JOIN users u ON u.id=s.user_id "
        "WHERE u.subject=:'subject')||' sessions'", subject=subject)


def role_of(subject: str) -> str:
    return psql("SELECT coalesce(string_agg(m.role, ','), '') FROM memberships m JOIN users u ON u.id=m.user_id "
                "WHERE u.subject=:'subject'", subject=subject)


def revoke(subject: str) -> str:
    psql("BEGIN; DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE subject=:'subject'); "
         "DELETE FROM memberships WHERE user_id IN (SELECT id FROM users WHERE subject=:'subject'); COMMIT;",
         subject=subject)
    return counts(subject)


def grant(subject: str, name: str, role: str) -> None:
    run(CTX + ["-n", "relay", "exec", "deploy/relay", "-c", "relay", "--", "node", "dist/scripts/member.js",
               "--subject", subject, "--name", name, "--role", role])
    got = role_of(subject)
    if got != role:
        raise SystemExit(f"relay-e2e-window: {name} reads back role {got!r}, not {role!r}")


def end_sso(uid: str) -> None:
    kc("create", f"users/{uid}/logout", "-r", REALM)


def live_agents(admin_subject: str) -> list[dict]:
    """Every agent this identity added that is not removed: the ONLY agents close may touch (by ID)."""
    out = psql(
        "SELECT coalesce(json_agg(json_build_object('workerId', w.id, 'name', w.name, 'jobId', j.id, "
        "'installationId', w.installation_id, 'jobState', j.state) ORDER BY j.created_at), '[]') "
        "FROM cluster_start_jobs j JOIN workers w ON w.id = j.worker_id AND w.tenant_id = j.tenant_id "
        "WHERE j.actor_id = (SELECT id FROM users WHERE subject=:'subject') AND w.removed_at IS NULL",
        subject=admin_subject)
    return json.loads(out or "[]")


# ---------------------------------------------------------------- the Lease (relay_operator_session's, renamed)
def lease_tools():
    sys.path.insert(0, str(HERE))
    import relay_operator_session as ros  # noqa: E402
    ros.LEASE = LEASE  # the same fenced protocol, on this window's own Lease (the reaper takes it the same way)

    def unused(*_a, **_k):
        raise RuntimeError("not used by the e2e window")
    o = ros.Ops(creds=unused, grant=unused, revoke=unused, end_sso=unused,
                kubectl=lambda args, stdin=None, timeout=60, check=True: run(CTX + list(args), stdin, check, timeout),
                docker=unused, git_show=unused, git_is_reviewed=unused)
    return ros, o


# ---------------------------------------------------------------- the admin calls
def call(username: str, password: str, *op: str, timeout: float = 600) -> tuple[int, dict]:
    container = "relay-e2e-" + secrets.token_hex(6)
    try:
        p = subprocess.run(["docker", "run", "--rm", "-i", "--name", container, "--network", "bridge",
                            "-v", f"{HERE}:/tool:ro", IMAGE, "python3", "-I", "/tool/relay-e2e-call.py",
                            "--username", username, *op],
                           input=(password + "\n").encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        run(["docker", "rm", "-f", container], check=False, timeout=75)
        return 1, {"op": op[0], "error": f"timed out after {timeout:.0f}s"}
    sys.stderr.write(p.stderr.decode("utf-8", "replace"))
    try:
        out = json.loads(p.stdout.decode().strip().splitlines()[-1])
    except (ValueError, IndexError):
        out = {"op": op[0], "error": "no JSON result"}
    return p.returncode, out


# ---------------------------------------------------------------- preflight (read-only)
def preflight(expect_release: str, admin_subject: str, cluster: str) -> dict:
    facts: dict = {}
    d = json.loads(run(CTX + ["-n", "relay", "get", "deploy", "relay", "-o", "json"]))
    release = ((d["spec"]["template"]["metadata"].get("annotations") or {}).get("chifor.me/release") or "")
    st = d.get("status") or {}
    want = d["spec"].get("replicas", 1)
    facts["release"] = release
    if not release.startswith(expect_release + "-"):
        raise Refused(f"live release is {release!r}, not {expect_release}")
    if not (st.get("observedGeneration") == d["metadata"]["generation"] and st.get("updatedReplicas") == want
            and st.get("availableReplicas") == want and not st.get("unavailableReplicas")):
        raise Refused("the relay Deployment is still rolling out")
    # Agent slots are the DEFINITION's slots (s01..s04; s00 is the canary slot), each enabled and not draining;
    # every live agent of the installation holds one (a failed start that was never removed included).
    env = psql("SELECT e.lifecycle || ',' || (e.paused_at IS NOT NULL) || ',' || "
               "(SELECT count(*) FROM jsonb_array_elements(e.definition->'slots') d JOIN cluster_slots s "
               " ON s.installation_id = e.installation_id AND s.name = d->>'name' "
               " AND s.state = 'enabled' AND NOT s.draining) || ',' || "
               "(SELECT count(*) FROM workers w WHERE w.installation_id = e.installation_id AND w.removed_at IS NULL) "
               "FROM cluster_environments e WHERE e.installation_id = :'inst'", inst=INSTALLATIONS[cluster])
    lifecycle, paused, slots, live = (env.split(",") + ["", "", "0", "0"])[:4]
    facts["installation"] = {"cluster": cluster, "lifecycle": lifecycle, "paused": paused == "true",
                             "agentSlots": int(slots or 0), "liveAgents": int(live or 0)}
    if lifecycle != "active" or paused == "true" or int(slots or 0) <= int(live or 0):
        raise Refused(f"{cluster} cannot take an agent: {facts['installation']}")
    mine = live_agents(admin_subject)
    if mine:
        raise Refused(f"{len(mine)} agent(s) of an earlier window still live; run `close` first: {mine}")
    if psql("SELECT count(*) FROM pg_proc WHERE proname = 'relay_e2e_reap'") != "1":
        raise Refused("the reaper's database function is missing: run scripts/relay-operator-reaper-setup.py")
    cj = json.loads(run(CTX + ["-n", "relay", "get", "cronjob", REAPER_CRONJOB, "-o", "json"]))
    last = (cj.get("status") or {}).get("lastSuccessfulTime")
    age = time.time() - calendar.timegm(time.strptime(last, "%Y-%m-%dT%H:%M:%SZ")) if last else None
    facts["reaperLastSuccessAgeS"] = None if age is None else int(age)
    if cj["spec"].get("suspend") or age is None or age > 900:
        raise Refused(f"the reaper is not healthy (suspended={cj['spec'].get('suspend')}, last success {last})")
    return facts


# ---------------------------------------------------------------- open / close
def open_window(expect_release: str, minutes: int, add_delay_s: int = 120, cluster: str = "ailab-k8s-2") -> int:
    if not 10 <= minutes <= MAX_MINUTES or not 0 <= add_delay_s <= 600:
        log(f"--minutes must be 10..{MAX_MINUTES} and --add-delay-s 0..600")
        return 2
    ros, o = lease_tools()
    c = admin_creds()
    admin_subject, admin_uid, username = c["subject"], c["keycloak_user_id"], c["username"]
    tester_uid = kc_user_id(TESTER_EMAIL)
    if not tester_uid:
        log("no tester account; run provision-tester and the shim first")
        return 2
    tester_subject = subject_of(tester_uid)
    try:
        facts = preflight(expect_release, admin_subject, cluster)
    except Refused as e:
        log(f"refused: {e}")
        return 2
    window = "window-" + secrets.token_hex(6)
    deadline = time.time() + minutes * 60
    try:
        ros.lease_acquire(o, window, deadline)
    except (ros.LeaseLost, SystemExit) as e:
        log(f"{e}; refusing (another window, a close or the reaper holds the Lease)")
        return 7
    result = {"window": window, "deadline": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(deadline)),
              "preflight": facts}
    try:
        for s in (admin_subject, tester_subject):
            orphan = revoke(s)
            if orphan != REVOKED:
                raise SystemExit(f"orphan authority not cleared ({orphan})")
        grant(admin_subject, ADMIN_NAME, "admin")
        log(f"relay-e2e-admin is admin until the window closes ({counts(admin_subject)})")
        # The tester BEFORE the agent: dev-worker-4 signs in and watches the row go Starting -> Running.
        grant(tester_subject, TESTER_NAME, "operator")
        result["tester"] = {"role": role_of(tester_subject), "email": TESTER_EMAIL}
        log(f"tester is operator; adding {AGENT_NAME} in {add_delay_s} s (dev-worker-4 signs in meanwhile)")
        time.sleep(add_delay_s)
        op_id = str(uuid.uuid5(NS, window + "/add"))
        rc, out = call(username, c["password"], "add-agent", cluster, "--operation-id", op_id, "--wait-s", "420")
        result["add"] = out
        if rc != 0:
            raise SystemExit(f"add-agent did not reach running (rc {rc}): {json.dumps(out)[:400]}")
        print(json.dumps(result, indent=1))
        log(f"window open until {result['deadline']}; run `close` when dev-worker-4 reports done "
            "(the reaper revokes both accounts at the deadline regardless)")
        return 0
    except BaseException as e:  # noqa: BLE001 - any failure after the Lease (Ctrl-C included): close what opened
        log(f"open failed ({type(e).__name__}: {e}); closing the window")
        print(json.dumps(result, indent=1))
        rc = close_window(holder=window)
        return rc if rc == 3 else 1
    finally:
        c = None


def close_window(holder: str | None = None) -> int:
    """Never stops early: every step runs, a failed one only sets rc. The admin is revoked last, always."""
    ros, o = lease_tools()
    admin_uid, tester_uid = kc_user_id(ADMIN_EMAIL), kc_user_id(TESTER_EMAIL)
    if not admin_uid:
        log("no e2e-admin account; nothing to close")
        return 0
    admin_subject = subject_of(admin_uid)
    if holder is None:
        cur = ros._lease_get(o)
        h = ros._lease_holder(cur) if cur else ""
        holder = h if h.startswith("window-") and not ros._lease_expired(cur, time.time()) else \
            "close-" + secrets.token_hex(6)
    owned = ros.lease_secure(o, holder, CLEANUP_S)
    if owned is not True:
        log("the Lease is " + ("held by another holder (the reaper holds it for <= 3 min; retry)"
                               if owned is False else "in an unknown state") + "; not closing")
        return 7
    rc = 0
    report: dict = {"holder": holder}

    def step(name, fn):
        nonlocal rc
        try:
            return fn()
        except BaseException as e:  # noqa: BLE001 - report it and go on to the next step
            log(f"{name} failed: {type(e).__name__}: {e}")
            rc = rc or 1
            return None

    # 1. the tester first: its browser sessions die with its role
    if tester_uid:
        report["tester"] = step("tester revoke", lambda: revoke(subject_of(tester_uid)))
        if report["tester"] != REVOKED:
            rc = 3
    # 2. every live agent this identity added, by ID; the identity must be admin for the call
    agents = step("agent lookup", lambda: live_agents(admin_subject))
    report["agentsBefore"] = agents
    if agents:
        def remove_all():
            nonlocal rc
            c = admin_creds()
            if role_of(admin_subject) != "admin":
                grant(admin_subject, ADMIN_NAME, "admin")
            names = {v: k for k, v in INSTALLATIONS.items()}
            for a in agents:
                cluster = names.get(a.get("installationId"))
                if cluster is None:  # never: open adds only on a pinned cluster; refuse rather than guess
                    log(f"agent {a['workerId']} is on an unpinned installation; not touching it")
                    rc = rc or 1
                    continue
                op_id = str(uuid.uuid5(NS, a["workerId"] + "/revoke"))
                arc, out = call(c["username"], c["password"], "revoke-agent", cluster, a["workerId"],
                                "--operation-id", op_id, "--wait-s", "300")
                report.setdefault("revoked", []).append(out)
                if arc != 0:
                    rc = rc or 1
        step("agent removal", remove_all)
    report["agentsAfter"] = step("agent readback", lambda: live_agents(admin_subject))
    if report["agentsAfter"] != []:
        rc = rc or 1
        log("agents may still be live: run `close` again (revoking the admin below still withdraws their authority)")
    # 3. the admin last: nothing it approved may outlive the window
    report["admin"] = step("admin revoke", lambda: revoke(admin_subject))
    if report["admin"] != REVOKED:
        rc = 3
    for uid in (admin_uid, tester_uid):
        if uid:
            step("Keycloak logout", lambda uid=uid: end_sso(uid))
    step("Lease release", lambda: ros.lease_release(o, holder))
    print(json.dumps(report, indent=1))
    if rc == 3:
        log("REVOKE NOT CONFIRMED: run `relay-e2e-window.py revoke` NOW")
    return rc


def status() -> int:
    ros, o = lease_tools()
    admin_uid, tester_uid = kc_user_id(ADMIN_EMAIL), kc_user_id(TESTER_EMAIL)
    if not admin_uid:
        raise SystemExit("relay-e2e-window: no e2e-admin account yet (provision-admin)")
    admin_subject = subject_of(admin_uid)
    cur = ros._lease_get(o)
    cj = json.loads(run(CTX + ["-n", "relay", "get", "cronjob", REAPER_CRONJOB, "-o", "json", "--ignore-not-found"])
                    or b"{}")
    out = {
        "lease": {"holder": ros._lease_holder(cur) if cur else None,
                  "expiresAt": ros._lease_exp(cur) if cur else None},
        "admin": {"counts": counts(admin_subject), "role": role_of(admin_subject)},
        "tester": ({"counts": counts(subject_of(tester_uid)), "role": role_of(subject_of(tester_uid))}
                   if tester_uid else None),
        "liveAgents": live_agents(admin_subject),
        "reaper": {"lastSuccessfulTime": (cj.get("status") or {}).get("lastSuccessfulTime"),
                   "function": psql("SELECT count(*) FROM pg_proc WHERE proname = 'relay_e2e_reap'")},
    }
    print(json.dumps(out, indent=1))
    return 0


def revoke_all() -> int:
    """Emergency: no Lease, no OpenBao; the accounts are found in Keycloak."""
    rc = 0
    for email in (ADMIN_EMAIL, TESTER_EMAIL):
        uid = kc_user_id(email)
        if not uid:
            continue
        after = revoke(subject_of(uid))
        log(f"{email}: {after}")
        if after != REVOKED:
            rc = 3
        end_sso(uid)
    return rc


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[1] == "shim":  # sops appends the decrypted file's path as the last argument
        if len(argv) < 3:
            raise SystemExit("usage: relay-e2e-window.py shim FILE")
        return shim(argv[-1])
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pa = sub.add_parser("provision-admin")
    pa.add_argument("--rotate", action="store_true")
    sub.add_parser("provision-tester")
    po = sub.add_parser("open")
    po.add_argument("--expect-release", required=True, help="e.g. relay-0.20.1 (the Deployment's chifor.me/release)")
    po.add_argument("--minutes", type=int, default=MAX_MINUTES)
    po.add_argument("--add-delay-s", type=int, default=120, help="between the tester's role and Add agent")
    po.add_argument("--cluster", choices=sorted(INSTALLATIONS), default="ailab-k8s-2")
    sub.add_parser("close")
    sub.add_parser("status")
    sub.add_parser("revoke")
    a = p.parse_args(argv[1:])
    if a.cmd == "provision-admin":
        return provision_admin(a.rotate)
    if a.cmd == "provision-tester":
        return provision_tester()
    if a.cmd == "open":
        if not re.fullmatch(r"relay-\d+\.\d+\.\d+", a.expect_release):
            p.error("--expect-release must look like relay-0.20.1")
        return open_window(a.expect_release, a.minutes, a.add_delay_s, a.cluster)
    if a.cmd == "close":
        return close_window()
    if a.cmd == "status":
        return status()
    return revoke_all()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
