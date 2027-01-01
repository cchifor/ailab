#!/bin/sh
# relay-agent-store - map the fixed-size store of the Relay agent VMs and bring up the volume group inside it.
# Relay VM-per-agent provider, relay issue 1051. docs/runbooks/relay-agent-bootstrap.md, "The store".
#
# DRAFT. Never run on a host. Installed as /usr/local/sbin/relay-agent-store, with its unit, by
# scripts/relay-agent-owner-bootstrap.sh; run only by relay-agent-store.service, which passes the four names.
#
# WHY A MAPPED DEVICE. The store is one thin volume of fixed size in the host's thin pool: its size is the cap.
# The volume group for agent disks lives inside it. LVM does not look for physical volumes on its own logical
# volumes (`scan_lvs = 0`, which stays as it is, because switching it on would show the host the volume groups
# INSIDE every guest's disk). A plain device-mapper mapping over that one volume is not a logical volume, so LVM
# reads this volume group and no other.
#
#   start   map the volume, activate the volume group if it exists, mount the image volume if it has a file system.
#           Every part that is already done is left alone, so `systemctl reload` runs the same command.
#   stop    unmount, deactivate, unmap. A volume that is in use stays, and the command fails.
#
# It creates, formats and removes nothing. A failure here takes the agent storages offline and nothing else: the
# unit is required by no other unit.
#
# WHAT IS THE STORE'S is told by what it is, never by its name: the mapped device by its table (this volume, all of it), the
# volume group by the device it is on, the mount by the device that is mounted. Anything else under one of these names is
# neither used nor taken away: the command says so and fails.
set -eu

LV="${RELAY_AGENT_STORE_LV:?}"        # <vg>/<volume> the store is
DM="${RELAY_AGENT_STORE_DM:?}"        # name of the mapped device
VG="${RELAY_AGENT_STORE_VG:?}"        # the volume group inside it
IMAGE_DIR="${RELAY_AGENT_STORE_IMAGE_DIR:?}"
IMAGE_DEV="/dev/$VG/image"
# Test seam: a scratch directory that stands for `/`.
ROOT_DIR="${RELAY_AGENT_STORE_TEST_ROOT:-}"

say() { printf 'relay-agent-store: %s\n' "$*"; }
refuse() { say "REFUSED: $*" >&2; exit 1; }

# The one table the store has. `mountpoint -x` prints the major:minor number of a device, the form dmsetup answers in.
table() {
  sectors="$(blockdev --getsz "/dev/$LV")" && number="$(mountpoint -x "/dev/$LV")" || sectors=""
  case "$sectors" in
    '' | 0 | *[!0-9]*) refuse "cannot read the size of /dev/$LV" ;;
  esac
  echo "0 $sectors linear $number 0"
}
mapped() {
  dmsetup info "$DM" >/dev/null 2>&1 || return 1
  want="$(table)" || exit 1
  [ "$(dmsetup table "$DM")" = "$want" ] || refuse "$DM maps something else than the volume $LV"
}
vg_exists() {
  on="$(vgs --noheadings -o pv_name "$VG" 2>/dev/null | tr -d ' ')"
  [ -n "$on" ] || return 1
  [ "$on" = "/dev/mapper/$DM" ] || refuse "the volume group $VG is on $on, not on $DM"
}
mounted() {
  on="$(mountpoint -d "$ROOT_DIR$IMAGE_DIR" 2>/dev/null)" || return 1
  [ "$on" = "$(mountpoint -x "$IMAGE_DEV" 2>/dev/null)" ] || refuse "another file system is mounted on $IMAGE_DIR"
}

case "${1:-}" in
  start)
    if mapped; then
      say "$DM is mapped already"
    else
      lvchange --activate y "$LV"
      want="$(table)"
      dmsetup create "$DM" --table "$want"
      say "$DM is mapped over $LV ($want)"
    fi
    udevadm settle --timeout=30 || true
    if ! vg_exists; then
      say "no volume group $VG yet"
      exit 0
    fi
    vgchange --activate y "$VG"
    if mounted; then
      say "$IMAGE_DIR is mounted already"
    elif [ "$(blkid -o value -s TYPE "$IMAGE_DEV" 2>/dev/null || true)" = ext4 ]; then
      mkdir -p "$ROOT_DIR$IMAGE_DIR"
      mount -t ext4 -o nodev,nosuid,noexec "$IMAGE_DEV" "$ROOT_DIR$IMAGE_DIR"
      say "$IMAGE_DIR is mounted"
    else
      say "the image volume has no file system yet"
    fi
    ;;
  stop)
    if mapped; then
      if vg_exists; then
        if mounted; then umount "$ROOT_DIR$IMAGE_DIR"; fi
        vgchange --activate n "$VG"
      fi
      dmsetup remove --retry "$DM"
    fi
    say "$DM is unmapped"
    ;;
  *)
    echo "usage: relay-agent-store start|stop" >&2
    exit 2
    ;;
esac
