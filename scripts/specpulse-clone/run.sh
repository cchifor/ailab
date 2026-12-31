#!/usr/bin/env bash
# Clone specpulse.chifor.me's database into the hosted kartra.com workspace. Plan:
# plans/2026-12-14-specpulse-standalone-clone-plan.md; record: docs/runbooks/specpulse-standalone-clone-20261214.md.
# Refreshes: plans/2026-12-18-specpulse-kartra-refresh-plan.md, plans/2026-12-20-specpulse-kartra-refresh-delta.md, then
# plans/2026-12-23-specpulse-kartra-refresh-runs-35.md.
# Usage (a tools container with kubectl + python3, bash): STAMP=<YYYYmmddTHHMMSSZ> bash <dir>/run.sh <step>
#   CLONE_DIR defaults to this script's own directory, which must be writable: step records go to $CLONE_DIR/run-$STAMP.
#   On 2026-12-14 it ran from a scratch copy mounted at /s/sp3/clone.
#   online (app up):    check | snapshot | scan | transfer | precheck | pre-down
#   window (app at 0):  wait-down | helper-up | sanitize | smoke | install | status | decide | rollback | helper-down
#                       (decide records which database the app will serve: #2643's gate, and what every step after it
#                       follows; it reads the current status, never a log)
#   after (app up):     wait-up | postcheck | cleanup | cleanup-source | cleanup-target (a failed transfer only)
#   any time:           collect live|staged|hosted (runs-collect.py; staged after transfer, hosted with the app up)
#                       probe | busy (read-only, no step lock: busy answers while a crashed step's lock is still there)
#                       compare live-staged|final (each JSON checked against its pod digest right before it is read)
# KCTX: the kube context, default admin@ai. KCTX=in-cluster uses the pod's own service account: dsh, the run host
#   (plan 2026-12-23, "The run host is dsh"). Every python3 here runs isolated (-I: no imports from the script's
#   directory, no PYTHON* variables), since other dsh sessions share the home volume.
# The scale-down and scale-up are reviewed Git commits (runbook "Maintenance scale-down"), not steps here.
# Each step requires the previous one's record in $R (bound to the snapshot digest d0); one step runs at a time.
set -euo pipefail
[[ "${STAMP:-}" =~ ^20[0-9]{6}T[0-9]{6}Z$ ]] || { echo "REFUSE STAMP must be YYYYmmddTHHMMSSZ" >&2; exit 2; }
case "${KCTX:-admin@ai}" in in-cluster) K=(kubectl) ;; *) K=(kubectl --context "${KCTX:-admin@ai}") ;; esac
D=${CLONE_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}
R=$D/run-$STAMP
REALM=sp-1c3d4381c297bf3674e8a2b798ff3e5c
WS=/data/workspaces/$REALM
BASE_DB=/data/.pre-roll-20261223-80bb608e/$REALM.db  # clone.py BASE (the refresh's three-way base; 12-20: 20261218-ca70b60e)
SNAP=/data/.clone-$STAMP.db
STAGE=/data/.clone-$STAMP
NS_S=specpulse NS_T=specpulse-hosted
L_S=app.kubernetes.io/name=specpulse L_T=app.kubernetes.io/name=specpulse-hosted
HELPER=specpulse-clone-helper

die() { echo "FAIL $*" >&2; exit 1; }
hex64() { [[ "$1" =~ ^[0-9a-f]{64}$ ]] || die "$2 is not a sha256"; }
need() { [ -s "$R/$1" ] || die "step '$1' has not passed for this STAMP"; [ "$(cat "$R/$1")" = "$(cat "$R/d0")" ] || die "record $1 is for another snapshot"; }
record() { printf '%s' "$2" > "$R/$1.tmp" && mv "$R/$1.tmp" "$R/$1"; }
unlock() { rm -f "$R/lock/pid"; rmdir "$R/lock"; }
# round 12: once decide has recorded the outcome, nothing may change what it describes
no_outcome() { [ ! -e "$R/outcome" ] || die "an outcome is recorded ($(cat "$R/outcome")): $1 now would change what it describes (an owner decision)"; }

