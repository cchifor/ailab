#!/usr/bin/env bash
# Behaviour of scripts/relay-agent-store.sh (relay VM-per-agent provider, relay issue 1051), with no device mapper,
# no LVM, no mount and no root:
#
#   bash scripts/tests/test-relay-agent-store.sh
#
# Every program the script calls is a stand-in that records its arguments and answers from files in a scratch
# directory. The test ABORTS unless each one resolves to its stand-in: `dmsetup remove`, `vgchange` and `umount`
# must never reach a real machine from here.
set -uo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
script="$here/../relay-agent-store.sh"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
stubs="$work/stubs"
mkdir -p "$stubs"

# One stand-in under many names. Its state is files: `mapped` (the table), `vg` (the disk it is on), `fs`, `mounted` (the
# device). The store's volume is device 252:7, the image volume in it 252:20.
cat >"$stubs/_stub" <<'STUB'
#!/usr/bin/env bash
name=$(basename "$0")
printf '%s %s\n' "$name" "$*" >>"$STATE/calls"
[ ! -e "$STATE/fail-$name" ] || exit 5
case "$name $1" in
  "dmsetup info") [ -e "$STATE/mapped" ] ;;
  "dmsetup table") cat "$STATE/mapped" ;;
  "dmsetup create") printf '%s\n' "$4" >"$STATE/mapped" ;;
  "dmsetup remove") rm -f "$STATE/mapped" ;;
  "blockdev --getsz") cat "$STATE/sectors" ;;
  "vgs --noheadings") [ -e "$STATE/vg" ] && [ -e "$STATE/mapped" ] && printf '  %s\n' "$(cat "$STATE/vg")" ;;
  "blkid -o") [ ! -e "$STATE/fs" ] || cat "$STATE/fs" ;;
  "mountpoint -x") case "$2" in /dev/pve/relay-agent-store) echo 252:7 ;; /dev/relayagent/image) echo 252:20 ;; *) exit 1 ;; esac ;;
  "mountpoint -d") [ -e "$STATE/mounted" ] && cat "$STATE/mounted" ;;
  "mount -t") echo 252:20 >"$STATE/mounted" ;;
  umount*) rm -f "$STATE/mounted" ;;
  *) exit 0 ;;
