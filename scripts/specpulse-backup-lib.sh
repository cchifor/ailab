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

# The host kind, detected once: windows (Git Bash, MSYS2, Cygwin) or linux. Anything else, and a failed or empty answer, is an
# error: never a fall-through to mode checks whose meaning on that host is unknown.
sp_host_kind() {
  local s
  s="$(uname -s 2>/dev/null)" && [ -n "$s" ] || return 1
  case "$s" in MINGW*|MSYS*|CYGWIN*) echo windows ;; Linux) echo linux ;; *) return 1 ;; esac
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
#   no entry for anyone else, and each directory must pass an owner rule on to what is created in it (ContainerInherit and
#   ObjectInherit), or a new file there would get the token's default DACL. Windows lets any user open a file by its full
#   path when the file's own ACL allows it, whatever the directories above say, so the top alone proves nothing inside.
# The DACLs are read RAW (every entry, from the binary descriptor): .NET's access-rule view skips entry types it does not
# model (object and callback entries), so it cannot prove what a DACL holds. An entry that is not a plain one refuses.
# Not SYSTEM: a SYSTEM caller refuses. Administrators and SYSTEM get no rule.
# shellcheck disable=SC2016  # PowerShell source: its $ are PowerShell's
SP_WIN_OWNER_ONLY_PS='
$ErrorActionPreference = "Stop"
try {
  $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
  if ($me.IsWellKnown([System.Security.Principal.WellKnownSidType]::LocalSystemSid)) { "state-acl-system-caller"; exit 1 }
  $AO =[System.Security.AccessControl.AccessControlSections]"Access,Owner"
  $RP = [System.IO.FileAttributes]::ReparsePoint
  $DIR = [System.IO.FileAttributes]::Directory
  $FC = [System.Security.AccessControl.FileSystemRights]::FullControl
  $CIOI = [System.Security.AccessControl.InheritanceFlags]"ContainerInherit,ObjectInherit"
  $NOPROP = [System.Security.AccessControl.PropagationFlags]::None
  $ALLOW = [System.Security.AccessControl.AccessControlType]::Allow
  $ALLOWED = [System.Security.AccessControl.AceQualifier]::AccessAllowed
  $PROTECTED = [int][System.Security.AccessControl.ControlFlags]::DiscretionaryAclProtected
  $CIOIF = [int][System.Security.AccessControl.AceFlags]"ContainerInherit,ObjectInherit"
  $NOPF = [int][System.Security.AccessControl.AceFlags]::NoPropagateInherit
  $FCMASK = [int]$FC
  $top = [System.IO.Path]::GetFullPath($env:SP_ACL_PATH)
  # the path bash checked, exactly: GetFullPath would silently drop a trailing dot or space, fold a component or a separator
  if ($top -cne $env:SP_ACL_PATH) { "state-acl-path-not-canonical"; exit 1 }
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
  function Get-Sd($p, $isDir) {
    if ($isDir) { $a = [System.IO.Directory]::GetAccessControl($p, $AO) } else { $a = [System.IO.File]::GetAccessControl($p, $AO) }
    [System.Security.AccessControl.RawSecurityDescriptor]::new($a.GetSecurityDescriptorBinaryForm(), 0)
  }
  function Test-Plain($x) { ($x -is [System.Security.AccessControl.CommonAce]) -and -not $x.IsCallback }
  function Test-OwnerOnly($p) {
    $at = Get-Attr $p
    if ($null -eq $at -or -not ($at -band $DIR)) { return "state-acl-not-a-directory" }
    if ($at -band $RP) { return "state-acl-reparse-point" }
    $sd = Get-Sd $p $true
    if ($null -eq $sd.Owner -or $sd.Owner.Value -ne $me.Value) { return "state-acl-not-owned" }
    if (([int]$sd.ControlFlags -band $PROTECTED) -eq 0) { return "state-acl-inherits" }
    $acl = $sd.DiscretionaryAcl
    if ($null -eq $acl) { return "state-acl-null-dacl" }
    foreach ($x in $acl) {
      if (-not (Test-Plain $x)) { return "state-acl-unsupported-entry" }
      if ($x.SecurityIdentifier.Value -ne $me.Value) { return "state-acl-other-principal" }
    }
    if ($acl.Count -ne 1) { return "state-acl-not-the-owner-only-rule" }
    $x = $acl[0]
    if ($x.AceQualifier -ne $ALLOWED -or $x.AccessMask -ne $FCMASK -or [int]$x.AceFlags -ne $CIOIF) { return "state-acl-not-the-owner-only-rule" }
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
      # a name ending in a dot or a space (possible through \\?\ paths) would be read as a DIFFERENT object by every call below
      $nm = [System.IO.Path]::GetFileName($e)
      if ($nm.EndsWith(".") -or $nm.EndsWith(" ")) { "state-acl-descendant-ambiguous-name"; exit 1 }
      $at = [System.IO.File]::GetAttributes($e)
      if ($at -band $RP) { "state-acl-descendant-reparse-point"; exit 1 }
      $isDir = ($at -band $DIR) -ne 0
      if ($isDir) { $todo.Push($e) }
      $sd = Get-Sd $e $isDir
      if ($null -eq $sd.Owner -or $sd.Owner.Value -ne $me.Value) { "state-acl-descendant-not-owned"; exit 1 }
      $acl = $sd.DiscretionaryAcl
      if ($null -eq $acl) { "state-acl-descendant-null-dacl"; exit 1 }
      $passes = $false
      foreach ($x in $acl) {
        if (-not (Test-Plain $x)) { "state-acl-descendant-unsupported-entry"; exit 1 }
        if ($x.SecurityIdentifier.Value -ne $me.Value) { "state-acl-descendant-other-principal"; exit 1 }
        $f = [int]$x.AceFlags
        if ($x.AceQualifier -eq $ALLOWED -and ($f -band $CIOIF) -eq $CIOIF -and ($f -band $NOPF) -eq 0) { $passes = $true }
      }
      if ($isDir -and -not $passes) { "state-acl-descendant-not-inheritable"; exit 1 }
    }
  }
  "PASS"
} catch { "state-acl-error (" + $_.Exception.GetType().FullName + ")"; exit 1 }'