mkdir -p -m 700 "$R"

kj() { local out; out=$("${K[@]}" "$@" -o json) || die "kubectl $*"; printf '%s' "$out"; }
# the edge's VIP: from a checkout the registry's rendered `vip` (no such file: an error), from a scratch copy, which has no
# registry folder beside it, the address written here, which test_specpulse_hosted_phase2.py holds to the registry's
EDGE_VIP=192.168.2.51
edge_vip() {
  local reg=$D/../../kubernetes/edge
  if [ -d "$reg" ]; then python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["vip"])' "$reg/lan-hosts.json"
  else echo "$EDGE_VIP"; fi
}
# one pod by label: Running, not deleting, every listed container ready (restarts noted), all on podcheck.py's WANT -> "name uid"
one_pod() {
  local ns=$1 lbl=$2 cs=$3 inits=$4 list name uid
  list=$(kj -n "$ns" get pod -l "$lbl")
  name=$(printf '%s' "$list" | python3 -I -c 'import json,sys; i=json.load(sys.stdin)["items"]; print(i[0]["metadata"]["name"] if len(i)==1 else "")')
  [ -n "$name" ] || die "want exactly one $ns pod"
  uid=$(kj -n "$ns" get pod "$name" | python3 -I -B "$D/podcheck.py" pod "$cs" "$inits") || die "$ns pod $name"
  echo "$name $uid"
}
src_pod() { read -r SP SP_UID < <(one_pod $NS_S $L_S specpulse -); [ -n "${SP:-}" ] || die "source pod"; }
tgt_pod() { read -r TP TP_UID < <(one_pod $NS_T $L_T web,provision prepare); [ -n "${TP:-}" ] || die "target pod"; }
# the window: Deployment desired 0 and observed, no app pod, nobody but the helper (if given) mounts the claims
exclusive() {
  local allowed=${1:--} n
  kj -n $NS_T get deploy specpulse-hosted | python3 -I -B "$D/podcheck.py" deploy0 >/dev/null || die "deployment not at 0"
  n=$(kj -n $NS_T get pod -l $L_T | python3 -I -c 'import json,sys; print(len(json.load(sys.stdin)["items"]))') || die "app pod listing"
  [ "$n" = 0 ] || die "$n app pod(s) exist"
  kj -n $NS_T get pod | python3 -I -B "$D/podcheck.py" claims "$allowed" >/dev/null || die "claims in use"
}
helper_ok() {
  local uid
  uid=$(kj -n $NS_T get pod $HELPER | python3 -I -B "$D/podcheck.py" pod helper -) || die "helper pod"
  [ "$uid" = "$(cat "$R/helper-uid")" ] || die "helper pod was replaced"
  exclusive "$uid"
}
# 2026-12-23 (plan 2026-12-23, rounds 7 and 9): a script streamed into a pod runs there only if the pod's own sha256 of
# the bytes it received is the reviewed file's. A changed byte on the way, or in the run host's copy (dsh's home volume
# is shared with its other sessions), refuses instead of running changed code. test_boot.py pins these to the files and runs BOOT.
CLONE_SHA256=12c2f99b2373b2183093963de739cf043130c784287d62b94f6e6e72243f25d2
COLLECT_SHA256=2bed27fd4a0079b98b875d125e39b68c6f5514d2d04b6cd7e36a52d8c195f3bb
# the standalone's Metrics MCP keyring roots (read 2026-12-23: one); scan refuses unless every one was a needle (round 12)
MCP_ROOTS=1
# runs-compare.py runs here, on the run host: compare final checks it, and clone.py it imports, first
COMPARE_SHA256=e213ee8c1aa0dd83eb6a4081ec8981a2b711ccb3665598af4af9bbf93cf57763
# BOOT runs the received bytes as `python -` would: sys.argv ["-", ...], __name__ "__main__", __file__ "<stdin>".
BOOT='def _boot():
    import hashlib, sys, __main__
    s = sys.stdin.buffer.read()
    h = hashlib.sha256(s).hexdigest()
    if h != sys.argv[1]:
        sys.exit("REFUSE streamed script sha256 " + h + " is not the reviewed " + sys.argv[1])
    sys.argv[:] = ["-"] + sys.argv[2:]
    g = __main__.__dict__
    del g["_boot"]
    g["__file__"] = "<stdin>"
    exec(compile(s, "<stdin>", "exec"), g)
