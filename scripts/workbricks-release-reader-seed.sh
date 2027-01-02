#!/usr/bin/env bash
# workbricks-release-reader-seed.sh [--execute | --dry-run] [--no-wait] | --recover-lock - ADR 0051 C6: the Workbricks
# image signer's forge token, into OpenBao without an OpenBao login. After any failure, run it again.
#
# Run by the operator (cluster-admin kubectl, context admin@ai) from a clean worktree of current main, at its root:
#   scripts/workbricks-release-reader-seed.sh                 # dry run: read-only checks, nothing is written
#   scripts/workbricks-release-reader-seed.sh --execute
#   scripts/workbricks-release-reader-seed.sh --recover-lock  # frees a lock a run left, once nothing of that run is left
# docs/runbooks/workbricks-cell.md, "The seed and the store", has the procedure around it.
#
# Every run ROTATES the token, new one first: it mints a new read token, has it stored and synced to the signer's
# Secret, and only then deletes the tokens made before it (a lower id: Gitea's token ids only grow). The signer's
# token keeps working at every point. A run cut short leaves at most its new read token and its helper token; the next
# complete run deletes both. A token made after a run's own (a later run's, or one made since) is never deleted by it.
#
# It REFUSES, before anything is written, unless: the checkout has no local changes; the live signature refusal is
# proven at its commit (live_gate.py --require-pass, ADR 0051: the mint waits for it; it passes only at the revision
# Flux applied); the forge's TLS listener (Service gitea/gitea-tls) has a ready address; the store is in place
# (CronJob openbao/workbricks-release-forge-store, not suspended, its Role and RoleBinding, and the provision Job
# succeeded with the live script); the Gitea container has the helper's tools and a clock within 10 s of this
# workstation's; this shell has /proc (the lock names its holder by host, pid and process start); the lock is FREE
# and its record whole (none, the reader's id alone, or all four fields); and the reader, in the Gitea CLI's user
# list, is absent with no record (the run creates it), or is the recorded account (the id, which Gitea never reuses)
# with the reader's email, active, not an admin, no 2FA, type User. An account that is there while the record names
# none is refused: the script records only an account it created itself.
# A lock that is held is never taken over, expired or not. --recover-lock frees it (the record kept), and only when:
# it runs on the run's host; the run's process is gone (pid and process start; one whose start cannot be read
# refuses); no process on this host names the run (its grant, or the timeout and kubectl of an exec); its last
# renewal is older than 600 s, a fixed bound longer than a renewal and the call after it (FENCE below); and no process
# in any Gitea pod names the run. These check what the run left; they do not prove that nothing of it remains (an exec
# the kubelet starts late is not listed yet). The helper's deadline, its id fence and the generation make such a late
# call harmless.
#
# With --execute, in this order, stopping at the first step that fails:
#   1. takes the lock, Lease workbricks-release/workbricks-release-forge-seed-lock: created, or replaced by its
#      resourceVersion when released. It renews the lock (replace by its resourceVersion) before every change below
#      and on every poll of the wait, and stops as soon as a renewal fails. The lock also carries the record
#      (annotations): the reader's id and created time, the name and id of the signer's token, and the GENERATION,
#      which every take counts up by one. The generation orders the runs whatever their clocks: the seed carries it,
#      and the store never writes a seed over a token of the same or a later generation;
#   2. creates the Gitea user workbricks-release-reader, restricted, when it is absent and the record names no account
#      (its random password is discarded unread); a create that does not answer 0 is not recorded. It checks the
#      user's row in the CLI's list again (the fields above), so a mismatch stops the run before any token exists, and
#      the first run records the id. It NEVER deletes the user;
#   3. gives the reader `read` on cchifor/workbricks (scripts/owner-ops/workbricks-release-reader.ops via
#      gitea-owner-op.sh, under a shell whose command line names the run; the PUT is the same for a new and an existing
#      collaborator);
#   4. mints the new read token (scope read:repository only) with the Gitea CLI in the pod, into a shell variable, and
#      checks the user's row once more: the grant and the mint name the user, so an account replaced meanwhile (another
#      id) stops the run before the seed. Gitea 28.4.0's tokens have no expiry, in its CLI or its API;
#   5. creates or replaces Secret workbricks-release/workbricks-release-forge-seed with it (server-side apply),
#      labelled out of Velero backups, with the token's NAME and the run's generation in annotations;
#   6. waits (unless --no-wait; up to 30 minutes in all) for: the store to take the seed (it writes the token with
#      check-and-set on the document's version, and deletes a seed only once OpenBao holds its sha256); then
#      ExternalSecret workbricks-release/workbricks-release-forge (refreshed every 5 minutes) to sync it: the sha256
#      of the base64 value in Secret workbricks-release/workbricks-release-forge equals the new token's (neither is
#      printed); then no signer pod to be Pending, Running or Unknown (one started earlier may hold the previous
#      token);
#   7. the last step: the HELPER below, in ONE exec in the Gitea container. It mints a helper token of the reader's
#      own (write:user, in that process's memory only) and checks the account: GET /user (the login, is_admin false,
#      restricted true, the reader's email, source_id 0, the recorded id, and the recorded created time once there is
#      one) and GET /user/keys (none); a mismatch deletes no token. Then the inventory, read whole: when a token newer
#      than the new one is listed (but the helper), it deletes none. Otherwise each older token is logged (the recorded
#      predecessor, a helper token an interrupted run left, or a token the record does not name) and deleted, and the
#      tokens must then be exactly the new one and the helper. The helper deletes itself and proves 401;
#   8. records the created time (the first time), the new token's name and its id on the lock, and releases it.
#
# An exec (the mint or the helper) that does not answer as ended (0, or one of the helper's own exits) may still run
# in the pod: the release then waits until no process of the run is in the pod, and otherwise keeps the lock. A write
# that does not answer 0 may still land: the release waits out its bound.
# Prints names, ids, steps and exit codes only: never a token, a part of one, or its length, and never a tool's own
# error text, but for the grant: gitea-owner-op.sh prints its own lines (its calls and their codes, the owner's token
# names, a failed call's status and the start of its body with its token cut out, and the delete to run if its token's
# deletion is not confirmed; it never holds the read token). The read token is a shell variable that is never
# exported. It reaches base64 and kubectl on their stdin only, and its shape is tested with `case`, so BASH_REMATCH
# never holds it.
# Exit: 0 rotated (seeded, with --no-wait; freed, with --recover-lock); 2 refused, nothing written; 3 a step failed:
# run it again; 4 the lock is kept (a process of this run may still run in the Gitea pod, or the release failed):
# --recover-lock once it has ended; 6 not stored, not synced, or a signer pod still running, within the wait: run it
# again later (the signer's token works meanwhile).
set -uo pipefail
set +x # never trace: a traced assignment would print the token
set +a
unset T B64 BSUM SEED_JSON OUT HELPER # none of these is ever exported, even when the caller's environment has the name
KCTX=admin@ai
U=workbricks-release-reader
EMAIL=workbricks-release-reader@noreply.git.chifor.me
REPO=cchifor/workbricks
NS=workbricks-release
SEED=workbricks-release-forge-seed
ES=workbricks-release-forge
SIGNER=workbricks-image-signer
LOCK=workbricks-release-forge-seed-lock
LOCK_TTL=3600
STORE_NS=openbao
STORE=workbricks-release-forge-store
PROVISION=openbao-workbricks-c1-provision
PROVISION_CM=openbao-workbricks-c1-provision-script
PRESET=scripts/owner-ops/workbricks-release-reader.ops
GATE=kubernetes/apps/infrastructure/workbricks-c1-images/live_gate.py
PASS=unsigned-digest,statefulset-unsigned,daemonset-unsigned
WAIT=${SEED_WAIT_SECONDS:-1800}
POLL=${SEED_POLL_SECONDS:-20}
KUBE_TIMEOUT=${SEED_KUBECTL_TIMEOUT:-60}
KUBE_MAX=120 # SEED_KUBECTL_TIMEOUT's cap: FENCE below counts on it
QUIET_WAIT=${SEED_QUIET_SECONDS:-120} # after an exec was cut short: how long to wait for its process in the pod to end
HELPER_TIMEOUT=240 # the exec's bound (see the helper's deadline)
HELPER_STEPS=150   # the helper starts no step later than this after the exec began
SKEW_MAX=10        # seconds between this workstation's clock and the Gitea pod's, at most
# --recover-lock frees a lock only when its last renewal is older than FENCE, whatever this shell's settings. A
# renewal's time is set before its request, which may take up to KUBE_MAX, and the next call starts only after it
# answers. So FENCE is longer than a renewal and the call after it: a write (KUBE_MAX, then the API server's own 60 s
# for a request it already has: 2 x 120 + 60 = 300 s), or the helper (KUBE_MAX, then 150 s to its last step, about
# 60 more, and the clock skew: about 340 s). The mint's CLI is bounded in the pod (20 s) once it starts.
FENCE=600
EPOCH=1970-01-01T00:00:00.000000Z

