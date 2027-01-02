#!/usr/bin/env python3
"""The Relay operator automation identity: just-in-time admin, no standing Relay membership.

    python scripts/relay-operator.py provision            # once: Keycloak user + password in OpenBao
    python scripts/relay-operator.py provision --rotate   # new password (Keycloak + OpenBao)
    python scripts/relay-operator.py call OP [ARGS]       # grant admin -> one allowlisted call -> revoke
    python scripts/relay-operator.py revoke               # delete its membership + sessions (idempotent)
    python scripts/relay-operator.py session --manifest-ref COMMIT:PATH --bundle DIR --runner-minutes N
                                     --evidence-dir NEW_DIR [--predecessor-report FILE]
                                     # ONE bounded automated run (relay_operator_session.py); an observer manifest
                                     # (automated phase A) also needs the preserved predecessor report
    python scripts/relay-operator.py observer-probe       # READ-ONLY phase A observer checks + latencies (no authority)
    python scripts/relay-operator.py status               # membership/session counts, Keycloak user state
    python scripts/relay-operator.py batch-delete-hosts --list FILE --list-sha256 HEX --out NEW_FILE
                                     # a reviewed list of delete-host items, one `call` each, stop at the first
                                     # surprise, one JSON line per item in NEW_FILE
    python scripts/relay-operator.py read-report BUS THREAD [--message ID] --out NEW_FILE
                                     # one agent's answer with its report into NEW_FILE, as one JSON object. It opens
                                     # message text on that bus for two reads and closes it again (relay-admin-call.py)
    python scripts/relay-operator.py send-task AGENT_ID --name NAME --brief-file FILE --scope TEXT --minutes N
                                     --operation-id ID [--answer-to MESSAGE_ID] --record FILE [--ask-relay]
                                     # one task to the only agent of the VM site that the owner approved. The same command
                                     # again sends nothing twice: it gives the first receipt, or says what to do when it is
                                     # not known whether the task was sent. Exit codes: see send_task

`call` OPs are relay-admin-call.py's allowlist (me, list-installations, get-installation ID, list-fleets, fleet-options,
fleet-readiness ID, enrollment-token ID [--ttl S], list-agent-keys [--match TEXT],
revoke-agent-key ID --expect-name NAME [--expect-host HOST], get-holder-observation CONNECTOR,
retire-holder-observation CONNECTOR
--holder --journal --observed-at --reason --operation-id, revoke-launch-profile ID REVISION --expect-name,
revoke-router-binding ID --expect-name --expect-route --expect-revision [--expect-host] [--operation-id],
list-hosts [--match TEXT], delete-host ID --expect-name NAME --expect-revision N --expect-last-seen TEXT|null
[--owner-decision KEY], remove-cluster-agent WORKER --expect-name NAME --installation ID --owner-decision KEY,
pause-vm-site ID --expect-name NAME --operation-id ID, resume-vm-site ID --expect-name NAME --operation-id ID,
approve-host ID --expect-name NAME --expect-revision N --expect-account ACCOUNT --expect-sockets default
--owner-decision KEY);
its stdout passes through unchanged (enrollment-token: the raw token only, for piping straight into a
Secret). The identity holds Relay admin ONLY between the grant and the revoke of one `call`; the revoke
runs in a finally block and is read back. It must never approve
grants, creation policies or delegations: Relay re-checks the approver's CURRENT admin membership at
every use of those (docs/runbooks/relay.md, "Operator automation identity").
approve-host is the ONLY approval `call` can make: a waiting host that an owner decision names (APPROVE_DECISIONS in
relay-admin-call.py), and no host without one. A host's approval stays valid after the membership is gone.

Requires kubectl context admin@ai (cluster admin is the real gate) and docker. Secrets travel only
through stdin pipes: the OpenBao breakglass token, the password. No secret is written to disk.
"""
from __future__ import annotations

import argparse
import base64
import ast
import contextlib
from datetime import datetime
import hashlib
import io
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

CTX = ["kubectl", "--context", "admin@ai"]
ISSUER = "https://id.chifor.me/realms/relay"
REALM = "relay"
EMAIL = "relay-operator@ailab.invalid"  # registrationEmailAsUsername: username == email; .invalid is unclaimable
NAME = "relay-operator (automation)"
BAO_PATH = "relay/operator-oidc"  # mount af
IMAGE = "python:3.13-bookworm@sha256:073ffebb96ae4d0ed73ccad59f08c47bd84af8a79f5258130f8458ac50ad9ff4"
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
KCADM = (
    'K=/opt/keycloak/bin/kcadm.sh; C=/tmp/kcadm-$$.cfg; trap "rm -f $C" EXIT; '
    '$K config credentials --config $C --server http://localhost:8080 --realm master '
    '--user "$KC_BOOTSTRAP_ADMIN_USERNAME" --password "$KC_BOOTSTRAP_ADMIN_PASSWORD" >/dev/null && '
    '$K "$@" --config $C'
)
BAO = 'read -r t; export BAO_TOKEN="$t" BAO_TLS_SERVER_NAME=openbao.openbao.svc; '


