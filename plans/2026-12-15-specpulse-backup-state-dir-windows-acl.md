# SpecPulse backup recipes: an owner-only state directory on Windows, and the read-back's own Drive authorization

Date: 2026-12-15. Status: implemented. Codex plan review: round 1 REJECT as drafted, round 2 REJECT as drafted (the last
round); every finding of both and what was done with it is under "Round 1" and "Round 2". Parent:
`plans/2026-12-14-specpulse-hosted-phase25-backup-plan.md` (D5: "Sets stay on the workstation OUTSIDE any worktree,
owner-only").

## Part 1. The state directory on the Windows workstation

### Problem

`sp_provision_state` (`scripts/specpulse-backup-lib.sh`) runs `chmod 700` and then requires `stat -c %a` to print `700`. The
recipes run on the operator workstation under Git Bash. There `/c` is mounted `noacl` (`C: on /c type ntfs
(binary,noacl,posix=0,...)`), so `chmod` is a no-op and `stat` prints `755` for every directory, whatever the ACL says. So every
recipe that needs the state refuses (`FAIL state-not-owner-only`): keycheck, baseline, check, backup, upload, readback, drill,
drill-down and finalize. The guard is right to refuse, because a mode on that mount proves nothing. It just cannot be satisfied.

### Options

- (a) On a Windows host never read the mode; prove owner-only from the NTFS ACL.
- (b) Keep the state on a filesystem with real modes, such as a Docker volume. Rejected: host-side bash touches the state
  directly (the `run.lock` and `run.guard` mkdir locks and their owner files, the readback staging mkdir, `ls`, `sha256sum` and
  `mv`, the `COMPLETE` check, the spool sizing), and every container mounts it by host path. A volume means rewriting all of
  that as `docker exec` steps on the capture path. Codex round 1 agreed.

### Decision: (a), one function for every owner-only directory

`sp_owner_only_dir DIR [SUBDIR...]` (subdirectory names `^[a-z]+$`), with `sp_provision_state DIR` =
`sp_owner_only_dir DIR sets readback run`. Part 2 uses the same function for its own directory.

1. **Host kind, detected once** (`sp_host_kind`): `MINGW*|MSYS*|CYGWIN*` = windows, `Linux` = linux, anything else = posix.
   If `uname -s` fails or prints nothing, the run refuses (`state-host-unknown`); it never falls through to the POSIX checks.
2. **POSIX and Linux:** unchanged (`mkdir -p`, `chmod 700`, mode must read 700), plus on Linux a filesystem ALLOWLIST
   (`stat -f -c %T` in ext2/ext3, ext4, xfs, btrfs, zfs, tmpfs, overlayfs, f2fs, bcachefs). Anything else refuses, including
   an unknown or unreadable type (`state-mode-not-enforced-filesystem`): WSL's 9p/drvfs view of `C:` (whose `metadata` option
   stores a 700 the NTFS ACL ignores), Docker Desktop bind-mount filesystems, FUSE, FAT, SMB. macOS is unchanged.