_boot()'
# clone.py on stdin, checked by BOOT in the pod: py <ns> <pod> <container> <command> [args...]
py() { local ns=$1 pod=$2 c=$3; shift 3; "${K[@]}" -n "$ns" exec -i "$pod" -c "$c" -- python -c "$BOOT" "$CLONE_SHA256" "$@" < "$D/clone.py"; }
# runs-collect.py the same way: rc <ns> <pod> <container> live|immutable PATH; stdout JSON, stderr its sha256
rc() { local ns=$1 pod=$2 c=$3; shift 3; "${K[@]}" -n "$ns" exec -i "$pod" -c "$c" -- python -c "$BOOT" "$COLLECT_SHA256" "$@" < "$D/runs-collect.py"; }
src() { py $NS_S "$SP" specpulse "$@"; }
# scan and transfer: not while the standalone's daily backup may run (~02:05Z); see snapshot
backup_window() { case "$(date -u +%H)" in 01|02) die "01:00Z-02:59Z is the standalone's daily backup window: run cleanup-source if the copy is still there" ;; esac; }
tgt() { py $NS_T "$TP" web "$@"; }
hlp() { helper_ok; py $NS_T $HELPER helper "$@"; }

step=${1:?step}
case "$step" in  # one step at a time; probe and busy are read-only and take no lock
  probe|busy) ;;
  *) mkdir "$R/lock" 2>/dev/null || die "another step holds $R/lock (run.sh busy says whether its holder still runs)"
     trap unlock EXIT; echo $$ > "$R/lock/pid" ;;  # the holder's pid, which busy reads
esac
case "$step" in
check)
  src_pod; tgt_pod
  src migcheck /data/specpulse.db
  tgt migcheck $WS/app.db
  size=$(src size /data/specpulse.db); [[ "$size" =~ ^[0-9]+$ ]] || die "size"
  src free /data $((size + (1 << 30)))
  bsize=$(tgt size "$BASE_DB"); [[ "$bsize" =~ ^[0-9]+$ ]] || die "base size"
  tgt free /data $((4 * size + bsize + (2 << 30)))  # staged + work + sanitized + smoke copy + precheck's migrated base
  src gate /data/specpulse.db live
  src expect /data/specpulse.db live  # 2026-12-23: run 35's state (runs 1-35, no open job; clone.py RUN_LAST, QUEUED_OK)
  tgt pending
  tgt base
  echo "CHECK OK (source $((size >> 20)) MiB with WAL)"
  ;;
snapshot)
  # the standalone's daily backup (~02:05Z) writes a full copy to the same volume, and the source's free space has no
  # room for both (2026-12-20, #2547). So the temporary copy lives only between 03:00Z and 01:00Z: snapshot starts no
  # later than 22:59Z, scan and transfer refuse from 01:00Z, and a copy still there at 00:45Z is removed with
  # cleanup-source (plans/2026-12-20-specpulse-kartra-refresh-delta.md). A standalone roll must not start meanwhile.
  case "$(date -u +%H)" in 23|00|01|02) die "23:00Z-02:59Z: too close to the standalone's daily backup, snapshot from 03:00Z" ;; esac
  src_pod
  [ ! -e "$R/d0" ] || die "this STAMP already has a snapshot"
  src gate /data/specpulse.db live
  out=$(src snapshot /data/specpulse.db "$SNAP") || { echo "$out"; die "snapshot"; }
  echo "$out"
  d0=$(sed -n 's/^digest //p' <<< "$out"); hex64 "$d0" "snapshot digest"
  src gate "$SNAP" file
  src expect "$SNAP" file || die "the snapshot is not run 35's state: cleanup-source, then report"
  [ "$(src digest "$SNAP")" = "$d0" ] || die "snapshot digest changed"
  record d0 "$d0"
  echo "SNAPSHOT OK $d0"
  ;;