# Runs that proof for $1 and the subdirectories named in $2.. Only a zero exit AND a stdout of exactly `PASS` and one line end
# (CRLF or LF) passes; the exit status is appended after the output, so no trailing line is lost to the command substitution.
# A token is reported as it is; anything else (no PowerShell, an error, other output) is state-acl-unverifiable.
# A `.` or `..` component refuses before any conversion (cygpath would fold it). `cygpath -w` follows links in the leading
# components (a junction there would be invisible to the proof) and `cygpath -u` does not: so the path, in either form, is
# made absolute in POSIX form without resolving anything, and every existing component that is a link (Git Bash reports a
# junction as one) refuses before the Windows form is taken.
sp_win_owner_only() {
  local p q win raw out rc
  # Win32 strips a trailing dot or space from a name, and Git Bash maps such names (and : * ? " < > |) to other characters,
  # so the two would not name the same object: refused, like `.` and `..`, before any conversion
  case "/${1//\\//}/" in */./*|*/../*|*./*|*" /"*) sp_fail state-acl-path; return 1 ;; esac
  p="$(cygpath -au "$1" 2>/dev/null)" && [ -n "$p" ] || { sp_fail state-acl-path; return 1; }
  case "$p" in /*) ;; *) sp_fail state-acl-path; return 1 ;; esac
  case "$p" in *[':*?"<>|']*) sp_fail state-acl-path; return 1 ;; esac
  if [[ "$p" =~ [[:cntrl:]] ]]; then sp_fail state-acl-path; return 1; fi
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
  # a token, or state-acl-error with the .NET exception's type name (no message) so an unmodeled failure is diagnosable
  [[ "$out" =~ ^state-acl-[a-z-]+$ || "$out" =~ ^state-acl-error\ \([A-Za-z][A-Za-z0-9_.+]{0,199}\)$ ]] ||
    out="state-acl-unverifiable"
  sp_fail "$out"; return 1
}

# One directory on Linux, checked on its own (a subdirectory can be a separate mount): never a symlink (mkdir and chmod would
# follow it), created if missing (with its parents when $2 is `parents`), a directory owned by the invoking user, mode 700
# (repaired by chmod), on a filesystem that enforces modes. With SP_PROVE_ONLY=1 nothing is created or repaired: it must
# already be so.
sp_linux_owner_only() {
  local p="$1"
  [ ! -L "$p" ] || { sp_fail state-symlink; return 1; }
  if [ ! -e "$p" ]; then
    [ "${SP_PROVE_ONLY:-}" != 1 ] || { sp_fail state-missing; return 1; }
    if [ "${2:-}" = parents ]; then mkdir -p "$p"; else mkdir "$p"; fi || { sp_fail state-not-creatable; return 1; }
  fi
  [ -d "$p" ] && [ ! -L "$p" ] || { sp_fail state-not-a-directory; return 1; }
  [ -O "$p" ] || { sp_fail state-not-owned; return 1; }
  if [ "${SP_PROVE_ONLY:-}" != 1 ]; then chmod 700 "$p" || { sp_fail state-chmod; return 1; }; fi
  sp_mode_enforcing_fs "$p" || { sp_fail state-mode-not-enforced-filesystem; return 1; }
  [ "$(stat -c %a "$p" 2>/dev/null)" = 700 ] || { sp_fail state-not-owner-only; return 1; }
}

# An owner-only directory with the named (lowercase) subdirectories, outside any git work tree, created if missing. Prints its
# physical path; returns non-zero on any doubt. Linux: each directory as above. Windows: the ACL proof above; chmod and the
# emulated mode are never used. Any other host refuses.
sp_owner_only_dir() {
  local dir="$1" kind real inside sub
  shift
  [ -n "$dir" ] || { sp_fail state-unset; return 1; }
  for sub in "$@"; do [[ "$sub" =~ ^[a-z]+$ ]] || { sp_fail state-bad-subdirectory; return 1; }; done
  kind="$(sp_host_kind)" || { sp_fail state-host-unknown; return 1; }
  if [ "$kind" = windows ]; then
    sp_win_owner_only "$dir" "$@" || return 1
  else
    # no `.` or `..` component (a logical and a physical walk could disagree), and no trailing slash (`-L dir/` follows
    # the link); what is checked is what is returned (same filesystem object)
    case "/$dir/" in */./*|*/../*) sp_fail state-path; return 1 ;; esac
    while [ "$dir" != / ] && [ "${dir%/}" != "$dir" ]; do dir="${dir%/}"; done
    [ "$dir" != / ] || { sp_fail state-path; return 1; }
    sp_linux_owner_only "$dir" parents || return 1
  fi
  real="$(cd -P "$dir" && pwd -P)" && [ -n "$real" ] && [ "$real" -ef "$dir" ] || { sp_fail state-path; return 1; }
  [ -O "$dir" ] || { sp_fail state-not-owned; return 1; }
  if inside="$(cd -P "$real" && git rev-parse --show-toplevel 2>/dev/null)" && [ -n "$inside" ]; then
    sp_fail state-inside-a-repository; return 1
  fi
  if [ "$kind" = linux ]; then
    for sub in "$@"; do sp_linux_owner_only "$dir/$sub" || return 1; done
  fi
  for sub in "" "$@"; do [ -w "$dir/$sub" ] || { sp_fail state-not-writable; return 1; }; done
  printf '%s' "$real"
}

# Refuses when $1 (a physical path) is, or is inside, the state directory $2 (compared by filesystem identity, so another
# spelling, case or alias of it cannot slip past). An absent state directory contains nothing.
sp_outside_state() {
  local a="$1" state="$2"
  [ -d "$state" ] || return 0
  while [ -n "$a" ] && [ "$a" != / ]; do
    if [ "$a" -ef "$state" ]; then sp_fail readback-dir-inside-the-state-directory; return 1; fi
    a="${a%/*}"
  done
}

# The read-back's rclone config, as SP_RCLONE_CONF names it: a regular file (not a link), owned by the invoking user, in a
# directory PROVED owner-only (as above, but nothing created or repaired: Windows never rewrites a populated directory, and on
# Linux SP_PROVE_ONLY) that is outside the state directory $2; on Linux the file itself is 600 or 400 (on Windows the proof's
# walk covers it). Prints its physical path.
sp_readback_conf() {
  local conf="$1" state="$2" d
  case "$conf" in /*) ;; *) sp_fail readback-conf-path; return 1 ;; esac  # POSIX form, absolute: as the helper prints it
  [ -f "$conf" ] && [ ! -L "$conf" ] || { sp_fail readback-conf-missing; return 1; }
  d="$(SP_PROVE_ONLY=1 sp_owner_only_dir "${conf%/*}")" || return 1
  sp_outside_state "$d" "$state" || return 1
  conf="$d/${conf##*/}"
  [ -f "$conf" ] && [ ! -L "$conf" ] && [ -O "$conf" ] || { sp_fail readback-conf-not-owned; return 1; }
  if [ "$(sp_host_kind)" = linux ]; then
    case "$(stat -c %a "$conf" 2>/dev/null)" in 600|400) ;; *) sp_fail readback-conf-not-owner-only; return 1 ;; esac
  fi
  printf '%s' "$conf"
}

# The read-back helper's image (scripts/specpulse-readback-auth): rclone/rclone with the config builder and verifier. Built by
# the authorization helper and by the read-back, which verifies the config in the same container that downloads.
# shellcheck disable=SC2034  # used by the scripts that source this library
SP_READBACK_IMAGE="sp-readback-auth:local"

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
