#!/usr/bin/env bash
# Local dead-man timer for an SDN apply on a Proxmox host.
# Stage S20b of the relay VM-per-agent provider plan. Runbook: docs/runbooks/relay-agent-sdn.md.
#
# DRAFT. Never run on a host. The offline test (scripts/tests/test-relay-agent-sdn-deadman.sh) runs it against
# a scratch directory with stand-ins for systemd and ifupdown2.
#
# An SDN apply makes Proxmox rewrite /etc/network/interfaces.d/sdn and reload networking on every host of the
# cluster. If that cuts the host off, nobody can reach it to undo it, and /etc/pve is read-only without
# quorum. So before the apply the operator arms this ON EVERY HOST: it saves the SDN interfaces file and
# /etc/network/interfaces as they are now, and starts a transient systemd timer that puts both back and runs
# `ifreload -a` unless the timer is cancelled first. It needs no network, no quorum and no API. It does not
# write to /etc/pve.
#
# The main file is saved too because the reload Proxmox runs on each node is believed to move a staged
# /etc/network/interfaces.new over /etc/network/interfaces first (a pending edit from the GUI), and only then
# run `ifreload -a`. `arm` therefore REFUSES while an interfaces.new exists: the apply would activate it. If
# one appears between arming and the reload, `fire` puts the saved main file back and moves the staged file
# out of /etc/network, so that its own reload cannot apply either. It is somebody's edit: it is kept under a name with
# the time in it, and nothing here deletes it.
#
#   relay-agent-sdn-deadman.sh arm [--minutes N]
#   relay-agent-sdn-deadman.sh status      exit 0 while the timer is armed, 3 when it is not
#   relay-agent-sdn-deadman.sh cancel      stop the timer; the saved copy stays until the SDN guard of this host, if there is one,
#                                          writes its own there. An error when the timer was first
#   relay-agent-sdn-deadman.sh fire        what the timer runs; never run it by hand without reading the runbook
#
# The timer does not survive a reboot or a power loss. relay-agent-sdn-guard.timer judges the files after the next boot.
#
# DHCP and DNS on the VNet need nothing here: relay-agent-vnet-dns.service stops dnsmasq by itself when its bridge goes
# (docs/runbooks/relay-agent-vnet-dns.md).
#
# The saved copy is NOT kept under /etc/network/interfaces.d: /etc/network/interfaces sources every file there.
set -euo pipefail

UNIT=relay-agent-sdn-deadman
# RELAY_AGENT_SDN_DEADMAN_TEST_ROOT is for the offline test only: a directory that stands for `/`.
TEST_ROOT="${RELAY_AGENT_SDN_DEADMAN_TEST_ROOT:-}"
SDN_FILE="${TEST_ROOT}/etc/network/interfaces.d/sdn"
MAIN_FILE="${TEST_ROOT}/etc/network/interfaces"
STAGED_FILE="${TEST_ROOT}/etc/network/interfaces.new"
STATE_DIR="${TEST_ROOT}/var/lib/relay-agent-sdn-deadman"
DEFAULT_MINUTES=10

log() { printf '%s %s\n' "$UNIT" "$*"; }
die() {
  log "ERROR: $*" >&2
  exit 1
}

need_root() {
  [[ -n "$TEST_ROOT" ]] && return 0
  [[ "$(id -u)" == "0" ]] || die "run as root on the Proxmox host"
}

timer_active() { systemctl is-active --quiet "${UNIT}.timer"; }

self_path() {
  local self
  self="$(readlink -f "${BASH_SOURCE[0]}")"
  [[ -f "$self" ]] || die "cannot resolve this script's own path"
  printf '%s\n' "$self"
}