scan)
  # SCAN_PRIOR (required): the source's earlier backups (space-separated /data/backups/*.db) whose stored secrets are
  # needles too. 2026-12-20: the backup from before the model account's re-key, so the revoked key is searched for in
  # the history the clone keeps. Only an explicit SCAN_PRIOR=none waives it (codex and claude review, #2547).
  read -r -a prior <<< "${SCAN_PRIOR:-}"
  if [ "${SCAN_PRIOR:-}" = none ]; then prior=()
  else [ "${#prior[@]}" -ge 1 ] || die "set SCAN_PRIOR to the pre-re-key backup(s), or SCAN_PRIOR=none to waive"; fi
  backup_window
  src_pod; [ -s "$R/d0" ] || die "no snapshot"
  [ "$(src digest "$SNAP")" = "$(cat "$R/d0")" ] || die "snapshot digest changed"
  out=$(src scan "$SNAP" ${prior[@]+"${prior[@]}"}) || { echo "$out"; die "scan"; }
  echo "$out"
  # round 12: the plan's acceptance, here rather than by reading the line: every keyring root, in every form
  for l in mcp-root-raw mcp-root-hex; do
    grep -q "'$l': $MCP_ROOTS[,}]" <<< "$out" || die "scan: the keyring's $MCP_ROOTS root(s) were not all searched for ($l)"
  done
  grep -q "'mcp-root': [1-9]" <<< "$out" || die "scan: no spelling of a keyring root was searched for"
  record scan-prior "${SCAN_PRIOR}"
  record scan-ok "$(cat "$R/d0")"
  echo "SCAN OK"
  ;;
transfer)
  need scan-ok; backup_window; src_pod; tgt_pod
  d0=$(cat "$R/d0")
  size=$(src size "$SNAP"); [[ "$size" =~ ^[0-9]+$ ]] || die "size"
  tgt free /data $((4 * size + (2 << 30)))
  tgt mkstage "$STAGE" || die "stage exists or cannot be made"
  # From here until transfer-ok is recorded, ANY exit (a die, a set -e failure, a signal) must not leave the unsanitized
  # copy on the hosted volume: one trap removes it and says whether the removal was confirmed.
  ok=0
  # Removed means: staged.db gone AND nothing of the stage left in or beside it (clone.py empty; the receiver below is
  # shell text from this host, and a changed redirection would write the copy under another name).
  drop_staged() {
    if tgt rm "$STAGE/staged.db" >&2 && tgt empty "$STAGE" >&2; then echo "transfer failed: the target's staged.db is removed and nothing of the stage is left; this STAMP is spent: cleanup-source, then a new STAMP" >&2
    else echo "transfer failed AND the removal of the target's staged.db is NOT confirmed: run cleanup-target for this STAMP now, then cleanup-source (anything it reports left: stop and decide)" >&2; fi
  }
  trap '[ "$ok" = 1 ] || drop_staged; unlock' EXIT  # keeps the step lock's release (taken before the dispatch)
  t0=$(date +%s)
  "${K[@]}" -n $NS_S exec "$SP" -c specpulse -- cat "$SNAP" \
    | "${K[@]}" -n $NS_T exec -i "$TP" -c web -- sh -c "umask 077 && cat > '$STAGE/staged.db'" \
    || die "transfer stream failed"
  d1=$(tgt digest "$STAGE/staged.db"); hex64 "$d1" "target digest"
  [ "$d1" = "$d0" ] || die "digest mismatch after transfer"
  echo "transferred in $(( $(date +%s) - t0 )) s, digest equal"
  record transfer-ok "$d0"
  ok=1; trap unlock EXIT
  src rm "$SNAP" || die "transfer recorded, but the source temp copy remains: run cleanup-source"
  echo "TRANSFER OK (source temp removed)"
  ;;
