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

# The host kind, detected once: windows (Git Bash, MSYS2, Cygwin), linux or posix. A failed or empty answer is an error, never
# a fall-through to the POSIX checks.
sp_host_kind() {
  local s
  s="$(uname -s 2>/dev/null)" && [ -n "$s" ] || return 1
  case "$s" in MINGW*|MSYS*|CYGWIN*) echo windows ;; Linux) echo linux ;; *) echo posix ;; esac
}

# Linux filesystems that ENFORCE modes for other local users. Anything else, including an unknown or unreadable type, is
# refused: WSL's views of a Windows disk (9p/drvfs, where the `metadata` option stores a 700 that the NTFS ACL ignores), the
# Docker Desktop bind-mount filesystems, FUSE, FAT and SMB would all show a mode that proves nothing.
sp_mode_enforcing_fs() {
  local t
  t="$(stat -f -c %T "$1" 2>/dev/null)" || return 1
  case "$t" in ext2/ext3|ext4|xfs|btrfs|zfs|tmpfs|overlayfs|f2fs|bcachefs) return 0 ;; *) return 1 ;; esac
}

# Windows: POSIX modes are EMULATED there (on Git for Windows' `noacl` mount `chmod` is a no-op and `stat` reports 755), so the
# proof is the NTFS ACL, read and set by one PowerShell run (stdout: PASS, or one state-acl-* token):
# - the path is on a fixed NTFS or ReFS volume, strictly inside the user's profile (whose ACL keeps other users from replacing
#   a parent), and no component of it is a reparse point (junction, symlink), checked before anything is created;
# - the directory and each named subdirectory is created, if missing, with the owner-only DACL in one call; an existing EMPTY
#   one that fails is given it; a populated one is never rewritten (a DACL change propagates to everything below it). That
#   DACL is protected (nothing inherited from above) and holds ONE rule: the invoking user's full control, inherited by
#   everything created inside, so files written later (by bash, or by a container through the Docker Desktop bind mount)
#   are owner-only too;
# - each of them must then hold exactly that DACL and be owned by the invoking user;
# - every existing descendant is walked without following reparse points: each must be owned by the invoking user and hold
#   no rule for anyone else, and each directory must pass an owner rule on to what is created in it (ContainerInherit and
#   ObjectInherit), or a new file there would get the token's default DACL. Windows lets any user open a file by its full
#   path when the file's own ACL allows it, whatever the directories above say, so the top alone proves nothing inside.
# Not SYSTEM: a SYSTEM caller refuses. Administrators and SYSTEM get no rule.
# shellcheck disable=SC2016  # PowerShell source: its $ are PowerShell's
SP_WIN_OWNER_ONLY_PS='
$ErrorActionPreference = "Stop"
try {
  $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
  if ($me.IsWellKnown([System.Security.Principal.WellKnownSidType]::LocalSystemSid)) { "state-acl-system-caller"; exit 1 }
  $S = [System.Security.Principal.SecurityIdentifier]
  $AO = [System.Security.AccessControl.AccessControlSections]"Access,Owner"
  $RP = [System.IO.FileAttributes]::ReparsePoint
  $DIR = [System.IO.FileAttributes]::Directory
  $FC = [System.Security.AccessControl.FileSystemRights]::FullControl
  $CIOI = [System.Security.AccessControl.InheritanceFlags]"ContainerInherit,ObjectInherit"
  $NOPROP = [System.Security.AccessControl.PropagationFlags]::None
  $ALLOW = [System.Security.AccessControl.AccessControlType]::Allow
  $top = [System.IO.Path]::GetFullPath($env:SP_ACL_PATH)
  if ($top -notmatch "^[A-Za-z]:[\\]") { "state-acl-not-a-local-path"; exit 1 }
  $drv = [System.IO.DriveInfo]::new($top.Substring(0, 1))
  if ($drv.DriveType -ne [System.IO.DriveType]::Fixed -or @("NTFS", "ReFS") -notcontains $drv.DriveFormat) { "state-acl-not-a-local-ntfs-volume"; exit 1 }
  $sep = [System.IO.Path]::DirectorySeparatorChar
  $prof = [System.IO.Path]::GetFullPath([System.Environment]::GetFolderPath("UserProfile")).TrimEnd($sep) + $sep
  if ($prof.Length -lt 4 -or -not $top.StartsWith($prof, [System.StringComparison]::OrdinalIgnoreCase)) { "state-acl-outside-the-user-profile"; exit 1 }
  function Get-Attr($p) { try { [System.IO.File]::GetAttributes($p) } catch [System.IO.FileNotFoundException], [System.IO.DirectoryNotFoundException] { $null } }
  for ($c = $top; $c; $c = [System.IO.Path]::GetDirectoryName($c)) {
    $at = Get-Attr $c
    if ($null -ne $at -and ($at -band $RP)) { "state-acl-reparse-point"; exit 1 }
  }
  function New-OwnerOnly {
    $s = [System.Security.AccessControl.DirectorySecurity]::new()
    $s.SetAccessRuleProtection($true, $false)
    $s.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($me, $FC, $CIOI, $NOPROP, $ALLOW))
    $s
  }
  function Test-OwnerOnly($p) {
    $at = Get-Attr $p
    if ($null -eq $at -or -not ($at -band $DIR)) { return "state-acl-not-a-directory" }
    if ($at -band $RP) { return "state-acl-reparse-point" }
    $a = [System.IO.Directory]::GetAccessControl($p, $AO)
    if ($a.GetOwner($S).Value -ne $me.Value) { return "state-acl-not-owned" }
    if (-not $a.AreAccessRulesProtected) { return "state-acl-inherits" }
    $r = @($a.GetAccessRules($true, $true, $S))
    foreach ($x in $r) { if ($x.IdentityReference.Value -ne $me.Value) { return "state-acl-other-principal" } }
    if ($r.Count -ne 1) { return "state-acl-not-the-owner-only-rule" }
    $x = $r[0]
    if ($x.IsInherited -or $x.AccessControlType -ne $ALLOW -or $x.FileSystemRights -ne $FC -or $x.InheritanceFlags -ne $CIOI -or
        $x.PropagationFlags -ne $NOPROP) { return "state-acl-not-the-owner-only-rule" }
    "PASS"
  }
  $dirs = @($top)
  foreach ($n in @($env:SP_ACL_SUBDIRS -split " " | Where-Object { $_ })) { $dirs += [System.IO.Path]::Combine($top, $n) }
  foreach ($d in $dirs) {
    if ($null -eq (Get-Attr $d)) { [void][System.IO.Directory]::CreateDirectory($d, (New-OwnerOnly)) }
    $t = Test-OwnerOnly $d
    if (@("PASS", "state-acl-not-a-directory", "state-acl-reparse-point", "state-acl-not-owned") -notcontains $t -and
        @([System.IO.Directory]::EnumerateFileSystemEntries($d)).Count -eq 0) {
      [System.IO.Directory]::SetAccessControl($d, (New-OwnerOnly))
      $t = Test-OwnerOnly $d
    }
    if ($t -ne "PASS") { $t; exit 1 }
  }
  $todo = [System.Collections.Stack]::new()
  $todo.Push($top)
  while ($todo.Count -gt 0) {
    foreach ($e in @([System.IO.Directory]::EnumerateFileSystemEntries($todo.Pop()))) {
      $at = [System.IO.File]::GetAttributes($e)
      if ($at -band $RP) { "state-acl-descendant-reparse-point"; exit 1 }
      if ($at -band $DIR) { $a = [System.IO.Directory]::GetAccessControl($e, $AO); $todo.Push($e) } else { $a = [System.IO.File]::GetAccessControl($e, $AO) }
      if ($a.GetOwner($S).Value -ne $me.Value) { "state-acl-descendant-not-owned"; exit 1 }
      $r = @($a.GetAccessRules($true, $true, $S))
      foreach ($x in $r) { if ($x.IdentityReference.Value -ne $me.Value) { "state-acl-descendant-other-principal"; exit 1 } }
      if (($at -band $DIR) -and @($r | Where-Object { $_.AccessControlType -eq $ALLOW -and ($_.InheritanceFlags -band $CIOI) -eq $CIOI -and
          ($_.PropagationFlags -band [System.Security.AccessControl.PropagationFlags]::NoPropagateInherit) -eq 0 }).Count -eq 0) {
        "state-acl-descendant-not-inheritable"; exit 1
      }
    }
  }
  "PASS"
} catch { "state-acl-error"; exit 1 }'

