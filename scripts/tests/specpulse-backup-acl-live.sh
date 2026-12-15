#!/usr/bin/env bash
# LIVE check of the Windows ACL proof in scripts/specpulse-backup-lib.sh (sp_owner_only_dir), on a Windows workstation under Git
# Bash. The Linux unit tests stub PowerShell; only this exercises the real NTFS ACLs. Everything happens under a throwaway
# directory in $TEMP, removed at the end. Optional: SP_ACL_LIVE_DOCKER=1 also writes through a Docker Desktop bind mount.
# Prints PASS/FAIL per case; exit 0 only if all pass.
set -uo pipefail
export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) ;; *) echo "this check runs only on Windows (Git Bash)" >&2; exit 2 ;; esac
here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=scripts/specpulse-backup-lib.sh
. "$here/../specpulse-backup-lib.sh"
# in mixed form (C:/...), which bash and the Windows programs (git, docker, PowerShell) all read the same way
base="$(mktemp -d "${TEMP:-/tmp}/sp-acl-live-XXXXXX")" && [ -d "$base" ] && base="$(cygpath -am "$base")" && [ -d "$base" ] ||
  { echo "cannot create the throwaway base directory; nothing was done" >&2; exit 2; }
case "$base" in
  [A-Za-z]:/*/sp-acl-live-??????) ;;
  *) [ -d "$base" ] && rmdir "$base" 2>/dev/null; echo "unexpected base directory '$base'; nothing was done" >&2; exit 2 ;;
esac
pass=0; fail=0
psh() { powershell.exe -NoProfile -NonInteractive -Command "$1"; }
w() { cygpath -aw "$1"; }
# .NET only (no Get-Acl: its module may not load in a Windows PowerShell started from another shell)
acl() { echo "\$p = '$(w "$1")'; \$a = if ([IO.Directory]::Exists(\$p)) { [IO.Directory]::GetAccessControl(\$p) } else { [IO.File]::GetAccessControl(\$p) }"; }
sddl() { psh "$(acl "$1"); \$a.GetSecurityDescriptorSddlForm('Access, Owner')" 2>/dev/null | tr -d '\r'; }
only_me() {  # exactly the owner-only descriptor: owned by the user, protected, ONE explicit rule: the user, FullControl, CI|OI
  psh "$(acl "$1"); \$me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
      \$S = [Security.Principal.SecurityIdentifier]; \$r = @(\$a.GetAccessRules(\$true, \$true, \$S))
      \$raw = [Security.AccessControl.RawSecurityDescriptor]::new(\$a.GetSecurityDescriptorBinaryForm(), 0)
      if (\$a.GetOwner(\$S).Value -eq \$me -and \$a.AreAccessRulesProtected -and \$raw.DiscretionaryAcl.Count -eq 1 -and \$r.Count -eq 1 -and
          \$r[0].IdentityReference.Value -eq \$me -and \$r[0].AccessControlType -eq 'Allow' -and \$r[0].FileSystemRights -eq 'FullControl' -and
          \$r[0].InheritanceFlags -eq 'ContainerInherit, ObjectInherit' -and \$r[0].PropagationFlags -eq 'None' -and -not \$r[0].IsInherited) {
        'yes' } else { 'no' }" | tr -d '\r'
}
# a DACL written through Win32 as given (SDDL, protected), for entry types .NET's rule model does not build; the PowerShell
# source goes in as -EncodedCommand, so no quoting survives a command line
set_raw_dacl() {
  local code
  code="Add-Type -Namespace SpAclLive -Name W -MemberDefinition '[DllImport(\"advapi32.dll\", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool ConvertStringSecurityDescriptorToSecurityDescriptor(string s, uint r, out IntPtr sd, out uint n); [DllImport(\"advapi32.dll\", SetLastError=true, CharSet=CharSet.Unicode)] public static extern bool SetFileSecurity(string f, uint info, IntPtr sd);'
\$sd = [IntPtr]::Zero; \$n = 0
if (-not [SpAclLive.W]::ConvertStringSecurityDescriptorToSecurityDescriptor('$2', 1, [ref]\$sd, [ref]\$n)) { 'convert-failed'; exit 1 }
if (-not [SpAclLive.W]::SetFileSecurity('$(w "$1")', [uint32]2147483652, \$sd)) { 'set-failed'; exit 1 }
'set'"
  [ "$(powershell.exe -NoProfile -NonInteractive -EncodedCommand "$(printf '%s' "$code" | iconv -f UTF-8 -t UTF-16LE | base64 -w0)" 2>/dev/null | tr -d '\r')" = set ]
}
me_sid="$(psh '[Security.Principal.WindowsIdentity]::GetCurrent().User.Value' | tr -d '\r')"
ok() { echo "PASS $1"; pass=$((pass + 1)); }
bad() { echo "FAIL $1${2:+: $2}"; fail=$((fail + 1)); }
expect_pass() {  # name dir subdirs...
  local name="$1" d="$2" out; shift 2
  if out="$(sp_owner_only_dir "$d" "$@" 2>&1)"; then ok "$name"; else bad "$name" "$out"; fi
}
expect_refusal() {  # name token dir subdirs...: refuses with that token and leaves the ACL of dir, and of $SNAP when set (the
  # descendant the case is about), exactly as it was
  local name="$1" token="$2" d="$3" before snap="" out; shift 3
  before="$(sddl "$d")"
  if [ -e "$d" ] && [ -z "$before" ]; then bad "$name" "cannot read the ACL, so 'untouched' is unprovable"; return; fi
  if [ -n "${SNAP:-}" ]; then
    snap="$(sddl "$SNAP")"; [ -n "$snap" ] || { bad "$name" "cannot read the descendant's ACL"; return; }
  fi
  if out="$(sp_owner_only_dir "$d" "$@" 2>&1)"; then bad "$name" "accepted"; return; fi
  case "$out" in *"FAIL $token"*) ;; *) bad "$name" "wrong refusal: $out"; return ;; esac
  [ "$(sddl "$d")" = "$before" ] || { bad "$name" "the ACL was changed"; return; }
  if [ -n "${SNAP:-}" ] && [ "$(sddl "$SNAP")" != "$snap" ]; then bad "$name" "the descendant's ACL was changed"; return; fi
  ok "$name"
}

# 1. a fresh directory: created owner-only in one call, with its subdirectories
expect_pass fresh "$base/fresh" sets readback run
for d in fresh fresh/sets fresh/readback fresh/run; do [ "$(only_me "$base/$d")" = yes ] && ok "fresh-acl:$d" || bad "fresh-acl:$d"; done
# 2. idempotent: a populated, proved directory is accepted again and not rewritten
printf x > "$base/fresh/sets/a"
s1="$(sddl "$base/fresh")"; expect_pass populated-again "$base/fresh" sets readback run
[ -n "$s1" ] && [ "$(sddl "$base/fresh")" = "$s1" ] && ok populated-not-rewritten || bad populated-not-rewritten
# 3. an EXISTING EMPTY directory that inherits from above is repaired
mkdir "$base/empty"; [ "$(only_me "$base/empty")" = no ] || bad "setup: empty already owner-only"
expect_pass empty-repaired "$base/empty"
[ "$(only_me "$base/empty")" = yes ] && ok empty-repaired-acl || bad empty-repaired-acl
# 4. a POPULATED directory that inherits is refused and left untouched
mkdir "$base/inh"; printf x > "$base/inh/f"
expect_refusal populated-inheriting state-acl-inherits "$base/inh"
# 5. protected, owner-only, but the rule is not inherited by children (this folder only), populated: refused
mkdir "$base/noinh"; printf x > "$base/noinh/f"
psh "\$p = '$(w "$base/noinh")'; \$me = [Security.Principal.WindowsIdentity]::GetCurrent().User
    \$s = New-Object Security.AccessControl.DirectorySecurity; \$s.SetAccessRuleProtection(\$true, \$false)
    \$s.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(\$me, 'FullControl', 'None', 'None', 'Allow')))
    [IO.Directory]::SetAccessControl(\$p, \$s)" >/dev/null
expect_refusal populated-not-inheritable state-acl-not-the-owner-only-rule "$base/noinh"
# 6. a proved directory with a descendant that grants Everyone read: refused, untouched
expect_pass desc-setup "$base/desc" sets
printf x > "$base/desc/sets/leak"
icacls "$(w "$base/desc/sets/leak")" /grant '*S-1-1-0:(R)' >/dev/null
SNAP="$base/desc/sets/leak" expect_refusal descendant-other-principal state-acl-descendant-other-principal "$base/desc" sets
# 7. the directory itself, or a component of its path, is a junction: refused before anything is created
expect_pass junction-target "$base/target"
psh "New-Item -ItemType Junction -Path '$(w "$base/j")' -Target '$(w "$base/target")'" >/dev/null
expect_refusal junction-itself state-acl-reparse-point "$base/j"
expect_refusal junction-component state-acl-reparse-point "$base/j/inner" sets
[ ! -e "$base/target/inner" ] && ok junction-component-created-nothing || bad junction-component-created-nothing
# 8. a junction INSIDE a proved directory: refused (the walk never follows it)
expect_pass jin-setup "$base/jin"
psh "New-Item -ItemType Junction -Path '$(w "$base/jin/x")' -Target '$(w "$base/inh")'" >/dev/null
expect_refusal descendant-junction state-acl-descendant-reparse-point "$base/jin"
# 9. a descendant DIRECTORY that passes no owner rule on to what is created in it: refused, untouched
expect_pass noinh-desc-setup "$base/nd" sets
mkdir "$base/nd/sets/archive"
psh "\$p = '$(w "$base/nd/sets/archive")'; \$me = [Security.Principal.WindowsIdentity]::GetCurrent().User
    \$s = New-Object Security.AccessControl.DirectorySecurity; \$s.SetAccessRuleProtection(\$true, \$false)
    \$s.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(\$me, 'FullControl', 'None', 'None', 'Allow')))
    [IO.Directory]::SetAccessControl(\$p, \$s)" >/dev/null
SNAP="$base/nd/sets/archive" expect_refusal descendant-not-inheritable state-acl-descendant-not-inheritable "$base/nd" sets
# 10. outside the user's profile (C:\ itself lets any user create folders): refused before anything is created
out_dir="/c/sp-acl-live-outside-$$"
expect_refusal outside-the-profile state-acl-outside-the-user-profile "$out_dir"
[ ! -e "$out_dir" ] && ok outside-the-profile-created-nothing || bad outside-the-profile-created-nothing
# 11. a dot component, in either path form: refused before any conversion
expect_refusal dot-component state-acl-path "$base/fresh/../dot"
expect_refusal dot-component-windows-form state-acl-path "$(w "$base")\\fresh\\..\\dot"
# 11b. a callback (conditional) entry, which the raw DACL read sees: on a descendant for Everyone, and on the top for the user
#      beside the owner rule (populated, so not repaired): both refused, untouched
expect_pass cb-setup "$base/cb" sets
printf x > "$base/cb/sets/f"
if set_raw_dacl "$base/cb/sets/f" "D:P(A;;FA;;;$me_sid)(XA;;FR;;;WD;(Exists WIN://SYSAPPID))"; then
  SNAP="$base/cb/sets/f" expect_refusal descendant-callback-entry state-acl-descendant-unsupported-entry "$base/cb" sets
else bad descendant-callback-entry "setup: could not write the DACL"; fi
mkdir "$base/cbt"; printf x > "$base/cbt/f"
if set_raw_dacl "$base/cbt" "D:P(A;OICI;FA;;;$me_sid)(XA;;FR;;;$me_sid;(Exists WIN://SYSAPPID))"; then
  expect_refusal top-callback-entry state-acl-unsupported-entry "$base/cbt"
else bad top-callback-entry "setup: could not write the DACL"; fi
# 11c. a name ending in a dot or a space: Win32 would read a different object. In the given path: refused before any
#      conversion, nothing created. As a descendant (only possible through a \\?\ path): refused, the descendant untouched.
expect_refusal trailing-dot-in-the-path state-acl-path "$base/td./state"
expect_refusal trailing-space-in-the-path state-acl-path "$base/ts /state"
[ ! -e "$base/td." ] && [ ! -e "$base/td" ] && [ ! -e "$base/ts " ] && [ ! -e "$base/ts" ] && ok trailing-name-created-nothing ||
  bad trailing-name-created-nothing
expect_pass amb-setup "$base/amb" sets
amb_win="\\\\?\\$(w "$base/amb/sets")\\x."
psh "[IO.File]::WriteAllText('$amb_win', 'x')" >/dev/null 2>&1
if [ "$(psh "if ([IO.File]::Exists('$amb_win')) { 'yes' }" 2>/dev/null | tr -d '\r')" = yes ]; then
  printf x > "$base/amb/sets/x"   # the object a normalized path would read instead: owner-only, so the old walk passed
  expect_refusal descendant-ambiguous-name state-acl-descendant-ambiguous-name "$base/amb" sets
else bad descendant-ambiguous-name "setup: could not create a trailing-dot name"; fi
# 12. inside a git work tree: refused
if command -v git >/dev/null 2>&1; then
  git init -q "$base/repo" && out="$(sp_owner_only_dir "$base/repo/state" 2>&1)"
  case "$out" in *"FAIL state-inside-a-repository"*) ok inside-a-repository ;; *) bad inside-a-repository "$out" ;; esac
fi
# 13. optional: files written by a container through the Docker Desktop bind mount inherit the owner-only rule and pass the walk
if [ "${SP_ACL_LIVE_DOCKER:-}" = 1 ]; then
  expect_pass docker-setup "$base/dk" sets
  docker run --rm --network none --user 10001:10001 -v "$(cygpath -am "$base/dk/sets"):/o" --entrypoint sh rclone/rclone:1.76.1 \
    -c 'mkdir /o/d && printf x > /o/d/f && mv /o/d/f /o/d/g' && expect_pass docker-written "$base/dk" sets ||
    bad docker-written "the container could not write"
fi

# cleanup: junctions first (removing the link, never its target), then the tree
for j in "$base/j" "$base/jin/x"; do psh "if (Test-Path -LiteralPath '$(w "$j")') { [IO.Directory]::Delete('$(w "$j")') }" >/dev/null 2>&1; done
[ -z "${amb_win:-}" ] || psh "if ([IO.File]::Exists('$amb_win')) { [IO.File]::Delete('$amb_win') }" >/dev/null 2>&1
rm -rf "$base"
echo "live ACL check: $pass passed, $fail failed"
[ "$fail" = 0 ]