# The helper, the last step: POSIX sh, run in the Gitea container as its user
# (`sh -s -- USER HELPER_NAME READ_NAME EMAIL DEADLINE RECORDED_ID RECORDED_CREATED PREDECESSOR`, "-" for none), against
# Gitea's own API on localhost:3000. Gitea serves its token endpoints under Basic auth only, so the helper token goes
# as the Basic username (measured on 28.4.0: a token header answers 401 there). J, then A (its Basic value), live only
# in this shell (unset first, so never exported); they reach base64 and curl on stdin, never an argument, a file or
# the environment, and curl reads no .curlrc and uses no proxy. It checks the account (the recorded id, and the
# recorded created time once there is one), then reads the token list whole (page by page). Gitea's token ids only
# grow, so it deletes only the tokens with an id lower than READ_NAME's: those made before it. One with a higher id
# (but itself) was made after READ_NAME, by a later run or since: then it deletes no token at all. It checks that
# READ_NAME and itself are all that is left, and deletes itself. It prints `helper: ...` lines (ids, HTTP codes, and
# only the token names of this script's form), then, only after its own 401, `account: ID CREATED` and
# `kept: ID READ_NAME`. It holds no read token and prints none. Its body is one function called on the last line, so
# a script that arrives cut short runs nothing.
# It bounds itself by the workstation's clock: it starts no step after DEADLINE (the exec's start + 150 s), and every
# call ends within 20 s, so it has finished by the exec's start + about 210 s however late the exec began; the dry run
# refuses a clock skew over 10 s.
# Exit: 0 done; 10 the helper's mint; 11 GET /user or the key list; 12 the account is not the recorded one (a flag,
# the id, the created time) or has an SSH key: no token deleted; 13 the token list; 14 a delete; 15 a token newer than
# READ_NAME is listed: no token deleted; 16 the tokens are not exactly the two; 17 its own delete; 18 it still
# answers; 19 out of time, or no deadline.
HELPER=$(cat <<'POD'
set -u
set +a
unset J A r rb # never exported, whatever the container's environment holds: a child's environment can be read
main() {
U=$1 JN=$2 NN=$3 EMAIL=$4 DL=$5 RID=$6 RCR=$7 PRED=$8
API=http://localhost:3000/api/v1
say() { printf 'helper: %s\n' "$*"; }
A=""
case $DL in ""|*[!0-9]*) say "no deadline"; exit 19 ;; esac
due() { [ "$(date +%s)" -lt "$DL" ] || { say "out of time before $1"; [ -z "$A" ] || selfdel; exit 19; }; }
# curl -q reads no .curlrc, and --noproxy '*' goes to localhost whatever a proxy variable says
call() { printf 'Authorization: Basic %s\n' "$A" | curl -q -s --noproxy '*' --max-time 20 -X "$1" -H @- -w '\n%{http_code}' "$API$2" 2>/dev/null || printf '\n000'; }
code() { printf '%s\n' "$1" | tail -n 1; }
body() { printf '%s\n' "$1" | sed '$d'; }
selfdel() {
  r=$(call DELETE "/users/$U/tokens/$JN")
  [ "$(code "$r")" = 204 ] || { say "deleting $JN answered $(code "$r")"; return 17; }
  r=$(call GET /user)
  [ "$(code "$r")" = 401 ] || { say "$JN still answers $(code "$r") after its delete"; return 18; }
  say "$JN deleted, and it answers 401"
}
# rows LISTING: "ID|NAME" per token; fails unless every id in the listing was read
rows() {
  rb=$(body "$1")
  rn=$(printf '%s' "$rb" | grep -o '"id":' | grep -c .)
  ro=$(printf '%s' "$rb" | tr '{' '\n' | sed -n 's/^"id":\([0-9][0-9]*\),"name":"\([^"]*\)".*/\1|\2/p')
  [ "$rn" -eq "$(printf '%s\n' "$ro" | grep -c .)" ] || return 1
  printf '%s\n' "$ro"
}
names() { printf '%s\n' "$1" | awk 'NF { print substr($0, index($0, "|") + 1) }'; }
# listall: every token of U, one "ID|NAME" line each, into LIST, page by page; fails unless every page was read whole.
# At most 20 pages of 50: a list ends at a page that is not full, so it holds fewer than 1,000 tokens.
listall() {
  LIST=""; p=1
  while :; do
    [ "$p" -le 20 ] || return 1
    due "a token list"
    r=$(call GET "/users/$U/tokens?page=$p&limit=50")
    [ "$(code "$r")" = 200 ] || { r=""; return 1; }
    pg=$(rows "$r") || { r=""; return 1; }
    r=""
    LIST=$(printf '%s\n%s\n' "$LIST" "$pg" | grep .)
    [ "$(printf '%s\n' "$pg" | grep -c .)" -ge 50 ] || return 0
    p=$((p + 1))
  done
}
idof() { printf '%s\n' "$LIST" | awk -v k="$1" 'NF && substr($0, index($0, "|") + 1) == k { print substr($0, 1, index($0, "|") - 1) }'; }
nameof() { printf '%s\n' "$LIST" | awk -v i="$1" 'substr($0, 1, index($0, "|") - 1) == i { print substr($0, index($0, "|") + 1); exit }'; }
# shown NAME: the name when it has the form of this script's tokens; any other name is not printed
shown() {
  case $1 in
    wbr[rh]-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]) printf '%s' "$1" ;;
    *) printf 'another name' ;;
  esac
}
due "the helper's mint"
J=$(timeout 20 gitea admin user generate-access-token --username "$U" --token-name "$JN" --scopes write:user --raw 2>/dev/null |
  tr -d '\r\n')