precheck)  # online, read-only: everything sanitize checks before its first write
  need transfer-ok; tgt_pod
  tgt precheck "$STAGE" "$(cat "$R/d0")"
  record precheck-ok "$(cat "$R/d0")"
  ;;
pre-down)  # just before merging the scale-down: record the running pod; nothing may be mid-provisioning
  need precheck-ok; tgt_pod
  tgt pending
  record old-uid "$TP_UID"
  echo "PRE-DOWN OK: old app pod $TP uid $TP_UID"  # the uid recorded, in the step's log too
  ;;
wait-down)
  for _ in $(seq 180); do
    # a subshell: exclusive's die is an exit, which must end only this probe, not the loop
    if (exclusive -) 2>/dev/null; then echo "DOWN: deployment at 0, no pod mounts the claims"; exit 0; fi
    sleep 5
  done
  exclusive -
  ;;
helper-up)
  need precheck-ok; [ -s "$R/old-uid" ] || die "pre-down has not run for this STAMP (wait-up needs its record)"
  exclusive -
  n=$(kj -n $NS_T get pod --field-selector metadata.name=$HELPER | python3 -I -c 'import json,sys; print(len(json.load(sys.stdin)["items"]))')
  [ "$n" = 0 ] || die "a helper pod already exists (helper-down, then helper-up)"
  "${K[@]}" apply -f "$D/helper.yaml" || die "helper apply"
  # two iSCSI attaches and possibly an image pull on a new node
  "${K[@]}" -n $NS_T wait --for=condition=Ready "pod/$HELPER" --timeout=600s || die "helper not ready in 600 s: helper-down, then helper-up"
  uid=$(kj -n $NS_T get pod $HELPER | python3 -I -B "$D/podcheck.py" pod helper -) || die "helper pod"
  record helper-uid "$uid"
  exclusive "$uid"
  echo "HELPER UP uid $uid"
  ;;
sanitize) need transfer-ok; no_outcome sanitize; hlp pending; hlp sanitize "$STAGE/staged.db" "$STAGE/sanitized.db" "$STAGE/manifest.json" "$(cat "$R/d0")" ;;
smoke)    need transfer-ok; no_outcome smoke; hlp smoke "$STAGE" ;;
install)  # install-started (synced) first: decide trusts "the workspace was never written" only without it
  need transfer-ok; no_outcome install; hlp pending
  record install-started "$(cat "$R/d0")"; sync "$R/install-started" "$R" 2>/dev/null || sync
  hlp install "$STAGE" ;;
status)   # read-only: through the helper while it exists, else through the running app's web container
  if [ -s "$R/helper-uid" ] && "${K[@]}" -n $NS_T get pod $HELPER >/dev/null 2>&1; then hlp status "$STAGE"
  else tgt_pod; tgt status "$STAGE"; fi ;;
decide)  # in the window, before #2643 is submitted: the outcome from the current state, never from a log
  need transfer-ok
  [ ! -e "$R/outcome" ] || die "outcome already recorded: $(cat "$R/outcome") (changing it is an owner decision)"
  if [ -s "$R/helper-uid" ] && "${K[@]}" -n $NS_T get pod $HELPER >/dev/null 2>&1; then helper_ok; h=1; else exclusive -; h=0; fi
  if [ ! -e "$R/install-started" ]; then
    out=original; why="install never started for this STAMP: the workspace was not written"
  elif [ "$h" = 1 ]; then
    # round 12: an install or rollback whose exec broke may still run in the helper, and its status is then transient
    py $NS_T $HELPER helper busy || die "something may still run in the helper (above): wait, then decide again"
    st=$(py $NS_T $HELPER helper status "$STAGE") || { echo "$st"; die "status"; }
    echo "$st"
    case "$st" in
      "phase published | workspace db: clone | sidecars [] | before/ yes | rollback temp no") out=clone ;;
      "phase none | workspace db: original | sidecars [] | before/ yes | rollback temp no"|\
      "phase none | workspace db: original | sidecars [] | before/ no | rollback temp no"|\
      "phase rolled-back | workspace db: original | sidecars [] | before/ yes | rollback temp no") out=original ;;
      *) die "not a complete clone or original state: stop and decide (the app stays at 0)" ;;
    esac
    why="status: $st"
  else die "install was started for this STAMP: helper-up (the app at 0), then decide from status"; fi
  record outcome "$out"; sync "$R/outcome" "$R" 2>/dev/null || sync
  echo "DECIDE OK $out ($why)"
  ;;