3. **Windows: no `mkdir`, `chmod` or `stat` at all.** One `powershell.exe` run (Windows PowerShell 5.1, .NET calls only, no
   cmdlet modules; the recipes already need `powershell.exe` for the clipboard guard). Its stdout is `PASS` or one
   `state-acl-*` token.
   - **Path, before anything is created.** `cygpath -w` follows links in the leading components, which would hide a
     junction from the proof (measured), while `cygpath -u` is lexical. So bash first takes `cygpath -au` of the path as given
     (POSIX or Windows form), refuses a `.` or `..` component, and refuses if any existing component is a link (`-L`; Git Bash
     reports a junction as one). Only then is the Windows form taken. PowerShell then requires a fixed NTFS or ReFS volume,
     a drive-letter path (no UNC) strictly inside the user's profile, and checks every existing component again for the
     ReparsePoint attribute.
   - **Creation is atomic.** A missing directory (the top, then each subdirectory) is created by
     `Directory.CreateDirectory(path, security)` with the owner-only DACL in the same call: protected (nothing inherited from
     above), ONE rule, the invoking user's SID, FullControl, ContainerInherit and ObjectInherit, propagation None.
   - **The exact-ACL proof** for the top and each subdirectory: a directory, not a reparse point, owner SID = the invoking
     user, protected, and exactly that one rule. An inheritable rule is required, so whatever is created inside later (by
     bash: `run.lock`, `run.guard`, staging, published sets; or by a container through the Docker Desktop bind mount)
     inherits owner-only. SYSTEM and Administrators get no rule; a SYSTEM caller refuses.
   - **Repair** only for an EMPTY existing directory that fails for an ACL reason (not for a file, a reparse point or another
     owner): its DACL is set to the owner-only one, then the proof runs again. A populated directory is NEVER rewritten (a
     DACL change propagates to the whole subtree; an accidental `SP_BACKUP_STATE=$HOME` must not rewrite a profile).
   - **Every existing descendant is walked** (a stack, never following a reparse point; a reparse point anywhere refuses):
     each must be owned by the invoking user and hold no rule for anyone else, inherited or explicit, and each directory
     must pass an owner rule on to new children (CI and OI). Windows lets any user
     open a file by its full path when the file's own ACL allows it (traverse checking is bypassed by default), so the top
     directory alone proves nothing about what is inside. The walk runs after creation and repair, so a file dropped in
     between is caught.
   - **Bash accepts only** exit status 0 AND stdout exactly `PASS` plus one CRLF or LF (the exit status is appended after
     the output, so no trailing line is lost). A `state-acl-*` token is reported as `FAIL <token>`; anything else (no
     PowerShell, an exception, other output, embedded CR, extra or blank lines) is `FAIL state-acl-unverifiable`.
4. Unchanged on every host: `-O`, the not-inside-a-repository check, `-w`. On Windows the four directories exist before the
   repository check refuses (POSIX creates the top one before it, too).

Nothing the capture does to the cluster changes: the container side and every recipe step are as before. So the bots may
merge it (no `no-automerge`).

### Round 1 (Codex, REJECT as drafted) and what was done

1. Blocker, chmod before validation on Windows: done, Windows never runs `chmod` (or `mkdir`, or `stat`).
2. Blocker, the proof did not establish inheritance: done, the exact one-rule DACL with CI|OI is required.
3. Blocker, descendants unverified: done, the full walk above. Files created during a run inherit from the proved
   directories (the script's `mv` moves only within the state, so no foreign ACL is carried in); the next run's walk checks
   them again.
4. Major, reparse points and TOCTOU: done for reparse points (the bash link check, then PowerShell) and for creation
   (atomic, with the DACL). Not done: a "trusted parent chain" proof. The parent is the user's profile, whose ACL already
   excludes other users; proving the chain would mean computing effective rights on every ancestor. The POSIX branch does not
   prove its parents either. Residual, below.
5. Major, bash could accept an unproved result: done (host kind detected once and fail-closed; one trailing CR only; exit
   status AND output). Not done: resolving `powershell.exe`, `cygpath` and `uname` by absolute path. The recipes already run
   `docker`, `git`, `age` and `powershell.exe` (clipboard guard) from PATH; whoever controls the operator's PATH controls the
   session anyway, and PATH stubs are how the tests drive it.
6. Minor, the Linux denylist: replaced by the allowlist above (unknown and unreadable refuse).
7. Major, tests: done, below.

### Round 2 (Codex, REJECT as drafted; it found the round-1 blockers "substantially closed") and what was done

1. High, an unverified config was usable at once: done. The build writes `rclone.conf.unverified`; only a passing verify
   renames it to `rclone.conf`. A wrong grant (another scope or client, verify exit 3) deletes it and tells the owner to
   remove rclone's access at https://myaccount.google.com/permissions. Any other failure keeps it under the unverified name
   for `verify` to retry.
2. High, the scope check covered only the current access token: done. `verify_conf.py` marks the tmpfs copy's token
   expired, so rclone must refresh through the refresh token. The refreshed access token must differ from the old one; real
   rclone 1.76.1 writes it back to its config copy (rehearsed offline against a fake provider). That token is the one
   tokeninfo checks: the scope must be exactly `drive.readonly` and the client (`azp`) must be rclone's. Unit tests cover the
   forced expiry, a refresh that did not happen, a revoked grant (`invalid_grant`, with the token text redacted), wrong crypt
   values, and another scope or client.
3. High, the containment check compared path strings: done. Each ancestor of the read-back directory is compared with the
   state directory by filesystem identity (`-ef`, case-insensitive on NTFS as measured).
4. Medium, descendant directories could stop inheritance: done. Every descendant directory must pass an owner rule on to
   new children (CI and OI, not NoPropagateInherit); otherwise `state-acl-descendant-not-inheritable`. Live case added.
5. Medium, possible secret exposure: done. tokeninfo is POST only, with the token in the Authorization header (no GET
   fallback). Failures print only the HTTP status or the exception class. The terminal gets no decrypted listing (only
   "velero/ present" and a count) and no digest of the crypt values (lengths only).
6. Low, parsing: done. The exit status is appended after PowerShell's output, so trailing blank lines are kept and refused.
   Only `PASS` plus one CRLF or LF passes. A `.` or `..` component, in either path form, refuses before any `cygpath`.
- Its condition on the parent-chain residual ("overrides explicitly require equally trusted parents") is now enforced on
  Windows: the directory must be strictly inside the user's profile (`state-acl-outside-the-user-profile`, checked before
  anything is created).
