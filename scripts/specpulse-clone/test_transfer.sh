#!/usr/bin/env bash
# run.sh's transfer step against a fake kubectl: every failure after staging removes the target's staged.db (or says
# it could not), the step lock is always released, transfer-ok only on success; cleanup-target's guard. 2026-12-20: scan
# requires SCAN_PRIOR; snapshot, scan and transfer refuse in the standalone's daily backup window. 2026-12-23: scripts
# arrive only through BOOT with run.sh's pins; the stage is made by clone.py, and a removal is confirmed only when
# nothing of the stage is left; collect's digest handshake; busy and probe take no lock; KCTX.
# Run in a python:3.12 container: bash test_transfer.sh <dir of run.sh, clone.py, podcheck.py>
set -uo pipefail
SRC=$1
W=$(mktemp -d); mkdir -p "$W/bin" "$W/clone"; cp "$SRC"/run.sh "$SRC"/clone.py "$SRC"/podcheck.py "$SRC"/runs-collect.py "$SRC"/runs-compare.py "$W/clone/"
D0=$(printf 'a%.0s' $(seq 64))
export CLONE_PIN=$(sed -n 's/^CLONE_SHA256=\([0-9a-f]\{64\}\)$/\1/p' "$SRC/run.sh")
[ -n "$CLONE_PIN" ] || { echo "FAIL no CLONE_SHA256 in run.sh"; exit 1; }
export COLLECT_PIN=$(sed -n 's/^COLLECT_SHA256=\([0-9a-f]\{64\}\)$/\1/p' "$SRC/run.sh")
[ -n "$COLLECT_PIN" ] || { echo "FAIL no COLLECT_SHA256 in run.sh"; exit 1; }
# the fake pods run podcheck.py's pinned image, whatever it is
WANT=$(sed -n 's/^WANT = "\(sha256:[0-9a-f]\{64\}\)".*/\1/p' "$SRC/podcheck.py")
[ -n "$WANT" ] || { echo "FAIL no WANT in podcheck.py"; exit 1; }
# the helper pod runs the same pinned image (independent of the fake, which inherits WANT)
grep -q "image: registry.chifor.me/specpulse/specpulse@$WANT\$" "$SRC/helper.yaml" || { echo "FAIL helper.yaml image is not podcheck.py's WANT"; exit 1; }
cat > "$W/bin/kubectl" <<EOF
#!/usr/bin/env bash
# fake: SCEN=ok|digest-fails|digest-bad|digest-mismatch|stream-fails, RM=ok|fails, EMPTY=ok|left, BUSY=<ns>,
# HELPERPOD=yes, COLLECT=ok|missing|malformed|duplicate|mismatch|fails; logs to \$FAKELOG
ns=; ctx=none; args=("\$@")
for ((i=0; i<\${#args[@]}; i++)); do [ "\${args[i]}" = -n ] && ns=\${args[i+1]}; [ "\${args[i]}" = --context ] && ctx=\${args[i+1]}; done
echo "CTX \$ctx" >> "\$FAKELOG"
# the lock-holder test: the first call waits here until the test writes to the FIFO (no child process, no orphan)
if [ -n "\${FAKEBLOCK:-}" ] && [ -p "\$FAKEBLOCK" ]; then read -r _ < "\$FAKEBLOCK"; rm -f "\$FAKEBLOCK"; fi
pod() { # \$1 containers (json list) \$2 inits (json list)
  printf '{"metadata":{"name":"p-%s","uid":"u-%s"},"spec":{"containers":%s,"initContainers":%s},"status":{"phase":"'"\${PODPHASE:-Running}"'","containerStatuses":%s,"initContainerStatuses":%s}}' \
    "\$ns" "\$ns" "\$(python3 -c "import json,sys; print(json.dumps([{'name':n,'image':'r@$WANT'} for n in json.loads(sys.argv[1])]))" "\$1")" \
    "\$(python3 -c "import json,sys; print(json.dumps([{'name':n,'image':'r@$WANT'} for n in json.loads(sys.argv[1])]))" "\$2")" \
    "\$(python3 -c "import json,sys; print(json.dumps([{'name':n,'imageID':'x@$WANT','ready':True} for n in json.loads(sys.argv[1])]))" "\$1")" \
    "\$(python3 -c "import json,sys; print(json.dumps([{'name':n,'imageID':'x@$WANT'} for n in json.loads(sys.argv[1])]))" "\$2")"
}
if [[ " \$* " == *" get pod "* ]]; then
  if [[ " \$* " == *" --field-selector "* ]]; then  # the helper pod by name
    if [ "\${HELPERPOD:-}" = yes ]; then printf '{"items":[%s]}' "\$(pod '["helper"]' '[]')"; else printf '{"items":[]}'; fi
    exit 0
  fi
  if [[ " \$* " == *" specpulse-clone-helper "* ]]; then  # the helper pod by its name (helper_ok, decide, status)
    [ "\${HELPERPOD:-}" = yes ] || { echo 'Error from server (NotFound): pods "specpulse-clone-helper" not found' >&2; exit 1; }
    printf '%s' "\$(pod '["helper"]' '[]')"; exit 0
  fi
  if [ "\${WINDOW:-}" = yes ] && [ "\$ns" = specpulse-hosted ]; then  # the app at 0: no app pod; the helper, if any
    if [[ " \$* " == *" -l "* ]]; then printf '{"items":[]}'
    elif [ "\${HELPERPOD:-}" = yes ]; then printf '{"items":[%s]}' "\$(pod '["helper"]' '[]')"; else printf '{"items":[]}'; fi
    exit 0
  fi
  if [ "\$ns" = specpulse ]; then p=\$(pod '["specpulse"]' '[]'); else p=\$(pod '["web","provision"]' '["prepare"]'); fi
  if [[ " \$* " == *" -l "* ]]; then printf '{"items":[%s]}' "\$p"; else printf '%s' "\$p"; fi
  exit 0
fi
if [[ " \$* " == *" get deploy "* ]]; then  # the app Deployment: at 0 in the window
  if [ "\${WINDOW:-}" = yes ]; then printf '{"metadata":{"generation":2},"spec":{"replicas":0},"status":{"observedGeneration":2}}'
  else printf '{"metadata":{"generation":1},"spec":{"replicas":1},"status":{"observedGeneration":1,"replicas":1}}'; fi
  exit 0
fi
# exec: the command after --
for ((i=0; i<\${#args[@]}; i++)); do [ "\${args[i]}" = -- ] && break; done
cmd=("\${args[@]:i+1}")
# 2026-12-23: a script arrives only through BOOT with one of run.sh's pins. A bare python - or python -c, or another
# pin, is unexpected (exit 9), before anything is normalized.
if [ "\${cmd[0]} \${cmd[1]:-}" = "python -c" ] && [[ "\${cmd[2]}" == *"streamed script"* ]]; then
  case "\${cmd[3]}" in
    "\$CLONE_PIN") cmd=(clone.py "\${cmd[@]:4}") ;;
    "\$COLLECT_PIN") cmd=(runs-collect.py "\${cmd[@]:4}") ;;
    *) echo "BOOT without a pin of run.sh's: \${cmd[3]}" >&2; exit 9 ;;
  esac
fi
case "\${cmd[0]}" in
  cat) echo snapshot-bytes; exit 0 ;;                      # the source stream
  sh) cat > /dev/null; [ "\$SCEN" = stream-fails ] && exit 1; exit 0 ;;   # the receiver
  runs-collect.py)
    cat > /dev/null
    j='{"children": {}, "runs": {}}'; dj=\$(printf '%s\n' "\$j" | sha256sum | cut -d' ' -f1)
    case "\${COLLECT:-ok}" in
      ok) echo "\$j"; echo "sha256 \$dj" >&2 ;;
      missing) echo "\$j" ;;
      malformed) echo "\$j"; echo "sha256 xyz" >&2 ;;
      duplicate) echo "\$j"; echo "sha256 \$dj" >&2; echo "sha256 \$dj" >&2 ;;
      mismatch) echo "\$j"; echo "sha256 \$(printf x | sha256sum | cut -d' ' -f1)" >&2 ;;
      fails) echo "REFUSE mode 'life': live or immutable" >&2; exit 1 ;;
    esac ;;
  clone.py)
    cat > /dev/null
    case "\${cmd[1]}" in
      size) echo 1000 ;;
      free) echo free ok ;;
      digest)
        case "\$SCEN" in
          digest-fails) echo "error: connection lost" >&2; exit 1 ;;
          digest-bad) echo "not-a-digest" ;;
          digest-mismatch) printf 'b%.0s' \$(seq 64); echo ;;
          *) echo "$D0" ;;
        esac ;;
      rm) echo "RM \$ns \${cmd[2]}" >> "\$FAKELOG"; [ "\$RM" = fails ] && { echo "error: rm" >&2; exit 1; }; echo removed ;;
      mkstage) echo "MKSTAGE \$ns \${cmd[2]}" >> "\$FAKELOG"; echo stage made ;;
      empty) echo "EMPTY \$ns \${cmd[2]}" >> "\$FAKELOG"
        [ "\${EMPTY:-ok}" = left ] && { echo "REFUSE: left: in the stage ['ctaged.db'], beside it []"; exit 2; }; echo stage empty ;;
      busy) echo "BUSY \${args[*]:0:i}" >> "\$FAKELOG"
        [ "\${BUSY:-}" = "\$ns" ] && { echo "busy pid 7 install"; echo "REFUSE: 1 process(es) of this procedure may still be running"; exit 2; }; echo idle ;;
      status) echo "\${STATUS:-phase none | workspace db: neither (changed or migrated) | sidecars [] | before/ no | rollback temp no}" ;;
      pending) echo "nothing pending" ;;
      install) echo "INSTALL OK $D0" ;;
      scan) echo "scan values {'db-secret': 1, 'key-file': 1, 'mcp-root': 4, 'mcp-root-raw': \${MCPROOTS:-1}, 'mcp-root-hex': \${MCPROOTS:-1}} | physical match False | values containing one 0 | MCP tokens: physical False values 0 | 1 s" ;;
      *) echo "unexpected clone.py command \${cmd[1]}" >&2; exit 9 ;;
    esac ;;
  *) echo "unexpected exec \${cmd[*]}" >&2; exit 9 ;;
