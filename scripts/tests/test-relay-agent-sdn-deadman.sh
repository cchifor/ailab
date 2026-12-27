#!/usr/bin/env bash
# Behaviour of scripts/relay-agent-sdn-deadman.sh (relay VM provider plan, stage S20b), against a scratch
# directory that stands for `/` and stand-ins for systemctl, systemd-run and ifreload. No host, no network,
# no root. Run by the relay-agent-sdn workflow:
#
#   bash scripts/tests/test-relay-agent-sdn-deadman.sh
#
# The stand-in systemd keeps "is the timer active" in a file; "the timer elapses" is the test calling `fire`,
# which is the command the script hands to systemd-run (the test checks that too).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
script="$here/../relay-agent-sdn-deadman.sh"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

stubs="$work/stubs"
mkdir -p "$stubs"

cat >"$stubs/systemctl" <<'STUB'
#!/usr/bin/env bash
# is-active --quiet UNIT | stop UNIT | reset-failed ... | list-timers ...
echo "systemctl $*" >>"$STUB_LOG"
case "$1" in
  is-active)
    unit="${*: -1}"
    grep -qx "$unit" "$STUB_ACTIVE" 2>/dev/null
    ;;
  stop)
    unit="${*: -1}"
    if [[ -f "$STUB_ACTIVE" ]]; then
      grep -vx "$unit" "$STUB_ACTIVE" >"$STUB_ACTIVE.new" || true
      mv "$STUB_ACTIVE.new" "$STUB_ACTIVE"
    fi
    ;;
  *) : ;;
esac
STUB

cat >"$stubs/systemd-run" <<'STUB'
#!/usr/bin/env bash
echo "systemd-run $*" >>"$STUB_LOG"
[[ -n "${STUB_SYSTEMD_RUN_FAILS:-}" ]] && exit 0   # returns, but no timer appears
echo "relay-agent-sdn-deadman.timer" >>"$STUB_ACTIVE"
STUB

cat >"$stubs/ifreload" <<'STUB'
#!/usr/bin/env bash
echo "ifreload $*" >>"$STUB_LOG"
# One line for each time that another ifreload is still running: ifupdown2 then does nothing and says 89.
if [[ -s "$STUB_ROOT/busy" ]]; then
  sed -i 1d "$STUB_ROOT/busy"
  exit 89
fi
# What the SDN file held at the moment of the reload: the order "restore, then reload" is the point.
if [[ -e "$STUB_ROOT/etc/network/interfaces.d/sdn" ]]; then
  cp "$STUB_ROOT/etc/network/interfaces.d/sdn" "$STUB_ROOT/reloaded-with"
else
  echo "<absent>" >"$STUB_ROOT/reloaded-with"