- Its note that other containers on the network could reach socat: the network is the helper's own. A leftover with
  nothing attached is replaced, one in use refuses, and it is removed at exit.

### Tests

Linux CI (`scripts/tests/test_specpulse_hosted_backup.py`, `WrapperLibraryTests`; PATH stubs for `uname`, `cygpath`,
`powershell.exe` (answer per case), and logging `chmod` (no-op), `stat` (mode 700: a fake mode that must not be believed) and
`mkdir`):
- PASS (CRLF or LF): accepted; exactly one PowerShell run, with the path and `sets readback run`; no chmod, stat or mkdir.
- With a fake 700: every refusal token; PASS with a non-zero exit; `PA\rSS`; `PASS\r\r`; two lines; a warning line; garbage;
  empty; a fake token with shell text: all refused, nothing printed on stdout, no mode tool run.
- No `powershell.exe`: unverifiable. `cygpath` failing: refused before PowerShell. `uname` failing or empty: refused, nothing
  created, nothing run.
- A link as the directory or as a component: refused before PowerShell, nothing created in the target.
- Subdirectory names other than `^[a-z]+$`: refused before anything is created.
- Linux: v9fs, 9p, fuseblk, fakeowner, virtiofs, vfat, cifs, `UNKNOWN (0x...)`, empty and unreadable types refuse even
  though the real mode is 700; ext2/ext3, xfs, btrfs, tmpfs and overlayfs pass. The existing POSIX test is unchanged.

