#!/usr/bin/env bash
set +x # never trace: nothing here may reach a terminal log by accident
# relay-agent-owner-bootstrap.sh - the ONE-TIME owner bootstrap of the Relay agent VM automation.
# Relay VM-per-agent provider, relay issue 1051. Runbook: docs/runbooks/relay-agent-bootstrap.md.
#
# Run as root ON a Proxmox host, once the owner approved it, from the tree of one commit of main that
# scripts/relay_agent_host_run.py brings there. It is the root of trust of everything that is automatic
# afterwards, and the only code that acts as root@pam:
#
#   relay-agent-owner-bootstrap.sh [options] preflight           read the cluster; say what would be refused
#   relay-agent-owner-bootstrap.sh [options] host                EVERY host: packages, pinned key, pull timer
#   relay-agent-owner-bootstrap.sh [options] identity            THE node of identity.yaml: pools, roles, users, the
#                                                                capped store and its storages, tokens and ACLs;
#                                                                it also reports the public facts of the hosts (below)
#   relay-agent-owner-bootstrap.sh [options] host-facts          report the public facts alone (a renewed CA)
#   relay-agent-owner-bootstrap.sh [options] rotate TOKEN [--retire-old]
#   relay-agent-owner-bootstrap.sh [options] verify              read back; compare with the plan
#   relay-agent-owner-bootstrap.sh [options] teardown [--host-only]
#
# Options (before the subcommand):
#   --dry-run                  print every command it would run and change nothing (it still READS the host)
#   --identity FILE            default kubernetes/infra/relay-agent-identity/identity.yaml of this checkout
#   --vnets FILE               default kubernetes/infra/relay-agent-sdn/vnets.yaml of this checkout
#   --site FILE                default kubernetes/infra/relay-agent-identity/site.yaml of this checkout (the size of
#                              a guest)
#   --expect-fingerprint HEX   host: the key's SHA-256 fingerprint as the owner read it from OpenBao, never from the
#                              forge: for a host that does not reach OpenBao. Without it `host` asks OpenBao itself.
#   --replace-key              host: allow replacing a pinned key that differs (a deliberate key rotation)
#
# WHICH KEY IT PINS: the one this repository pins, docs/keys/relay-agent-host-release.pub, and no other. No option names
# another file: a key gets onto a host by a reviewed pull request. The pull wrapper compares the host's copy with the
# one on the mirror's main in every run.
#
# WHAT IT READS FROM: the identity file through `scripts/relay_agent_identity.py plan`, which refuses while any
# decision in it is null. This script holds no name, address, VMID or privilege of its own.
#
# WHAT IT CHECKS, so that nobody reads it by hand first (`preflight`, and `identity` before its first change):
# every privilege name, node, VMID, storage id, SDN name and the next-id range against the cluster; each agent /24
# against the corosync rings and every host's addresses and routes; memory and thin pool against `capacity` of
# identity.yaml; that the running kernel was not built without a kind of table the outer filter needs; that OpenBao
# answers. With its login to OpenBao `identity` also reads the applier's logins, the release signer's login and the
# state passphrases, BEFORE the first change on the host.
# It reads the PUBLIC FACTS that would otherwise be copied by hand: the certificate of this cluster's CA
# (/etc/pve/pve-root-ca.pem), after the node's API answered with a certificate it signed, and the networks of the
# corosync rings and of migration. `preflight` prints them; `identity`, `rotate` and `host-facts` write them to
# OpenBao (af/relay-agent-iac/host-facts), and the automation opens the pull request that commits them
# (docs/runbooks/relay-agent-automation.md, "Host facts").
# It records the packet filter, addresses and routes as they are BEFORE this work, once, under
# /var/lib/relay-agent-bootstrap/before, and prints the rule sets.
# `host` installs only packages that the host does not have, and none when apt would change or remove one that is there for them.
# It ends with the output of `pvecm status`, in a dry run too: a person reads there whether the Proxmox cluster has its quorum
# before the next host is touched. After that come the checks of scripts/edge/smoke.py for a Proxmox host, run from this one: what
# it reaches at the edge, and what is refused. They are anonymous requests that change nothing. The script decides nothing by either.
#
# IT CREATES NO PROXMOX TOKEN while the merge rule of this repository's main is not enough: scripts/relay_agent_merge_rule.py
# reads the rule on the forge and holds what the owner decided is enough. `identity` and `rotate` ask it before anything is
# changed, and only when there is a token to create. `identity` asks through scripts/relay_agent_final_cut.py, which also
# compares the files of this work with the final reviewed cut, as they were when only the owner began to approve them.
#
# SECRETS. Four exist, and none ever reaches an argument, an exported variable, a file or the journal:
#   - for `host`, a token of the cluster's ServiceAccount relay-agent-release-key-read, good for ten minutes. The library logs
#     in to OpenBao with it, reads the public half of the key that signs releases with the one request that login is good for,
#     and shows the login to nobody, not even to this script;
#   - a forge token of the owner's own session (scope read:repository), to read that rule. It is asked for with a no-echo
#     prompt before the OpenBao token, used for one read and forgotten; the owner deletes it in the forge;
#   - for `identity`, `rotate` and `host-facts`, a token of the ServiceAccount relay-agent-iac-bootstrap, read with a
#     no-echo prompt from stdin. This script logs in to OpenBao with it, over verified TLS, keeps that login in an
#     unexported shell variable, and hands it to the HTTP client on a pipe. It is revoked when the run ends, however it ends;
#   - each new Proxmox token secret. `pveum user token add ... --output-format json` is piped straight into
#     scripts/relay_agent_bootstrap_lib.py, which builds `user@realm!id=secret` in memory and writes it to
#     OpenBao KV v2. If that write is not confirmed, the token just minted is removed again.
# OpenBao: its address, its CA and the addresses its name stands for come from this checkout
# (ansible/roles/openbao_agent), so nothing is typed. RELAY_AGENT_OPENBAO_ADDR (https://host[:port]),
# RELAY_AGENT_OPENBAO_CA (a CA file) and RELAY_AGENT_OPENBAO_CONNECT (one IP address: where the connection goes
# when this host's DNS does not know the name) replace them. The certificate is verified for the name either way:
# no /etc/hosts line is needed, and there is no insecure mode.
#
# IT NEVER TOUCHES A GUEST. No `qm`, no `pct`; a pool or a store that still holds a guest stays. The only volume it
# makes or removes is the store of identity.yaml, storage.dedicated (docs/runbooks/relay-agent-bootstrap.md).
#
# A RUN THAT IS CUT OFF is run again. The one exception: apt was installing a package, and then the next run refuses (the runbook,
# "On every host"). One run at a time on a host (a lock the kernel gives back). Before a Proxmox token is made, its name and its
# end date are on the disk, without any secret; the record goes when OpenBao confirmed the delivery. A token whose record is
# still there is replaced by the next run, and a token is removed only when its end date is the recorded one.
#
# Exit: 0 done; 1 verify or preflight found a difference; 2 refused, nothing changed; 3 a step failed part-way
# (run it again: every step is idempotent); 4 teardown left something behind on purpose (it says what).
set -euo pipefail
set +a
umask 077
ulimit -c 0 2>/dev/null || true
case $- in *x*) echo "refusing to run traced" >&2; exit 2 ;; esac

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
LIB="$HERE/relay_agent_bootstrap_lib.py"
PLANNER="$HERE/relay_agent_identity.py"
MERGE_RULE="$HERE/relay_agent_merge_rule.py"
FINAL_CUT="$HERE/relay_agent_final_cut.py"
# Test seam, as in scripts/relay-agent-sdn-deadman.sh: a scratch directory that stands for `/`. With it set the
# script does not insist on being root. It changes no rule about secrets.
ROOT_DIR="${RELAY_AGENT_BOOTSTRAP_TEST_ROOT:-}"
ETC="$ROOT_DIR/etc/relay-agent-host"
STATE_HOME="$ROOT_DIR/var/lib/relay-agent-bootstrap"
UNIT_DIR="$ROOT_DIR/etc/systemd/system"
# Where the committed OpenBao address and CA are. In a test they are the test's own files or nothing: a test can
# then never reach the estate's OpenBao by leaving a variable unset.
OPENBAO_DEFAULTS="$REPO/ansible/roles/openbao_agent/defaults/main.yml"
OPENBAO_CA="$REPO/ansible/roles/openbao_agent/files/ailab-root-ca.crt"
PVE_CA="$ROOT_DIR/etc/pve/pve-root-ca.pem"
RELEASE_KEY="$REPO/docs/keys/relay-agent-host-release.pub" # the key this repository pins; no option replaces it
API_CONNECT="" # where the node's API is asked: its own address. In a test, only where the test says.
if [ -n "$ROOT_DIR" ]; then
  OPENBAO_DEFAULTS="$ROOT_DIR/openbao-defaults.yml"
  OPENBAO_CA="$ROOT_DIR/openbao-ca.crt"
  RELEASE_KEY="$ROOT_DIR/committed-release.pub"
  if [ -f "$ROOT_DIR/merge-rule.py" ]; then MERGE_RULE="$ROOT_DIR/merge-rule.py" FINAL_CUT="$ROOT_DIR/merge-rule.py"; fi
  API_CONNECT="127.0.0.1:1"
  if [ -f "$ROOT_DIR/pve-api-connect" ]; then API_CONNECT="$(cat "$ROOT_DIR/pve-api-connect")"; fi