cmd_arm() {
  local minutes="$DEFAULT_MINUTES"
  while (($# > 0)); do
    case "$1" in
      --minutes)
        minutes="${2:-}"
        shift 2 || die "--minutes needs a value"
        ;;
      *) die "unknown argument for arm: $1" ;;
    esac
  done
  [[ "$minutes" =~ ^[0-9]+$ ]] && ((minutes >= 2 && minutes <= 30)) ||
    die "--minutes must be a whole number from 2 to 30 (the plan says 10)"
  need_root
  command -v systemd-run >/dev/null || die "systemd-run not found"
  command -v ifreload >/dev/null || die "ifreload not found: this host does not run ifupdown2"
  if timer_active; then
    die "the timer is already armed. Cancel it first; arming twice would overwrite the saved copy with a newer state"
  fi
  # Checked before anything is saved or started: with a staged file present the apply is not safe to run.
  if [[ -e "$STAGED_FILE" || -L "$STAGED_FILE" ]]; then
    die "$STAGED_FILE exists: a network change is staged on this host and the SDN apply's reload would activate it. Apply or discard it in its own change first. NOT ARMED, DO NOT APPLY."
  fi
  [[ -f "$MAIN_FILE" ]] || die "$MAIN_FILE is missing or is not a regular file. NOT ARMED, DO NOT APPLY."
  # A unit left over from an earlier run that fired or failed would make systemd-run refuse the name.
  systemctl reset-failed "${UNIT}.timer" "${UNIT}.service" >/dev/null 2>&1 || true

  (umask 077 && mkdir -p "$STATE_DIR")
  rm -f "$STATE_DIR/sdn.saved" "$STATE_DIR/sdn.state" "$STATE_DIR/fired" "$STATE_DIR/cancelled" "$STATE_DIR/interfaces.saved"
  cp -a -- "$MAIN_FILE" "$STATE_DIR/interfaces.saved"
  cmp -s -- "$MAIN_FILE" "$STATE_DIR/interfaces.saved" || die "the saved copy differs from $MAIN_FILE"
  log "saved $MAIN_FILE ($(sha256sum <"$MAIN_FILE" | cut -d' ' -f1))"
  if [[ -e "$SDN_FILE" ]]; then
    cp -a -- "$SDN_FILE" "$STATE_DIR/sdn.saved"
    cmp -s -- "$SDN_FILE" "$STATE_DIR/sdn.saved" || die "the saved copy differs from $SDN_FILE"
    echo present >"$STATE_DIR/sdn.state"
    log "saved $SDN_FILE ($(sha256sum <"$SDN_FILE" | cut -d' ' -f1))"
  else
    echo absent >"$STATE_DIR/sdn.state"
    log "$SDN_FILE does not exist now; firing would remove it"
  fi
  date -u +%Y-%m-%dT%H:%M:%SZ >"$STATE_DIR/armed-at"

  systemd-run --unit="$UNIT" --on-active="${minutes}min" --timer-property=AccuracySec=1s \
    --description="Restore the SDN interfaces file unless cancelled (relay-agent-sdn)" \
    "$(self_path)" fire --by-timer
  timer_active || die "systemd-run returned, but ${UNIT}.timer is not active. DO NOT APPLY."
  log "armed for ${minutes} minutes"
  systemctl list-timers "${UNIT}.timer" --no-pager || true
}

cmd_status() {
  if timer_active; then
    systemctl list-timers "${UNIT}.timer" --no-pager || true
    log "ARMED; saved state: $(cat "$STATE_DIR/sdn.state" 2>/dev/null || echo unknown)"
    if [[ -e "$STAGED_FILE" || -L "$STAGED_FILE" ]]; then
      log "WARNING: $STAGED_FILE appeared after arming. DO NOT APPLY: the reload would activate it."
    fi
    return 0
  fi
  log "NOT ARMED"
  if [[ -e "$STATE_DIR/fired" ]]; then
    log "it FIRED at $(cat "$STATE_DIR/fired"). Read the runbook, 'If a timer fired'."
  fi
  return 3
}

cmd_cancel() {
  need_root
  if ! timer_active; then
    log "the timer is not armed; nothing to cancel"
    if [[ -e "$STATE_DIR/fired" ]]; then
      die "it FIRED at $(cat "$STATE_DIR/fired"). Read the runbook, 'If a timer fired'."
    fi
    return 0
  fi
  # The timer may elapse in this very second, and it counts as active while its `fire` runs. Whoever moves armed-at away first
  # has decided, because a rename is one step: the timer's `fire` then does nothing, or this is no cancel.
  if [[ ! -e "$STATE_DIR/cancelled" ]] && ! mv -- "$STATE_DIR/armed-at" "$STATE_DIR/cancelled" 2>/dev/null; then
    die "NOT CANCELLED: the timer was first, and has restored the files or is doing it now. Read the runbook, 'If a timer fired'."
  fi
  systemctl stop "${UNIT}.timer"
  if timer_active; then
    die "the timer is still active after stop"
  fi
  log "cancelled. The saved copy is in $STATE_DIR, until the SDN guard of this host writes its own there"
}