Windows, live (`scripts/tests/specpulse-backup-acl-live.sh`, repeatable, under `$TEMP`, `SP_ACL_LIVE_DOCKER=1` adds the
bind-mount case). Run 2026-12-15 on the workstation: 28 passed, 0 failed. Since round 2 that includes: a descendant directory
without an inheritable rule refuses, unchanged; a path outside the profile (`C:\`) refuses and creates nothing; and a dot
component refuses in both path forms. The earlier cases are:
fresh (top and three subdirectories hold only the user's one rule, protected); a populated proved directory is accepted again
and its SDDL is unchanged; an existing empty inheriting directory is repaired; a populated inheriting directory refuses
(`state-acl-inherits`) with its SDDL unchanged; a populated protected directory whose rule is not inheritable refuses
(`state-acl-not-the-owner-only-rule`), unchanged; a descendant granting Everyone read refuses
(`state-acl-descendant-other-principal`), unchanged; a junction as the directory, and as a path component, refuses
(`state-acl-reparse-point`) and creates nothing in the target; a junction inside refuses (`state-acl-descendant-reparse-point`);
inside a git work tree refuses; files a container (uid 10001) wrote, renamed and read through the Docker Desktop bind mount
pass the walk.

### Residuals

- An Administrator or SYSTEM can take ownership and read. That is equally true of root and `chmod 700`.
- The proof is at provisioning time, as on POSIX. Between it and a later use, only a principal that can already write the
  user's profile (SYSTEM, Administrators) could swap a path component.

## Part 2. The read-back's own, read-only Drive authorization

The runbook requires `SP_RCLONE_CONF` (the read-back's rclone config: Drive authorization and the crypt password and salt) to
be "never the running cluster's Secret or the workstation copy". So it gets its own authorization.

- **Not the cluster's OAuth client either.** The cluster's `[gdrive]` uses its own Google Cloud client (`client_id` set,
  length 71). The natural response to a leaked cluster Secret is to delete or reset that client, which revokes every token
  minted under it: the read-back would die in exactly the incident it exists for. The read-back uses rclone's built-in client
  instead (no `client_id` in the config), so nothing new is needed in Google Cloud and the owner's part is one sign-in.
  Fallback, only if Google ever blocks rclone's client: a Desktop-app OAuth client in a SEPARATE Google Cloud project, Drive
  API enabled, consent screen in production (a "Testing" client's refresh tokens expire after 7 days).
- **Scope `drive.readonly`.** The read-back only downloads.
- **Helper `scripts/specpulse-readback-auth.sh`** (image `scripts/specpulse-readback-auth/`: pinned `rclone/rclone:1.76.1` plus
  socat and python3; `build_conf.py`). Three containers, the same hygiene flags as the recipes:
  - auth: `rclone authorize drive <blob {"scope":"drive.readonly"}> --auth-no-open-browser`. rclone listens on the container's
    127.0.0.1:53682 only, so socat forwards a published `127.0.0.1:53682` (host loopback only) to it. rclone's logs (the link)
    go to stderr, the terminal; its stdout (the paste block holding the token) goes only into the next container's stdin.
    No escrow, no output directory.
  - build: `--network none`; the escrow file read-only; writes `<dir>/rclone.conf` exclusively (`O_EXCL`, 0600): `[gdrive]`
    (`type = drive`, `scope = drive.readonly`, the token) and `[gdrive-crypt]` (`remote = gdrive:ailab-backups`,
    `filename_encryption = standard`, `directory_name_encryption = true`, the password and salt obscured by `rclone obscure -`
    on stdin), the same layout as the cluster's (checked: no `root_folder_id`, no team drive). Prints only lengths and
    sha256 prefixes.
  - verify (`verify_conf.py`; also `verify` alone, to re-check and keep the token alive): on a tmpfs copy whose token is
    marked expired, `rclone lsf gdrive-crypt:` must refresh through the refresh token and list the DECRYPTED `velero/`; the
    refreshed access token must be new; tokeninfo (POST, token in a header) must report exactly `drive.readonly` and rclone's
    client. The build's `rclone.conf.unverified` becomes `rclone.conf` only on a pass (see Round 2, item 1).
  - The network is the helper's own (a leftover with nothing attached is replaced, one in use refuses), removed at exit.
  - `<dir>` = `SP_READBACK_DIR` (default `~/.sp-readback`), proved by `sp_owner_only_dir`, never inside the state directory
    (which the tooling containers mount) or a repository. A second authorize refuses while the file exists.
- **Where it goes, how it is used:** the owner attaches the file to the password-manager entry. For a read-back it sits in
  that owner-only directory and `SP_RCLONE_CONF=<dir>/rclone.conf just sp-backup-readback <stamp> <manifest-sha256>` mounts it
  read-only (the recipe copies it to the container's tmpfs and runs `rclone copy gdrive-crypt:specpulse-backups/<stamp>`; the
  remote names match). Google expires a refresh token unused for six months: run `verify` at least every few months.
- **Rehearsed offline** (2026-12-15): the same containers against a fake OAuth provider (the blob's `auth_url`/`token_url`
  pointed at it; nothing reached Google): the link printed on stderr; the request asked for
  `https://www.googleapis.com/auth/drive.readonly` with rclone's client `202264815644.apps.googleusercontent.com`; the
  "browser" went through the real host publish (`docker port`: `127.0.0.1:53682` only); the paste block reached the build;
  the config was written with the expected layout into an ACL-proved directory, which still proved owner-only with the file
  inside; a second build refused. No real sign-in was started.
- **Tests** (`scripts/tests/test_specpulse_readback_auth.py`): the built config (both paste forms) has no client id, scope
  `drive.readonly`, the escrowed crypt values obscured, mode 0600, and nothing secret on stdout; an existing file is never
  replaced; bad input refuses and writes nothing; the script publishes only on 127.0.0.1, asks for and verifies exactly
  `drive.readonly`, never names the cluster's config, SOPS or kubectl, and gives the escrow only to the network-less build.