def run(args, stdin: bytes | None = None, check=True, timeout: float = 120) -> bytes:
    """Every subprocess is bounded; a timeout becomes the same SystemExit as a failure, which cleanup() handles."""
    try:
        p = subprocess.run(args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"relay-operator: {' '.join(args[:6])} ... timed out after {timeout:.0f}s")
    if check and p.returncode != 0:
        raise SystemExit(f"relay-operator: {' '.join(args[:6])} ... failed ({p.returncode}): "
                         f"{p.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    return p.stdout


def breakglass() -> bytes:
    raw = run(CTX + ["-n", "openbao", "get", "secret", "openbao-breakglass-token", "-o", "jsonpath={.data.root_token}"])
    return base64.b64decode(raw).strip()


def bao(script: str, payload: bytes = b"") -> bytes:
    return run(CTX + ["-n", "openbao", "exec", "-i", "openbao-0", "--", "sh", "-c", BAO + script],
               breakglass() + b"\n" + payload)


def kc(*args, stdin: bytes | None = None) -> bytes:
    return run(CTX + ["-n", "keycloak", "exec", "-i", "deploy/keycloak", "-c", "keycloak", "--",
                      "sh", "-c", KCADM, "kc", *args], stdin)


def psql(sql: str, **params: str) -> str:
    """SQL on stdin; values only as psql variables (`:'name'` in the SQL), never interpolated into it."""
    var = [a for k, v in params.items() for a in ("-v", f"{k}={v}")]
    return run(CTX + ["-n", "relay", "exec", "-i", "relay-postgres-0", "-c", "postgres", "--",
                      "psql", "-U", "postgres", "-d", "relay", "-v", "ON_ERROR_STOP=1", *var, "-tA"],
               sql.encode()).decode().strip()


def creds() -> dict:
    d = json.loads(bao(f"bao kv get -mount=af -format=json {BAO_PATH}"))["data"]["data"]
    if not re.fullmatch(re.escape(ISSUER) + r"\|" + UUID, d.get("subject", "")):
        raise SystemExit("relay-operator: stored subject is malformed")
    return d


def kc_user_id() -> str | None:
    out = kc("get", "users", "-r", REALM, "-q", f"username={EMAIL}", "-q", "exact=true", "--fields", "id")
    ids = re.findall(UUID, out.decode())
    if len(ids) > 1:
        raise SystemExit("relay-operator: more than one Keycloak user matches")
    return ids[0] if ids else None


def provision(rotate: bool) -> None:
    uid = kc_user_id()
    if rotate and not uid:
        raise SystemExit("relay-operator: --rotate, but no Keycloak user exists")
    if not rotate and uid:
        raise SystemExit("relay-operator: the Keycloak user already exists; use --rotate for a new password")
    if not uid:
        user = {"username": EMAIL, "email": EMAIL, "emailVerified": True, "enabled": True,
                "firstName": "Relay", "lastName": "Operator automation", "requiredActions": []}
        uid = re.findall(UUID, kc("create", "users", "-r", REALM, "-f", "-", "-i",
                                  stdin=json.dumps(user).encode()).decode())[0]
    pw = secrets.token_urlsafe(40)
    kc("update", f"users/{uid}/reset-password", "-r", REALM, "-f", "-",
       stdin=json.dumps({"type": "password", "value": pw, "temporary": False}).encode())
    subject = f"{ISSUER}|{uid}"
    bao(f"bao kv put -mount=af {BAO_PATH} username={EMAIL} subject='{subject}' keycloak_user_id={uid} "
        f"password=- >/dev/null", pw.encode())
    stored = creds()
    want = hashlib.sha256(pw.encode()).hexdigest()[:12]
    got = hashlib.sha256(stored["password"].encode()).hexdigest()[:12]
    pw = stored = None
    u = _json_tail(kc("get", f"users/{uid}", "-r", REALM, "--fields",
                      "id,username,email,emailVerified,enabled,requiredActions"))
    print(json.dumps({"keycloakUser": u, "subject": subject, "openbao": f"af/{BAO_PATH}",
                      "passwordSha256Prefix": {"set": want, "stored": got, "match": want == got}}, indent=1))
    if want != got:
        raise SystemExit(1)


def _json_tail(raw: bytes):
    t = raw.decode()
    return json.loads(t[t.find("{"):])


REVOKED = "0 memberships, 0 sessions"


def counts(subject: str) -> str:
    return psql(
        "SELECT (SELECT count(*) FROM memberships m JOIN users u ON u.id=m.user_id WHERE u.subject=:'subject')"
        "||' memberships, '||(SELECT count(*) FROM sessions s JOIN users u ON u.id=s.user_id WHERE u.subject=:'subject')"
        "||' sessions'", subject=subject)


def revoke(subject: str) -> str:
    psql(
        "BEGIN; DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE subject=:'subject'); "
        "DELETE FROM memberships WHERE user_id IN (SELECT id FROM users WHERE subject=:'subject'); COMMIT;",
        subject=subject)
    return counts(subject)


def grant(subject: str) -> None:
    run(CTX + ["-n", "relay", "exec", "deploy/relay", "-c", "relay", "--", "node", "dist/scripts/member.js",
               "--subject", subject, "--name", NAME, "--role", "admin"])


def end_sso(uid: str) -> None:
    """End the account's Keycloak SSO sessions (admin logout of the user)."""
    kc("create", f"users/{uid}/logout", "-r", REALM)


def cleanup(subject: str, uid: str, rc: int) -> int:
    """Always runs after a grant was ATTEMPTED (member.js may commit and still report a transport error).
    Never raises: a failure is reported loudly and turned into a non-zero rc."""
    try:
        after = revoke(subject)
    except SystemExit as e:
        after = f"revoke failed: {e}"
    print(f"relay-operator: revoked ({after})", file=sys.stderr)
    if after != REVOKED:
        print("relay-operator: REVOKE NOT CONFIRMED - run `revoke` again NOW", file=sys.stderr)
        rc = 3  # always wins: a possibly standing admin outranks any other failure
    try:
        end_sso(uid)
        print("relay-operator: Keycloak SSO sessions ended", file=sys.stderr)
    except SystemExit as e:
        print(f"relay-operator: Keycloak logout failed ({e}); sessions expire at the realm idle timeout", file=sys.stderr)
        rc = rc or 5
    return rc


REPO = Path(__file__).resolve().parents[1]


def _session_module():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import relay_operator_session as ros  # noqa: E402 - the orchestrator lives beside this script
    return ros


def ops():
    ros = _session_module()
    return ros, ros.Ops(
        creds=creds, grant=grant, revoke=revoke, end_sso=end_sso,
        kubectl=lambda args, stdin=None, timeout=60, check=True: run(CTX + list(args), stdin, check, timeout),
        docker=lambda args, stdin=None, timeout=60, check=True: run(["docker", *args], stdin, check, timeout),
        git_show=lambda commit, path: run(["git", "-C", str(REPO), "show", f"{commit}:{path}"], timeout=30),
        git_is_reviewed=lambda commit: subprocess.run(
            ["git", "-C", str(REPO), "merge-base", "--is-ancestor", commit, "gitea/main"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30).returncode == 0)


CALL_DOCKER_TIMEOUT_S = 300
# Worst case of everything a call may spend while holding authority: creds, orphan revoke, grant and counts
# (4 x 120 s), the admin container (300 s) plus its stop/remove (75 s), then cleanup (revoke, readback, SSO:
# 3 x 120 s). The Lease must outlive all of it.
CALL_LEASE_S = 1800
CLEANUP_SECURE_S = 600  # the validity re-secured before destructive cleanup (cleanup's worst case is ~360 s)


class _Interrupted(BaseException):
    pass


class _SafeStream:
    """Wraps stderr/stdout during a call: a write or flush failure (a closed pipe) is swallowed, so reporting can
    never abort the cleanup that revokes the temporary admin."""

    def __init__(self, inner):
        self.inner = inner

    def write(self, s):
        try:
            return self.inner.write(s)
        except (OSError, ValueError):
            return len(s)

    def flush(self):
        try:
            self.inner.flush()
        except (OSError, ValueError):
            pass

    @property
    def buffer(self):
        return _SafeStream(self.inner.buffer) if hasattr(self.inner, "buffer") else self

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _let_go(stream) -> None:
    """Sends what STREAM still has. One that takes nothing goes to the null device, or Python's own flush at the end makes the
    exit code 120."""
    try:
        stream.flush()
    except (OSError, ValueError):
        with contextlib.suppress(OSError, ValueError):
            os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())


def call(op_args: list[str], sink=None, pending=None, on_deferred=None, report=False, ready=None, behind=None, on_standing=None,
         on_login=None) -> int:
    """One allowlisted call. Its stdout goes to `sink` (a binary stream) when given, else to stdout. `pending` (a
    batch's held-signal check) is asked once this call's own handlers are in place: a signal held before that
    point stops the call before the Lease, the grant or the admin call (rc 130). A signal deferred during the
    cleanup does not change the call's rc (the work finished); `on_deferred(n)` tells a batch, which then stops.
    `report` is for `read_report` alone: relay-admin-call.py reads no message text without the variable that it sets in
    the container. What a person typed stands behind the image, as arguments of that program, and sets none. The last four are
    for `send_task` alone. `ready` is asked once the Lease is taken and before anything is granted: whatever it raises ends the
    call there. `behind` is asked once, at the moment the container starts, for what follows the password on its stdin.
    `on_standing()` tells it that this call did not revoke, because its Lease was not confirmed: the rc is 7 then, as it is
    for a Lease that was not free at the start and for one whose release failed. One that could not be asked for is a 2.
    `on_login()` tells it that the account's login at Keycloak was not ended, which is a 5 only when nothing else failed.
    The rc 3 comes before every other: the membership is not confirmed gone. That is also so when the end of the grant is not
    known, whatever the revoke after it finds: the membership may still come.
    The rc is 120 when the operation did what it was asked for, the membership is gone, and stdout did not take its output: that
    can be the only copy, as with enrollment-token. 120 is what Python itself ends with when its last flush fails."""
    ros, o = ops()
    holder = "call-" + secrets.token_hex(6)
    container = "relay-admin-" + holder
    state = {"cleanup": False, "deferred": 0, "standing": False, "lost": False}

    def on_signal(*_):  # the same lifecycle as `session`: interrupt the work, never the cleanup
        if state["cleanup"]:
            state["deferred"] += 1
            return
        raise _Interrupted()

    def handed_on(out: bytes | None, err: bytes | None) -> bool:
        """What the container said, to where it belongs. False: stdout did not take its output."""
        sys.stderr.write((err or b"").decode("utf-8", "replace"))
        if sink is not None:
            sink.write(out or b"")
        elif out:
            try:
                saved_streams[0].buffer.write(out)
                saved_streams[0].buffer.flush()
            except (AttributeError, OSError, ValueError):  # the first one: there is no stdout
                print("relay-operator: THE OUTPUT OF THIS CALL IS LOST: stdout did not take it. What the call did stays done", file=sys.stderr)
                return False
        return True

    prev = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    for s in prev:
        signal.signal(s, on_signal)
    saved_streams = (sys.stdout, sys.stderr)
    words = _SafeStream(sys.stderr or io.StringIO())  # None when it was closed before the start, and the cleanup says its words all the same
    sys.stdout, sys.stderr = _SafeStream(sys.stdout), words
    rc = 1
    try:
        if pending is not None and pending():  # from here on a signal reaches on_signal, so nothing slips between
            print("relay-operator: interrupted before the call started; nothing granted or sent", file=sys.stderr)
            return 130
        try:  # the same fenced Lease as `session`: a call never overlaps a run, and the reaper waits for it
            ros.lease_acquire(o, holder, time.time() + CALL_LEASE_S)
        except (ros.LeaseLost, SystemExit) as e:
            print(f"relay-operator: {e}; refusing (a session or reaper holds the identity)", file=sys.stderr)
            return 7
        except (OSError, ValueError) as e:  # such as: no kubectl here
            print(f"relay-operator: refused, nothing was granted or sent: the Lease could not be taken ({type(e).__name__}: {e})", file=sys.stderr)
            return 2
        subject = uid = None
        try:  # credentials, the grant and the call are all INSIDE the cleanup + Lease-release scope
            if ready is not None:
                ready()
            c = creds()
            subject, username, pw, uid = c["subject"], c["username"], c["password"], c["keycloak_user_id"]
            c = None
            tool = str(Path(__file__).resolve().parent)
            orphan = revoke(subject)
            if orphan != REVOKED:
                raise SystemExit(f"orphan authority not cleared ({orphan})")
            rc = 3  # until the grant has ended
            grant(subject)
            rc = 1
            print(f"relay-operator: granted admin ({counts(subject)})", file=sys.stderr)
            try:
                p = subprocess.run(["docker", "run", "--rm", "-i", "--name", container, "--network", "bridge",
                                    "--log-driver", "none",  # no output of the container is kept in Docker's log
                                    *(["-e", "RELAY_OPERATOR_READ_REPORT=1"] if report else []),
                                    "-v", f"{tool}:/tool:ro", IMAGE, "python3", "-I", "/tool/relay-admin-call.py",
                                    "--username", username, *op_args],
                                   input=(pw + "\n").encode() + (behind() if behind else b""), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   timeout=CALL_DOCKER_TIMEOUT_S)
            except subprocess.TimeoutExpired as e:  # a receipt or a token can be in it already. Python has it as bytes, or None
                handed_on(e.stdout, e.stderr)
                raise SystemExit(f"the admin call exceeded {CALL_DOCKER_TIMEOUT_S}s")
            pw = None
            state["lost"] = not handed_on(p.stdout, p.stderr) and p.returncode in (0, 4)  # with these two it did what it was asked for
            rc = p.returncode
        except BaseException as e:  # noqa: BLE001 - grant/count/docker/signal: report it; cleanup's verdict decides
            state["cleanup"] = True  # first of all: a signal cuts short neither these words nor the cleanup
            print(f"relay-operator: {type(e).__name__}: {e}", file=sys.stderr)
            if rc == 3:
                print("relay-operator: it is NOT KNOWN whether the grant went through. Its membership may still come, also when 0 memberships are "
                      "read below: run `relay-operator.py revoke` once the Lease is free", file=sys.stderr)
            rc = rc or 1
        finally:
            state["cleanup"] = True
            # 1. the admin container: gone before anything else (a timed-out docker client leaves it running)
            try:
                run(["docker", "rm", "-f", container], check=False, timeout=75)
            except BaseException as e:  # noqa: BLE001
                print(f"relay-operator: could not remove {container} ({type(e).__name__})", file=sys.stderr)
                rc = rc or 1
            # 2. destructive cleanup only while this call still owns the Lease, with enough validity for it
            if subject is not None:
                owned = ros.lease_secure(o, holder, CLEANUP_SECURE_S)
                if owned is True:
                    try:
                        left = cleanup(subject, uid, 0)  # its own code, which another one could hide
                        rc = 3 if left == 3 else rc or left
                        if left == 5 and on_login is not None:
                            on_login()
                    except BaseException as e:  # noqa: BLE001 - cleanup() never raises by contract; be sure
                        print(f"relay-operator: cleanup raised {type(e).__name__}; REVOKE NOT CONFIRMED",
                              file=sys.stderr)
                        rc = 3
                else:
                    print("relay-operator: Lease ownership NOT confirmed (" + ("a successor holds it"
                          if owned is False else "unknown") + "); not revoking: run `relay-operator.py revoke` "
                          "once the Lease is free (the reaper also clears it)", file=sys.stderr)
                    rc = rc if rc == 3 else 7
                    state["standing"] = True
                    if on_standing is not None:
                        on_standing()
            # 3. the Lease
            try:
                if ros.lease_release(o, holder) is not True:
                    print("relay-operator: Lease release NOT confirmed (not ours any more); it expires on its own",
                          file=sys.stderr)
                    rc = rc or 7
            except BaseException as e:  # noqa: BLE001 - the Lease expires on its own; report it
                print(f"relay-operator: Lease release failed ({type(e).__name__}); it expires on its own",
                      file=sys.stderr)
                rc = rc or 7
    finally:
        try:
            state["cleanup"] = True  # until the handlers are back a signal is counted, and hides no rc
            if state["lost"] and rc != 3 and not state["standing"]:  # a membership that may stand comes before it
                rc = 120
            streams = [x for x in saved_streams if x is not None]  # after a 0 too: what stdout did not take is a 120 by now
            for stream in streams:
                _let_go(stream)
            if state["deferred"]:
                print(f"relay-operator: {state['deferred']} signal(s) deferred until cleanup finished", file=words)
                for stream in streams:  # these words as well
                    _let_go(stream)
        finally:
            for s, h in prev.items():
                signal.signal(s, h)
            sys.stdout, sys.stderr = saved_streams
        # read after both handlers are back: a signal deferred at any point of the cleanup or the restore reaches the
        # batch (a later one goes to the restored handler), so it does not go on
        if state["deferred"] and on_deferred is not None:
            on_deferred(state["deferred"])
    return rc


BATCH_ITEM_KEYS = ("id", "name", "revision", "lastSeen")
# relay-admin-call.py ISO_TS_RE: an ISO 8601 time with a zone, as the hub prints last_seen
ISO_TS = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)"