# Runs that proof for $1 and the subdirectories named in $2.. Only a zero exit AND a stdout of exactly `PASS` and one line end
# (CRLF or LF) passes; the exit status is appended after the output, so no trailing line is lost to the command substitution.
# A token is reported as it is; anything else (no PowerShell, an error, other output) is state-acl-unverifiable.
# A `.` or `..` component refuses before any conversion (cygpath would fold it). `cygpath -w` follows links in the leading
# components (a junction there would be invisible to the proof) and `cygpath -u` does not: so the path, in either form, is
# made absolute in POSIX form without resolving anything, and every existing component that is a link (Git Bash reports a
# junction as one) refuses before the Windows form is taken.
sp_win_owner_only() {
  local p q win raw out rc
  case "/${1//\\//}/" in */./*|*/../*) sp_fail state-acl-path; return 1 ;; esac
  p="$(cygpath -au "$1" 2>/dev/null)" && [ -n "$p" ] || { sp_fail state-acl-path; return 1; }
  case "$p" in /*) ;; *) sp_fail state-acl-path; return 1 ;; esac
  q="$p"
  while [ -n "$q" ] && [ "$q" != / ]; do
    if [ -L "$q" ]; then sp_fail state-acl-reparse-point; return 1; fi
    q="${q%/*}"
  done
  win="$(cygpath -aw "$p" 2>/dev/null)" && [ -n "$win" ] || { sp_fail state-acl-path; return 1; }
  shift
  raw="$(SP_ACL_PATH="$win" SP_ACL_SUBDIRS="$*" MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' \
         powershell.exe -NoProfile -NonInteractive -Command "$SP_WIN_OWNER_ONLY_PS" 2>/dev/null; printf '\n%s' "$?")"
  rc="${raw##*$'\n'}"
  out="${raw%$'\n'*}"
  if [ "$rc" = 0 ] && { [ "$out" = $'PASS\r\n' ] || [ "$out" = $'PASS\n' ]; }; then return 0; fi
  out="${out%$'\n'}"; out="${out%$'\r'}"
  [[ "$out" =~ ^state-acl-[a-z-]+$ ]] || out=state-acl-unverifiable
  sp_fail "$out"; return 1
}

# An owner-only directory with the named (lowercase) subdirectories, outside any git work tree, created if missing. Prints its
# physical path; returns non-zero on any doubt. POSIX: mode 700, repaired by chmod, on a filesystem that enforces modes.
# Windows: the ACL proof above; chmod and the emulated mode are never used.
sp_owner_only_dir() {
  local dir="$1" kind real mode inside sub
  shift
  [ -n "$dir" ] || { sp_fail state-unset; return 1; }
  for sub in "$@"; do [[ "$sub" =~ ^[a-z]+$ ]] || { sp_fail state-bad-subdirectory; return 1; }; done
  kind="$(sp_host_kind)" || { sp_fail state-host-unknown; return 1; }
  if [ "$kind" = windows ]; then
    sp_win_owner_only "$dir" "$@" || return 1
    real="$(cd "$dir" && pwd -P)" || return 1
  else
    mkdir -p "$dir" || { sp_fail state-not-creatable; return 1; }
    chmod 700 "$dir" || { sp_fail state-chmod; return 1; }
    real="$(cd "$dir" && pwd -P)" || return 1
    if [ "$kind" = linux ] && ! sp_mode_enforcing_fs "$real"; then sp_fail state-mode-not-enforced-filesystem; return 1; fi
    mode="$(stat -c %a "$dir" 2>/dev/null || stat -f %Lp "$dir")"
    [ "$mode" = 700 ] || { sp_fail state-not-owner-only; return 1; }
  fi
  [ -O "$dir" ] || { sp_fail state-not-owned; return 1; }
  if inside="$(cd "$dir" && git rev-parse --show-toplevel 2>/dev/null)" && [ -n "$inside" ]; then
    sp_fail state-inside-a-repository; return 1
  fi
  if [ "$kind" != windows ]; then
    for sub in "$@"; do mkdir -p "$dir/$sub" && chmod 700 "$dir/$sub" || return 1; done
  fi
  for sub in "" "$@"; do [ -w "$dir/$sub" ] || { sp_fail state-not-writable; return 1; }; done
  printf '%s' "$real"
}

# The state directory: sets, readback and run inside an owner-only directory.
sp_provision_state() { sp_owner_only_dir "$1" sets readback run; }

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
