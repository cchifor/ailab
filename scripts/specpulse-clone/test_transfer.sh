#!/usr/bin/env bash
# run.sh's transfer step against a fake kubectl: every failure after staging removes the target's staged.db (or says
# it could not), the step lock is always released, transfer-ok only on success; cleanup-target's guard. 2026-12-20: scan
# requires SCAN_PRIOR; snapshot, scan and transfer refuse in the standalone's daily backup window.
# Run in a python:3.12 container: bash test_transfer.sh <dir of run.sh, clone.py, podcheck.py>
set -uo pipefail
SRC=$1
W=$(mktemp -d); mkdir -p "$W/bin" "$W/clone"; cp "$SRC"/run.sh "$SRC"/clone.py "$SRC"/podcheck.py "$W/clone/"
D0=$(printf 'a%.0s' $(seq 64))
export CLONE_PIN=$(sed -n 's/^CLONE_SHA256=\([0-9a-f]\{64\}\)$/\1/p' "$SRC/run.sh")
[ -n "$CLONE_PIN" ] || { echo "FAIL no CLONE_SHA256 in run.sh"; exit 1; }
# the fake pods run podcheck.py's pinned image, whatever it is
WANT=$(sed -n 's/^WANT = "\(sha256:[0-9a-f]\{64\}\)".*/\1/p' "$SRC/podcheck.py")
[ -n "$WANT" ] || { echo "FAIL no WANT in podcheck.py"; exit 1; }
# the helper pod runs the same pinned image (independent of the fake, which inherits WANT)
grep -q "image: registry.chifor.me/specpulse/specpulse@$WANT\$" "$SRC/helper.yaml" || { echo "FAIL helper.yaml image is not podcheck.py's WANT"; exit 1; }
cat > "$W/bin/kubectl" <<EOF
#!/usr/bin/env bash
# fake: SCEN=ok|digest-fails|digest-bad|digest-mismatch|stream-fails, RM=ok|fails; logs to \$FAKELOG
ns=; args=("\$@")
for ((i=0; i<\${#args[@]}; i++)); do [ "\${args[i]}" = -n ] && ns=\${args[i+1]}; done
pod() { # \$1 containers (json list) \$2 inits (json list)
  printf '{"metadata":{"name":"p-%s","uid":"u-%s"},"spec":{"containers":%s,"initContainers":%s},"status":{"phase":"Running","containerStatuses":%s,"initContainerStatuses":%s}}' \
    "\$ns" "\$ns" "\$(python3 -c "import json,sys; print(json.dumps([{'name':n,'image':'r@$WANT'} for n in json.loads(sys.argv[1])]))" "\$1")" \
    "\$(python3 -c "import json,sys; print(json.dumps([{'name':n,'image':'r@$WANT'} for n in json.loads(sys.argv[1])]))" "\$2")" \
    "\$(python3 -c "import json,sys; print(json.dumps([{'name':n,'imageID':'x@$WANT','ready':True} for n in json.loads(sys.argv[1])]))" "\$1")" \
    "\$(python3 -c "import json,sys; print(json.dumps([{'name':n,'imageID':'x@$WANT'} for n in json.loads(sys.argv[1])]))" "\$2")"
}
if [[ " \$* " == *" get pod "* ]]; then
  if [ "\$ns" = specpulse ]; then p=\$(pod '["specpulse"]' '[]'); else p=\$(pod '["web","provision"]' '["prepare"]'); fi
  if [[ " \$* " == *" -l "* ]]; then printf '{"items":[%s]}' "\$p"; else printf '%s' "\$p"; fi
  exit 0
fi
# exec: the command after --
for ((i=0; i<\${#args[@]}; i++)); do [ "\${args[i]}" = -- ] && break; done
cmd=("\${args[@]:i+1}")
# 2026-12-23: clone.py arrives through BOOT with run.sh's pin; anything else under BOOT is unexpected here
if [ "\${cmd[0]} \${cmd[1]:-}" = "python -c" ] && [[ "\${cmd[2]}" == *"streamed script"* ]]; then
  [ "\${cmd[3]}" = "\$CLONE_PIN" ] || { echo "BOOT without clone.py's pin: \${cmd[3]}" >&2; exit 9; }
  cmd=(python - "\${cmd[@]:4}")
fi
case "\${cmd[0]} \${cmd[1]:-}" in
  "python -c") exit 0 ;;                                   # mkdir of the stage
  "cat "*) echo snapshot-bytes; exit 0 ;;                  # the source stream
  "sh -c") cat > /dev/null; [ "\$SCEN" = stream-fails ] && exit 1; exit 0 ;;
  "python -")
    cat > /dev/null
    case "\${cmd[2]}" in
      size) echo 1000 ;;
      free) echo free ok ;;
      digest)
        case "\$SCEN" in
          digest-fails) echo "error: connection lost" >&2; exit 1 ;;
          digest-bad) echo "not-a-digest" ;;
          digest-mismatch) printf 'b%.0s' \$(seq 64); echo ;;
          *) echo "$D0" ;;
        esac ;;
      rm) echo "RM \$ns \${cmd[3]}" >> "\$FAKELOG"; [ "\$RM" = fails ] && { echo "error: rm" >&2; exit 1; }; echo removed ;;
      *) echo "unexpected clone.py command \${cmd[2]}" >&2; exit 9 ;;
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