case $J in ""|*[!0-9a-f]*) J=""; say "minting $JN failed"; exit 10 ;; esac
[ "${#J}" -eq 40 ] || { J=""; say "minting $JN failed"; exit 10; }
A=$(printf '%s:' "$J" | base64 | tr -d '\n')
J=""
say "$JN minted (write:user)"
due "the account"
r=$(call GET /user)
[ "$(code "$r")" = 200 ] || { say "GET /user answered $(code "$r")"; selfdel; exit 11; }
b=$(body "$r")
aid=$(printf '%s' "$b" | sed -n 's/^{"id":\([0-9][0-9]*\),.*/\1/p')
login=$(printf '%s' "$b" | sed -n 's/.*"login":"\([^"]*\)".*/\1/p')
adm=$(printf '%s' "$b" | sed -n 's/.*"is_admin":\([a-z]*\).*/\1/p')
res=$(printf '%s' "$b" | sed -n 's/.*"restricted":\([a-z]*\).*/\1/p')
mail=$(printf '%s' "$b" | sed -n 's/.*"email":"\([^"]*\)".*/\1/p')
src=$(printf '%s' "$b" | sed -n 's/.*"source_id":\([0-9]*\).*/\1/p')
cr=$(printf '%s' "$b" | sed -n 's/.*"created":"\([0-9TZ:+.-]*\)".*/\1/p')
lo=WRONG; [ "$login" = "$U" ] && lo=ok
em=WRONG; [ "$mail" = "$EMAIL" ] && em=ok
ik=WRONG; [ -n "$aid" ] && [ "$aid" = "$RID" ] && ik=ok
ck=WRONG; [ -n "$cr" ] && { [ "$RCR" = - ] || [ "$cr" = "$RCR" ]; } && ck=ok
if [ "$lo" != ok ] || [ "$adm" != false ] || [ "$res" != true ] || [ "$em" != ok ] || [ "$src" != 0 ] ||
  [ "$ik" != ok ] || [ "$ck" != ok ]; then
  say "account: login $lo, is_admin ${adm:-?}, restricted ${res:-?}, email $em, source_id ${src:-?}, id ${aid:-?} ($ik), created ${cr:-?} ($ck; the record: $RID, $RCR): no token deleted"
  selfdel; exit 12
fi
say "account: login ok, is_admin false, restricted true, email ok, source_id 0 (a local account), id $aid, created $cr"
due "the key list"
r=$(call GET /user/keys)
[ "$(code "$r")" = 200 ] || { say "listing its SSH keys answered $(code "$r")"; selfdel; exit 11; }
[ "$(body "$r")" = "[]" ] || { say "$U has SSH keys: no token deleted"; selfdel; exit 12; }
say "ssh keys: none"
listall || { say "a token list this helper cannot read whole"; selfdel; exit 13; }
[ "$(names "$LIST" | grep -cxF "$JN")" = 1 ] && [ "$(names "$LIST" | grep -cxF "$NN")" = 1 ] ||
  { say "$JN and $NN are not each listed once: stopped"; selfdel; exit 13; }
kid=$(idof "$NN")
# Gitea's token ids only grow, so every token made before NN has a lower id. One with a higher id (but JN) was made
# after NN: a later run's, or one made since. It is never deleted, and then no token is.
newer=$(printf '%s\n' "$LIST" | awk -v k="$kid" -v j="$JN" 'NF { i = substr($0, 1, index($0, "|") - 1); if (i + 0 > k + 0 && substr($0, index($0, "|") + 1) != j) print i }')
if [ -n "$newer" ]; then
  for id in $newer; do say "token $id ($(shown "$(nameof "$id")")) is newer than $NN: not deleted"; done
  say "a token newer than $NN is listed: no token deleted"; selfdel; exit 15
fi
ids=$(printf '%s\n' "$LIST" | awk -v k="$kid" -v j="$JN" 'NF { i = substr($0, 1, index($0, "|") - 1); if (i + 0 < k + 0 && substr($0, index($0, "|") + 1) != j) print i }')
gone=0; seen=""
for id in $ids; do
  nm=$(nameof "$id")
  if [ "$PRED" != - ] && [ "$nm" = "$PRED" ]; then what="the recorded predecessor"; seen=1
  else
    case $nm in
      wbrh-*) what="a helper token an interrupted run left" ;;
      wbrr-*) what="a read token the record does not name" ;;
      *) what="a token the record does not name" ;;
    esac
  fi
  due "a delete"
  r=$(call DELETE "/users/$U/tokens/$id")
  [ "$(code "$r")" = 204 ] || { say "deleting token $id ($(shown "$nm")) answered $(code "$r")"; selfdel; exit 14; }
  say "token $id ($(shown "$nm")), $what: deleted"
  gone=$((gone + 1))
done
[ "$PRED" = - ] || [ -n "$seen" ] || say "the recorded predecessor $PRED is not listed: it was deleted before"
say "every token of $U older than $NN deleted ($gone)"
listall || { say "the last token list cannot be read whole"; selfdel; exit 16; }
[ "$(names "$LIST" | sort | tr '\n' ' ')" = "$(printf '%s\n%s\n' "$JN" "$NN" | sort | tr '\n' ' ')" ] ||
  { say "the tokens of $U are not exactly $JN and $NN"; selfdel; exit 16; }
kid=$(idof "$NN")
say "the tokens of $U are exactly $JN and $NN (id $kid)"
selfdel || exit $?
printf 'account: %s %s\n' "$aid" "$cr"
printf 'kept: %s %s\n' "$kid" "$NN"
}
main "$@"
POD
)

ts() { date -u +%H:%M:%SZ; }
log() { echo "[$(ts)] $*"; }
refuse() { echo "[$(ts)] REFUSED: $*" >&2; exit 2; }
fail() { echo "[$(ts)] FAILED: $*. Run the script again" >&2; exit 3; }
keep() { echo "[$(ts)] LOCK MAY BE HELD: $*" >&2; exit 4; }
usage() {
  echo "usage: workbricks-release-reader-seed.sh [--execute | --dry-run] [--no-wait] | --recover-lock" >&2
  exit 2
}

EXECUTE=""; NOWAIT=""; RECOVER=""
for a; do
  case $a in
    --execute) EXECUTE=1 ;;
    --dry-run) EXECUTE="" ;;
    --no-wait) NOWAIT=1 ;;
    --recover-lock) RECOVER=1 ;;
    *) usage ;;
  esac