cmd_fire() {
  need_root
  local state kept rc
  if [[ "${1:-}" == --by-timer ]] && ! mv -- "$STATE_DIR/armed-at" "$STATE_DIR/fired" 2>/dev/null &&
    [[ -e "$STATE_DIR/cancelled" ]]; then
    log "cancelled in the second in which the timer elapsed; nothing changed"
    return 0
  fi
  state="$(cat "$STATE_DIR/sdn.state" 2>/dev/null || true)"
  date -u +%Y-%m-%dT%H:%M:%SZ >"$STATE_DIR/fired" 2>/dev/null || true
  log "FIRING: nobody cancelled the timer; restoring the SDN and main interfaces files (saved state: ${state:-missing})"
  case "$state" in
    present) [[ -f "$STATE_DIR/sdn.saved" ]] || die "state says present, but $STATE_DIR/sdn.saved is missing; nothing changed" ;;
    absent) ;;
    *) die "no saved state in $STATE_DIR; nothing changed" ;;
  esac
  # The main file first, and on the disk, before the SDN file. When the power goes in between, the SDN file still differs, and
  # relay-agent-sdn-guard judges the apply again after the boot. A main file that differs alone is somebody's own edit to it.
  #
  # Put back what was there at arming, whether the reload replaced it with a staged file or not. A state directory written by
  # an older copy of this script has no saved main file: say so and go on.
  if [[ -f "$STATE_DIR/interfaces.saved" ]]; then
    if cmp -s -- "$STATE_DIR/interfaces.saved" "$MAIN_FILE"; then
      log "$MAIN_FILE is unchanged since arming"
    else
      cp -a -- "$STATE_DIR/interfaces.saved" "$MAIN_FILE"
      sync -- "$MAIN_FILE" || true
      log "RESTORED $MAIN_FILE: it had changed since arming"
    fi
  else
    log "WARNING: no saved copy of $MAIN_FILE in $STATE_DIR; it was left as it is"
  fi
  if [[ "$state" == present ]]; then cp -a -- "$STATE_DIR/sdn.saved" "$SDN_FILE"; else rm -f -- "$SDN_FILE"; fi
  # A staged file that appeared since arming is moved out of /etc/network, not deleted: it is somebody's edit.
  if [[ -e "$STAGED_FILE" || -L "$STAGED_FILE" ]]; then
    kept="$STATE_DIR/interfaces.new.removed-$(date -u +%Y%m%dT%H%M%SZ)"
    while [[ -e "$kept" || -L "$kept" ]]; do kept+=x; done
    # On a full disk it stays where it is: the restored files are there already, and only the reload brings the host back.
    if mv -f -- "$STAGED_FILE" "$kept"; then
      log "MOVED $STAGED_FILE to $kept: it appeared after arming"
    else
      log "WARNING: $STAGED_FILE could not be moved to $kept, and is still there: the next network reload from Proxmox activates it"
    fi
  fi
  # 89: another ifreload is running and this one did nothing (ifupdown2 3.3.0, STATUS_ALREADY_RUNNING). It may be Proxmox's own
  # after the apply, which has read the files from before. So this one has to come after it.
  for _ in {1..30}; do
    rc=0
    ifreload -a || rc=$?
    ((rc == 89)) || break
    log "another ifreload is running; asking again in 10 seconds"
    sleep 10
  done
  log "ifreload -a exited $rc"
  log "DONE. /etc/pve still holds the SDN configuration: the next SDN apply or host boot brings it back."
  log "Read the runbook, 'If a timer fired', before any SDN apply, network reload or reboot."
  return "$rc"
}

main() {
  local command="${1:-}"
  shift || true
  case "$command" in
    arm) cmd_arm "$@" ;;
    status) cmd_status ;;
    cancel) cmd_cancel ;;
    fire) cmd_fire "$@" ;;
    *)
      sed -n '2,29p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 2
      ;;
  esac
}

main "$@"