fi

say() { printf '%s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() { local code=$1; shift; printf 'REFUSED: %s\n' "$*" >&2; exit "$code"; }

USAGE="usage: relay-agent-owner-bootstrap.sh [--dry-run] [--identity FILE] [--vnets FILE] [--site FILE] [--expect-fingerprint HEX] [--replace-key] preflight|host|identity|host-facts|rotate TOKEN [--retire-old]|verify|teardown [--host-only]"

DRY=""; IDENTITY="$REPO/kubernetes/infra/relay-agent-identity/identity.yaml"
VNETS="$REPO/kubernetes/infra/relay-agent-sdn/vnets.yaml"
SITE="$REPO/kubernetes/infra/relay-agent-identity/site.yaml"
EXPECT_FP=""; REPLACE_KEY=""
CMD=""; ROTATE_TOKEN=""; RETIRE_OLD=""; HOST_ONLY=""
while [ $# -gt 0 ]; do
  case $1 in
    --dry-run) DRY=1 ;;
    --identity | --vnets | --site | --expect-fingerprint)
      [ $# -ge 2 ] || die 2 "$1 needs a value; $USAGE"
      case $1 in
        --identity) IDENTITY=$2 ;;
        --vnets) VNETS=$2 ;;
        --site) SITE=$2 ;;
        --expect-fingerprint) EXPECT_FP=$2 ;;
      esac
      shift ;;
    --replace-key) REPLACE_KEY=1 ;;
    --retire-old) RETIRE_OLD=1 ;;
    --host-only) HOST_ONLY=1 ;;
    -*) die 2 "unknown option $1; $USAGE" ;;
    *)
      if [ -z "$CMD" ]; then CMD=$1
      elif [ "$CMD" = rotate ] && [ -z "$ROTATE_TOKEN" ]; then ROTATE_TOKEN=$1
      else die 2 "unexpected argument $1; $USAGE"; fi ;;
  esac
  shift
done
case $CMD in
  preflight | host | identity | host-facts | verify | teardown) ;;
  rotate) [ -n "$ROTATE_TOKEN" ] || die 2 "rotate needs the token's name; $USAGE" ;;
  *) die 2 "$USAGE" ;;
esac
[ -z "$RETIRE_OLD" ] || [ "$CMD" = rotate ] || die 2 "--retire-old belongs to rotate"
[ -z "$HOST_ONLY" ] || [ "$CMD" = teardown ] || die 2 "--host-only belongs to teardown"

PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import json, ssl' >/dev/null 2>&1; then PY=$c; break; fi
done
[ -n "$PY" ] || die 2 "no working python3"
[ -f "$LIB" ] && [ -f "$PLANNER" ] || die 2 "run this from a complete checkout of ailab (scripts/ is incomplete)"
if [ -z "$ROOT_DIR" ] && [ "$(id -u)" != 0 ]; then die 2 "run as root on the Proxmox host"; fi

WORK="$(mktemp -d)"
BAO_TOKEN=""; declare +x BAO_TOKEN
PENDING_USER=""; PENDING_TOKEN=""; PENDING_EXPIRE=""; BLOCKED=""; FAILED_STEP=""; LOCAL=""; REREAD=""; SHOW_END=""

lib() { "$PY" "$LIB" "$@"; }

take_lock() { # one run at a time on this host; the kernel gives the lock back when the run ends, however it ends
  need_tools flock
  mkdir -p "$ROOT_DIR/run"
  exec 9>>"$ROOT_DIR/run/relay-agent-bootstrap.lock"
  flock -n 9 || die 2 "another run of this script is under way on this host. Nothing was changed"
}

# remove_pending: takes away the token this run made and did not deliver, and no other one of that name. Only `finish` calls it:
# nothing cuts it off there. The record of the token stays, and the next run replaces what could not be removed here. A signal to this
# script alone is heard only when the delivery is over: a token that OpenBao confirmed stays then, and its record too.
remove_pending() {
  [ -n "$PENDING_TOKEN" ] || return 0
  if [ -e "$WORK/delivered" ]; then
    say "the token $PENDING_USER!$PENDING_TOKEN was delivered before this run ended, so it stays. The same command again replaces it"
    return 0
  fi
  local user=$PENDING_USER token=$PENDING_TOKEN made=0
  PENDING_USER=""; PENDING_TOKEN=""
  pvesh get /access/users --full 1 --output-format json | lib token-made --token "$user!$token" --expire "$PENDING_EXPIRE" || made=$?
  case $made in
    0)
      say "removing the token $user!$token: its secret was not delivered, so it is useless and must not stay"
      pveum user token remove "$user" "$token" || made=2 ;;
    1) say "this run made no token $user!$token: nothing is removed" ;;
  esac
  [ "$made" -le 1 ] || warn "$user!$token was not removed. Run the same command again: it replaces it"
}

revoke_bao_token() {
  [ -n "$BAO_TOKEN" ] || return 0
  # Best effort: the token lives ten minutes at most either way.
  if printf '%s\n' "$BAO_TOKEN" | lib bao-revoke-self --addr "${RELAY_AGENT_OPENBAO_ADDR:-}" \
    --ca-file "${RELAY_AGENT_OPENBAO_CA:-}" --connect-to "${RELAY_AGENT_OPENBAO_CONNECT:-}"; then :; else warn "the OpenBao token was not revoked; it expires by itself"; fi
  BAO_TOKEN=""
}

# show_quorum: at the end of `host`, for the person who decides about the next host. It only reads. Nothing here is decided by
# what it says, and the exit status is the same when it cannot be read.
show_quorum() {
  local said code=0
  said=$(timeout -k 5 20 pvecm status </dev/null 2>&1) || code=$?
  say "---- pvecm status ----"
  [ -z "$said" ] || say "$said"
  # It was read when the line is there. The exit does not say it: without a quorum the line says `No`, and pvecm ends with 2.
  case $'\n'$said in
    *$'\n'Quorate:*) ;;
    *) say "pvecm status COULD NOT BE READ (exit $code): nobody knows from this run whether the cluster has its quorum" ;;
  esac
  say "---- pvecm status: end ----"
}