esac
STUB
programs="dmsetup lvchange blockdev udevadm vgs vgchange blkid mountpoint mount umount"
for name in $programs; do cp "$stubs/_stub" "$stubs/$name"; done
chmod +x "$stubs"/*
export PATH="$stubs:$PATH"
for name in $programs; do
  found="$(command -v "$name" || true)"
  [ "$found" = "$stubs/$name" ] || { echo "ABORT: $name resolves to '$found', not to the stand-in" >&2; exit 99; }
done

fails=0
checks=0
check() {
  local name=$1
  shift
  checks=$((checks + 1))
  if "$@"; then echo "ok   $name"; else echo "FAIL $name"; fails=$((fails + 1)); fi
}
fresh() { # fresh NAME: an empty state
  export STATE="$work/state.$1"
  mkdir -p "$STATE"
  : >"$STATE/calls"
  echo 536870912 >"$STATE/sectors"
}
run() {
  : >"$STATE/calls"
  env RELAY_AGENT_STORE_LV=pve/relay-agent-store RELAY_AGENT_STORE_DM=relayagentstore RELAY_AGENT_STORE_VG=relayagent \
    RELAY_AGENT_STORE_IMAGE_DIR=/var/lib/relay-agent-image RELAY_AGENT_STORE_TEST_ROOT="$work/root" \
    sh "$script" "$@" >"$STATE/out" 2>&1
  rc=$?
}
ours="0 536870912 linear 252:7 0"
inside=/dev/mapper/relayagentstore
called() { grep -q -F -x -- "$1" "$STATE/calls"; }
never() { ! grep -q -E -- "$1" "$STATE/calls"; }

fresh new
run start
check "a new store: mapped over the whole volume, as a plain linear device" called "dmsetup create relayagentstore --table $ours"
check "a new store: the volume is activated first" [ "$(grep -n -m1 '^lvchange --activate y pve/relay-agent-store$' "$STATE/calls" | cut -d: -f1)" -lt "$(grep -n -m1 '^dmsetup create' "$STATE/calls" | cut -d: -f1)" ]
check "a new store without a volume group: exit 0, nothing activated or mounted" [ "$rc" -eq 0 -a -z "$(grep -E '^(vgchange|mount) ' "$STATE/calls")" ]

echo $inside >"$STATE/vg"
run start
check "with a volume group and no file system: activated, not mounted, not mapped twice" called "vgchange --activate y relayagent"
check "with no file system: nothing is formatted and nothing is mounted" never '^(mount |mkfs|dmsetup create)'

echo ext4 >"$STATE/fs"
run start
check "with a file system: mounted without devices, setuid files or programs" called "mount -t ext4 -o nodev,nosuid,noexec /dev/relayagent/image $work/root/var/lib/relay-agent-image"
run start
check "a second start changes nothing" never '^(mount |dmsetup create|lvchange)'
check "a second start: exit 0" [ "$rc" -eq 0 ]

run stop
check "stop: unmounted, deactivated, unmapped, in this order" [ "$(grep -E '^(umount|vgchange|dmsetup remove)' "$STATE/calls" | cut -d' ' -f1 | tr '\n' ' ')" = "umount vgchange dmsetup " ]
check "stop: exit 0 and nothing left mapped" [ "$rc" -eq 0 -a ! -e "$STATE/mapped" ]
run stop
check "stop again: exit 0, nothing to do" [ "$rc" -eq 0 -a -z "$(grep -E '^(umount|vgchange|dmsetup remove)' "$STATE/calls")" ]

fresh busy
echo "$ours" >"$STATE/mapped"
echo $inside >"$STATE/vg"
: >"$STATE/fail-vgchange"
run stop
check "stop while a volume is in use: fails, and the device stays mapped" [ "$rc" -ne 0 -a -e "$STATE/mapped" ]

fresh nosize
echo 0 >"$STATE/sectors"
run start
check "a volume whose size cannot be read: refused, not mapped" [ "$rc" -ne 0 -a ! -e "$STATE/mapped" ]

fresh otherfs
echo "$ours" >"$STATE/mapped"
echo $inside >"$STATE/vg"
echo xfs >"$STATE/fs"
run start
check "another file system on the image volume is not mounted" never '^mount '

# What has one of the store's names and is not the store: neither used nor taken away.
untouched() { [ "$rc" -ne 0 -a -z "$(grep -E '^((umount|mount|vgchange|lvchange) |dmsetup (create|remove))' "$STATE/calls")" ]; }
for table in "0 536870912 linear 8:16 0" "0 536870912 linear 252:7 2048" "0 1024 linear 252:7 0" "0 536870912 crypt 252:7 0"; do
  for command in start stop; do
    fresh "othermap-$command-$(echo "$table" | tr ' :' '__')"
    echo "$table" >"$STATE/mapped"
    echo $inside >"$STATE/vg"
    echo 252:20 >"$STATE/mounted"
    run "$command"
    check "$command while the name is mapped to '$table': refused, nothing touched" untouched
  done
done
for command in start stop; do
  fresh "othervg-$command"
  echo "$ours" >"$STATE/mapped"
  echo /dev/sdz >"$STATE/vg"
  run "$command"
  check "$command while the volume group is on another disk: refused, nothing touched" untouched
done
fresh othermount
echo "$ours" >"$STATE/mapped"
echo $inside >"$STATE/vg"
echo ext4 >"$STATE/fs"
echo 0:51 >"$STATE/mounted"
run start
check "start while another file system is on the image directory: refused, nothing mounted" [ "$rc" -ne 0 -a -z "$(grep '^mount ' "$STATE/calls")" ]
run stop
check "stop while another file system is on the image directory: refused, nothing touched" untouched

run
check "no command: usage, exit 2" [ "$rc" -eq 2 ]
check "it holds no command that makes, formats or removes a volume" bash -c "! grep -v '^ *#' '$script' | grep -q -E 'lvcreate|vgcreate|pvcreate|mkfs|lvremove|vgremove|wipefs'"

echo
if [ "$fails" -ne 0 ]; then
  echo "$fails of $checks checks FAILED"
  exit 1
fi
echo "all $checks checks passed"