done
[ -z "$RECOVER" ] || [ "$#" = 1 ] || usage
[[ "$WAIT" =~ ^[0-9]{1,5}$ ]] && [[ "$POLL" =~ ^[1-9][0-9]{0,2}$ ]] || refuse "SEED_WAIT_SECONDS and SEED_POLL_SECONDS are seconds"
[[ "$KUBE_TIMEOUT" =~ ^[1-9][0-9]{0,2}$ ]] && [ "$KUBE_TIMEOUT" -le "$KUBE_MAX" ] ||
  refuse "SEED_KUBECTL_TIMEOUT must be 1..$KUBE_MAX seconds"
[[ "$QUIET_WAIT" =~ ^[1-9][0-9]{0,2}$ ]] || refuse "SEED_QUIET_SECONDS must be 1..999 seconds"
[ "$WAIT" -le 2700 ] || refuse "SEED_WAIT_SECONDS is at most 2700: a run ends well inside its hour of lock"
LAND=$((KUBE_TIMEOUT + 65)) # a write's bound: kubectl's, then the API server's own 60 s for a request it already has

ROOT=$(cd "$(dirname "$0")/.." && pwd) || exit 2
cd "$ROOT" || exit 2
[ -f "$PRESET" ] && [ -f scripts/gitea-owner-op.sh ] && [ -f "$GATE" ] || refuse "run from a checkout of ailab: $PRESET is missing"
for tool in kubectl git timeout base64 sha256sum od; do
  command -v "$tool" >/dev/null 2>&1 || refuse "$tool is not on PATH"
done
PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import json' >/dev/null 2>&1; then PY=$c; break; fi
done
[ -n "$PY" ] || refuse "no working python3 or python"

kube() { timeout -k 5 "$KUBE_TIMEOUT" kubectl --context "$KCTX" "$@"; }
gitea() { kube -n gitea exec "$GP" -c gitea -- gitea "$@"; }
# user_row: the reader's row in `gitea admin user list` (ID Username Email IsActive IsAdmin 2FA Type), as
# "ID EMAIL ISACTIVE ISADMIN 2FA TYPE COLUMNS"; "absent"; or "unknown" (the list failed, or has the name twice)
user_row() {
  local list
  list=$(gitea admin user list 2>/dev/null | tr -d '\r') || { echo unknown; return; }
  printf '%s\n' "$list" | awk -v u="$U" '$2 == u { n++; r = $1 " " $3 " " $4 " " $5 " " $6 " " $7 " " NF }
    END { if (n == 1) print r; else if (n) print "unknown"; else print "absent" }'
}
# row_check ROW: true when the row is the reader's as it must be: the recorded id (Gitea never reuses one), the
# reader's email, active, not an admin, no 2FA, type User. WHAT says what is not.
row_check() {
  local id mail act adm tfa typ nf
  read -r id mail act adm tfa typ nf <<<"$1"
  WHAT=""
  [ "$nf" = 7 ] || WHAT+=" its row is not 7 columns;"
  [[ "$id" =~ ^[0-9]+$ ]] || WHAT+=" no id;"
  [ -z "$REC_ID" ] || [ "$id" = "$REC_ID" ] || WHAT+=" its id is not the recorded $REC_ID (the account was replaced);"
  [ "$mail" = "$EMAIL" ] || WHAT+=" another email;"
  [ "$act" = true ] || WHAT+=" not active;"
  [ "$adm" = false ] || WHAT+=" an admin, or no IsAdmin false;"
  [ "$tfa" = false ] || WHAT+=" 2FA, or no 2FA false;"
  [ "$typ" = User ] || WHAT+=" not type User;"
  [ -z "$WHAT" ]
}
# seed_state: present, absent or unknown. Names only: -o name prints no data.
seed_state() {
  local names
  names=$(kube -n "$NS" get secret "$SEED" --ignore-not-found -o name 2>/dev/null | tr -d '\r') || { echo unknown; return; }
  [ -n "$names" ] && echo present || echo absent
}
# synced: Secret $ES holds the new token. Its base64 value goes to sha256sum on a pipe, compared with the seed's:
# neither is printed.
synced() {
  local s
  s=$(kube -n "$NS" get secret "$ES" -o jsonpath='{.data.token}' 2>/dev/null | tr -d '\r\n' | sha256sum | cut -c1-64) ||
    return 1
  [ "$s" = "$BSUM" ]
}
# signers_idle: no signer pod is Pending, Running or Unknown (one that is may hold the previous token)
signers_idle() {
  local phases
  phases=$(kube -n "$NS" get pods -l "app.kubernetes.io/name=$SIGNER" \
    -o jsonpath='{range .items[*]}{.status.phase}{"\n"}{end}' 2>/dev/null | tr -d '\r') || return 1
  ! printf '%s\n' "$phases" | grep -E '^(Pending|Running|Unknown)$' >/dev/null
}
# proc_start PID: the process's start time (field 22 of /proc/PID/stat, after the command name); fails when it is gone
proc_start() {
  local s
  s=$(cat "/proc/$1/stat" 2>/dev/null) || return 1
  s=${s##*) }
  set -- $s
  [ "$#" -ge 20 ] && [[ "${20}" =~ ^[0-9]+$ ]] || return 1
  echo "${20}"
}
# pod_quiet RUN: 0 when no process of run RUN (its id in the command line) is in any running Gitea pod; 1 when one
# is; 2 when a pod's processes cannot be read. The command lines are read from /proc in the pod and searched here.
pod_quiet() {
  local pods p out
  pods=$(kube -n gitea get pod -l app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea \
    --field-selector=status.phase=Running -o name 2>/dev/null | tr -d '\r') || return 2
  for p in $pods; do
    out=$(kube -n gitea exec "${p#pod/}" -c gitea -- sh -c \
      'for f in /proc/[0-9]*/cmdline; do if c=$(tr "\000" " " < "$f"); then printf "%s\n" "$c"; elif [ -e "$f" ]; then echo unreadable-process; fi; done 2>/dev/null; echo end-of-list' 2>/dev/null |
      tr -d '\r') || return 2
    [ "$(printf '%s\n' "$out" | tail -n 1)" = end-of-list ] || return 2
    ! printf '%s\n' "$out" | grep -x unreadable-process >/dev/null || return 2
    ! printf '%s\n' "$out" | grep -F -- "$1" >/dev/null || return 1
  done
  return 0
}
# host_quiet RUN: 0 when no process on this host has run RUN's id in its command line (the grant's wrapper, or the
# timeout and kubectl of an exec); 1 when one has; 2 when a process's command line cannot be read
host_quiet() {
  local f c
  for f in /proc/[0-9]*/cmdline; do
    if c=$(tr '\0' ' ' < "$f" 2>/dev/null); then
      case $c in *"$1"*) return 1 ;; esac
    elif [ -e "$f" ]; then
      return 2
    fi
  done
  return 0
}
quiet_wait() {
  local end=$((SECONDS + QUIET_WAIT))
  while :; do
    pod_quiet "$RUN" && return 0
    [ "$SECONDS" -lt "$end" ] || return 1
    sleep 5
  done
}