esac
EOF
chmod +x "$W/bin/kubectl"
# fake date: the UTC hour run.sh's backup-window guards read is FAKEHOUR (default 12); anything else is the real date
REALDATE=$(command -v date)
cat > "$W/bin/date" <<EOF
#!/usr/bin/env bash
[ "\$*" = "-u +%H" ] && { echo "\${FAKEHOUR:-12}"; exit 0; }
exec "$REALDATE" "\$@"
EOF
chmod +x "$W/bin/date"
export PATH="$W/bin:$PATH"

fails=0
run() { # scen rm step -> sets OUT, RC; fresh records per case
  local scen=$1 rm=$2 step=$3 stamp=20261215T0000${4}Z
  R=$W/clone/run-$stamp; mkdir -p "$R"; printf '%s' "$D0" > "$R/d0"; printf '%s' "$D0" > "$R/scan-ok"
  [ "${5:-}" = with-transfer-ok ] && printf '%s' "$D0" > "$R/transfer-ok"
  export FAKELOG=$W/log-$stamp; : > "$FAKELOG"
  OUT=$(SCEN=$scen RM=$rm STAMP=$stamp bash "$W/clone/run.sh" "$step" 2>&1); RC=$?
}
expect() { # name condition...
  local name=$1; shift
  if "$@"; then echo "PASS $name"; else echo "FAIL $name"; echo "$OUT" | sed 's/^/    | /'; fails=$((fails + 1)); fi
}
has() { grep -q -- "$1" <<< "$OUT"; }
rm_target() { grep -q "^RM specpulse-hosted /data/.clone-.*/staged.db$" "$FAKELOG"; }
rm_source() { grep -q "^RM specpulse /data/.clone-.*\.db$" "$FAKELOG"; }
nolock() { [ ! -e "$R/lock" ]; }
no_ok() { [ ! -e "$R/transfer-ok" ]; }

