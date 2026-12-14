#!/usr/bin/env bash
# Pure helpers for scripts/specpulse-backup.sh, sourced by it and by the bash tests (scripts/tests/test_specpulse_hosted_backup.py).
# Every value that reaches a `docker run`, a Git ref or a kubectl argument is validated HERE, before any use.

sp_fail() { echo "FAIL $1" >&2; return 1; }

sp_valid_stamp() { [[ "${1:-}" =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || sp_fail bad-stamp; }
sp_valid_sha256() { [[ "${1:-}" =~ ^[0-9a-f]{64}$ ]] || sp_fail bad-digest; }
sp_valid_commit() { [[ "${1:-}" =~ ^[0-9a-f]{40}$ ]] || sp_fail bad-commit; }
sp_valid_recipient() { [[ "${1:-}" =~ ^age1[a-z0-9]{58}$ ]] || sp_fail bad-recipient; }

# Lowercase RFC 1123 Job name from a stamp (the stamp's T and Z are uppercase, which a Job name forbids).
sp_job_name() {
  sp_valid_stamp "${1:-}" || return 1
  local low="${1,,}"
  echo "rclone-specpulse-$low"
}

# The state directory: owner-only, outside any git work tree, created if missing. Prints nothing; returns non-zero on any doubt.
sp_provision_state() {
  local dir="$1" real mode inside
  [ -n "$dir" ] || { sp_fail state-unset; return 1; }
  mkdir -p "$dir" || { sp_fail state-not-creatable; return 1; }
  chmod 700 "$dir" || { sp_fail state-chmod; return 1; }
  real="$(cd "$dir" && pwd -P)" || return 1
  mode="$(stat -c %a "$dir" 2>/dev/null || stat -f %Lp "$dir")"
  [ "$mode" = 700 ] || { sp_fail state-not-owner-only; return 1; }
  [ -O "$dir" ] || { sp_fail state-not-owned; return 1; }
  if inside="$(cd "$dir" && git rev-parse --show-toplevel 2>/dev/null)" && [ -n "$inside" ]; then
    sp_fail state-inside-a-repository; return 1
  fi
  mkdir -p "$dir/sets" "$dir/readback" "$dir/run" && chmod 700 "$dir/sets" "$dir/readback" "$dir/run" || return 1
  [ -w "$dir/sets" ] || { sp_fail state-not-writable; return 1; }
  printf '%s' "$real"
}

# A host path usable as a docker bind source: Windows form under MSYS (path conversion is disabled), unchanged elsewhere.
sp_hostpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }

# name path-in-layer -> "name commit blob" for the three encrypted Secrets, from the layer revisions Flux APPLIED
# (`revisions` output lines: "<kustomization> main@sha1:<sha>"), never from the latest local change.
sp_sops_records() {  # $1 = git dir, stdin = revisions output
  local repo="$1" applied name ks path sha blob
  applied="$(cat)"
  while read -r name ks path; do
    sha="$(printf '%s\n' "$applied" | awk -v k="$ks" '$1==k{print $2}' | sed 's/.*sha1://')"
    sp_valid_commit "$sha" || return 1
    blob="$(git -C "$repo" rev-parse "$sha:$path")" || { sp_fail "sops-blob-unresolved:$name"; return 1; }
    echo "$name $sha $blob"
  done <<'EOF'
keys specpulse-hosted-install kubernetes/apps/specpulse-hosted/install/specpulse-hosted-keys.sops.yaml
install specpulse-hosted-identity kubernetes/apps/specpulse-hosted/identity/specpulse-hosted-install.sops.yaml
google specpulse-hosted-app kubernetes/apps/specpulse-hosted/app/specpulse-hosted-google.sops.yaml
EOF
}

# The recorded blob must still exist locally and be what the recorded commit holds at the path.
sp_sops_blob() {  # $1 repo, $2 commit, $3 blob, $4 path
  sp_valid_commit "$2" && sp_valid_commit "$3" || return 1
  [ "$(git -C "$1" rev-parse "$2:$4" 2>/dev/null)" = "$3" ] || { sp_fail sops-record-mismatch; return 1; }
  git -C "$1" cat-file blob "$3"
}