# The lock and its record. REC_* are annotations carried by every write of the lock: the reader's id and created time,
# the name and id of the signer's token, and the generation (the count of takes); each is checked against a pattern
# before it is used.
REC_ID=""; REC_CREATED=""; REC_TOKEN=""; REC_TOKEN_ID=""; REC_GEN=""
# P_*: the record as the lock's last write that answered carried it (or as it was read). The release writes only this,
# so an exit between two of the record's assignments never leaves a record half-updated.
P_ID=""; P_CREATED=""; P_TOKEN=""; P_TOKEN_ID=""
persisted() { P_ID=$REC_ID; P_CREATED=$REC_CREATED; P_TOKEN=$REC_TOKEN; P_TOKEN_ID=$REC_TOKEN_ID; }
# rec_ok (a Lease that exists): each field has its form, the generation is there (the first take sets it, and no
# write of the script drops it), and the record is whole: none, the id alone (a first run stopped after recording
# it), or all four
rec_ok() {
  [[ ( -z "$REC_ID" || "$REC_ID" =~ ^[1-9][0-9]{0,18}$ ) && "$REC_CREATED" =~ ^[0-9TZ:+.-]{0,40}$ ]] &&
    [[ ( -z "$REC_TOKEN_ID" || "$REC_TOKEN_ID" =~ ^[1-9][0-9]{0,18}$ ) ]] &&
    [[ -z "$REC_TOKEN" || "$REC_TOKEN" =~ ^wbrr-[0-9]{14}-[0-9a-f]{8}$ ]] &&
    [[ "$REC_GEN" =~ ^[1-9][0-9]{0,16}$ ]] || return 1
  if [ -z "$REC_ID" ]; then [ -z "$REC_CREATED$REC_TOKEN$REC_TOKEN_ID" ]
  elif [ -z "$REC_CREATED" ]; then [ -z "$REC_TOKEN$REC_TOKEN_ID" ]
  else [ -n "$REC_TOKEN" ] && [ -n "$REC_TOKEN_ID" ]
  fi
}
# lease RESOURCEVERSION HOLDER SECONDS TIME: the lock object, with the record
lease() {
  printf '{"apiVersion":"coordination.k8s.io/v1","kind":"Lease","metadata":{"name":"%s","namespace":"%s"%s,"annotations":{"ailab.io/reader-id":"%s","ailab.io/reader-created":"%s","ailab.io/live-token":"%s","ailab.io/live-token-id":"%s","ailab.io/generation":"%s"}},"spec":{"holderIdentity":"%s","leaseDurationSeconds":%s,"acquireTime":"%s","renewTime":"%s"}}' \
    "$LOCK" "$NS" "${1:+,\"resourceVersion\":\"$1\"}" "$REC_ID" "$REC_CREATED" "$REC_TOKEN" "$REC_TOKEN_ID" "$REC_GEN" "$2" "$3" "$4" "$4"
}
utc() { date -u +%Y-%m-%dT%H:%M:%S.000000Z; }
LOCKED=""; LRV=""; HOLD=0; INEXEC=""; RUN=""; TAKING=""; TS=""
# take_state: after a take that did not answer as taken, read the lock. TS=mine: it names this run (LRV set); other:
# another run's, or changed or gone since it was read, so this take can no longer land; unsure: as it was read, or
# unreadable, so the take may still land.
take_state() {
  local now v h
  TS=unsure
  now=$(kube -n "$NS" get lease "$LOCK" --ignore-not-found -o jsonpath='{.metadata.resourceVersion}|{.spec.holderIdentity}' \
    2>/dev/null | tr -d '\r') || return 0
  if [ -z "$now" ]; then [ -z "$LRV0" ] || TS=other; return 0; fi
  v=${now%%|*}; h=${now#*|}
  [[ "$v" =~ ^[0-9]+$ ]] || return 0
  if [ "$h" = "$HOLDER" ]; then TS=mine; LRV=$v
  elif [ -z "$LRV0" ] || [ "$v" != "$LRV0" ]; then TS=other
  fi
}
# renew STEP: keep the lock before every change and on every poll: replace it by its resourceVersion, with a fresh
# renewTime and the record. A run whose lock was changed by anyone else (or whose renewal fails) stops here.
renew() {
  local rv
  rv=$(lease "$LRV" "$HOLDER" "$LOCK_TTL" "$(utc)" | kube replace -f - -o jsonpath='{.metadata.resourceVersion}' 2>/dev/null |
    tr -d '\r') && [[ "$rv" =~ ^[0-9]+$ ]] ||
    fail "the lock $NS/$LOCK is no longer this run's (changed by someone else, or the renewal failed): stopped before $1"
  persisted
  LRV=$rv
}
# hold SECONDS: a write is about to start whose effect may land up to SECONDS later even if this run stops meanwhile;
# the release waits until then. unhold: the write returned.
hold() { HOLD=$(( $(date -u +%s) + $1 )); }
unhold() { HOLD=0; }
finish() {
  local rc=$? w
  trap '' INT TERM HUP # a second interrupt does not cut the release short
  unset T B64 BSUM SEED_JSON OUT
  if [ -n "$TAKING" ] && [ -z "$LOCKED" ]; then # cut short in the take: release it if it landed
    TAKING=""; take_state
    case $TS in
      mine) LOCKED=1 ;;
      unsure) echo "[$(ts)] LOCK MAY BE HELD: the take was cut short and may still land. If the lock names run $RUN, --recover-lock frees it once 600 s have passed (the runbook)" >&2
        rc=4 ;;
    esac
  fi
  if [ -n "$LOCKED" ]; then
    if [ -n "$INEXEC" ] && ! quiet_wait; then
      echo "[$(ts)] LOCK KEPT: an exec of run $RUN did not answer as ended (cut short, or its stream broke), and a process of it may still run in the Gitea pod." \
        "Once it has ended, free the lock with --recover-lock" >&2
      exit 4
    fi
    w=$(( HOLD - $(date -u +%s) ))
    if [ "$w" -gt 0 ]; then
      log "waiting $w s before the release: this run's last write may still land"
      sleep "$w"
    fi
    REC_ID=$P_ID; REC_CREATED=$P_CREATED; REC_TOKEN=$P_TOKEN; REC_TOKEN_ID=$P_TOKEN_ID # as the lock last carried it
    if lease "$LRV" released 1 "$EPOCH" | kube replace -f - -o name >/dev/null 2>&1; then
      log "lock released"
    else
      echo "[$(ts)] LOCK KEPT: the release failed. Free it with --recover-lock" >&2
      [ "$rc" != 0 ] || rc=4
    fi
  fi
  exit "$rc"
}
trap finish EXIT
trap 'exit 130' INT TERM HUP