n=10
for s in digest-fails digest-bad digest-mismatch stream-fails; do
  n=$((n + 1)); run "$s" ok transfer "$n"  # one STAMP (and record directory) per case
  expect "$s: exit non-zero" test "$RC" -ne 0
  expect "$s: target staged.db removed" rm_target
  expect "$s: says removed" has "the target's staged.db is removed"
  expect "$s: no transfer-ok" no_ok
  expect "$s: lock released" nolock
  expect "$s: source copy kept (cleanup-source)" bash -c "! grep -q '^RM specpulse /' '$FAKELOG'"
done
run digest-fails fails transfer 41
expect "rm fails: exit non-zero" test "$RC" -ne 0
expect "rm fails: says NOT confirmed + cleanup-target" has "NOT confirmed: run cleanup-target"
expect "rm fails: lock released" nolock
run ok ok transfer 42
expect "ok: exit 0" test "$RC" -eq 0
expect "ok: transfer-ok recorded" test -s "$R/transfer-ok"
expect "ok: target NOT removed" bash -c "! grep -q '^RM specpulse-hosted' '$FAKELOG'"
expect "ok: source temp removed" rm_source
expect "ok: lock released" nolock
run ok ok cleanup-target 43 with-transfer-ok
expect "cleanup-target refuses after transfer-ok" test "$RC" -ne 0
expect "cleanup-target: nothing removed" bash -c "! grep -q '^RM' '$FAKELOG'"
run ok ok cleanup-target 44
expect "cleanup-target removes staged.db" rm_target
expect "cleanup-target exit 0" test "$RC" -eq 0
# 2026-12-23 (round 8): clone.py makes the stage; a removal counts only when nothing of the stage is left
run digest-fails ok transfer 45
expect "transfer: the stage is made by clone.py" grep -q "^MKSTAGE specpulse-hosted /data/.clone-.*Z$" "$FAKELOG"
expect "failed transfer: the stage is checked empty" grep -q "^EMPTY specpulse-hosted /data/.clone-.*Z$" "$FAKELOG"
EMPTY=left run digest-fails ok transfer 46
expect "something left: removal NOT confirmed" has "NOT confirmed: run cleanup-target"
expect "something left: no transfer-ok" no_ok
expect "something left: lock released" nolock
EMPTY=left run ok ok cleanup-target 47
expect "cleanup-target, something left: refuses" test "$RC" -ne 0
expect "cleanup-target, something left: names it" has "ctaged.db"
# busy: read-only and lock-free, through clone.py in the source, the app and (when it exists) the helper
stamp=20261215T000048Z; R=$W/clone/run-$stamp; mkdir -p "$R/lock"; export FAKELOG=$W/log-$stamp; : > "$FAKELOG"
sleep 0 & dead=$!; wait "$dead"; printf '%s' "$dead" > "$R/lock/pid"  # a holder that is gone
OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" busy 2>&1); RC=$?
expect "busy with a stale lock: exit 0" test "$RC" -eq 0
expect "busy: says the lock is stale" has "lock: stale (its holder, pid $dead, is gone)"
expect "busy: says idle" has "BUSY CHECK: idle"
expect "busy: leaves the stale lock alone" test -d "$R/lock"
expect "busy: checks the source and the app" bash -c "grep -q 'BUSY .*-n specpulse exec -i p-specpulse -c specpulse$' '$FAKELOG' && grep -q 'BUSY .*-n specpulse-hosted exec -i p-specpulse-hosted -c web$' '$FAKELOG'"
expect "busy: no helper, not checked" bash -c "! grep -q 'BUSY .*specpulse-clone-helper' '$FAKELOG'"
: > "$FAKELOG"
OUT=$(HELPERPOD=yes BUSY=specpulse-hosted SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" busy 2>&1); RC=$?
expect "busy, a step running: refuses" test "$RC" -ne 0
expect "busy: names the process" has "busy pid 7 install"
expect "busy: checks the helper when it exists" grep -q "BUSY .*exec -i specpulse-clone-helper -c helper$" "$FAKELOG"
expect "busy, refusing: the stale lock stays" test -d "$R/lock"
# the lock's holder still running on this host, and a lock with no holder recorded
bash -c 'exec -a run.sh sleep 30' & live=$!; sleep 0.5; printf '%s' "$live" > "$R/lock/pid"
OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" busy 2>&1); RC=$?
expect "busy, the lock's holder still runs here: refuses" test "$RC" -ne 0
expect "busy: names the holder" has "(pid $live) is still running on this host"
kill "$live"; wait "$live" 2>/dev/null
rm -f "$R/lock/pid"
OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" busy 2>&1); RC=$?
expect "busy, a lock with no holder pid: refuses" test "$RC" -ne 0
expect "busy: says to check by hand" has "no holder pid"
rmdir "$R/lock"
# a step's lock records its pid while it runs, and is released whole
stamp=20261215T000050Z; R=$W/clone/run-$stamp; mkdir -p "$R"; export FAKELOG=$W/log-$stamp; : > "$FAKELOG"
OUT=$(SCEN=ok RM=ok STAMP=$stamp bash -c 'bash "$1" cleanup-target & p=$!; wait $p' _ "$W/clone/run.sh" 2>&1); RC=$?
expect "a locked step releases the lock and its pid file" nolock
stamp=20261215T000049Z; R=$W/clone/run-$stamp; mkdir -p "$R"; export FAKELOG=$W/log-$stamp; : > "$FAKELOG"
OUT=$(PODPHASE=Failed SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" busy 2>&1); RC=$?
expect "busy: pods that are not Running are skipped" bash -c "[ $RC = 0 ] && ! grep -q '^BUSY ' '$FAKELOG'"
: > "$FAKELOG"
OUT=$(HELPERPOD=yes PODPHASE=Failed SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" busy 2>&1); RC=$?
expect "busy: a terminated helper is not exec'd, and says what replaces it" bash -c "[ $RC = 0 ] && ! grep -q '^BUSY ' '$FAKELOG' && grep -q 'helper pod Failed: nothing runs in it' <<< \"\$1\"" _ "$OUT"
# a step holds the lock with its own pid while it runs: its first kubectl call waits on a FIFO until released. Nothing
# is killed, so no orphan is left (on dsh, pid 1 never reaps one)
stamp=20261215T010059Z; R=$W/clone/run-$stamp; mkdir -p "$R"; export FAKELOG=$W/log-$stamp; : > "$FAKELOG"
F=$W/block-$stamp; mkfifo "$F"
FAKEBLOCK=$F SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" check > /dev/null 2>&1 & held=$!
for _ in $(seq 50); do [ -s "$R/lock/pid" ] && break; sleep 0.1; done
expect "a running step records its own pid in the lock" bash -c "[ \"\$(cat '$R/lock/pid')\" = $held ]"
OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" busy 2>&1); RC=$?
expect "busy while that step runs: refuses, naming it" bash -c "[ $RC != 0 ] && grep -q '(pid $held) is still running' <<< \"\$1\"" _ "$OUT"
timeout 20 sh -c "echo go > '$F'"; rel=$?
for _ in $(seq 100); do kill -0 "$held" 2>/dev/null || break; sleep 0.1; done
if kill -0 "$held" 2>/dev/null; then ended=no; kill "$held"; else ended=yes; fi
wait "$held" 2>/dev/null
expect "that step, released, ends and frees its lock" bash -c "[ $rel = 0 ] && [ $ended = yes ] && [ ! -e '$R/lock' ]"
# busy on the run host itself (round 11): a run.sh step or a kubectl still running here refuses, with no lock at all
stamp=20261215T010058Z; R=$W/clone/run-$stamp; mkdir -p "$R"; export FAKELOG=$W/log-$stamp
for name in kubectl run.sh; do
  : > "$FAKELOG"
  bash -c "exec -a $name sleep 30" & lp=$!; sleep 0.5
  OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" busy 2>&1); RC=$?
  kill "$lp"; wait "$lp" 2>/dev/null
  expect "busy: a $name still running on this host refuses, before any pod" bash -c "[ $RC != 0 ] && grep -q 'local: $lp $name' <<< \"\$1\" && ! grep -q '^BUSY ' '$FAKELOG'" _ "$OUT"
done
# round 12: a process whose text only mentions run.sh (the 00:45Z guard's shape) is not a step: busy reads idle
python3 -c 'import time; time.sleep(30)' 'while :; do bash run.sh cleanup-source; done' & gp=$!; sleep 0.5
: > "$FAKELOG"
OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" busy 2>&1); RC=$?
kill "$gp"; wait "$gp" 2>/dev/null
expect "busy: a guard-shaped text naming run.sh is not a step: idle" bash -c "[ $RC = 0 ] && grep -q 'BUSY CHECK: idle' <<< \"\$1\" && ! grep -q 'local: $gp' <<< \"\$1\"" _ "$OUT"
# busy: a phase that cannot say whether anything runs refuses
for ph in Pending Unknown; do
  : > "$FAKELOG"
  OUT=$(PODPHASE=$ph SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" busy 2>&1); RC=$?
  expect "busy: a $ph pod refuses" bash -c "[ $RC != 0 ] && grep -q 'phase $ph: cannot tell' <<< \"\$1\" && ! grep -q '^BUSY ' '$FAKELOG'" _ "$OUT"
done
OUT=$(HELPERPOD=yes PODPHASE=Unknown SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" busy 2>&1); RC=$?
expect "busy: a helper of unknown phase refuses" bash -c "[ $RC != 0 ] && grep -q 'helper pod phase Unknown: cannot tell' <<< \"\$1\"" _ "$OUT"
# probe, and KCTX (dsh, the run host, runs with KCTX=in-cluster: no --context)
for c in default in-cluster; do
  if [ "$c" = default ]; then stamp=20261215T000051Z; else stamp=20261215T000052Z; fi
  R=$W/clone/run-$stamp; mkdir -p "$R"; export FAKELOG=$W/log-$stamp; : > "$FAKELOG"
  if [ "$c" = default ]; then OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" probe 2>&1); RC=$?; want='CTX admin@ai'
  else OUT=$(KCTX=in-cluster SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" probe 2>&1); RC=$?; want='CTX none'; fi
  expect "probe ($c context): PROBE OK" bash -c "[ $RC = 0 ] && grep -q 'PROBE OK p-specpulse-hosted' <<< \"\$1\"" _ "$OUT"
  expect "probe ($c context): every kubectl call has it" bash -c "[ -s '$FAKELOG' ] && ! grep -v '^$want$' '$FAKELOG'"
done
# collect: the JSON is kept only when the pod's one digest line matches the received bytes; never twice
coll() { # COLLECT scenario, stamp seconds
  stamp=20261215T0000${2}Z; R=$W/clone/run-$stamp; mkdir -p "$R"; printf '%s' "$D0" > "$R/d0"
  export FAKELOG=$W/log-$stamp; : > "$FAKELOG"
  OUT=$(COLLECT=$1 SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" collect live 2>&1); RC=$?
}
coll ok 53
expect "collect live: exit 0" test "$RC" -eq 0
expect "collect live: the JSON and the pod's digest recorded" bash -c "[ -s '$R/live.json' ] && [ \"\$(sha256sum < '$R/live.json' | cut -d' ' -f1)\" = \"\$(cat '$R/live.sha256')\" ]"
OUT=$(COLLECT=ok SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" collect live 2>&1); RC=$?
expect "collect live twice: refuses" test "$RC" -ne 0
expect "collect live twice: says why" has "live.json exists"
s=54
for c in missing malformed duplicate mismatch fails; do
  coll "$c" "$s"; s=$((s + 1))
  expect "collect, digest $c: refuses" test "$RC" -ne 0
  expect "collect, digest $c: no JSON kept" test ! -e "$R/live.json"
  expect "collect, digest $c: lock released" nolock
done
expect "collect, a refusal in the pod: its reason is shown" has "REFUSE mode 'life'"
# compare: each JSON checked against its recorded pod digest right before it is read
stamp=20261215T000053Z; R=$W/clone/run-$stamp; export FAKELOG=$W/log-$stamp; printf '%s' "$D0" > "$R/transfer-ok"
OUT=$(COLLECT=ok SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" collect staged 2>&1); RC=$?
expect "collect staged: exit 0" test "$RC" -eq 0
OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" compare live-staged 2>&1); RC=$?
expect "compare live-staged: equal" bash -c "[ $RC = 0 ] && grep -q 'COMPARE OK live = staged' <<< \"\$1\"" _ "$OUT"
cp "$R/live.json" "$W/live.keep"; printf ' ' >> "$R/live.json"
OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" compare live-staged 2>&1); RC=$?
expect "compare: a JSON changed since its collection refuses" bash -c "[ $RC != 0 ] && grep -q 'live.json is not the collected bytes' <<< \"\$1\"" _ "$OUT"
cp "$W/live.keep" "$R/live.json"
OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" compare final 2>&1); RC=$?
expect "compare final without the outcome clone: refuses" bash -c "[ $RC != 0 ] && grep -q 'recorded outcome is none' <<< \"\$1\"" _ "$OUT"
printf clone > "$R/outcome"
OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" compare final 2>&1); RC=$?
expect "compare final without hosted: refuses" bash -c "[ $RC != 0 ] && grep -q 'no hosted collection' <<< \"\$1\"" _ "$OUT"
OUT=$(COLLECT=ok SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" collect hosted 2>&1); RC=$?
expect "collect hosted: exit 0" test "$RC" -eq 0
cp "$W/clone/runs-compare.py" "$W/rc.keep"; printf '\n' >> "$W/clone/runs-compare.py"
OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" compare final 2>&1); RC=$?
expect "compare final: a changed runs-compare.py refuses" bash -c "[ $RC != 0 ] && grep -q 'runs-compare.py is not the reviewed file' <<< \"\$1\"" _ "$OUT"
cp "$W/rc.keep" "$W/clone/runs-compare.py"
expect "compare: lock released" nolock
# decide (round 11): the outcome from the current state, recorded before #2643 is submitted; never from a log
dec() { stamp=20261215T0101${1}Z; R=$W/clone/run-$stamp; mkdir -p "$R"; printf '%s' "$D0" > "$R/d0"; printf '%s' "$D0" > "$R/transfer-ok"
  export FAKELOG=$W/log-$stamp; : > "$FAKELOG"; }
dec 01
OUT=$(WINDOW=yes SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" decide 2>&1); RC=$?
expect "decide, install never started, no helper: original" bash -c "[ $RC = 0 ] && [ \"\$(cat '$R/outcome')\" = original ] && grep -q 'DECIDE OK original' <<< \"\$1\"" _ "$OUT"
OUT=$(WINDOW=yes SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" decide 2>&1); RC=$?
expect "decide twice: refuses" bash -c "[ $RC != 0 ] && grep -q 'outcome already recorded' <<< \"\$1\"" _ "$OUT"
OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" postcheck 2>&1); RC=$?
expect "postcheck with the outcome original: refuses" bash -c "[ $RC != 0 ] && grep -q 'postcheck is for the clone' <<< \"\$1\"" _ "$OUT"
dec 02; printf '%s' "$D0" > "$R/install-started"
OUT=$(WINDOW=yes SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" decide 2>&1); RC=$?
expect "decide, install started, no helper: refuses, records nothing" bash -c "[ $RC != 0 ] && [ ! -e '$R/outcome' ] && grep -q 'install was started' <<< \"\$1\"" _ "$OUT"
dec 03
OUT=$(SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" decide 2>&1); RC=$?
expect "decide with the app up: refuses, records nothing" bash -c "[ $RC != 0 ] && [ ! -e '$R/outcome' ] && grep -q 'deployment not at 0' <<< \"\$1\"" _ "$OUT"
i=4
for st in "clone|phase published | workspace db: clone | sidecars [] | before/ yes | rollback temp no" \
          "original|phase rolled-back | workspace db: original | sidecars [] | before/ yes | rollback temp no" \
          "original|phase none | workspace db: original | sidecars [] | before/ yes | rollback temp no" \
          "-|phase published | workspace db: clone | sidecars [] | before/ yes | rollback temp yes" \
          "-|phase publishing | workspace db: clone | sidecars [] | before/ yes | rollback temp no" \
          "-|phase published | workspace db: clone | sidecars ['-wal'] | before/ yes | rollback temp no" \
          "-|phase published | workspace db: original | sidecars [] | before/ yes | rollback temp no"; do
  want=${st%%|*}; line=${st#*|}
  dec "$(printf %02d $i)"; i=$((i + 1)); printf '%s' "$D0" > "$R/install-started"; printf u-specpulse-hosted > "$R/helper-uid"
  OUT=$(WINDOW=yes HELPERPOD=yes STATUS="$line" SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" decide 2>&1); RC=$?
  if [ "$want" = - ]; then expect "decide refuses: $line" bash -c "[ $RC != 0 ] && [ ! -e '$R/outcome' ] && grep -q 'not a complete clone or original state' <<< \"\$1\"" _ "$OUT"
  else expect "decide: $line -> $want" bash -c "[ $RC = 0 ] && [ \"\$(cat '$R/outcome')\" = $want ]"; fi
done
dec 19; printf '%s' "$D0" > "$R/install-started"; printf u-specpulse-hosted > "$R/helper-uid"
OUT=$(WINDOW=yes HELPERPOD=yes BUSY=specpulse-hosted STATUS="phase none | workspace db: original | sidecars [] | before/ no | rollback temp no" SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" decide 2>&1); RC=$?
expect "decide while something still runs in the helper: refuses, records nothing" bash -c "[ $RC != 0 ] && [ ! -e '$R/outcome' ] && grep -q 'something may still run in the helper' <<< \"\$1\"" _ "$OUT"
for s in sanitize smoke install; do
  dec "2$((${#s} % 10))"; printf original > "$R/outcome"; printf u-specpulse-hosted > "$R/helper-uid"; rm -f "$R/install-started"
  OUT=$(WINDOW=yes HELPERPOD=yes SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" $s 2>&1); RC=$?
  expect "$s after decide: refuses" bash -c "[ $RC != 0 ] && [ ! -e '$R/install-started' ] && grep -q 'an outcome is recorded' <<< \"\$1\"" _ "$OUT"
done
dec 20; printf u-specpulse-hosted > "$R/helper-uid"
OUT=$(WINDOW=yes HELPERPOD=yes SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" install 2>&1); RC=$?
expect "install records install-started before it runs" bash -c "[ $RC = 0 ] && [ \"\$(cat '$R/install-started')\" = '$D0' ]"
dec 21; printf clone > "$R/outcome"; printf u-specpulse-hosted > "$R/helper-uid"
OUT=$(WINDOW=yes HELPERPOD=yes SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" rollback 2>&1); RC=$?
expect "rollback after decide: refuses (an owner decision)" bash -c "[ $RC != 0 ] && grep -q 'an outcome is recorded' <<< \"\$1\"" _ "$OUT"
# scan needs SCAN_PRIOR (2026-12-20): unset, empty or blank refuses before reaching a pod, and records nothing
fresh() { n=$((n + 1)); stamp=20261215T0000${n}Z; R=$W/clone/run-$stamp; mkdir -p "$R"; printf '%s' "$D0" > "$R/d0"
  export FAKELOG=$W/log-$stamp; : > "$FAKELOG"; }
for v in unset empty blank; do
  fresh
  case $v in
    unset) OUT=$(unset SCAN_PRIOR; SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" scan 2>&1); RC=$? ;;
    empty) OUT=$(SCAN_PRIOR="" SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" scan 2>&1); RC=$? ;;
    blank) OUT=$(SCAN_PRIOR="   " SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" scan 2>&1); RC=$? ;;
  esac
  expect "scan SCAN_PRIOR $v: refuses" test "$RC" -ne 0
  expect "scan SCAN_PRIOR $v: says why" has "set SCAN_PRIOR"
  expect "scan SCAN_PRIOR $v: no scan-ok" test ! -e "$R/scan-ok"
  expect "scan SCAN_PRIOR $v: no kubectl call" test ! -s "$FAKELOG"
  expect "scan SCAN_PRIOR $v: lock released" nolock
done
# scan's own acceptance (round 12): every keyring root was a needle, or it refuses and records no scan-ok
for v in 1 0 2; do
  stamp=20261215T01020${v}Z; R=$W/clone/run-$stamp; mkdir -p "$R"; printf '%s' "$D0" > "$R/d0"
  export FAKELOG=$W/log-$stamp; : > "$FAKELOG"
  OUT=$(MCPROOTS=$v SCAN_PRIOR=none SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" scan 2>&1); RC=$?
  if [ "$v" = 1 ]; then expect "scan: the keyring's one root searched for: SCAN OK, scan-ok" bash -c "[ $RC = 0 ] && [ -s '$R/scan-ok' ] && grep -q '^SCAN OK' <<< \"\$1\"" _ "$OUT"
  else expect "scan: $v keyring root(s) searched for, not 1: refuses, no scan-ok" bash -c "[ $RC != 0 ] && [ ! -e '$R/scan-ok' ] && grep -q 'were not all searched for' <<< \"\$1\"" _ "$OUT"; fi
done
# the daily backup window: snapshot refuses 23:00Z-02:59Z, scan and transfer 01:00Z-02:59Z, before reaching a pod
for case in "snapshot 23" "snapshot 02" "scan 01" "transfer 02"; do
  set -- $case; fresh; rm -f "$R/d0"; [ "$1" = snapshot ] || printf '%s' "$D0" > "$R/d0"; [ "$1" = transfer ] && printf '%s' "$D0" > "$R/scan-ok"
  OUT=$(FAKEHOUR=$2 SCAN_PRIOR=none SCEN=ok RM=ok STAMP=$stamp bash "$W/clone/run.sh" "$1" 2>&1); RC=$?
  expect "$1 at ${2}Z: refuses" test "$RC" -ne 0
  expect "$1 at ${2}Z: says why" has "daily backup"
  expect "$1 at ${2}Z: no kubectl call" test ! -s "$FAKELOG"
  expect "$1 at ${2}Z: lock released" nolock
done
expect "transfer at 02Z: no transfer-ok" no_ok
echo; [ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAILED"
exit "$fails"