rollback)
  [ ! -e "$R/outcome" ] || die "an outcome is recorded ($(cat "$R/outcome")): a rollback now is an owner decision (remove the record by hand first)"
  hlp rollback "$STAGE" ;;
helper-down)
  "${K[@]}" -n $NS_T delete pod $HELPER --wait=true --timeout=120s
  echo "HELPER DOWN"
  ;;
wait-up)
  old=$(cat "$R/old-uid"); [ -n "$old" ] || die "no old uid"
  for _ in $(seq 180); do
    if res=$(kj -n $NS_T get pod -l $L_T | python3 -I -B "$D/podcheck.py" ready-new "$old" 2>/dev/null); then
      record new-pod "$res"
      echo "UP: new pod uid ${res%% *}, 2/2 ready, web 0 restarts, on the pinned image, started ${res##* }"; exit 0
    fi
    sleep 5
  done
  kj -n $NS_T get pod -l $L_T | python3 -I -B "$D/podcheck.py" ready-new "$old"
  ;;
postcheck)
  [ "$(cat "$R/outcome" 2>/dev/null)" = clone ] || die "postcheck is for the clone: the recorded outcome is $(cat "$R/outcome" 2>/dev/null || echo none)"
  [ "${NO_LAN_LOGIN:-}" != 1 ] || [ "${KCTX:-}" = in-cluster ] || die "NO_LAN_LOGIN=1 is for the in-cluster run host only"
  tgt_pod
  uid= started=
  read -r uid started < "$R/new-pod" || true  # record writes no trailing newline, so read returns 1 at EOF
  [ -n "$uid" ] && [ -n "$started" ] || die "no new-pod record (wait-up)"
  [ "$uid" = "$TP_UID" ] || die "not the pod wait-up saw"
  sleep 30  # the poll loop ticks every ready workspace every 5 s
  tgt postcheck "$STAGE" "$started"
  # NO_LAN_LOGIN=1: from dsh, whose traffic leaves as a node address outside the edge's admin tier (the scheduled 503
  # while the marker is on); the workstation makes this check, inside the tier
  lan="LAN /login 200"
  if [ "${NO_LAN_LOGIN:-}" = 1 ]; then lan="LAN /login SKIPPED (NO_LAN_LOGIN=1, the workstation makes it)"; echo "$lan"
  else
    vip=$(edge_vip) || die "the edge's address"
    code=$(curl -s -o /dev/null -w '%{http_code}' --resolve "specpulse.ai:443:$vip" https://specpulse.ai/login) || die "curl"
    [ "$code" = 200 ] || die "LAN /login $code"
  fi
  logs=$("${K[@]}" -n $NS_T logs "$TP" -c web) || die "log retrieval"
  n=$(printf '%s\n' "$logs" | grep -c -E 'Workspace tick failed|Workspace polling deferred|Traceback|Request failed' || true)
  [ "$n" = 0 ] || die "web log has $n tick/poll/request failure line(s) since start"
  # the carried secrets under the gateway's real key (an unreadable row would break every signed-in page), then the
  # carried seat: a free GET /v1/routes with the workspace's own seats file and key file
  sc=$("${K[@]}" -n $NS_T exec "$TP" -c web -- python -m specpulse.hosted secret-check "$REALM") || { echo "$sc"; die "secret-check"; }
  echo "$sc"
  grep -q "^github_token ${SECRET_FP:-310274} readable" <<< "$sc" || die "github_token is not readable with its fingerprint"
  # NO_SEAT_PROBE=1 skips the seat probe (the 2026-12-18 window: the owner asked that nothing reach a model seat)
  if [ "${NO_SEAT_PROBE:-}" = 1 ]; then
    echo "POSTCHECK OK: $lan, no failure lines, secrets readable; seat probe SKIPPED (NO_SEAT_PROBE=1) (the owner's signed-in look is the last check)"
    exit 0
  fi
  # its exit also covers the diagnostic `claude doctor`; the router seat's own probe line is the check
  probe=$("${K[@]}" -n $NS_T exec "$TP" -c web -- env SPECPULSE_SEATS_FILE="$WS/seats.toml" specpulse seat status --db "$WS/app.db" --probe 2>&1) || true
  printf '%s\n' "$probe" | grep -E '^(router|probe router)[: ]' || true
  grep -q "^probe router: passed" <<< "$probe" || die "the router seat's probe did not pass"
  echo "POSTCHECK OK: $lan, no failure lines, secrets readable, seat probe passed (the owner's signed-in look is the last check)"
  ;;
collect)  # read-only: runs-collect.py through BOOT -> $R/<side>.json, and the sha256 the pod computed -> $R/<side>.sha256
  side=${2:-}
  case "$side" in live|staged|hosted) ;; *) die "collect live|staged|hosted" ;; esac
  # the comparisons use the first collection of each side (a new snapshot is a new STAMP, with its own records)
  [ ! -e "$R/$side.json" ] || die "collect $side: $R/$side.json exists"
  case "$side" in
    live)   src_pod; set -- $NS_S "$SP" specpulse live /data/specpulse.db ;;
    staged) need transfer-ok; tgt_pod; set -- $NS_T "$TP" web immutable "$STAGE/staged.db" ;;
    hosted) tgt_pod; set -- $NS_T "$TP" web live "$WS/app.db" ;;
  esac
  rc "$@" > "$R/$side.json.tmp" 2> "$R/$side.err" || { cat "$R/$side.err" >&2; die "collect $side"; }
  pod_sha=$(sed -n 's/^sha256 \([0-9a-f]\{64\}\)$/\1/p' "$R/$side.err"); hex64 "$pod_sha" "the pod's digest"
  got=$(sha256sum "$R/$side.json.tmp" | cut -d' ' -f1)
  [ "$got" = "$pod_sha" ] || die "collect $side: the received JSON is not what the pod wrote"
  # the digest first: a crash between the two leaves no JSON, so the side can simply be collected again
  record "$side.sha256" "$pod_sha"; mv "$R/$side.json.tmp" "$R/$side.json"
  echo "COLLECT OK $side $pod_sha"
  ;;