# the lock as it is: LRV0, the holder, the renewal, and the record
read_lock() {
  local held
  held=$(kube -n "$NS" get lease "$LOCK" --ignore-not-found -o jsonpath='{.metadata.resourceVersion}|{.spec.holderIdentity}|{.spec.renewTime}|{.metadata.annotations.ailab\.io/reader-id}|{.metadata.annotations.ailab\.io/reader-created}|{.metadata.annotations.ailab\.io/live-token}|{.metadata.annotations.ailab\.io/live-token-id}|{.metadata.annotations.ailab\.io/generation}' \
    2>/dev/null | tr -d '\r') || refuse "the lock $NS/$LOCK cannot be read"
  LRV0=""; LHOLDER=""; LRENEW=""
  [ -n "$held" ] || return 0
  IFS='|' read -r LRV0 LHOLDER LRENEW REC_ID REC_CREATED REC_TOKEN REC_TOKEN_ID REC_GEN <<<"$held"
  [[ "$LRV0" =~ ^[0-9]+$ ]] && rec_ok || refuse "the lock $NS/$LOCK or its record is not this script's: read it (kubectl get lease) and see the runbook"
  persisted
}

HOSTN=$(hostname 2>/dev/null | tr -cd 'A-Za-z0-9.-' | cut -c1-63)
PSTART=$(proc_start "$$") && [ -n "$HOSTN" ] ||
  refuse "this shell has no /proc/$$/stat or no host name: the lock could not name its holder for a later --recover-lock"

# ---- --recover-lock: free a lock once nothing of its run is left to land ---------------------------------------------
if [ -n "$RECOVER" ]; then
  read_lock
  if [ -z "$LRV0" ] || [ "$LHOLDER" = released ]; then log "the lock $NS/$LOCK is free: nothing to recover"; exit 0; fi
  IFS=/ read -r hrun hhost hpid hstart <<<"$LHOLDER"
  [[ "$hrun" =~ ^[0-9]{14}-[0-9a-f]{8}$ && "$hpid" =~ ^[0-9]+$ && "$hstart" =~ ^[0-9]+$ ]] ||
    refuse "the lock's holder is not a run of this script: check by hand that it has ended (the runbook)"
  [ "$hhost" = "$HOSTN" ] || refuse "run $hrun ran on $hhost: run --recover-lock there, where its process can be checked"
  if [ -e "/proc/$hpid" ]; then
    s=$(proc_start "$hpid") ||
      refuse "run $hrun's process $hpid is listed, and its start cannot be read: check by hand that it has ended (the runbook)"
    [ "$s" != "$hstart" ] || refuse "run $hrun's process $hpid is still running"
  fi
  host_quiet "$hrun"; q=$?
  [ "$q" != 1 ] || refuse "a process on this host still names run $hrun (its grant, or the kubectl of an exec): wait for it to end"
  [ "$q" = 0 ] || refuse "the command line of a process on this host cannot be read"
  at=$(date -u -d "$LRENEW" +%s 2>/dev/null) || refuse "the lock's last renewal cannot be read"
  [ $(( $(date -u +%s) - at )) -ge "$FENCE" ] ||
    refuse "the lock was renewed less than $FENCE s ago: a call of run $hrun may still land. Try again after $(date -u -d "@$((at + FENCE))" +%H:%M:%SZ)"
  pod_quiet "$hrun"; q=$?
  [ "$q" != 1 ] || refuse "a process of run $hrun still runs in a Gitea pod: wait for it to end"
  [ "$q" = 0 ] || refuse "the processes of the Gitea pods cannot be read"
  lease "$LRV0" released 1 "$EPOCH" | kube replace -f - -o name >/dev/null 2>&1 ||
    fail "the lock was not freed (changed meanwhile, or the call failed)"
  log "lock freed: run $hrun's process $hpid has ended, no process of it runs on this host or in a Gitea pod, and its last renewal is over $FENCE s old"
  exit 0
fi

