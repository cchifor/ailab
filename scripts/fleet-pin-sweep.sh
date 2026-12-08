#!/usr/bin/env bash
# fleet-pin-sweep.sh [--since <sha>] - the W8 fleet-pin hold's detective sweep (ailab#2191). While the hold record
# (scripts/owner-ops/w8-fleet-pin-hold.json on ailab main, read as scripts/gitea-owner-merge.sh reads it) is active,
# it judges every platform PR merged into platform main after SINCE (default: the record's frozen_main) by the
# gate's own rule, and prints one line per merge: OK, or HELD with file:line, sha and rule. scripts/fleet_pin_sweep.py
# holds the logic; this script only does its reads, which are the gate's: routine GETs as workstation-bot through
# scripts/gitea-api.sh, and anonymous reads from registry.chifor.me. No owner token, no write of any kind.
# Exit: 0 every merge is OK, or the record is not active; 1 a merge is HELD or UNMAPPED, or a read failed (fail
# closed); 2 bad input. Runbook: docs/runbooks/owner-credentials.md § "The W8 fleet-pin hold".
#   scripts/fleet-pin-sweep.sh
#   scripts/fleet-pin-sweep.sh --since 595c281e39667947824e1832849c319910d64c3a
set -uo pipefail
set +x

HERE=$(cd "$(dirname "$0")" && pwd)
REGISTRY="https://registry.chifor.me" # read anonymously, as by the gate
OCI_ACCEPT="application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json"

die() { echo "fleet-pin-sweep: $2" >&2; exit "$1"; }

SINCE=""
while [ $# -gt 0 ]; do
  case $1 in
    --since) [ $# -ge 2 ] || die 2 "--since needs a sha"; SINCE=$2; shift 2 ;;
    *) die 2 "usage: fleet-pin-sweep.sh [--since <40-hex platform commit>]" ;;
  esac
done
[ -z "$SINCE" ] || [[ "$SINCE" =~ ^[0-9a-f]{40}$ ]] || die 2 "--since takes a full 40-hex (lowercase) commit"

PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import json' >/dev/null 2>&1; then PY=$c; break; fi
done
[ -n "$PY" ] || die 2 "no working python3 or python"
py() { "$PY" "$@" | tr -d '\r'; } # Windows Python ends lines with CRLF

WORK=$(mktemp -d) || die 1 "mktemp failed"
trap 'rm -rf "$WORK"' EXIT
mkdir "$WORK/sweep" || die 1 "cannot create $WORK/sweep"

# The read helpers, as in scripts/gitea-owner-merge.sh. A failed read leaves its first line in READ_ERR.
# get PATH OUT: a routine read as workstation-bot (gitea-api.sh refuses any other identity); the body -> OUT.
get() {
  local r
  if ! r=$(bash "$HERE/gitea-api.sh" GET "$1" 2>&1); then
    READ_ERR=$(printf '%s\n' "$r" | head -1)
    echo "read failed: GET $1: $READ_ERR" >&2
    return 1
  fi
  printf '%s\n' "$r" | sed 1d > "$2"
}

# get_pages PATH OUT: every page (limit=50) of a list endpoint until an empty one, one JSON document per line. PATH
# may carry a query of its own.
get_pages() {
  local p n sep="?"
  case $1 in *\?*) sep="&" ;; esac
  : > "$2"
  for p in $(seq 1 40); do
    get "$1${sep}limit=50&page=$p" "$WORK/page" || return 1
    n=$(py -c 'import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
print(len(d if isinstance(d, list) else (d.get("statuses") or [])))' "$WORK/page") || return 1
    [ "$n" -gt 0 ] || return 0
    { tr -d '\r\n' < "$WORK/page"; echo; } >> "$2"
  done
  READ_ERR="more than 40 pages"
  echo "read failed: more than 40 pages at $1 (use --since a later main commit)" >&2
  return 1
}

# reg_get PATH OUT: an anonymous registry read; no credential of any kind is sent; the body byte for byte -> OUT.
reg_get() {
  local code
  code=$(curl -q --proto =https --max-redirs 0 -sS --max-time 60 -o "$2" -w '%{http_code}' -H "Accept: $OCI_ACCEPT" \
    "$REGISTRY$1") || code=000
  [ "$code" = 200 ] && return 0
  READ_ERR="HTTP $code"
  echo "registry read failed: GET $1: $READ_ERR" >&2
  return 1
}

for _ in $(seq 1 60); do
  out=$(py "$HERE/fleet_pin_sweep.py" "$WORK/sweep" ${SINCE:+--since "$SINCE"}) || die 1 "the sweep's evaluation failed"
  case $out in
    GET\ *|PAGES\ *|REG\ *) ;;
    *)
      code=$(printf '%s\n' "$out" | sed -n 's/^EXIT \([0-9]\)$/\1/p' | tail -1)
      printf '%s\n' "$out" | grep -v '^EXIT [0-9]$'
      exit "${code:-1}" ;;
  esac
  while read -r kind name path <&3; do
    case $name in ""|/*|*..*) die 1 "the sweep asked for a bad name: $name" ;; esac
    READ_ERR=""
    case $kind in
      PAGES) get_pages "$path" "$WORK/sweep/$name" ;;
      REG) reg_get "$path" "$WORK/sweep/$name" ;;
      GET) get "$path" "$WORK/sweep/$name" ;;
      *) die 1 "the sweep asked for an unknown read: $kind" ;;
    esac || { rm -f "$WORK/sweep/$name"; printf '%s\n' "${READ_ERR:-read failed}" > "$WORK/sweep/$name.failed"; }
  done 3<<< "$out"
done
die 1 "the sweep reached no verdict"