probe)  # read-only: the target pod is found, and clone.py runs there through BOOT (the run host's check)
  tgt_pod; tgt free /data 1; echo "PROBE OK $TP"
  ;;
busy)  # read-only, no lock (crash recovery): may a step still be running in the source, the app or the helper?
  # Running pods are checked; Succeeded and Failed ones have ended; any other phase cannot say, so it refuses.
  # First the step lock: its holder records its pid; while that pid still runs run.sh here, a step is running.
  if [ -d "$R/lock" ]; then
    hp=$(cat "$R/lock/pid" 2>/dev/null || true)
    if ! [[ "$hp" =~ ^[0-9]+$ ]]; then die "the lock has no holder pid: check by hand that no run.sh step runs on this host"
    elif [ ! -e "/proc/$hp" ]; then echo "lock: stale (its holder, pid $hp, is gone)"
    elif ! cl=$( { tr '\0' ' ' < "/proc/$hp/cmdline"; } 2>/dev/null ); then die "the lock's holder pid $hp exists but cannot be read: check by hand"
    elif grep -q 'run\.sh' <<< "$cl"; then die "the step holding the lock (pid $hp) is still running on this host"
    else echo "lock: stale (pid $hp no longer runs run.sh${cl:+; it now runs: ${cl:0:60}})"; fi
  fi
  # Then this host: a killed step can leave a kubectl whose remote exec has not started, which no pod shows.
  python3 -I -B "$D/podcheck.py" local < /dev/null || die "a run.sh step or a kubectl may still run on this host (above): wait, then busy again"
  b=0
  for spec in "$NS_S $L_S specpulse" "$NS_T $L_T web"; do
    read -r ns lbl c <<< "$spec"
    pods=$(kj -n "$ns" get pod -l "$lbl" | python3 -I -c 'import json,sys; print(" ".join(i["metadata"]["name"] + "=" + (i.get("status", {}).get("phase") or "none") for i in json.load(sys.stdin)["items"]))') || die "$ns pod listing"
    for e in $pods; do
      case "${e#*=}" in
        Running) py "$ns" "${e%%=*}" "$c" busy || b=1 ;;
        Succeeded|Failed) echo "$ns pod ${e%%=*} ${e#*=}: its containers have ended" ;;
        *) echo "$ns pod ${e%%=*} phase ${e#*=}: cannot tell whether anything runs there"; b=1 ;;
      esac
    done
  done
  hs=$(kj -n $NS_T get pod --field-selector metadata.name=$HELPER | python3 -I -c 'import json,sys; print(" ".join((i.get("status", {}).get("phase") or "none") for i in json.load(sys.stdin)["items"]))') || die "helper listing"
  for ph in $hs; do
    case "$ph" in
      Running) py $NS_T $HELPER helper busy || b=1 ;;
      Succeeded|Failed) echo "helper pod $ph: nothing runs in it (before #2643: helper-down, then helper-up, replaces it)" ;;
      *) echo "helper pod phase $ph: cannot tell whether anything runs there"; b=1 ;;
    esac
  done
  [ "$b" = 0 ] || die "a step may still be running, or a pod could not be checked (above): wait, then busy again"
  echo "BUSY CHECK: idle"
  ;;
