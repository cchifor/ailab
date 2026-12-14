#!/usr/bin/env bash
# Local Docker rehearsal of the hosted SpecPulse backup and restore drill (phase 2.5). Needs only docker; touches no
# cluster, no Gitea, no Drive and no real key. Prints PASS/FAIL lines and a final count; exit 0 only if all pass.
set -euo pipefail
export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) repo_mount="$(cd "$repo" && pwd -W)"; sock="//var/run/docker.sock";; *) repo_mount="$repo"; sock="/var/run/docker.sock";; esac
docker build -q -t sp-backup-tools:local "$repo_mount/scripts/specpulse_backup" >/dev/null
docker build -q -t sp-backup-rehearsal:local "$repo_mount/scripts/tests/specpulse-backup-rehearsal" >/dev/null
# ---- single-instance guard and ownership (ownership.py has the same rules for the driver): the rehearsal removes a fixed-name
# resource only when it carries the sp25r.owner=rehearsal label, and never while another run's driver container is running.
if [ -n "$(docker ps -q --filter label=sp25r.role=driver)" ]; then
  echo "refusing to start: another rehearsal run is live (a container labelled sp25r.role=driver is running)" >&2; exit 1
fi
stale="$(docker ps -aq --filter label=sp25r.owner=rehearsal)"
if [ -n "$stale" ]; then
  echo "removing stale rehearsal containers from a run whose driver is gone (they carry the sp25r.owner=rehearsal label)" >&2
  docker rm -f $stale >/dev/null
fi
if docker volume inspect sp25r-rh >/dev/null 2>&1; then
  if [ "$(docker volume inspect -f '{{index .Labels "sp25r.owner"}}' sp25r-rh)" != rehearsal ]; then
    echo "refusing: volume sp25r-rh exists and does not carry the sp25r.owner=rehearsal label, so it is not the rehearsal's; nothing was touched" >&2
    exit 1
  fi
  echo "removing the stale rehearsal volume sp25r-rh (it carries the sp25r.owner=rehearsal label)" >&2
  docker volume rm -f sp25r-rh >/dev/null
fi
run_id="$(date +%s)-$$"
docker volume create --label sp25r.owner=rehearsal --label "sp25r.run=$run_id" sp25r-rh >/dev/null
trap 'docker volume rm -f sp25r-rh >/dev/null 2>&1 || true' EXIT
docker run --rm --user 0 --label sp25r.owner=rehearsal --label sp25r.role=driver --label "sp25r.run=$run_id" -e "SP_REHEARSAL_RUN_ID=$run_id" \
  --entrypoint python -e PYTHONDONTWRITEBYTECODE=1 -e SP_E2E_ONLY -e SP_REHEARSAL_APP_IMAGE \
  -v "$repo_mount:/w:ro" -v sp25r-rh:/rh -v "$sock:/var/run/docker.sock" -w /w sp-backup-rehearsal:local \
  -I /w/scripts/tests/specpulse-backup-rehearsal/rehearsal.py