def owner_decisions() -> set[str]:
    """OWNER_DECISIONS' keys, read from relay-admin-call.py's source without importing it (it runs in the
    container): a batch with an unknown decision refuses before any grant."""
    tree = ast.parse((Path(__file__).resolve().parent / "relay-admin-call.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "OWNER_DECISIONS"
                                                for t in node.targets):
            return set(ast.literal_eval(node.value))
    raise SystemExit("relay-admin-call.py defines no OWNER_DECISIONS")


def _iso_ok(v) -> bool:
    """relay-admin-call.py iso_epoch's rule: the syntax, and a real calendar date and time."""
    if not isinstance(v, str) or re.fullmatch(ISO_TS, v) is None:
        return False
    try:
        datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _pins_match(before, pinned: dict) -> bool:
    """Every pin present in the report's `before`, of the same type and value (a missing last_seen is not null)."""
    return isinstance(before, dict) and all(k in before and type(before[k]) is type(v) and before[k] == v
                                            for k, v in pinned.items())


def _unique_keys(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise SystemExit("the list repeats a key in an object")
    return dict(pairs)


def load_batch(path: str, sha256: str) -> tuple[str | None, list[dict]]:
    """A reviewed delete-host list: {"ownerDecision": KEY|null, "items": [{"id", "name", "revision", "lastSeen"}]},
    pinned by its sha256 so the run is the list that was reviewed. Anything else refuses (SystemExit)."""
    raw = Path(path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != sha256.strip().lower():
        raise SystemExit(f"the list's sha256 is {digest}, not the reviewed {sha256}")
    doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    if not isinstance(doc, dict) or set(doc) != {"ownerDecision", "items"}:
        raise SystemExit("the list must be an object with exactly ownerDecision and items")
    decision, items = doc["ownerDecision"], doc["items"]
    if decision is not None and not (isinstance(decision, str) and decision in owner_decisions()):
        raise SystemExit("ownerDecision must be null or an OWNER_DECISIONS key of relay-admin-call.py")
    if not isinstance(items, list) or not items:
        raise SystemExit("items must be a non-empty list")
    seen: set[str] = set()
    for it in items:
        ok = (isinstance(it, dict) and set(it) == set(BATCH_ITEM_KEYS) and isinstance(it["id"], str)
              and re.fullmatch(UUID, it["id"]) is not None and it["id"] not in seen
              and isinstance(it["name"], str) and it["name"].strip() != ""
              and isinstance(it["revision"], int) and not isinstance(it["revision"], bool) and it["revision"] > 0
              and (it["lastSeen"] is None or _iso_ok(it["lastSeen"])))
        if not ok:
            raise SystemExit("every item needs exactly a unique lowercase UUID id, a name, a positive revision and "
                             "lastSeen (an ISO 8601 time with a zone, or null)")
        seen.add(it["id"])
    return decision, items


def batch_delete_hosts(list_path: str, sha256: str, out_path: str) -> int:
    """delete-host for each item of a reviewed list, one `call` (grant, one DELETE, read-back, revoke) per item, in
    order. Each item's outcome is appended to OUT (a new file) and synced before the next starts. It stops at the
    first item without the one expected answer (see `ok` below), returning its rc (or 2), and at a signal: 130,
    unless that rc is a 3.
    Outside a call (which handles its own) a signal is held until the current record is synced."""
    decision, items = load_batch(list_path, sha256)
    held = {"signals": 0}

    def on_signal(*_):
        held["signals"] += 1

    prev = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    for s in prev:
        signal.signal(s, on_signal)
    try:
        return _batch(decision, items, out_path, held)
    finally:
        for s, h in prev.items():
            signal.signal(s, h)


def _batch(decision: str | None, items: list[dict], out_path: str, held: dict) -> int:
    with open(out_path, "x", encoding="utf-8") as out:  # never appends to, or overwrites, an earlier record
        for n, it in enumerate(items, 1):
            if held["signals"]:  # a signal held since the last record: no further item starts
                print(f"relay-operator: batch STOPPED before {n}/{len(items)}: interrupted", file=sys.stderr)
                return 130
            args = ["delete-host", it["id"], "--expect-name", it["name"], "--expect-revision", str(it["revision"]),
                    "--expect-last-seen", "null" if it["lastSeen"] is None else it["lastSeen"]]
            if decision is not None:
                args += ["--owner-decision", decision]
            print(f"relay-operator: batch {n}/{len(items)}: {it['id']}", file=sys.stderr)
            buf = io.BytesIO()
            failure = None
            try:
                rc = call(args, sink=buf, pending=lambda: held["signals"] > 0,
                          on_deferred=lambda k: held.update(signals=held["signals"] + k))
            except BaseException as e:  # noqa: BLE001 - recorded below, then the batch stops
                rc, failure = None, e
            try:
                report = json.loads(buf.getvalue().decode("utf-8"))
            except ValueError:
                report = None
            rep = report if isinstance(report, dict) else {}
            before = rep.get("before") if isinstance(rep.get("before"), dict) else {}
            pinned = {"id": it["id"], "name": it["name"], "revision": it["revision"], "last_seen": it["lastSeen"]}
            # Go on only after the one expected answer: the reviewed host, a 200 {"ok": true} DELETE, and a read-back
            # with the host gone and every other host still listed. Anything else is a surprise.
            body = rep.get("body")
            ok = (failure is None and rc == 0 and _pins_match(rep.get("before"), pinned) and rep.get("status") == 200
                  and rep.get("deleteOk") is True and isinstance(body, dict) and body.get("ok") is True
                  and "error" not in rep and "readBackError" not in rep
                  and rep.get("deleted") is True and rep.get("otherHostsUnchanged") is True)
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            line = {"n": n, "id": it["id"], "name": it["name"], "at": stamp, "rc": rc, "ok": ok,
                    "ownerDecision": decision,
                    "before": {k: before.get(k) for k in (*pinned, "access_state", "revoked", "online")},
                    "exception": None if failure is None else type(failure).__name__, "deleteOk": rep.get("deleteOk"),
                    **{k: rep.get(k) for k in ("status", "body", "error", "deleted", "otherHostsUnchanged",
                                               "otherHosts", "readBackError", "recentHost")}}
            out.write(json.dumps(line) + "\n")
            out.flush()
            os.fsync(out.fileno())
            if not ok:
                print(f"relay-operator: batch STOPPED at {n}/{len(items)} ({it['id']}): rc {rc}, deleted "
                      f"{rep.get('deleted')!r}, otherHostsUnchanged {rep.get('otherHostsUnchanged')!r}",
                      file=sys.stderr)
                if rc != 3 and (isinstance(failure, (KeyboardInterrupt, _Interrupted)) or held["signals"]):
                    return 130
                return rc or 2
            if held["signals"]:
                print(f"relay-operator: batch STOPPED after {n}/{len(items)}: interrupted", file=sys.stderr)
                return 130
    print(f"relay-operator: batch done: {len(items)} host(s) deleted", file=sys.stderr)
    return 0


def _is_text(v) -> bool:
    """JSON can also hold half a character, which has no UTF-8."""
    try:
        return isinstance(v, str) and v.encode("utf-8") is not None
    except UnicodeEncodeError:
        return False


def _wrong_fields(doc, thread: str, message: str | None) -> str:
    """The fields in which DOC is not what relay-admin-call.py's `read_report` gives for the answer that was asked for; ""
    when there is none. What stands in them came from outside: it is not told, and neither is a name not known here."""
    doc = doc if isinstance(doc, dict) else {}

    def is_id(name, asked):
        v = doc.get(name)
        return isinstance(v, str) and re.fullmatch(UUID, v) is not None and asked in (None, v)

    version, sent = doc.get("version"), doc.get("sentAt")
    right = {"version": type(version) is int and version == 1, "kind": doc.get("kind") == "relay-task-report",
             "threadId": is_id("threadId", thread), "messageId": is_id("messageId", message),
             "sentAt": type(sent) is int and 0 < sent < 2**53,  # milliseconds
             **{name: _is_text(doc.get(name)) for name in ("scope", "summary", "report")}}
    return ", ".join([name for name, ok in right.items() if not ok] + (["one that is not known"] if set(doc) - set(right) else []))


def _is_there(path: str, held: int) -> bool:
    """Whether the file that is open as HELD is the one at PATH now. Only a clear yes counts; otherwise it says why not.
    While HELD is open, no other file gets its number."""
    try:
        ours, there = os.fstat(held), os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        why = "is not there any more"
    except OSError as e:
        why = f"could not be looked at ({type(e).__name__})"
    else:
        if ours.st_ino == 0:
            why = "is on a file system that does not tell its files apart"
        elif os.path.samestat(ours, there):
            return True
        else:
            why = "is another file by now"
    print(f"relay-operator: read-report: stopped: {path} {why}", file=sys.stderr)
    return False


def _empty(path: str, held: int) -> None:
    """Empties the file that is open as HELD, wherever it is by now. Nothing is removed: what is at PATH could be another
    file again by the time of the removal."""
    try:
        os.ftruncate(held, 0)
        said = f"an empty file stays at {path}, or where it was moved; the next try needs a new name"
    except OSError as e:
        said = f"the file at {path}, or where it was moved, MAY STILL HOLD THE REPORT ({type(e).__name__})"
    print(f"relay-operator: read-report: {said}", file=_SafeStream(sys.stderr))


def read_report(bus: str, thread: str, message: str | None, out_path: str) -> int:
    """One agent's answer with its report, into a new file that only this user can read (on Windows, whoever may read its
    directory). The text is on no terminal and in no log: stdout has the ids, the size and the SHA-256. After a failure the
    file is empty, and stays."""
    for v in (bus, thread, message):
        if v is not None and not re.fullmatch(UUID, v):
            raise SystemExit("relay-operator: BUS, THREAD and --message must be lowercase UUIDs")
    try:  # before anything is granted or opened
        held = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as e:
        raise SystemExit(f"relay-operator: --out must be a new file: {type(e).__name__}")
    done = False
    try:
        # It is written and closed through a second descriptor. The first one stays open until the receipt is out.
        with os.fdopen(os.dup(held), "wb") as out:
            if not _is_there(out_path, held):  # so nothing is granted where files cannot be told apart
                return 2
            buf = io.BytesIO()
            rc = call(["read-report", bus, thread, *(["--message", message] if message else [])], sink=buf, report=True)
            if rc != 0:  # also when the text was read: a revoke that is not confirmed comes first
                return rc
            try:
                doc = json.loads(buf.getvalue().decode("utf-8"))
            except ValueError:
                doc = None
            wrong = _wrong_fields(doc, thread, message)
            if wrong:
                print(f"relay-operator: read-report: wrong in the answer: {wrong}", file=sys.stderr)
                return 2
            if not _is_there(out_path, held):  # nothing is written into a file that was moved
                return 2
            out.write(json.dumps(doc).encode("ascii") + b"\n")  # what was checked, and nothing besides
            out.flush()
            os.fsync(out.fileno())
        if not _is_there(out_path, held):  # the receipt would name another file
            return 2
        raw = doc["report"].encode("utf-8")
        print(json.dumps({"threadId": doc["threadId"], "messageId": doc["messageId"], "reportBytes": len(raw),
                          "reportSha256": hashlib.sha256(raw).hexdigest(), "file": out_path}), flush=True)
        done = True  # only now: the file is closed and its receipt is out
        return 0
    finally:
        if not done:
            _empty(out_path, held)
        with contextlib.suppress(OSError):  # what was written is on the disk since the first close
            os.close(held)


# Relay's own limits for a task (v0.31.6: packages/contracts/fleet-messages.ts; server/conversations/attachments.ts).
BRIEF_BYTES, SCOPE_CHARS, TASK_MINUTES = 65536, 256, 7 * 24 * 60
# What Relay takes for a credential (v0.31.6: server/agent-sessions/redact-context.ts). It refuses a task that has one and does
# not say where. Each has what it is, its pattern, and what stays of it before the word `[redacted]`.
CREDENTIALS = (
    ("a key of Relay", r"(?a:\b)(?:rwm1\.|rmt_)[a-f0-9-]{36}\.[a-f0-9-]{36}\.[A-Za-z0-9_-]+", ""),
    ("a key of Relay", r"(?a:\b)(?:ra[kp]|rvl)_[A-Za-z0-9_.-]{20,}", ""),
    ("a key", r"(?a:\b)(?:lrk_|sk-|sk_)[A-Za-z0-9_-]+", ""),
    ("a private key", r"-----BEGIN [^-]*PRIVATE KEY-----", ""),
    ("a login", r"(?i)(?a:\b)Bearer\s+[^\s\"']+", "Bearer "),
    ("a name with its value", r"(?i)(?a:\b)((?:api[_-]?key|token|password|secret)\s*[:=]\s*)(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s,;]+)", r"\1"),
)
SITES = "kubernetes/components/relay-vm-site-approvals/approvals.json"


def installation_of(public_key: str) -> str:
    """The id that Relay gives a site, from its public key alone (packages/infrastructure-protocol/cluster-pairing.ts,
    `clusterInstallationId`)."""
    return str(uuid.UUID(bytes=hashlib.sha256(b"relay.cluster/v1/installation-id\0" + public_key.encode("ascii")).digest()[:16], version=4))


def approved_site() -> dict:
    """The one VM site that the owner approved: what main has now, and not what lies in this checkout. An entry of that file is
    the owner's approval (docs/runbooks/relay-agent-automation.md)."""
    main = "refs/remotes/gitea/main"
    if b"gitea" not in run(["git", "-C", str(REPO), "remote"]).split():
        raise ValueError("this clone has no remote named gitea, the name of the forge for these tools; a clone made from the forge calls it "
                         "origin. Once: git remote add gitea, with the address that `git remote get-url origin` prints")
    run(["git", "-C", str(REPO), "fetch", "-q", "gitea", f"+refs/heads/main:{main}"])
    doc = json.loads(run(["git", "-C", str(REPO), "show", f"{main}:{SITES}"]))
    rows = doc.get("approvals") if isinstance(doc, dict) else None
    row = rows[0] if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) else {}
    name, key = row.get("name"), row.get("publicKey")
    if not (isinstance(name, str) and name and isinstance(key, str) and re.fullmatch("[A-Za-z0-9_-]{43}", key)):
        raise ValueError(f"{SITES} on main does not have exactly one approved site")
    return {"id": installation_of(key), "name": name}


def credentials_in(text: str) -> list[str]:
    """Where Relay would take something for a credential: the line and what it is, never the words."""
    return [f"line {text.count(chr(10), 0, m.start()) + 1}: {what}" for what, pattern, stays in CREDENTIALS
            for m in re.finditer(pattern, text) if m.expand(stays + "[redacted]") != m[0]]


def _task(a) -> tuple[dict, dict]:
    """(what the record has of this task, its texts), or ValueError. Everything that Relay would refuse is found here, before
    anything is granted or opened."""
    raw = Path(a.brief_file).read_bytes()
    try:
        brief = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(f"the file is no UTF-8 at byte {e.start}") from None
    sha = hashlib.sha256(raw).hexdigest()
    message = f"{a.scope}\n\nThe task is the attached brief: {len(raw)} bytes, sha256 {sha}."
    wrong = [f"{option} must be a lowercase UUID" for option, v in (
        ("AGENT_ID", a.agent), ("--operation-id", a.operation_id), ("--answer-to", a.answer_to))
        if v is not None and not re.fullmatch(UUID, v)]
    if not brief.strip() or "\0" in brief or len(raw) > BRIEF_BYTES:
        wrong.append(f"the file must have text without a NUL, and at most {BRIEF_BYTES} bytes: it has {len(raw)}")
    if not (a.scope.strip() == a.scope != "" and a.scope.isprintable() and len(a.scope.encode("utf-16-le")) <= 2 * SCOPE_CHARS):
        wrong.append(f"--scope must be one line of 1 to {SCOPE_CHARS} characters, without a space at its ends")
    if not 1 <= a.minutes <= TASK_MINUTES:
        wrong.append(f"--minutes must be 1 to {TASK_MINUTES}")
    # The scope with what follows it in the message: there Relay would change the text, and not say so.
    wrong += [f"Relay refuses the {where}, {at}" for where, text in (("file", brief), ("scope", message)) for at in credentials_in(text)]
    if wrong:
        raise ValueError("; ".join(wrong))
    return ({"operationId": a.operation_id, "agentId": a.agent, "agentName": a.name, "briefSha256": sha, "briefBytes": len(raw),
             "scopeSha256": hashlib.sha256(a.scope.encode("utf-8")).hexdigest(), "minutes": a.minutes, "answerTo": a.answer_to},
            {"brief": brief, "scope": a.scope, "message": message})


def _tries(path: str, operation: str) -> list[dict]:
    """What the record has of this operation id. A record that takes no line any more can still say what is open."""
    try:
        lines = Path(path).read_bytes().decode("utf-8", "replace").splitlines()
    except FileNotFoundError:
        lines = []
    tries = []
    for n, line in enumerate(lines, 1):
        try:
            row = json.loads(line)
        except ValueError:  # such as the rest of a line after a crash. Relay holds the operation id to one task as well
            print(f"relay-operator: send-task: line {n} of {path} cannot be read, and is left out", file=_SafeStream(sys.stderr))
            continue
        if not isinstance(row, dict) or "try" not in row:
            raise ValueError(f"{path} is not a record of this version: line {n} has no `try`")
        if row.get("operationId") == operation:
            tries.append(row)
    return tries


def _receipt(tries: list[dict], task: dict) -> dict | None:
    """The line of the try that sent this task, if there is one. An operation id stands for one task for good: ValueError when
    the record has it for another one."""
    other = sorted({k for row in tries for k in task if row.get(k) != task[k]})
    if other:
        raise ValueError(f"this operation id belongs to a task with another {', '.join(other)}, since {tries[0].get('at')}")
    return next((row for row in tries if row.get("what") == "sent"), None)


def _noted(path: str, line: dict) -> None:
    with open(path, "a+b") as file:
        if file.seek(0, os.SEEK_END):
            file.seek(-1, os.SEEK_END)
        torn = file.read(1) not in (b"", b"\n")  # a crash left a line without its end
        file.write(b"\n" * torn + json.dumps(line).encode("ascii") + b"\n")
        file.flush()
        os.fsync(file.fileno())


def _name_kept(path: str) -> None:
    """Syncs the folder of the file: only that keeps the name of a new one over a loss of power, and without its name the lines in it
    are lost too. Not on Windows, where a folder cannot be opened for it."""
    if os.name == "nt":
        return
    folder = os.open(os.path.dirname(os.path.realpath(path)), os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def _utc(seconds: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))  # None is now


def _told(raw: bytes) -> dict:
    """What relay-admin-call.py said of the task. Anything else than one of its answers says nothing, but that its text is not
    confirmed closed counts with every outcome."""
    try:
        told = json.loads(raw)
    except ValueError:
        return {}
    ids = ("busId", "threadId", "messageId")
    if not isinstance(told, dict):
        return {}
    if told.get("outcome") not in ("sent", "not sent") or (
            told["outcome"] == "sent" and not all(re.fullmatch(UUID, str(told.get(k))) for k in ids)):
        return {"notClosed": True} if told.get("notClosed") is True else {}
    return told


def _last(line: dict | None, *said: str) -> None:
    """The last words: what is said on stderr, and the line on stdout. Either may be closed by now, and the exit code stands all
    the same."""
    for stream, words in ((sys.stderr, "".join(f"relay-operator: send-task: {one}\n" for one in said)),
                          (sys.stdout, "" if line is None else json.dumps(line) + "\n")):
        with contextlib.suppress(OSError, ValueError):
            stream.write(words)
        _let_go(stream)


def _null_where_closed() -> None:
    """For the two commands that have what they make in a file. Started with a closed stdout or stderr, Python has None there: a
    write to it is an error that would hide the exit code, and `print` takes stdout when stderr is None. Not for `call`, whose
    stdout can be the only copy of something."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8", errors="backslashreplace"))


def _locked(fd: int) -> bool:
    """Locks the file that is open as FD for this process. False: another one has the lock. The system frees it when its process
    ends, however that comes."""
    if os.name == "nt":
        import msvcrt
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except PermissionError:  # what it says of a byte that is locked
            return False
    else:
        import fcntl
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def _one_name(path: str) -> None:
    """The lock follows a symbolic link, and not a second name of the same file (a hard link): each would have a lock of its own.
    Windows counts the names of a file as well. ValueError when there are more than one."""
    with contextlib.suppress(FileNotFoundError):  # a new record, which gets its one name when its first line is written
        names = os.stat(path).st_nlink
        if names > 1:
            raise ValueError(f"{path} is a file with {names} names (hard links), and a lock for each of them would not keep two calls apart: "
                             "leave it one name")


def _not_known(a, revoked: bool) -> str:
    """What comes next when it is not known whether the task was sent. A person looks, unless they have asked for --ask-relay. They
    look after the revoke: a POST that the hub has taken holds the row of its login until the message is stored, and the revoke, which
    deletes that row, waits for it. So nothing arrives after that. Before it a message still can, beside one with a new id."""
    if a.ask_relay:
        return ("NOT KNOWN whether the task was sent. Put right what stands above, if anything does. Then the first command again, unchanged, "
                f"with the SAME --operation-id {a.operation_id} and --ask-relay. It cannot send the task twice")
    return ("NOT KNOWN whether the task was sent. " + ("Look" if revoked else "First `relay-operator.py status`: it must say `0 memberships, "
            "0 sessions`. Then look") + " for it in the agent's conversation in Relay. It is there: it was sent, and nothing more is to do. "
            "It is not there: the same file again, with a NEW --operation-id")


def send_task(a) -> int:
    """One task from a file to the only agent of the VM site that the owner approved. An operation id whose last try has no known end
    sends and asks nothing any more: the code is 6, and a person looks in Relay. Only --ask-relay lets the program ask Relay for that
    try (`_has_it` in relay-admin-call.py), which rests on an order of Relay's checks that is proven for one release at a time
    (docs/runbooks/relay.md, "Giving an agent a task"). One call at a time for each record: before its first look at the record and
    until its last words it holds the lock of RECORD.lock, an empty file that stays. Exit codes:
    0 sent, now or by an earlier try; 2 refused, nothing was sent by this try, and no earlier one is without a known end, or the
    record was not read, which the words say then; 6 it is not known whether the task was sent, or it was sent and that line
    is not confirmed in the record; 8 the message text was not confirmed closed; 3, before every other, the membership is not
    confirmed gone; 4 sent, and what came after the receipt is not confirmed: the end of the tool's session at Relay, which the
    revoke ends as well. Any other is that of `call`: 5 sent, and the login at Keycloak was not ended; with 7 the Lease was not
    free at the start and this try sent nothing, or only its release failed. 7 also means that another call has the record, and
    then there is no line on stdout. With 3, 7 and 8 that line has the outcome. With every code it has `keycloakLogin` when that
    login was not ended."""
    fd, before = None, {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        if os.path.exists(a.record) and os.path.exists(a.brief_file) and os.path.samefile(a.record, a.brief_file):
            raise ValueError("--record is the file of the task itself")
        fd = os.open(os.path.realpath(a.record) + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        if not _locked(fd):
            _last(None, "another send-task uses this record: nothing is granted and nothing is sent by this one. Once that one has ended: "
                  f"the same command again, with the SAME --operation-id {a.operation_id}")
            return 7
        _one_name(a.record)
        tries = _tries(a.record, a.operation_id)
    except (OSError, ValueError) as e:
        _last(None, f"refused, this try sent nothing: {e}",
              "the record was not read, so this says nothing of an earlier try: put that right, and keep the operation id")
        return 2
    else:
        return _send_task(a, tries)
    finally:
        try:
            if fd is not None:
                with contextlib.suppress(OSError):  # the outcome is told by now, and an error here must not replace it
                    os.close(fd)
        finally:
            for s, h in before.items():  # `_send_task` has its own from `call` on
                signal.signal(s, h)


def _send_task(a, tries: list[dict]) -> int:
    """As one `call`. The record gets a line `begun` before anything is granted, `asked` before the container starts, and the
    outcome: ids, sums and times, no text. stdout has the last line that is known. From `call` on a signal waits until that is out."""
    went = [row for row in tries if row.get("what") != "begun"]  # `begun` asked Relay for nothing
    open_try = None  # a try without a known end
    if went and went[-1].get("what") not in ("sent", "not sent"):
        open_try = {k: v for k, v in went[-1].items() if k != "keycloakLogin"}  # which is of that try alone
    begun = asked = False
    this = secrets.token_hex(4)  # in each line of this try

    def unconfirmed(e: OSError) -> str:
        return f"the line of the outcome could not be confirmed on the disk, in {a.record} ({type(e).__name__}), and may be missing there: " \
               "keep the printed one"

    def still_open(*said: str) -> int:
        """This try sent nothing, and the one before it has no known end. A 3, or no outcome at all, leaves open what it had granted."""
        _last({**open_try, "at": _utc(), "what": "unknown", "thisTry": "not sent", "exit": 6}, *said,
              _not_known(a, open_try.get("what") == "unknown" and open_try.get("exit") != 3))
        return 6

    try:
        task, texts = _task(a)
        print(f"relay-operator: send-task: to {a.name} ({a.agent}), {a.minutes} minutes, operation id {a.operation_id}\n"
              f"relay-operator: send-task: file {a.brief_file}: {task['briefBytes']} bytes, sha256 {task['briefSha256']}\n"
              f"relay-operator: send-task: scope: {a.scope}", file=_SafeStream(sys.stderr))
        receipt = _receipt(tries, task)
        if receipt is not None:
            rc, said = 0, [f"sent already, and nothing is sent now. This is the receipt; its line gives that try the exit code {receipt.get('exit')}"]
            try:
                with open(a.record, "ab") as file:  # the try that wrote the line may not have got this far
                    os.fsync(file.fileno())
            except OSError as e:
                rc = 6
                said.append(unconfirmed(e))
            _last(receipt, *said)
            return rc
        if open_try is not None and not a.ask_relay:
            return still_open("nothing is asked and nothing is sent now: the last try with this operation id has no known end")
        with open(a.record, "ab"):  # so nothing is granted where no line can be written
            pass
        site = approved_site()
    except (SystemExit, OSError, ValueError) as e:
        refused = f"refused, this try sent nothing: {e}"
        if open_try is None:
            _last(None, refused)
            return 2
        return still_open(refused)

    def line(what, **more):
        until = deadline or (open_try or {}).get("deadline")  # in milliseconds, as Relay has it
        return {"at": _utc(), "what": what, "try": this, **task, "deadline": until, "deadlineAt": until and _utc(until / 1000), **more}

    def ready() -> None:  # the Lease is taken, and nothing is granted yet
        nonlocal begun
        try:
            _noted(a.record, line("begun"))
            begun = True
            _name_kept(a.record)
        except OSError as e:
            raise SystemExit(f"{a.record} takes no line that is sure to stay ({type(e).__name__}), so nothing is granted") from None

    def behind() -> bytes:  # the container starts next
        nonlocal asked, deadline
        # What an open try told Relay, if there is one: Relay compares it. When it has passed and Relay has no message of that try,
        # relay-admin-call.py says so, which ends it. The next one sets a new deadline.
        deadline = (open_try or {}).get("deadline") or int(time.time() * 1000) + a.minutes * 60_000
        _noted(a.record, line("asked"))
        asked = True
        return json.dumps({**task, "deadline": deadline, **texts, "site": site, "again": open_try is not None}).encode("ascii") + b"\n"

    deadline, buf, standing, login, held = None, io.BytesIO(), [], [], []
    for s in (signal.SIGTERM, signal.SIGINT):  # `call` has its own, and gives these back: none comes between it and the last words
        signal.signal(s, lambda *_: held.append(True))
    rc = call(["send-task"], sink=buf, pending=lambda: bool(held), ready=ready, behind=behind, on_standing=lambda: standing.append(True),
              on_login=lambda: login.append(True))
    if standing:
        rc = 3  # not the 7 of `call`, which also stands for a try without any membership
    told = _told(buf.getvalue()) if asked else {"outcome": "not sent"}
    what = this_try = told.pop("outcome", "unknown")
    unused, not_closed = told.pop("unused", False), told.pop("notClosed", False)
    if what == "not sent" and open_try is not None and unused is not True:
        what = "unknown"  # this try sent nothing, which says nothing of the earlier one
    if what == "unknown":
        told["thisTry"] = this_try
    if login:
        told["keycloakLogin"] = "not ended"  # the 2, the 4 and the 6 below hide the 5 that says so
    if rc not in (3, 7, 8):
        if not_closed:
            rc = 8  # the container told it, and did not get as far as its own 8
        elif what != "sent":
            rc = 2 if what == "not sent" else 6
        elif rc not in (0, 5):
            rc = 4  # the receipt is out before the logout, so whatever ended the container after it left only that open
    done, said = line(what, **told, exit=rc), []
    try:
        if begun:
            _noted(a.record, done)
    except OSError as e:
        said.append(unconfirmed(e))
        rc = done["exit"] = rc or 6
    if what == "unknown":
        said.append(_not_known(a, rc != 3))
    _last(done, *said)
    if held:
        _last(None, f"{len(held)} signal(s) waited until the outcome was told. The exit code is that of the outcome")
    return rc


def session(a) -> int:
    ros, o = ops()
    subprocess.run(["git", "-C", str(REPO), "fetch", "-q", "gitea", "main"], timeout=60, check=False)
    return ros.run_session(o, a.manifest_ref, a.bundle, a.runner_minutes, a.evidence_dir, a.predecessor_report,
                           a.finalization_inputs, a.finalization_plan, a.finalization_plan_sha256)


def observer_probe() -> int:
    """Read-only: the phase A observer's sources against the live estate, with per-call latency. No Relay session, no
    Lease, no holder start (plans/2026-11-27-relay-phase-a-observer-plan.md, Verification 3)."""
    _session_module()
    import relay_phase_a_host as H  # noqa: E402
    report = H.probe(REPO)
    print(json.dumps(report, indent=1, sort_keys=True))
    return 0 if report["ok"] else 1


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("provision"); pr.add_argument("--rotate", action="store_true")
    ca = sub.add_parser("call"); ca.add_argument("op", nargs=argparse.REMAINDER)
    sub.add_parser("revoke"); sub.add_parser("status")
    se = sub.add_parser("session")
    se.add_argument("--manifest-ref", required=True, help="FULL_COMMIT:path of the reviewed bundle manifest")
    se.add_argument("--bundle", required=True)
    se.add_argument("--runner-minutes", type=int, required=True)
    se.add_argument("--evidence-dir", required=True)
    se.add_argument("--predecessor-report", help="the preserved original phase A report (observer manifests only)")
    se.add_argument("--finalization-inputs", help="private fixed report/decision/manifest directory (cleanup purpose only)")
    se.add_argument("--finalization-plan", help="independently retained authorized cleanup plan")
    se.add_argument("--finalization-plan-sha256", help="expected plan hash from the operator's retained ledger")
    sub.add_parser("observer-probe")
    bd = sub.add_parser("batch-delete-hosts")
    bd.add_argument("--list", required=True, help="the reviewed list (JSON, see load_batch)")
    bd.add_argument("--list-sha256", required=True, help="the reviewed list's sha256")
    bd.add_argument("--out", required=True, help="a NEW file for one JSON line per item")
    rr = sub.add_parser("read-report")
    rr.add_argument("bus"); rr.add_argument("thread")
    rr.add_argument("--message", help="the answer, when the thread has more than one")
    rr.add_argument("--out", required=True, help="a NEW file for the answer and its report")
    st = sub.add_parser("send-task")
    st.add_argument("agent", help="the agent's id, as `call list-fleets` prints it")
    st.add_argument("--name", required=True, help="the agent's name, exactly")
    st.add_argument("--brief-file", required=True, help=f"the whole task: a UTF-8 file of at most {BRIEF_BYTES} bytes. Read it before")
    st.add_argument("--scope", required=True, help=f"the task in one line, at most {SCOPE_CHARS} characters. It is printed")
    st.add_argument("--minutes", required=True, type=int, help=f"the time for the task, 1 to {TASK_MINUTES}: Relay takes a "
                    "deadline in the future, and at most seven days away")
    st.add_argument("--operation-id", required=True, help="a new lowercase UUID for each task")
    st.add_argument("--ask-relay", action="store_true", help="when the last try with this operation id has no known end: ask Relay whether "
                    "it has the task, and send it if not. Only for a release of Relay that the runbook names")
    st.add_argument("--answer-to", help="the id of the agent's answer, for a follow-up in the same conversation")
    st.add_argument("--record", required=True, help="the file that gets the lines of each send: ids, sums and times, no text")
    a = p.parse_args()
    if a.cmd == "provision":
        provision(a.rotate)
        return 0
    if a.cmd == "session":
        return session(a)
    if a.cmd == "observer-probe":
        return observer_probe()
    if a.cmd == "batch-delete-hosts":
        return batch_delete_hosts(a.list, a.list_sha256, a.out)
    if a.cmd == "call":
        if not a.op:
            p.error("call needs an OP")
        # A word before anything is granted, and not what holds: relay-admin-call.py refuses them without `report` or `behind`
        # of `call`. Behind an option the word is that option's value, as in `list-hosts --match read-report`; else the operation.
        own = {"read-report": "writes the text into a file and not to the terminal", "send-task": "checks the task and keeps the record"}
        for before, w in zip(["", *a.op], a.op):
            if w in own and not re.fullmatch("--[a-z][a-z-]*", before):
                p.error(f"{w} has its own command, which {own[w]}")
        return call(a.op)
    if a.cmd == "read-report":
        _null_where_closed()
        return read_report(a.bus, a.thread, a.message, a.out)
    if a.cmd == "send-task":
        _null_where_closed()
        return send_task(a)
    subject = creds()["subject"]
    if a.cmd == "revoke":
        rc = cleanup(subject, subject.rsplit("|", 1)[1], 0)
        print(counts(subject))
        return rc
    uid = subject.rsplit("|", 1)[1]
    u = _json_tail(kc("get", f"users/{uid}", "-r", REALM, "--fields", "id,username,emailVerified,enabled,requiredActions"))
    print(json.dumps({"relay": counts(subject), "keycloakUser": u}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