# show_edge: what the edge answers THIS host, against what its registry has for a Proxmox host (the tier `agent`). The checks are those of
# scripts/edge/smoke.py of this commit: anonymous GETs to the edge, and nothing is written. This is for a person as well: nothing is
# decided by it, and the exit status is the same whatever it says. It takes 65 s at most. scripts/relay_agent_host_run.py ends a run
# after 1700 s, and that time is for the work and not for this: so the edge is asked only in the first EDGE_BEFORE_S of the run.
EDGE_BEFORE_S=1600
show_edge() {
  local checks="" said code=0
  say "---- edge smoke, from this host ----"
  if [ "$SECONDS" -ge "$EDGE_BEFORE_S" ]; then
    say "THE EDGE WAS NOT ASKED: this run has taken $SECONDS s, and what is left of its time is for its end"
  elif ! command -v curl >/dev/null 2>&1; then
    say "THE EDGE WAS NOT ASKED: this host has no curl"
  elif ! "$PY" -c 'import yaml' >/dev/null 2>&1; then
    say "THE EDGE WAS NOT ASKED: this host has no python3-yaml, and the registry of the edge cannot be read without it"
  elif ! checks=$("$PY" -B "$REPO/scripts/edge/smoke.py" --as agent --emit-sh </dev/null) || [ "${checks%%$'\n'*}" != "#!/bin/sh" ]; then
    say "THE EDGE WAS NOT ASKED: scripts/edge/smoke.py gave no checks. Nobody knows from this run what this host reaches there"
  else
    said=$(timeout -k 5 60 sh -c "$checks" </dev/null 2>&1) || code=$?
    [ -z "$said" ] || say "$said"
    if [ "$code" -ne 0 ] || [ "${said##*$'\n'}" != "all passed" ]; then
      say "THE EDGE DID NOT ANSWER THIS HOST AS ITS REGISTRY SAYS, or not within 60 s (exit $code). What this run did on the host is not changed by that"
    fi
  fi
  say "---- edge smoke: end ----"
}