compare)  # on the run host: each JSON must still be the bytes the pod digested, right before it is read
  chk() { [ -s "$R/$1.json" ] && [ -s "$R/$1.sha256" ] || die "no $1 collection"
          [ "$(sha256sum < "$R/$1.json" | cut -d' ' -f1)" = "$(cat "$R/$1.sha256")" ] || die "$1.json is not the collected bytes"; }
  case "${2:-}" in
    live-staged) chk live; chk staged
      python3 -I -c 'import json,sys; a,b=(json.load(open(f)) for f in sys.argv[1:]); sys.exit(0 if all(a[k]==b[k] for k in ("runs","children")) else 1)' "$R/live.json" "$R/staged.json" || die "live and staged differ (runs or children)"
      echo "COMPARE OK live = staged (runs, children)" ;;
    final)
      [ "$(cat "$R/outcome" 2>/dev/null)" = clone ] || die "compare final is for the clone: the recorded outcome is $(cat "$R/outcome" 2>/dev/null || echo none)"
      [ "$(sha256sum < "$D/clone.py" | cut -d' ' -f1)" = "$CLONE_SHA256" ] || die "clone.py is not the reviewed file"
      [ "$(sha256sum < "$D/runs-compare.py" | cut -d' ' -f1)" = "$COMPARE_SHA256" ] || die "runs-compare.py is not the reviewed file"
      chk live; chk staged; chk hosted
      python3 -I -B "$D/runs-compare.py" "$R/live.json" "$R/staged.json" "$R/hosted.json" 35 33 || die "runs-compare"
      echo "COMPARE OK final" ;;
    *) die "compare live-staged|final" ;;
  esac
  ;;
cleanup) tgt_pod; tgt cleanup "$STAGE" ;;
cleanup-source)  # after a failed snapshot/scan/transfer: the source temp copy
  src_pod; src rm "$SNAP"
  ;;
cleanup-target)  # after a failed transfer whose own removal was not confirmed: the target's unsanitized staged.db
  [ ! -s "$R/transfer-ok" ] || die "transfer-ok is recorded: staged.db is this run's input (cleanup, after postcheck)"
  tgt_pod; tgt rm "$STAGE/staged.db"; tgt empty "$STAGE"  # empty refuses, naming it, if anything else is left: stop and decide
  ;;
*) die "unknown step $step" ;;
esac