# ---- checks, read-only (the dry run stops after them) ---------------------------------------------------------------
REV=$(git rev-parse HEAD 2>/dev/null | tr -d '\r') && [[ "$REV" =~ ^[0-9a-f]{40}$ ]] || refuse "not a git checkout"
dirty=$(git status --porcelain --untracked-files=no 2>/dev/null) || refuse "git status failed"
[ -z "$dirty" ] || refuse "the checkout has local changes: run from a clean worktree of main"
log "checkout ${REV:0:9}, context $KCTX"
"$PY" "$GATE" --context "$KCTX" --revision "$REV" --require-pass "$PASS" >/dev/null 2>&1; rc=$?
[ "$rc" = 0 ] || refuse "the live signature refusal is not proven at ${REV:0:9} (live_gate.py answered $rc; run it to read why)"
log "live gate: OK at ${REV:0:9} (--require-pass $PASS)"
GP=$(kube -n gitea get pod -l app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea \
  --field-selector=status.phase=Running -o name 2>/dev/null | head -1 | tr -d '\r'); GP=${GP#pod/}
[ -n "$GP" ] || refuse "no running Gitea pod"
tls=$(kube -n gitea get endpoints gitea-tls -o jsonpath='{.subsets[*].addresses[*].ip}' 2>/dev/null | tr -d '\r')
[ -n "$tls" ] || refuse "the forge's TLS listener (Service gitea/gitea-tls, which the store checks a token through) has no ready address"
suspend=$(kube -n "$STORE_NS" get cronjob "$STORE" -o jsonpath='{.spec.suspend}' 2>/dev/null | tr -d '\r') ||
  refuse "CronJob $STORE_NS/$STORE is missing: merge its PR and let Flux apply it first"
[ "$suspend" != true ] || refuse "CronJob $STORE_NS/$STORE is suspended"
n=$(kube -n "$NS" get role,rolebinding "$STORE" -o name 2>/dev/null | grep -c .)
[ "$n" = 2 ] || refuse "Role and RoleBinding $NS/$STORE are not both there ($n of 2)"
kube -n "$STORE_NS" get configmap "$PROVISION_CM" -o jsonpath='{.data.provision\.sh}' 2>/dev/null |
  grep "write_role workbricks-release-forge-store " >/dev/null || refuse "the live provision script does not make the store's role yet"
want=$(kube -n "$STORE_NS" get configmap "$PROVISION_CM" -o jsonpath='{.data.provision\.sh}' 2>/dev/null |
  { cat; echo; } | sha256sum | cut -c1-12) || refuse "ConfigMap $STORE_NS/$PROVISION_CM cannot be read"
got=$(kube -n "$STORE_NS" get job "$PROVISION" \
  -o jsonpath='{.spec.template.metadata.annotations.checksum/provision-script} {.status.succeeded}' 2>/dev/null | tr -d '\r')
[ "$got" = "$want 1" ] || refuse "Job $STORE_NS/$PROVISION has not succeeded with the live script (job: ${got:-none}; script: $want)"
log "the store is in place: CronJob $STORE_NS/$STORE, Role + RoleBinding $NS/$STORE, provision Job $want succeeded"
tools=$(kube -n gitea exec "$GP" -c gitea -- sh -c \
  'for t in curl base64 sed awk tr grep sort tail date timeout; do command -v "$t" >/dev/null || echo "$t"; done; echo "now $(date +%s)"' \
  2>/dev/null | tr -d '\r')
podnow=$(printf '%s\n' "$tools" | sed -n 's/^now \([0-9][0-9]*\)$/\1/p')
missing=$(printf '%s\n' "$tools" | grep -v '^now ' | tr -cd 'a-z0-9\n' | tr '\n' ' ')
[ -n "$podnow" ] && [ -z "${missing// /}" ] || refuse "the Gitea container lacks a tool the helper needs: ${missing:-its answer}"
skew=$(( $(date -u +%s) - podnow )); skew=${skew#-}
[ "$skew" -le "$SKEW_MAX" ] || refuse "the Gitea pod's clock is $skew s off this workstation's (at most $SKEW_MAX): the helper's deadline needs both"
read_lock
if [ -n "$LRV0" ] && [ "$LHOLDER" != released ]; then
  refuse "the lock $NS/$LOCK is held by $LHOLDER (run/host/pid/start; last renewed $LRENEW). A run is in progress, or one stopped without releasing it: it is never taken over. If no run is in progress, --recover-lock frees it once that run's process, its calls and its processes in the Gitea pod are gone (the runbook)"
fi
gitea admin user create --help 2>/dev/null | grep -- '--restricted' >/dev/null || refuse "this Gitea's user create has no --restricted"
row=$(user_row)
[ "$row" != unknown ] || refuse "the Gitea user list cannot be read, or lists $U twice"
if [ "$row" = absent ]; then
  [ -z "$REC_ID" ] ||
    refuse "user $U is gone, and the record on the lock names id $REC_ID: a new account is not the recorded one (the runbook, \"the reader's record\")"
  state="absent (created by --execute)"
else
  [ -n "$REC_ID" ] ||
    refuse "user $U exists, and the record on the lock names no account: this script records only an account it created itself (the runbook, \"The reader's record\")"
  row_check "$row" ||
    refuse "user $U is not the recorded reader:$WHAT nothing is written (the runbook, \"the reader's record\")"
  state="id ${row%% *}"
fi
log "lock: free; Gitea user $U: $state; record: id ${REC_ID:-none}, created ${REC_CREATED:-none}, token ${REC_TOKEN:-none}, generation ${REC_GEN:-none}"
if [ -z "$EXECUTE" ]; then
  log "DRY RUN: every check holds. --execute takes the lock, makes sure $U exists with read on $REPO, mints a new" \
    "read token, seeds $NS/$SEED, waits for the store and the sync, and then deletes every other token of $U"
  exit 0
fi

# ---- 1. the lock ----------------------------------------------------------------------------------------------------
R=$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n') && [[ "$R" =~ ^[0-9a-f]{8}$ ]] || fail "no random suffix for the run"
RUN="$(date -u +%Y%m%d%H%M%S)-$R"
N="wbrr-$RUN"  # the read token
JN="wbrh-$RUN" # the last step's helper token
HOLDER="$RUN/$HOSTN/$$/$PSTART"
# The generation: one more than the lock's. The take is a create, or a replace by the resourceVersion read, so no two
# takes get the same one, and every later write of this run carries it.
GEN=$(( ${REC_GEN:-0} + 1 )); REC_GEN=$GEN
TAKING=1
if [ -z "$LRV0" ]; then
  LRV=$(lease "" "$HOLDER" "$LOCK_TTL" "$(utc)" | kube create -f - -o jsonpath='{.metadata.resourceVersion}' 2>/dev/null | tr -d '\r')
else
  LRV=$(lease "$LRV0" "$HOLDER" "$LOCK_TTL" "$(utc)" | kube replace -f - -o jsonpath='{.metadata.resourceVersion}' 2>/dev/null | tr -d '\r')
fi
rc=$?
if [ "$rc" = 0 ] && [[ "$LRV" =~ ^[0-9]+$ ]]; then
  LOCKED=1; TAKING=""
else
  # refused, or its answer lost: the lock says which
  take_state
  case $TS in
    mine) LOCKED=1; TAKING=""; log "1. the take did not answer ($rc), and the lock is this run's" ;;
    other) TAKING=""; refuse "the lock $NS/$LOCK was not taken (another run took it or changed it meanwhile: $rc)" ;;
    *) TAKING=""
      keep "the take of $NS/$LOCK did not answer ($rc), and may still land. If the lock then names run $RUN, --recover-lock frees it once 600 s have passed (the runbook)" ;;
  esac
fi
log "1. lock $NS/$LOCK taken by run $RUN (holder $HOLDER), generation $GEN"

# ---- 2. the user ----------------------------------------------------------------------------------------------------
row=$(user_row)
[ "$row" != unknown ] || fail "the Gitea user list cannot be read, or lists $U twice"
if [ -z "$REC_ID" ]; then
  # only an account this run creates is recorded: one that is there already, or that a create which did not answer
  # 0 may have made, is not
  [ "$row" = absent ] ||
    fail "user $U exists, and the record names no account: this script records only an account it created itself (the runbook, \"The reader's record\")"
  renew "the user create"
  gitea admin user create --username "$U" --email "$EMAIL" --random-password --must-change-password=false \
    --restricted >/dev/null 2>&1; rc=$?
  [ "$rc" = 0 ] ||
    fail "user create answered $rc: nothing recorded. A user $U it may have made is not recorded, and the next run refuses it (the runbook, \"The reader's record\")"
  row=$(user_row)
  case $row in absent|unknown) fail "user create answered 0, and the list has no single user $U" ;; esac
  log "2. user $U created"
fi
[ "$row" != absent ] || fail "user $U is gone"
row_check "$row" || fail "user $U is not the recorded reader:$WHAT nothing minted; fix it in Gitea first (the runbook)"
uid=${row%% *}
if [ -z "$REC_ID" ]; then
  REC_ID=$uid
  renew "the record of the account" # writes it
  log "2. user $U (id $uid; active, not an admin, no 2FA, type User) is recorded on the lock"
else
  log "2. user $U is the recorded account (id $uid; active, not an admin, no 2FA, type User)"
fi

# ---- 3. read on the repository ---------------------------------------------------------------------------------------
renew "the grant"
# The owner op runs under a shell whose command line names the run, so --recover-lock sees it while it runs.
bash -c 'bash scripts/gitea-owner-op.sh "$1" --execute; exit $?' "grant-$RUN" "$PRESET" ||
  fail "the grant ($PRESET) did not complete: nothing minted"
log "3. $U has read on $REPO"

# ---- 4. the new read token --------------------------------------------------------------------------------------------
renew "the mint"
INEXEC=1
T=$(kube -n gitea exec "$GP" -c gitea -- timeout 20 gitea admin user generate-access-token --username "$U" \
  --token-name "$N" --scopes read:repository --raw </dev/null 2>/dev/null | tr -d '\r\n'); rc=$?