finish() {
  local code=$?
  # The work is over and has its exit code. A signal that comes after the next line ends neither the cleaning up nor what is shown after
  # it, and changes no code. While it cleans up, a signal is ignored, and by the programs it starts as well: a second Ctrl-C, or a terminal
  # that is gone, and what is still to be removed is removed all the same. One that comes before that line still ends it here: then the
  # login ends by itself, and the next run replaces a token that was not delivered.
  trap '' INT TERM HUP PIPE
  trap - EXIT
  set +e
  remove_pending
  revoke_bao_token
  rm -rf "$WORK"
  # For what is shown it does nothing here and is not handed on: `timeout` ends those programs with a signal.
  trap : INT TERM HUP PIPE
  if [ -n "$SHOW_END" ]; then
    show_quorum
    show_edge
  fi
  exit "$code"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

# ---- inputs ----------------------------------------------------------------------------------------------------------

load_plan() {
  [ -f "$IDENTITY" ] || die 2 "no identity file $IDENTITY"
  "$PY" -c 'import yaml' >/dev/null 2>&1 || die 2 "python3-yaml is missing: run \`host\` first (it installs it)"
  # The planner refuses a file with a null in it, and prints every finding.
  if ! "$PY" "$PLANNER" plan --file "$IDENTITY" --vnets "$VNETS" --site "$SITE" >"$WORK/plan.raw.json"; then
    die 2 "the identity file is not complete: every decision above is recorded by pull request first. Nothing was called"
  fi
  lib plan-check <"$WORK/plan.raw.json" >"$WORK/plan.json" || die 2 "the identity plan was refused. Nothing was called"
}

need_openbao() { # the committed address, CA and connection address, unless the caller names others
  local line candidates=""
  if [ -z "${RELAY_AGENT_OPENBAO_CA:-}" ] && [ -f "$OPENBAO_CA" ]; then RELAY_AGENT_OPENBAO_CA=$OPENBAO_CA; fi
  if [ -z "${RELAY_AGENT_OPENBAO_ADDR:-}" ] && [ -f "$OPENBAO_DEFAULTS" ]; then
    lib openbao-target --defaults "$OPENBAO_DEFAULTS" >"$WORK/openbao" || die 2 "the committed OpenBao address cannot be read. Nothing was called"
    while IFS= read -r line || [ -n "$line" ]; do
      line=${line%$'\r'}
      if [ -z "${RELAY_AGENT_OPENBAO_ADDR:-}" ]; then RELAY_AGENT_OPENBAO_ADDR=$line; else candidates="$candidates $line"; fi
    done <"$WORK/openbao"
  fi
  check_openbao_settings
  # Without a name server that knows OpenBao, the first of its committed addresses that answers is used.
  if [ -z "${RELAY_AGENT_OPENBAO_CONNECT:-}" ] && [ -n "$candidates" ]; then
    for line in $candidates; do
      if openbao_answers "$line" >/dev/null 2>&1; then RELAY_AGENT_OPENBAO_CONNECT=$line; break; fi
    done
  fi
}

openbao_answers() { # openbao_answers [IP]: a health read, with the certificate verified and no token
  lib bao-reach --addr "$RELAY_AGENT_OPENBAO_ADDR" --ca-file "$RELAY_AGENT_OPENBAO_CA" --connect-to "${1:-}"
}

check_openbao_settings() {
  [ -n "${RELAY_AGENT_OPENBAO_ADDR:-}" ] || die 2 "RELAY_AGENT_OPENBAO_ADDR is not set (https://host[:port] of OpenBao). Nothing was called"
  case $RELAY_AGENT_OPENBAO_ADDR in https://*) ;; *) die 2 "RELAY_AGENT_OPENBAO_ADDR must be https://host[:port]; there is no insecure mode. Nothing was called" ;; esac
  [ -n "${RELAY_AGENT_OPENBAO_CA:-}" ] || die 2 "RELAY_AGENT_OPENBAO_CA is not set (the CA file of OpenBao's certificate). Nothing was called"
  [ -f "$RELAY_AGENT_OPENBAO_CA" ] || die 2 "RELAY_AGENT_OPENBAO_CA=$RELAY_AGENT_OPENBAO_CA is not a file. Nothing was called"
}

# need_node: these subcommands read and make volumes on ONE host, the node identity.yaml names.
need_node() {
  local node
  node=$(lib node --plan "$WORK/plan.json") || die 2 "the plan names no node. Nothing was changed"
  node=${node%$'\r'}
  [ "$(hostname)" = "$node" ] || die 2 "run $CMD on $node, the node identity.yaml names (this is $(hostname)). Nothing was changed"
  LOCAL=1
}

# capture_before: the packet filter, forwarding, addresses and routes of this host before this work changes any.
# Recorded once and never overwritten: a second run after the outer table is loaded must not call that "before".
capture_before() {
  local dir="$STATE_HOME/before" name
  if [ -n "$DRY" ]; then say "DRY-RUN: record the rule sets, forwarding, addresses and routes of this host in $dir (once)"; return 0; fi
  if [ -f "$dir/complete" ]; then say "before: recorded in $dir on $(cat "$dir/complete"); left as it is"; return 0; fi
  mkdir -p "$dir"
  chmod 0700 "$STATE_HOME" "$dir"
  capture "$dir/nft-ruleset.txt" nft --stateless list ruleset
  capture "$dir/iptables-save.txt" iptables-save
  capture "$dir/ip6tables-save.txt" ip6tables-save
  capture "$dir/forwarding.txt" sysctl net.ipv4.ip_forward net.ipv4.conf.all.forwarding net.ipv6.conf.all.forwarding
  capture "$dir/address.json" ip -json address show
  capture "$dir/route.json" ip -json route show table all
  sync "$dir"/*
  date -u +%Y-%m-%dT%H:%M:%SZ >"$dir/complete"
  say "before: this host's rule sets as they are now, also in $dir (they carry no secret; the pull request shows them)"
  for name in nft-ruleset.txt iptables-save.txt ip6tables-save.txt forwarding.txt; do
    say "---- before: $name ----"
    cat "$dir/$name"
  done
  say "---- before: end ----"
}

capture() { # capture FILE COMMAND...: a missing program is written down as such; a failing one stops the run
  local file=$1
  shift
  if ! command -v "$1" >/dev/null 2>&1; then printf '# %s is not installed on this host\n' "$1" >"$file"; return 0; fi
  "$@" >"$file.new" || die 3 "could not record the state before: $*"
  mv -f "$file.new" "$file"
}

need_tools() {
  local tool
  for tool in "$@"; do
    command -v "$tool" >/dev/null 2>&1 || die 2 "no $tool on this machine: this runs on a Proxmox host"
  done
}

# collect_state KIND: run the read-only calls of KIND; their JSON answers become $WORK/state/<key>.json.
collect_state() {
  local line key config
  local -a f local_flag=()
  [ -z "$LOCAL" ] || local_flag=(--local)
  rm -rf "$WORK/state"
  mkdir -p "$WORK/state"
  lib reads "$1" --plan "$WORK/plan.json" "${local_flag[@]}" >"$WORK/reads"
  while IFS= read -r line <&3 || [ -n "$line" ]; do
    line=${line%$'\r'}
    [ -n "$line" ] || continue
    IFS=$'\x1f' read -r -a f <<<"$line"$'\x1f'
    key=${f[0]}
    if ! "${f[@]:1}" >"$WORK/state/$key.json" 3<&- 9>&-; then
      # A token that does not exist has no permissions to read: verify then reports it as missing.
      case $key in
        permissions.*) rm -f "$WORK/state/$key.json" ;;
        *) die 3 "could not read the host: ${f[*]:1}" ;;
      esac
    fi
  done 3<"$WORK/reads"
  for line in "$STATE_HOME"/next-id.saved.json "$STATE_HOME"/pending.*.json; do
    if [ -f "$line" ]; then cp "$line" "$WORK/state/"; fi
  done
  if [ -n "$LOCAL" ]; then
    # The two files of the store, compared byte for byte with what this checkout renders, and whether the unit is enabled.
    if [ -L "$UNIT_DIR/multi-user.target.wants/relay-agent-store.service" ]; then : >"$WORK/state/file.enabled"; fi
    if [ -f "$ROOT_DIR/usr/local/sbin/relay-agent-store" ]; then cp "$ROOT_DIR/usr/local/sbin/relay-agent-store" "$WORK/state/file.relay-agent-store"; fi
    if [ -f "$UNIT_DIR/relay-agent-store.service" ]; then cp "$UNIT_DIR/relay-agent-store.service" "$WORK/state/file.relay-agent-store.service"; fi
    # What the running kernel was built with. Its package puts the file there.
    config="$ROOT_DIR/boot/config-$(uname -r)"
    if [ -f "$config" ]; then cp "$config" "$WORK/state/file.kernel-config"; fi
  fi
}

show() { # show WORD ARGV...: one command, quoted so that it can be read back
  local word=$1 text
  shift
  text=$(printf '%q ' "$@")
  say "$word ${text% }"
}

# read_facts: the public facts of the hosts, checked and printed; $WORK/host-facts.json holds them.
read_facts() {
  lib host-facts --plan "$WORK/plan.json" --state "$WORK/state" --ca "$PVE_CA" --out "$WORK/host-facts.json" --connect "$API_CONNECT"
}

deliver_facts() {
  printf '%s\n' "$BAO_TOKEN" | lib deliver-facts --facts "$WORK/host-facts.json" --addr "$RELAY_AGENT_OPENBAO_ADDR" \
    --ca-file "$RELAY_AGENT_OPENBAO_CA" --connect-to "${RELAY_AGENT_OPENBAO_CONNECT:-}" \
    || die 2 "the host facts were not written to OpenBao. Nothing was changed on the host"
}

# read_bao_token [host-facts]: logs in to OpenBao with the cluster's token from stdin. The login is checked before anything
# else happens (for that one path only)
read_bao_token() {
  local -a what=(--plan "$WORK/plan.json")
  [ -z "${1:-}" ] || what+=(--only "$1")
  local login=""
  BAO_TOKEN=""
  if [ -t 0 ]; then printf 'Token of the ServiceAccount relay-agent-iac-bootstrap (ten minutes); it is not shown: ' >&2; fi
  IFS= read -rs login || true
  if [ -t 0 ]; then printf '\n' >&2; fi
  [ -n "$login" ] || die 2 "no token of the cluster was given. Nothing was changed"
  BAO_TOKEN=$(printf '%s\n' "$login" | lib bao-login --addr "$RELAY_AGENT_OPENBAO_ADDR" --ca-file "$RELAY_AGENT_OPENBAO_CA" \
    --connect-to "${RELAY_AGENT_OPENBAO_CONNECT:-}") || { BAO_TOKEN=""; die 2 "OpenBao did not let the bootstrap log in. Nothing was changed"; }
  BAO_TOKEN=${BAO_TOKEN%$'\r'} login=""
  printf '%s\n' "$BAO_TOKEN" | lib bao-check --addr "$RELAY_AGENT_OPENBAO_ADDR" --ca-file "$RELAY_AGENT_OPENBAO_CA" \
    --connect-to "${RELAY_AGENT_OPENBAO_CONNECT:-}" "${what[@]}" >"$WORK/bao-check" || die 2 "OpenBao cannot take this bootstrap. Nothing was changed"
  cat "$WORK/bao-check"
}

# hold_main identity|rotate: no Proxmox token is created while the merge rule of main does not read back as enough. Before
# the first ones, the files of this work must also have been the reviewed ones when only the owner began to approve them.
hold_main() {
  local token=""
  if [ -t 0 ]; then printf 'Forge token of your own session, scope read:repository (it reads the merge rule of main); it is not shown: ' >&2; fi
  IFS= read -rs token || true
  if [ -t 0 ]; then printf '\n' >&2; fi
  local -a ask=("$FINAL_CUT" compare)
  [ "$1" != rotate ] || ask=("$MERGE_RULE" read)
  printf '%s\n' "$token" | "$PY" "${ask[@]}" || die 2 "main is not held well enough for a Proxmox token to exist. Nothing was changed"
}

# release_key_of_openbao: is the key this repository pins the one OpenBao signs with? The file came by a pull request, and
# so did the fingerprint that request shows. This asks the vault, with a login that can read this one public key, once, and do
# nothing else. The library logs in and reads in one process.
release_key_of_openbao() {
  local name pinned token=""
  [ -f "$RELEASE_KEY" ] || die 2 "this checkout pins no release key ($RELEASE_KEY is missing): the pull request that commits it is merged first. Nothing was changed"
  pinned=$(lib fingerprint "$RELEASE_KEY") || die 2 "$RELEASE_KEY is not one ECDSA P-256 public key. Nothing was changed"
  name=$(sed -n 's/^  signing_key: *\([a-z0-9-]*\) *\(#.*\)\{0,1\}$/\1/p' "$SITE") || name=""
  [ -n "$name" ] || die 2 "$SITE names no release.signing_key. Nothing was changed"
  need_openbao
  if [ -t 0 ]; then printf 'Token of the ServiceAccount relay-agent-release-key-read (ten minutes); it is not shown: ' >&2; fi
  IFS= read -rs token || true
  if [ -t 0 ]; then printf '\n' >&2; fi
  [ -n "$token" ] || die 2 "no token of the cluster was given. Nothing was changed"
  EXPECT_FP=$(printf '%s\n' "$token" | lib bao-release-fingerprint --name "$name" --addr "$RELAY_AGENT_OPENBAO_ADDR" \
    --ca-file "$RELAY_AGENT_OPENBAO_CA" --connect-to "${RELAY_AGENT_OPENBAO_CONNECT:-}") || die 2 "OpenBao did not show the key $name. Nothing was changed"
  EXPECT_FP=${EXPECT_FP%$'\r'} pinned=${pinned%$'\r'} token=""
  say "SHA-256 fingerprint of the key this repository pins: $pinned"
  say "SHA-256 fingerprint of the key OpenBao signs with:   $EXPECT_FP"
  [ "$EXPECT_FP" = "$pinned" ] || die 2 "OpenBao signs with ANOTHER key than this repository pins. Do not pin it. Nothing was changed"
}

cmd_host_facts() {
  load_plan
  need_openbao
  need_tools "${NODE_TOOLS[@]}"
  need_node
  collect_state identity
  read_facts || die 2 "the facts of the hosts cannot be reported. Nothing was changed"
  if [ -n "$DRY" ]; then
    say "DRY-RUN: would write these facts to openbao af/relay-agent-iac/host-facts; no token was asked for"
    return 0
  fi
  read_bao_token host-facts
  deliver_facts
  revoke_bao_token
}

# keep FILE: standard input becomes FILE, whole or not at all, and is on the disk when this returns. It says itself when it
# fails: its callers run where `set -e` does not.
keep() {
  mkdir -p "$STATE_HOME" && chmod 0700 "$STATE_HOME" && cat >"$1.new" && sync "$1.new" && mv -fT "$1.new" "$1" && sync "$STATE_HOME"
}

# put MODE SOURCE FILE: FILE of the root file system, whole or as it was, and on the disk before it has its name: a power cut
# leaves no empty key or unit behind. It says itself when it fails, as `keep` does.
put() {
  mkdir -p "$(dirname "$3")" && install -m "$1" "$2" "$3.new" && sync "$3.new" && mv -fT "$3.new" "$3"
}

grant() { # grant TOKEN [PATH ROLE PROPAGATE]...: the ACL rows of one token
  local token=$1 word="+"
  [ -z "$DRY" ] || word="DRY-RUN:"
  shift
  while [ $# -ge 3 ]; do
    show "$word" pveum acl modify "$1" --tokens "$token" --roles "$2" --propagate "$3"
    [ -n "$DRY" ] || pveum acl modify "$1" --tokens "$token" --roles "$2" --propagate "$3" || return 1
    shift 3
  done
}

# mint NAME USER TOKENID EXPIRE COMMENT MOUNT PATH FIELD [PATH ROLE PROPAGATE]...: make the token, give it its rows and deliver its
# secret, as one pipe. The last line says that it has its rows: without it nothing is delivered, and OpenBao keeps what it has.
# A mark that cannot be written does not make a delivery a failed one: OpenBao holds the token then.
mint() {
  local name=$1 user=$2 token=$3 expire=$4 comment=$5 mount=$6 path=$7 field=$8
  local record="$STATE_HOME/pending.$user.$token.json"
  local -a rc
  shift 8
  if [ -n "$DRY" ]; then
    show "DRY-RUN:" pveum user token add "$user" "$token" --privsep 1 --expire "$expire" --comment "$comment" --output-format json
    grant "$user!$token" "$@"
    say "DRY-RUN:   | deliver '$user!$token=<secret>' to openbao $mount/$path field $field (never shown, never stored here)"
    return 0
  fi
  printf '{"token": "%s!%s", "expire": %s}\n' "$user" "$token" "$expire" | keep "$record" \
    || die 3 "$record could not be written, so the token $name was not made"
  say "+ pveum user token add $user $token --privsep 1 --expire $expire ... | deliver to openbao $mount/$path"
  rm -f "$WORK/delivered" # the mark of the token before this one
  PENDING_EXPIRE=$expire
  PENDING_USER=$user
  PENDING_TOKEN=$token
  set +e
  {
    printf '%s\n' "$BAO_TOKEN"
    pveum user token add "$user" "$token" --privsep 1 --expire "$expire" --comment "$comment" --output-format json \
      && grant "$user!$token" "$@" >&2 && printf '\ngranted\n'
  } | { lib deliver --addr "$RELAY_AGENT_OPENBAO_ADDR" --ca-file "$RELAY_AGENT_OPENBAO_CA" \
    --connect-to "${RELAY_AGENT_OPENBAO_CONNECT:-}" --mount "$mount" --path "$path" --field "$field" --expect "$user!$token" \
      && { : >"$WORK/delivered" || true; }; }
  rc=("${PIPESTATUS[@]}")
  set -e
  if [ "${rc[0]}" -ne 0 ] || [ "${rc[1]}" -ne 0 ]; then # `finish` removes the token
    die 3 "token $name was not delivered to OpenBao (pveum exit ${rc[0]}, delivery exit ${rc[1]}). Run the same command again"
  fi
  PENDING_USER=""
  PENDING_TOKEN=""
  rm -f "$record" || die 3 "token $name was delivered, and $record could not be removed. Run the same command again: it makes the token anew"
}

save_next_id() { # the range from BEFORE the bootstrap, kept once: teardown puts it back
  if [ -n "$DRY" ]; then say "DRY-RUN: record the current next-id range ($1) in $STATE_HOME/next-id.saved.json"; return 0; fi
  [ ! -f "$STATE_HOME/next-id.saved.json" ] || return 0
  printf '{"value": %s}\n' "$1" | keep "$STATE_HOME/next-id.saved.json"
}

# run_steps FILE: carry out (or, with --dry-run, print) the steps the library derived.
run_steps() {
  local line count=0 found
  local -a f
  while IFS= read -r line <&3 || [ -n "$line" ]; do
    line=${line%$'\r'}
    [ -n "$line" ] || continue
    IFS=$'\x1f' read -r -a f <<<"$line"$'\x1f'
    case ${f[0]} in
      run)
        count=$((count + 1))
        if [ -n "$DRY" ]; then
          show "DRY-RUN:" "${f[@]:1}"
        else
          show "+" "${f[@]:1}"
          # No input: a program that asks (LVM, before it writes over something) is answered no.
          if ! "${f[@]:1}" </dev/null 3<&- 9>&-; then FAILED_STEP="${f[*]:1}"; return 3; fi
        fi ;;
      reread) # carry_out goes on from here
        if [ -z "$DRY" ]; then REREAD=1; return 0; fi
        say "DRY-RUN: read ${f[1]}; what is left to do is derived from that" ;;
      empty) # before a file system is made: the device itself is read, because mkfs asks nobody here and lsblk may be behind
        if [ -n "$DRY" ]; then say "DRY-RUN: blkid -p ${f[1]}: go on only if it holds nothing"; else
          found=0
          blkid -p "${f[1]}" </dev/null 3<&- 9>&- || found=$?
          if [ "$found" -ne 2 ]; then FAILED_STEP="${f[1]} holds something already, or it cannot be read: nothing is formatted"; return 3; fi
        fi ;;
      mint)
        count=$((count + 1))
        mint "${f[@]:1}" ;;
      install) # NAME DEST MODE: a file the library rendered
        count=$((count + 1))
        if [ -n "$DRY" ]; then say "DRY-RUN: install ${f[2]} (mode ${f[3]})"; else
          say "+ install ${f[2]}"
          if ! put "${f[3]}" "$WORK/render/${f[1]}" "$ROOT_DIR${f[2]}"; then FAILED_STEP="install ${f[2]}"; return 3; fi
        fi ;;
      uninstall)
        count=$((count + 1))
        if [ -n "$DRY" ]; then say "DRY-RUN: remove ${f[1]}"; else
          say "+ remove ${f[1]}"
          if ! rm -f "$ROOT_DIR${f[1]}"; then FAILED_STEP="remove ${f[1]}"; return 3; fi
        fi ;;
      save-next-id)
        if ! save_next_id "${f[1]}"; then FAILED_STEP="record the next-id range from before"; return 3; fi ;;
      note) say "note: ${f[1]}" ;;
      blocked)
        BLOCKED=1
        say "LEFT IN PLACE: ${f[1]}" ;;
      *) die 3 "unknown step kind ${f[0]}" ;;
    esac
  done 3<"$1"
  if [ "$count" -eq 0 ]; then say "nothing to do: the host already matches"; fi
}

steps_or_die() { # steps_or_die KIND [extra lib args]: derive the steps into $WORK/steps
  local kind=$1
  shift
  mkdir -p "$WORK/render"
  lib render --plan "$WORK/plan.json" --out "$WORK/render" || die 2 "the store's files could not be rendered. Nothing was changed"
  lib steps "$kind" --plan "$WORK/plan.json" --state "$WORK/state" "$@" >"$WORK/steps" || die 2 "no steps were derived. Nothing was changed"
}

# carry_out KIND [extra lib args]: runs the derived steps. A store that is there and not mapped is only mapped by them: what is in it
# is read then, checked, and the rest is derived from that.
carry_out() {
  local failed="Nothing after it ran. Fix the cause and run the same command again" reads=$1
  run_steps "$WORK/steps" || die 3 "a step failed: $FAILED_STEP. $failed"
  [ -n "$REREAD" ] || return 0
  REREAD=""
  [ "$reads" = teardown ] || reads=identity
  collect_state "$reads"
  [ "$reads" = teardown ] || lib preflight --plan "$WORK/plan.json" --state "$WORK/state" \
    || die 3 "the store was mapped, and what is in it is not the plan's. Nothing was made or removed in it"
  (steps_or_die "$@") || die 3 "the store was mapped, and no further steps were derived"
  run_steps "$WORK/steps" || die 3 "a step failed: $FAILED_STEP. $failed"
  [ -z "$REREAD" ] || die 3 "the store was mapped and still cannot be read. Nothing was made or removed in it"
}

verify_now() { # verify_now [extra lib args]
  collect_state verify
  lib verify --plan "$WORK/plan.json" --state "$WORK/state" "$@"
}

# ---- subcommands -----------------------------------------------------------------------------------------------------

NODE_TOOLS=(pveum pvesm pvesh lvs pvs lsblk ip)

cmd_preflight() {
  local code=0
  load_plan
  need_openbao
  need_tools "${NODE_TOOLS[@]}"
  need_node
  collect_state identity
  lib preflight --plan "$WORK/plan.json" --state "$WORK/state" || code=1
  read_facts || code=1
  openbao_answers "${RELAY_AGENT_OPENBAO_CONNECT:-}" || code=1
  capture_before
  say "not read here, because it needs a login to OpenBao: the applier's and the signer's logins and the state passphrases. \`identity\` reads them before its first change"
  return "$code"
}

cmd_identity() { # also rotate: $1 = identity | rotate
  local kind=$1
  local -a extra=()
  load_plan
  need_openbao
  need_tools "${NODE_TOOLS[@]}" lvcreate vgcreate blkid mkfs.ext4 systemctl
  need_node
  collect_state identity
  lib preflight --plan "$WORK/plan.json" --state "$WORK/state" || die 2 "the host fails the preflight. Nothing was changed"
  read_facts || die 2 "the facts of the hosts cannot be reported. Nothing was changed"
  if [ "$kind" = rotate ]; then
    extra=(--token "$ROTATE_TOKEN")
    [ -z "$RETIRE_OLD" ] || extra+=(--retire-old)
  fi
  steps_or_die "$kind" "${extra[@]}"
  if [ -n "$DRY" ]; then
    run_steps "$WORK/steps"
    if grep -q '^mint' "$WORK/steps"; then
      say "DRY-RUN: a real run first reads the merge rule of main and the final cut, with a forge token, and is refused when that is not enough"
    fi
    say "DRY-RUN: nothing was changed, and no token was asked for"
    return 0
  fi
  if grep -q '^mint' "$WORK/steps"; then hold_main "$kind"; fi
  capture_before
  if grep -q '^mint' "$WORK/steps"; then
    read_bao_token
    deliver_facts
  fi
  # Without a token to make, none of the two was read. What is on standard input is not for the programs that follow.
  exec </dev/null
  carry_out "$kind" "${extra[@]}"
  revoke_bao_token
  say "reading back"
  if [ "$kind" = rotate ] && [ -z "$RETIRE_OLD" ]; then
    verify_now --rotated "$ROTATE_TOKEN"
    say "the token before it is still there. When its reader has the new one: rotate $ROTATE_TOKEN --retire-old"
    return 0
  fi
  verify_now
}

cmd_verify() {
  load_plan
  need_tools pveum pvesm pvesh
  local code=0 node pinned
  node=$(lib node --plan "$WORK/plan.json")
  if [ "$(hostname)" = "${node%$'\r'}" ]; then need_tools lvs pvs lsblk; LOCAL=1; else
    say "note: the store is checked on ${node%$'\r'} only; this is $(hostname)"
  fi
  verify_now || code=1
  if [ -f "$ETC/release.pub" ]; then
    pinned=$(lib fingerprint "$ETC/release.pub") || { pinned="unreadable"; code=1; }
    say "pinned release key on this host: sha256:$pinned"
    lib host-source --plan "$WORK/plan.json" >"$WORK/source.json"
    if ! cmp -s "$WORK/source.json" "$ETC/source.json"; then
      say "DIFFERS: $ETC/source.json is not the identity file's mirror URL and tag pattern (run \`host\` again)"
      code=1
    fi
  else
    say "note: this host has no pinned release key yet (\`host\` has not run here)"
  fi
  return "$code"
}

# A package is installed only when this host does not have it, and only when nothing that the host has is changed for it. A newer
# version of a package that is there is an upgrade of the host. That is decided on its own, and never comes with this script.
# The options -o keep apt from writing its two cache files and its logs of what it planned: the question changes nothing on the host.
APT_ASK=(apt-get --simulate -o Dir::Cache::pkgcache= -o Dir::Cache::srcpkgcache= -o Dir::Log::Planner= -o Dir::Log::Solver=)
APT_INSTALL=(install -y --no-install-recommends)
MISSING=()

find_missing() { # find_missing PACKAGE...: MISSING becomes those of them that this host does not have
  local name said code
  need_tools apt-get dpkg-query
  MISSING=()
  for name in "$@"; do
    code=0
    said=$(dpkg-query -W -f='${db:Status-Status}\n' "$name" </dev/null 2>"$WORK/dpkg-query") || code=$?
    case $code:$said in
      0:installed) say "package $name: this host has it, so it is not asked for" ;;
      1: | 0:not-installed | 0:config-files) MISSING+=("$name") ;;
      *) die 2 "dpkg does not say whether this host has the package $name (exit $code: $said $(cat "$WORK/dpkg-query")). NOT installed: $*" ;;
    esac
  done
}

ask_apt() { # ask_apt WORD: what apt would do for the packages of MISSING. Fails when it is more than to add new ones, or cannot be read
  local code=0
  show "$1" "${APT_ASK[@]}" "${APT_INSTALL[@]}" "${MISSING[@]}"
  LC_ALL=C DEBIAN_FRONTEND=noninteractive "${APT_ASK[@]}" "${APT_INSTALL[@]}" "${MISSING[@]}" </dev/null >"$WORK/apt" 2>"$WORK/apt.err" || code=$?
  if [ "$code" -eq 0 ] && lib apt-changes "${MISSING[@]}" <"$WORK/apt"; then return 0; fi
  say "---- what apt said (exit $code) ----"
  cat "$WORK/apt" "$WORK/apt.err"
  say "---- what apt said: end ----"
  return 1
}

dry_packages() { # dry_packages PACKAGE...: what install_packages would do. Fails when that would stop
  find_missing "$@"
  [ "${#MISSING[@]}" -gt 0 ] || return 0
  say "DRY-RUN: apt-get update"
  say "apt is asked with the package lists as they are on this host: a dry run does not renew them, because that writes. A real run asks again after its apt-get update"
  ask_apt "DRY-RUN:" || return 1
  show "DRY-RUN:" apt-get "${APT_INSTALL[@]}" "${MISSING[@]}"
}

install_packages() { # install_packages PACKAGE...
  find_missing "$@"
  [ "${#MISSING[@]}" -gt 0 ] || return 0
  SHOW_END=1 # this changes the host
  show "+" apt-get update
  # 9>&- here and in cmd_host: what one of these programs leaves running must not hold the lock of this run.
  DEBIAN_FRONTEND=noninteractive apt-get update </dev/null 9>&- || die 3 "apt-get update failed"
  ask_apt "+" || die 3 "NOT installed: ${MISSING[*]}. For them apt would change what this host has, or its answer cannot be read (above). This step changed nothing but apt's package lists. An upgrade of this host is decided on its own, and after it this is run again"
  show "+" apt-get "${APT_INSTALL[@]}" "${MISSING[@]}"
  DEBIAN_FRONTEND=noninteractive apt-get "${APT_INSTALL[@]}" "${MISSING[@]}" </dev/null 9>&- || die 3 "these packages could not be installed: ${MISSING[*]}"
}

# other_hosts_allowed: a host that identity.yaml does not name gets something only while the owner's one switch says so. Read
# without the planner, because the planner's YAML reader is the first thing that would be installed.
other_hosts_allowed() {
  local node
  node=$(sed -n 's/^node: *\([A-Za-z0-9-]*\).*$/\1/p' "$IDENTITY")
  [ -n "$node" ] || die 2 "$IDENTITY names no node. Nothing was changed"
  [ "$(hostname)" = "$node" ] || grep -Eq '^  other_hosts: guard *(#.*)?$' "$IDENTITY" \
    || die 2 "nothing goes on $(hostname): host_pull.other_hosts in $IDENTITY allows it on $node only. Nothing was changed"
}

cmd_host() {
  local fp name stops=""
  local -a tools=(git openssl ansible-core)
  local would_stop="a real run would stop at its packages (above), if apt says the same after its apt-get update. Nothing was changed"
  other_hosts_allowed
  if [ -n "$DRY" ] && ! "$PY" -c 'import yaml' >/dev/null 2>&1; then
    # Not a refusal by itself: its text would send the reader into the real run, which has to come after a dry run.
    say "DRY-RUN: this host has no python3-yaml, and the plan cannot be read without it. A real run first asks OpenBao for the key it signs with, and then installs the package:"
    dry_packages python3-yaml || stops=1
    say "DRY-RUN: and later, after its checks, the other packages:"
    dry_packages "${tools[@]}" || stops=1
    say "DRY-RUN: what else follows cannot be shown before python3-yaml is there. Who approves the run decides whether it goes on from here (docs/runbooks/relay-agent-bootstrap.md, \"From another machine\")"
    say "DRY-RUN: nothing was changed"
    SHOW_END=1
    [ -z "$stops" ] || die 2 "$would_stop"
    return 0
  fi
  [ -n "$DRY$EXPECT_FP" ] || release_key_of_openbao
  if [ -z "$DRY" ] && [ -n "$EXPECT_FP" ] && ! "$PY" -c 'import yaml' >/dev/null 2>&1; then
    # The planner needs it and a Proxmox host may not have it. Nothing else is changed before the checks below.
    install_packages python3-yaml
  fi
  load_plan
  # The same refusal as the pull wrapper's: Ansible below would run a plugin that only lies beside the playbook.
  "$PY" "$REPO/ansible/roles/relay_agent_host_pull/files/relay-agent-host-pull.py" check-tree "$REPO" \
    || die 2 "no Ansible run from this checkout. Nothing was changed"
  [ -f "$RELEASE_KEY" ] || die 2 "this checkout pins no release key ($RELEASE_KEY is missing): the pull request that commits it is merged first. Nothing was changed"
  fp=$(lib fingerprint "$RELEASE_KEY") || die 2 "$RELEASE_KEY is not one ECDSA P-256 public key. Nothing was changed"
  fp=${fp%$'\r'}
  say "release public key $RELEASE_KEY"
  say "  SHA-256 fingerprint: $fp"
  if [ -f "$ETC/release.pub" ] && ! cmp -s "$ETC/release.pub" "$RELEASE_KEY" && [ -z "$REPLACE_KEY" ]; then
    die 2 "this host already pins ANOTHER key (sha256:$(lib fingerprint "$ETC/release.pub")). Replacing it changes who may sign releases for this host: pass --replace-key if that is the intent. Nothing was changed"
  fi
  lib host-source --plan "$WORK/plan.json" >"$WORK/source.json"
  name=$(hostname)
  if [ -n "$DRY" ]; then
    say "DRY-RUN: check this host's addresses and routes against the agent networks"
    capture_before
    dry_packages "${tools[@]}" || stops=1
    say "DRY-RUN: write $ETC/release.pub (the key above) and $ETC/source.json:"
    sed 's/^/DRY-RUN:   /' "$WORK/source.json"
    say "DRY-RUN: ansible-playbook -i inventory/hosts.yml -l $name -c local -e relay_agent_host_phase=bootstrap ansible/relay-agent-host.yml"
    say "DRY-RUN: systemctl start relay-agent-host-pull.service   (one verified converge)"
    say "DRY-RUN: nothing was changed"
    SHOW_END=1
    [ -z "$stops" ] || die 2 "$would_stop"
    return 0
  fi
  [ -n "$EXPECT_FP" ] || die 2 "nothing says which key OpenBao signs with. Nothing was changed"
  [ "$EXPECT_FP" = "$fp" ] || die 2 "the key's fingerprint is NOT the one you expected. Do not pin it. Nothing was changed"
  need_tools apt-get systemctl ip
  # The one check only this host can answer: does an agent /24 meet an address or a route it carries?
  collect_state host-network
  lib host-network --plan "$WORK/plan.json" --state "$WORK/state" --node "$name" || die 2 "this host's network meets an agent network. Nothing was changed"
  SHOW_END=1 # from here on this run changes the host, so its end is of interest however it comes
  capture_before

  install_packages "${tools[@]}"

  # The two files no release can change: who signs, and where releases come from.
  mkdir -p "$ETC"
  chmod 0755 "$ETC"
  put 0644 "$RELEASE_KEY" "$ETC/release.pub" || die 3 "$ETC/release.pub could not be written"
  put 0644 "$WORK/source.json" "$ETC/source.json" || die 3 "$ETC/source.json could not be written"
  say "pinned: $ETC/release.pub (sha256:$fp) and $ETC/source.json"

  # The pull wrapper, its library and its timer, from THIS checkout: the first copy has nothing to be verified
  # by, which is why the owner brings it. Every later copy comes from a tag the wrapper verified.
  show "+" ansible-playbook -i inventory/hosts.yml -l "$name" -c local -e relay_agent_host_phase=bootstrap ansible/relay-agent-host.yml
  (cd "$REPO" && ansible-playbook -i inventory/hosts.yml -l "$name" -c local -e relay_agent_host_phase=bootstrap ansible/relay-agent-host.yml) </dev/null 9>&- \
    || die 3 "the pull wrapper could not be installed (the key and the source stay pinned; run \`host\` again)"

  show "+" systemctl start relay-agent-host-pull.service
  if systemctl start relay-agent-host-pull.service </dev/null 9>&-; then
    say "the first pull ran. \`relay-agent-host-pull status\` shows what it applied"
  else
    warn "the pull wrapper is installed and its timer runs, but the first pull did not succeed. Read: journalctl -u relay-agent-host-pull.service"
    return 3
  fi
}

# pull_is_over: waits while a run of the pull is going on, and fails when it cannot say that none is. It ends no run: that may be
# installing a package, or at the change of the network. scripts/relay_agent_host_run.py ends this script after 1700 s, so it waits only
# in the first PULL_BEFORE_S of its own run.
PULL_BEFORE_S=1200
pull_is_over() {
  local state
  while state=$(systemctl show --property=ActiveState --value relay-agent-host-pull.service </dev/null); do
    case $state in inactive | failed) return 0 ;; esac
    [ "$SECONDS" -lt "$PULL_BEFORE_S" ] || return 1
    sleep 2
  done
  return 1
}

host_teardown() {
  local path leftovers="" metrics="$ROOT_DIR/var/lib/prometheus/node-exporter"
  local under_way="a run of relay-agent-host-pull.service is going on, or systemd does not say that none is. The pull and its key were not removed. Run the same command again when it is over"
  # What a run is still installing or taking away is not to be seen yet.
  if [ -z "$DRY" ] && [ -e "$UNIT_DIR/relay-agent-host-pull.service" ]; then
    need_tools systemctl
    pull_is_over || die 3 "$under_way"
  fi
  # A signed release with the host roles `absent` comes first (runbook, teardown step 5): this only checks it did. The state
  # `off` of the VNet's DNS role removes nothing, and without the timer and the key no release can clean the host any more.
  # So of each role: the file it writes first and what it removes last, for a converge that was cut off anywhere. For the
  # DNS role that is one file, its check.
  for path in "$ROOT_DIR/usr/local/sbin/relay-agent-outer-filter" "$ROOT_DIR/etc/relay-agent-outer/relay-agent-outer.nft" \
              "$ROOT_DIR/var/lib/relay-agent-outer-filter" "$ROOT_DIR/etc/sysctl.d/90-relay-agent-vnet-ipv6.conf" \
              "$ROOT_DIR/usr/local/sbin/relay-agent-sdn-deadman.sh" "$ROOT_DIR/usr/local/sbin/relay-agent-sdn-guard" \
              "$ROOT_DIR/etc/relay-agent-sdn-guard" "$ROOT_DIR/var/lib/relay-agent-sdn-guard" "$metrics/relay_agent_sdn_guard.prom" \
              "$UNIT_DIR/relay-agent-vnet-dns.service" "$ROOT_DIR/etc/apt/apt.conf.d/52relay-agent-vnet-dns" \
              "$ROOT_DIR/usr/local/sbin/relay-agent-vnet-dns-check" \
              "$ROOT_DIR/usr/local/sbin/relay-agent-vm-deadline-stop" "$UNIT_DIR/relay-agent-vm-deadline-stop.timer" \
              "$UNIT_DIR/relay-agent-vm-deadline-stop.service" "$ROOT_DIR/usr/local/lib/relay-agent-vm-deadline-stop" \
              "$ROOT_DIR/var/lib/relay-agent-vm-deadline-stop"; do
    if [ -e "$path" ]; then leftovers="$leftovers $path"; fi
  done
  if [ -n "$leftovers" ]; then
    BLOCKED=1
    say "LEFT IN PLACE: the pull timer and the pinned key, because a host role is still installed ($leftovers ). Release a signed tag that sets the host roles to absent first (off removes nothing)"
    return 0
  fi
  if [ ! -e "$UNIT_DIR/relay-agent-host-pull.timer" ] && [ ! -e "$ETC/release.pub" ] && [ ! -e "$ETC/source.json" ] \
    && [ ! -e "$ETC/health.json" ]; then
    say "host: nothing to do, no pull timer and no pinned key here"
    return 0
  fi
  if [ -n "$DRY" ]; then
    say "DRY-RUN: systemctl disable --now relay-agent-host-pull.timer"
    say "DRY-RUN: wait until no run of relay-agent-host-pull.service is going on"
    say "DRY-RUN: remove $metrics/relay_agent_host_pull.prom, $metrics/relay_agent_host_network_change.prom"
    say "DRY-RUN: remove $UNIT_DIR/relay-agent-host-pull.timer, $UNIT_DIR/relay-agent-host-pull.service, $ETC/release.pub, $ETC/source.json, $ETC/health.json"
    say "DRY-RUN: systemctl daemon-reload"
    return 0
  fi
  need_tools systemctl
  if [ -e "$UNIT_DIR/relay-agent-host-pull.timer" ]; then
    show "+" systemctl disable --now relay-agent-host-pull.timer
    systemctl disable --now relay-agent-host-pull.timer || die 3 "the pull timer could not be stopped, so nothing of it was removed. Run the same command again"
  fi
  # A run writes its two files for node_exporter when it ends. After the last one they would say for ever that this host is behind, or
  # that a change of its network is to come. They go before the key: a teardown that broke off here does it again.
  pull_is_over || die 3 "$under_way"
  rm -f "$metrics/relay_agent_host_pull.prom" "$metrics/relay_agent_host_network_change.prom" \
    || die 3 "what the pull last said to node_exporter could not be removed. The pinned key is still there. Run the same command again"
  rm -f "$UNIT_DIR/relay-agent-host-pull.timer" "$UNIT_DIR/relay-agent-host-pull.service" \
    || die 3 "the units of the pull could not be removed. The pinned key is still there. Run the same command again"
  show "+" systemctl daemon-reload
  systemctl daemon-reload || die 3 "systemctl daemon-reload failed. The pinned key is still there. Run the same command again"
  rm -f "$ETC/release.pub" "$ETC/source.json" "$ETC/health.json" \
    || die 3 "the pinned key or what is beside it in $ETC could not be removed. The pull and its timer are gone. Run the same command again"
  # /var/lib/relay-agent-host stays: it records the last applied sequence, which is what refuses an old signed
  # tag if this host is ever bootstrapped again.
  say "host: the pull timer, what it said to node_exporter and the pinned key are removed. /var/lib/relay-agent-host is kept (the applied sequence)"
}

cmd_teardown() {
  load_plan
  if [ -z "$HOST_ONLY" ]; then
    need_tools "${NODE_TOOLS[@]}" lvremove systemctl
    need_node
    collect_state teardown
    steps_or_die teardown
    carry_out teardown
    if [ -z "$DRY" ] && [ -z "$BLOCKED" ]; then
      rm -f "$STATE_HOME"/next-id.saved.json "$STATE_HOME"/pending.*.json \
        || die 3 "the next-id range or the record of a token in $STATE_HOME could not be removed. Run the same command again"
    fi
  fi
  host_teardown
  if [ -n "$DRY" ]; then say "DRY-RUN: nothing was changed"; fi
  if [ -n "$BLOCKED" ]; then
    say "teardown is NOT complete: see every LEFT IN PLACE line above"
    return 4
  fi
}

[ -n "$DRY" ] || [ "$CMD" = verify ] || take_lock
case $CMD in
  preflight) cmd_preflight ;;
  host) cmd_host ;;
  identity) cmd_identity identity ;;
  host-facts) cmd_host_facts ;;
  rotate) cmd_identity rotate ;;
  verify) cmd_verify ;;
  teardown) cmd_teardown ;;
esac
