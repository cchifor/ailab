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
# out of /etc/network, so that its own reload cannot apply either.
#
#   relay-agent-sdn-deadman.sh arm [--minutes N] [--zone ZONE]...
#   relay-agent-sdn-deadman.sh status      exit 0 while the timer is armed, 3 when it is not
#   relay-agent-sdn-deadman.sh cancel      stop the timer; the saved copy stays for the record
#   relay-agent-sdn-deadman.sh fire        what the timer runs; never run it by hand without reading the runbook
#
# --zone names an SDN zone this apply creates. When the timer fires, `dnsmasq@ZONE.service` is stopped if it
# was not running when the timer was armed, because its bridge is about to go.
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
  local minutes="$DEFAULT_MINUTES" zones=() zone
  while (($# > 0)); do
    case "$1" in
      --minutes)
        minutes="${2:-}"
        shift 2 || die "--minutes needs a value"
        ;;
      --zone)
        zone="${2:-}"
        shift 2 || die "--zone needs a value"
        [[ "$zone" =~ ^[a-z][a-z0-9]{0,7}$ ]] || die "zone '$zone' is not an SDN zone id"
        zones+=("$zone")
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
  rm -f "$STATE_DIR/sdn.saved" "$STATE_DIR/sdn.state" "$STATE_DIR/zones" "$STATE_DIR/fired" \
    "$STATE_DIR/interfaces.saved" "$STATE_DIR/interfaces.new.removed"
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
  : >"$STATE_DIR/zones"
  for zone in ${zones[@]+"${zones[@]}"}; do
    if systemctl is-active --quiet "dnsmasq@${zone}.service"; then
      log "dnsmasq@${zone}.service already runs; firing would leave it running"
    else
      echo "$zone" >>"$STATE_DIR/zones"
    fi
  done
  date -u +%Y-%m-%dT%H:%M:%SZ >"$STATE_DIR/armed-at"

  systemd-run --unit="$UNIT" --on-active="${minutes}min" --timer-property=AccuracySec=1s \
    --description="Restore the SDN interfaces file unless cancelled (relay-agent-sdn)" \
    "$(self_path)" fire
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
  systemctl stop "${UNIT}.timer"
  if timer_active; then
    die "the timer is still active after stop"
  fi
  log "cancelled. The saved copy stays in $STATE_DIR"
}

cmd_fire() {
  need_root
  local state zone rc=0
  state="$(cat "$STATE_DIR/sdn.state" 2>/dev/null || true)"
  date -u +%Y-%m-%dT%H:%M:%SZ >"$STATE_DIR/fired" 2>/dev/null || true
  log "FIRING: nobody cancelled the timer; restoring the SDN and main interfaces files (saved state: ${state:-missing})"
  case "$state" in
    present)
      [[ -f "$STATE_DIR/sdn.saved" ]] || die "state says present, but $STATE_DIR/sdn.saved is missing; nothing changed"
      cp -a -- "$STATE_DIR/sdn.saved" "$SDN_FILE"
      ;;
    absent)
      rm -f -- "$SDN_FILE"
      ;;
    *)
      die "no saved state in $STATE_DIR; nothing changed"
      ;;
  esac
  # The main file: put back what was there at arming, whether the reload replaced it with a staged file or
  # not. A state directory written by an older copy of this script has no saved main file; the SDN file was
  # restored above, so go on and say so.
  if [[ -f "$STATE_DIR/interfaces.saved" ]]; then
    if cmp -s -- "$STATE_DIR/interfaces.saved" "$MAIN_FILE"; then
      log "$MAIN_FILE is unchanged since arming"
    else
      cp -a -- "$STATE_DIR/interfaces.saved" "$MAIN_FILE"
      log "RESTORED $MAIN_FILE: it had changed since arming"
    fi
  else
    log "WARNING: no saved copy of $MAIN_FILE in $STATE_DIR; it was left as it is"
  fi
  # A staged file that appeared since arming is moved out of /etc/network, not deleted: it is somebody's edit.
  if [[ -e "$STAGED_FILE" || -L "$STAGED_FILE" ]]; then
    mv -f -- "$STAGED_FILE" "$STATE_DIR/interfaces.new.removed"
    log "MOVED $STAGED_FILE to $STATE_DIR/interfaces.new.removed: it appeared after arming"
  fi
  # Reload first: getting the host's own interfaces back matters more than a clean dnsmasq stop.
  ifreload -a || rc=$?
  log "ifreload -a exited $rc"
  if [[ -s "$STATE_DIR/zones" ]]; then
    while IFS= read -r zone; do
      [[ "$zone" =~ ^[a-z][a-z0-9]{0,7}$ ]] || continue
      systemctl stop "dnsmasq@${zone}.service" || log "could not stop dnsmasq@${zone}.service"
      log "stopped dnsmasq@${zone}.service"
    done <"$STATE_DIR/zones"
  fi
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
    fire) cmd_fire ;;
    *)
      sed -n '2,28p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 2
      ;;
  esac
}

main "$@"