# Only an answer of 0 proves the CLI in the pod has ended: after any other (kubectl's timeout, or a stream that broke),
# the release waits until no process of this run is in the pod.
[ "$rc" != 0 ] || INEXEC=""
[ "$rc" = 0 ] || { T=""; fail "the mint of $N answered $rc (a token it may have made is deleted by the next complete run)"; }
case $T in ""|*[!0-9a-f]*) T=""; fail "the mint of $N answered something that is not a Gitea token" ;; esac
[ "${#T}" = 40 ] || { T=""; fail "the mint of $N answered something that is not a Gitea token"; }
# The grant and the mint name the user: the recorded account must still be the one listed. Gitea never reuses an id,
# so an account replaced meanwhile shows another one.
row=$(user_row)
case $row in absent|unknown) T=""; fail "after the mint, the Gitea user list cannot be read or has no single $U: token $N is not seeded" ;; esac
row_check "$row" || { T=""; fail "after the mint, user $U is not the recorded reader:$WHAT token $N is not seeded (the runbook)"; }
log "4. read token $N minted (read:repository; Gitea's tokens do not expire); $U is still the recorded account"

# ---- 5. the seed -----------------------------------------------------------------------------------------------------
B64=$(printf '%s' "$T" | base64 | tr -d '\r\n')
unset T
BSUM=$(printf '%s' "$B64" | sha256sum | cut -c1-64)
SEED_JSON=$(printf '{"apiVersion":"v1","kind":"Secret","type":"Opaque","metadata":{"name":"%s","namespace":"%s",%s,%s},%s}' \
  "$SEED" "$NS" \
  '"labels":{"velero.io/exclude-from-backup":"true","app.kubernetes.io/name":"workbricks-release-forge-store","app.kubernetes.io/part-of":"workbricks"}' \
  "\"annotations\":{\"ailab.io/token-name\":\"$N\",\"ailab.io/generation\":\"$GEN\"}" "\"data\":{\"token\":\"$B64\"}")
unset B64
renew "the seed"
hold "$LAND"
printf '%s' "$SEED_JSON" | kube apply --server-side --force-conflicts --field-manager=workbricks-release-reader-seed \
  -f - -o name >/dev/null 2>&1; rc=$?
unset SEED_JSON
[ "$rc" != 0 ] || unhold # after any other answer the write may still land: the release waits it out
[ "$rc" = 0 ] || fail "writing the seed answered $rc (token $N is deleted by the next complete run)"
log "5. seed $NS/$SEED written (token $N), excluded from Velero backups"

# ---- 6. the store, the sync, the signer -----------------------------------------------------------------------------
if [ -n "$NOWAIT" ]; then
  log "seeded; not waiting. The store ($STORE_NS/$STORE, every 10 minutes) takes it, and $NS/$ES syncs it within 5" \
    "minutes more. The tokens before it stay until a run completes"
  exit 0
fi
end=$((SECONDS + WAIT)); stage=store
while [ "$SECONDS" -lt "$end" ]; do
  renew "a poll of the wait"
  case $stage in
    store) if [ "$(seed_state)" = absent ]; then
        log "6. the store took the seed: token $N is stored (the store deletes a seed only once OpenBao holds its value)"
        stage=sync; continue
      fi ;;
    sync) if synced; then log "6. Secret $NS/$ES holds token $N (the sha256 of its value)"; stage=idle; continue; fi ;;
    idle) if signers_idle; then log "6. no signer pod is Pending or Running"; stage=done; break; fi ;;
  esac
  sleep "$POLL"
done
case $stage in
  done) ;;
  store) echo "[$(ts)] NOT STORED YET after $WAIT s: the seed is still there, and the signer's token works meanwhile." \
    "Run the script again later, or read the store's log:" \
    "\`kubectl --context $KCTX -n $STORE_NS logs -l app.kubernetes.io/name=$STORE --tail=-1\`" >&2; exit 6 ;;
  sync) echo "[$(ts)] NOT SYNCED YET after $WAIT s: token $N is stored, and Secret $NS/$ES does not hold it yet; the" \
    "tokens before it stay. Run the script again later" >&2; exit 6 ;;
  *) echo "[$(ts)] A SIGNER POD is still Pending or Running after $WAIT s: the tokens before $N stay. Run the script" \
    "again later" >&2; exit 6 ;;
esac

# ---- 7. the last step: the account, then every token but the new one deleted, in ONE helper exec ----------------------
renew "the last step"
log "7. the last step: helper token $JN (write:user, deletes itself); every token of $U but $N is deleted"
INEXEC=1
DEADLINE=$(( $(date -u +%s) + HELPER_STEPS ))
OUT=$(printf '%s\n' "$HELPER" | timeout -k 5 "$HELPER_TIMEOUT" kubectl --context "$KCTX" -n gitea exec -i "$GP" -c gitea -- \
  sh -s -- "$U" "$JN" "$N" "$EMAIL" "$DEADLINE" "$REC_ID" "${REC_CREATED:--}" "${REC_TOKEN:--}" 2>/dev/null); rc=$?
# 0 and 10..19 are the helper's own exits, so it has ended; after any other answer it may still run in the pod
case $rc in 0|1[0-9]) INEXEC="" ;; esac
printf '%s\n' "$OUT" | grep '^helper: ' | tr -cd '[:print:]\n' | sed "s/^/[$(ts)]   /"
ACCOUNT=$(printf '%s\n' "$OUT" | sed -n 's/^account: //p' | head -n 1 | tr -d '\r')
KEPT=$(printf '%s\n' "$OUT" | sed -n 's/^kept: //p' | head -n 1 | tr -d '\r')
unset OUT
case $rc in
  0) ;;
  12) fail "user $U is not the recorded account, or has a wrong flag or an SSH key (the helper's lines say which): no token deleted, and token $N works; fix it in Gitea first (the runbook)" ;;
  15) fail "a token of $U newer than $N is listed (a later run's, or one made since): no token deleted, and token $N works. Run the script again: its new token is newer than both" ;;
  *) fail "the last step stopped (exit $rc; its lines above say where): token $N works; the next complete run deletes what this one left" ;;
esac
read -r aid acr <<<"$ACCOUNT"
read -r kid kname <<<"$KEPT"
[[ "${aid:-}" =~ ^[0-9]+$ && "${acr:-}" =~ ^[0-9TZ:+.-]{1,40}$ ]] && [ "$aid" = "$REC_ID" ] &&
  { [ -z "$REC_CREATED" ] || [ "$acr" = "$REC_CREATED" ]; } &&
  [[ "${kid:-}" =~ ^[0-9]+$ ]] && [ "${kname:-}" = "$N" ] || fail "the last step handed over no account or token line"

# ---- 8. the record ---------------------------------------------------------------------------------------------------
[ -n "$REC_CREATED" ] || REC_CREATED=$acr
REC_TOKEN=$N; REC_TOKEN_ID=$kid
renew "the record of the new token" # writes it
log "8. the record on the lock: the reader id $REC_ID, created $REC_CREATED; the signer's token $N (id $kid)"
log "DONE. $U has exactly one token, $N, which Secret $NS/$ES holds"
exit 0