fi
# The main file, and whether a staged file was still in /etc/network, at the same moment.
cp "$STUB_ROOT/etc/network/interfaces" "$STUB_ROOT/reloaded-main" 2>/dev/null || echo "<absent>" >"$STUB_ROOT/reloaded-main"
if [[ -e "$STUB_ROOT/etc/network/interfaces.new" ]]; then echo yes >"$STUB_ROOT/reloaded-staged"; else echo no >"$STUB_ROOT/reloaded-staged"; fi
exit "${STUB_IFRELOAD_EXIT:-0}"
STUB
printf '#!/usr/bin/env bash\necho "sleep $*" >>"$STUB_LOG"\n' >"$stubs/sleep"
chmod +x "$stubs"/*

fails=0
pass() { printf 'ok   %s\n' "$1"; }
fail() {
  printf 'FAIL %s\n' "$1"
  fails=$((fails + 1))
}
check() { # check NAME COMMAND...
  local name="$1"
  shift
  if "$@"; then pass "$name"; else fail "$name"; fi
}

new_root() {
  root="$work/root.$1"
  mkdir -p "$root/etc/network/interfaces.d"
  export RELAY_AGENT_SDN_DEADMAN_TEST_ROOT="$root"
  export STUB_ROOT="$root" STUB_LOG="$root/stub.log" STUB_ACTIVE="$root/active"
  : >"$STUB_LOG"
  : >"$STUB_ACTIVE"
  unset STUB_IFRELOAD_EXIT STUB_SYSTEMD_RUN_FAILS
  sdn="$root/etc/network/interfaces.d/sdn"
  main="$root/etc/network/interfaces"
  staged="$root/etc/network/interfaces.new"
  printf 'auto vmbr0\niface vmbr0 inet static\n\taddress 192.0.2.4/24\n\nsource /etc/network/interfaces.d/*\n' >"$main"
  cp "$main" "$root/main.before"
  state="$root/var/lib/relay-agent-sdn-deadman"
}
dm() { PATH="$stubs:$PATH" bash "$script" "$@"; }
rc_of() {
  set +e
  "$@" >/dev/null 2>&1
  local rc=$?
  set -e
  echo "$rc"
}

# ---- 1. No SDN file before the apply: firing removes what the apply wrote ------------------------------------
new_root absent
check "status is 3 before arming" test "$(rc_of dm status)" = 3
dm arm >/dev/null
check "arm: the timer is active" grep -qx relay-agent-sdn-deadman.timer "$STUB_ACTIVE"
check "arm: ten minutes by default" grep -q -- "--on-active=10min" "$STUB_LOG"
check "arm: the timer runs this script's fire" grep -Eq "relay-agent-sdn-deadman\.sh fire --by-timer$" "$STUB_LOG"
check "arm: state says absent" test "$(cat "$state/sdn.state")" = absent
check "status is 0 while armed" test "$(rc_of dm status)" = 0
check "arming twice is refused" test "$(rc_of dm arm)" = 1
printf 'auto agentv3\niface agentv3\n' >"$sdn" # the apply writes the file
: >"$STUB_ACTIVE"                              # the timer elapses
dm fire >/dev/null
check "fire: the SDN file is gone" test ! -e "$sdn"
check "fire: reloaded after the removal" test "$(cat "$root/reloaded-with")" = "<absent>"
check "fire: ifreload -a" grep -qx "ifreload -a" "$STUB_LOG"
check "fire: stops no unit" test "$(grep -c "^systemctl stop" "$STUB_LOG")" = 0
check "fire: marked as fired" test -s "$state/fired"
check "status is 3 after firing" test "$(rc_of dm status)" = 3
check "cancel after firing is an error" test "$(rc_of dm cancel)" = 1

# ---- 2. An SDN file exists before the apply: firing puts back exactly that file ------------------------------
new_root present
printf 'auto agentv3\niface agentv3\n\taddress 172.31.253.1/24\n' >"$sdn"
cp "$sdn" "$root/before"
dm arm --minutes 5 >/dev/null
check "arm: --minutes is passed on" grep -q -- "--on-active=5min" "$STUB_LOG"
check "arm: state says present" test "$(cat "$state/sdn.state")" = present
check "arm: the saved copy equals the file" cmp -s "$sdn" "$state/sdn.saved"
check "arm: nothing saved under interfaces.d" test "$(ls "$root/etc/network/interfaces.d" | wc -l)" = 1
check "arm: the main file is saved too" cmp -s "$main" "$state/interfaces.saved"
printf 'auto agentv1\niface agentv1\n' >>"$sdn" # the apply changes the file
grep -vx relay-agent-sdn-deadman.timer "$STUB_ACTIVE" >"$STUB_ACTIVE.new" && mv "$STUB_ACTIVE.new" "$STUB_ACTIVE"
dm fire >/dev/null
check "fire: the file is the one from before" cmp -s "$sdn" "$root/before"
check "fire: reloaded with the restored file" cmp -s "$root/reloaded-with" "$root/before"
check "fire: an unchanged main file stays as it was" cmp -s "$main" "$root/main.before"
check "fire: nothing was moved aside" test "$(find "$state" -name 'interfaces.new.removed*' | wc -l)" = 0

# ---- 3. Cancel: nothing is restored, nothing is reloaded -----------------------------------------------------
new_root cancel
printf 'before\n' >"$sdn"
dm arm >/dev/null
printf 'after\n' >"$sdn"
dm cancel >/dev/null
check "cancel: the timer is stopped" test "$(grep -c relay-agent-sdn-deadman.timer "$STUB_ACTIVE")" = 0
check "cancel: the applied file stays" test "$(cat "$sdn")" = after
check "cancel: no reload" test "$(grep -c '^ifreload' "$STUB_LOG")" = 0
check "cancel: the saved copy stays for the record" test "$(cat "$state/sdn.saved")" = before
check "cancel twice is not an error" test "$(rc_of dm cancel)" = 0
dm fire --by-timer >/dev/null                  # the timer elapsed in the second of the cancel, and its fire comes last
check "cancel first: the timer's fire restores nothing" test "$(cat "$sdn")" = after
check "cancel first: and reloads nothing" test "$(grep -c '^ifreload' "$STUB_LOG")" = 0
dm fire >/dev/null
check "fire by hand after a cancel restores the saved copy" test "$(cat "$sdn")" = before

# The other way round: `fire` is running, and systemd still calls the timer active.
new_root late
printf 'before\n' >"$sdn"
dm arm >/dev/null
printf 'after\n' >"$sdn"
dm fire --by-timer >/dev/null
check "the timer first: cancel is refused" test "$(rc_of dm cancel)" = 1
check "the timer first: the file is the one from before" test "$(cat "$sdn")" = before
# Both at once: a cancel that succeeds keeps the change, one that is refused has it taken back. Nothing between.
wrong=0
for _ in $(seq 25); do
  : >"$STUB_ACTIVE"
  printf 'before\n' >"$sdn"
  dm arm >/dev/null
  printf 'after\n' >"$sdn"
  dm fire --by-timer >/dev/null 2>&1 &
  if [[ "$(rc_of dm cancel)" == 0 ]]; then want=after; else want=before; fi
  wait "$!" || true
  [[ "$(cat "$sdn")" == "$want" ]] || wrong=$((wrong + 1))
done
check "both at once, 25 times: the answer of cancel is what happened" test "$wrong" = 0

# ---- 4. Refusals ---------------------------------------------------------------------------------------------
new_root refusals
check "fire with no saved state changes nothing and fails" test "$(rc_of dm fire)" = 1
check "fire with no saved state does not reload" test "$(grep -c '^ifreload' "$STUB_LOG")" = 0
check "arm takes no zone" test "$(rc_of dm arm --zone agentz3)" = 1
check "arm refuses 0 minutes" test "$(rc_of dm arm --minutes 0)" = 1
check "arm refuses 60 minutes" test "$(rc_of dm arm --minutes 60)" = 1
check "arm refuses an unknown argument" test "$(rc_of dm arm --force)" = 1
check "a refused arm starts no timer" test "$(grep -c '^systemd-run' "$STUB_LOG")" = 0
export STUB_SYSTEMD_RUN_FAILS=1
check "arm fails if no timer appears" test "$(rc_of dm arm)" = 1
unset STUB_SYSTEMD_RUN_FAILS
check "no command prints usage and exits 2" test "$(rc_of dm)" = 2

# ---- 5. A failing reload is reported, after the file was restored --------------------------------------------
new_root reloadfails
printf 'before\n' >"$sdn"
dm arm >/dev/null
printf 'after\n' >"$sdn"
: >"$STUB_ACTIVE"
export STUB_IFRELOAD_EXIT=7
check "fire returns ifreload's exit status" test "$(rc_of dm fire)" = 7
check "fire restored the file before the failing reload" test "$(cat "$sdn")" = before

# Another ifreload is still running, Proxmox's own after the apply for example: it has read the files from before.
new_root busy
printf 'before\n' >"$sdn"
dm arm >/dev/null
printf 'after\n' >"$sdn"
: >"$STUB_ACTIVE"
seq 2 >"$root/busy"
check "fire waits for another ifreload" test "$(rc_of dm fire)" = 0
check "fire: and reloads the restored file after it" cmp -s "$root/reloaded-with" "$sdn"
seq 1000 >"$root/busy"
: >"$STUB_LOG"
check "fire does not wait for ever, and says so" test "$(rc_of dm fire)" = 89
check "fire: it waits for five minutes at most, and the guard gives it ten" test "$(grep -cx 'sleep 10' "$STUB_LOG")" -le 30

# ---- 6. A staged /etc/network/interfaces.new: the apply's reload would activate it ------------------------------
new_root staged
printf 'auto vmbr0\niface vmbr0 inet static\n\taddress 192.0.2.99/24\n' >"$staged"
check "arm refuses while interfaces.new exists" test "$(rc_of dm arm)" = 1
check "the refusal names the file" bash -c 'PATH="$1:$PATH" bash "$2" arm 2>&1 | grep -q "interfaces.new exists"' _ "$stubs" "$script"
check "a refused arm starts no timer (staged)" test "$(grep -c '^systemd-run' "$STUB_LOG")" = 0
check "a refused arm saves nothing" test ! -e "$state/interfaces.saved"
check "a refused arm leaves the staged file alone" test -s "$staged"
rm -f "$staged"
check "arm works once the staged file is gone" test "$(rc_of dm arm)" = 0

# ---- 7. The reload activated a staged file that appeared after arming: firing undoes that too -------------------
new_root activated
printf 'before\n' >"$sdn"
dm arm >/dev/null
check "arm: the saved main file equals the file" cmp -s "$main" "$state/interfaces.saved"
printf 'after\n' >"$sdn"                                       # the apply rewrites the SDN file,
printf 'auto vmbr0\niface vmbr0 inet manual\n' >"$main"       # its reload moved a staged file over the main file,
printf 'auto vmbr0\niface vmbr0 inet dhcp\n' >"$staged"       # and somebody staged one more edit
cp "$staged" "$root/staged.copy"
check "status warns about a staged file while armed" bash -c 'PATH="$1:$PATH" bash "$2" status | grep -q "appeared after arming"' _ "$stubs" "$script"
: >"$STUB_ACTIVE"
dm fire >/dev/null
check "fire: the main file is the one from before" cmp -s "$main" "$root/main.before"
check "fire: the SDN file is the one from before" test "$(cat "$sdn")" = before
check "fire: the staged file left /etc/network" test ! -e "$staged"
check "fire: the staged file is kept for the record" cmp -s "$(find "$state" -name 'interfaces.new.removed-*')" "$root/staged.copy"
check "fire: reloaded with the restored main file" cmp -s "$root/reloaded-main" "$root/main.before"
check "fire: no staged file at the reload" test "$(cat "$root/reloaded-staged")" = no
dm arm >/dev/null
check "arm: the staged file of an earlier firing is still kept" cmp -s "$(find "$state" -name 'interfaces.new.removed-*')" "$root/staged.copy"
printf 'one more edit\n' >"$staged"
: >"$STUB_ACTIVE"
dm fire >/dev/null
check "fire: a second staged file is kept beside the first" test "$(find "$state" -name 'interfaces.new.removed-*' | wc -l)" = 2
check "fire: and the first one is what it was" test "$(find "$state" -name 'interfaces.new.removed-*' -exec cmp -s {} "$root/staged.copy" \; -print | wc -l)" = 1
printf 'an edit that cannot be moved\n' >"$staged"
rm -f "$root/reloaded-main"
printf '#!/usr/bin/env bash\nexit 1\n' >"$stubs/mv"          # a full disk
chmod +x "$stubs/mv"
check "fire: a staged file that cannot be moved is said" bash -c 'PATH="$1:$PATH" bash "$2" fire 2>&1 | grep -q "WARNING: .*interfaces.new could not be moved"' _ "$stubs" "$script"
rm -f "$stubs/mv"
check "fire: and the network is reloaded all the same" cmp -s "$root/reloaded-main" "$root/main.before"

# ---- 8. A state directory from before the main file was saved: the SDN file is still restored ------------------
new_root oldstate
printf 'before\n' >"$sdn"
dm arm >/dev/null
rm -f "$state/interfaces.saved"
printf 'after\n' >"$sdn"
: >"$STUB_ACTIVE"
check "fire without a saved main file still succeeds" test "$(rc_of dm fire)" = 0
check "fire without a saved main file restored the SDN file" test "$(cat "$sdn")" = before
check "fire without a saved main file left the main file" cmp -s "$main" "$root/main.before"

# ---- 9. No main file at all: not a host this script knows ------------------------------------------------------
new_root nomain
rm -f "$main"
check "arm refuses without /etc/network/interfaces" test "$(rc_of dm arm)" = 1
check "a refused arm starts no timer (no main file)" test "$(grep -c '^systemd-run' "$STUB_LOG")" = 0

if ((fails > 0)); then
  echo "$fails check(s) failed"
  exit 1
fi
echo "all checks passed"
