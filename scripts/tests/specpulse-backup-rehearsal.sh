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
docker volume create sp25r-rh >/dev/null
trap 'docker volume rm -f sp25r-rh >/dev/null 2>&1 || true' EXIT
docker run --rm --user 0 --entrypoint python -e PYTHONDONTWRITEBYTECODE=1 -e SP_E2E_ONLY -e SP_REHEARSAL_APP_IMAGE \
  -v "$repo_mount:/w:ro" -v sp25r-rh:/rh -v "$sock:/var/run/docker.sock" -w /w sp-backup-rehearsal:local \
  -I /w/scripts/tests/specpulse-backup-rehearsal/rehearsal.py
