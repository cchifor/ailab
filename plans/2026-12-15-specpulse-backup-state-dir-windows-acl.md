# SpecPulse backup recipes: an owner-only state directory on Windows, and the read-back's own Drive authorization

Date: 2026-12-15. Status: implemented (PR #2404). Codex plan review: round 1 REJECT as drafted, round 2 REJECT as drafted
(the last round); every finding of both and what was done with it is under "Round 1" and "Round 2". Codex implementation
review round 1: REQUEST-CHANGES; round 2 (the last): REQUEST-CHANGES; dispositions of both under "Implementation review".
Parent:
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

1. **Host kind, detected once** (`sp_host_kind`): `MINGW*|MSYS*|CYGWIN*` = windows, `Linux` = linux. Anything else
   (macOS, the BSDs, `Windows_NT`), and a `uname -s` that fails or prints nothing, refuses (`state-host-unknown`): never a
   fall-through to mode checks whose meaning on that host is unknown.
2. **Linux, each directory on its own** (the top, then each subdirectory: one can be a separate mount): not a symlink
   (`state-symlink`; `mkdir` and `chmod` would follow it), created if missing, a directory owned by the invoking user,
   `chmod 700`, the mode must read 700, and a filesystem ALLOWLIST (`stat -f -c %T` in ext2/ext3, ext4, xfs, btrfs, zfs,
   tmpfs, overlayfs, f2fs, bcachefs). Anything else refuses, including an unknown or unreadable type
   (`state-mode-not-enforced-filesystem`): WSL's 9p/drvfs view of `C:` (whose `metadata` option stores a 700 the NTFS ACL
   ignores), Docker Desktop bind-mount filesystems, FUSE, FAT, SMB.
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
     must pass an owner rule on to new children (CI and OI). Every DACL (the top's, the subdirectories' and the
     descendants') is read RAW, entry by entry from the binary descriptor: .NET's access-rule view skips entry types it does
     not model, so it cannot prove what a DACL holds. An entry that is not a plain allow or deny entry (object, callback or
     unknown) refuses (`state-acl-unsupported-entry`, `state-acl-descendant-unsupported-entry`), as does a null DACL.
     Windows lets any user
     open a file by its full path when the file's own ACL allows it (traverse checking is bypassed by default), so the top
     directory alone proves nothing about what is inside. The walk runs after creation and repair, so a file dropped in
     between is caught.
   - **Bash accepts only** exit status 0 AND stdout exactly `PASS` plus one CRLF or LF (the exit status is appended after
     the output, so no trailing line is lost). A `state-acl-*` token is reported as `FAIL <token>`; anything else (no
     PowerShell, an exception, other output, embedded CR, extra or blank lines) is `FAIL state-acl-unverifiable`.
4. Unchanged on every host: `-O`, the not-inside-a-repository check, `-w`. On Windows the four directories exist before the
   repository check refuses (POSIX creates the top one before it, too).

Nothing the capture does to the cluster changes: the capture's container side and steps are as before. The only recipe
step that changes is the read-back, which verifies its config before it downloads, on the workstation, touching no cluster
object. So the bots may merge it (no `no-automerge`).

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
   renames it to `rclone.conf`. A wrong grant (another scope or client, verify exit 3) tells the owner to remove rclone's
   access at https://myaccount.google.com/permissions. Any other failure keeps it under the unverified name for `verify` to
   retry. (Since the PR review: a wrong grant is kept too, unused, with what Google reported; see "PR review bots".)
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
- Its note that other containers on the network could reach the forwarder (then socat): the network is the helper's own,
  labelled with the run that made it. Only that run removes it; a leftover is removed only if nothing is attached and its
  run is gone; anything else refuses.

### Implementation review, round 1 (Codex, REQUEST-CHANGES) and what was done

1. Blocker, a malformed config could print a line of itself (a `configparser` exception quotes it), and regex redaction of
   rclone's stderr cannot be complete: done. `verify_conf.py` catches everything and prints only the exception class;
   rclone's stderr is never printed, only which of a fixed list of known causes appeared (`invalid_grant`, `network`, ...)
   or `unrecognised`. `build_conf.py` does the same. Tests feed secret-bearing malformed input and check stdout and stderr.
2. Blocker, only the refreshed token was checked, while the published file kept the authorization's access token, and a
   read-back would use whatever `SP_RCLONE_CONF` named: done. The build keeps the refresh token only (the access token is
   a fixed placeholder, expired; measured: rclone 1.76.1 then refreshes before any request, and an EMPTY access token does
   not refresh, so a placeholder it is). The verifier requires exactly that shape: rclone's own client (no `client_id`,
   `client_secret`, service account or other key, case-sensitive), `drive.readonly`, the crypt remote, sections and nothing
   else. And every read-back now runs the verifier in the container that downloads, then downloads with the copy it just
   verified: a config of any other shape (the cluster's included) refuses before any request, and the token used is the one
   tokeninfo just checked. Tests: a stored live access token beside the refresh token (mismatched grants), the cluster's
   layout, case-variant keys, a `DEFAULT` section, another remote, another crypt remote.
3. Major, .NET's `GetAccessRules` skips entry types it does not model: done, the raw read above. Measured on the
   workstation: a callback entry for Everyone written through Win32 shows up raw as `AccessAllowedCallback` and refuses; a
   GUID-less object entry is stored by Windows as a plain one, so NTFS cannot hold that case. Live cases: a callback entry
   on a descendant, and one beside the owner rule on the top.
4. Major, an unrecognised host fell through to the POSIX checks: done, only Windows and Linux are accepted (above). Tests:
   `Windows_NT`, `Darwin`, `FreeBSD`, `linux` with a fake 700 refuse and run nothing.
5. Major, Linux checked only the top, and `mkdir -p`/`chmod` follow symlinks: done, each directory on its own (above).
   Tests: a symlinked top or subdirectory refuses and nothing changes in the target; a subdirectory on a filesystem that
   does not enforce modes refuses; a file in a subdirectory's place refuses; a wrong mode on each subdirectory is repaired.
6. Minor, a relative escrow path: done, resolved to an absolute path before the sign-in.
7. Minor, the publish-after-verify test was textual: done, replaced by runs of the script against a stub `docker` that
   plays each container: verified (published, the containers' flags), wrong grant (deleted; kept since the PR review),
   transient failure (kept
   unverified; `verify` publishes it later; a second authorize refuses without a sign-in), inside the state directory by
   path and by a symlinked alias (refused before any container), relative and missing escrow, a busy or stale network.

### Implementation review, round 2 (Codex, REQUEST-CHANGES; the last round) and what was done

Its closure of round 1: 1, 4, 6 and 7 closed; 2 open (item 3 below); 3 and 5 partly (items 1, 2 and 6 below).

1. Blocker, Win32 drops a trailing dot or space from a name (and Git Bash maps such names, and `: * ? " < > |`, to other
   characters), so bash and PowerShell could name different objects: done. Such a component, or one of those characters or a
   control character, refuses in bash before any conversion. PowerShell refuses unless `GetFullPath` returns exactly the path
   it was given (`state-acl-path-not-canonical`), and the walk refuses a descendant whose name ends in a dot or a space
   (`state-acl-descendant-ambiguous-name`, checked before anything reads it). Live: both path forms refuse and create nothing;
   a real `x.` (made through `\\?\`) beside an owner-only `x` refuses.
2. Blocker, Linux: `-L dir/` follows the link, and a logical `cd` could resolve `..` differently: done. A `.` or `..`
   component refuses (`state-path`), trailing slashes are removed before any check, the path is resolved physically
   (`cd -P`) and must be the same object (`-ef`) as the one checked. Tests: a symlinked top given as `state/` and `state//`
   refuses and its target is untouched; `x/../state`, `./state` and `/` refuse.
3. Blocker, the token JSON: rclone decodes it case-insensitively, so a `ACCESS_TOKEN` beside the placeholder would be used:
   done. Exactly the four keys, case-sensitively, all strings; no two keys equal when lowercased (duplicates too); a refresh
   token of token characters only; `token_type` Bearer; the obscured crypt values base64url. And rclone never reads the file's
   text: the tmpfs copy is a canonical rendering of the checked values, so no parser difference (comments, continuation
   lines, key case) can reach it. Tests for each.
4. Major, the read-back mounted any `SP_RCLONE_CONF`: done. `sp_readback_conf`: an absolute POSIX path to a regular file
   (not a link) owned by the user, in a directory PROVED owner-only without creating or repairing anything (Linux
   `SP_PROVE_ONLY`; on Windows a populated directory is never rewritten), not inside the state directory (by identity), and on
   Linux the file itself 600 or 400 (on Windows the walk covers it). Checked before the run lock. Tests for each refusal.
5. Major, rclone's diagnostics reached the terminal: done. `authorize.py` runs `rclone authorize`: its stdout (the paste
   block) is inherited unread, and of its stderr only the sign-in link is printed, plus a fixed code. Rehearsed offline with
   the real rclone: the auth container's whole stderr was the link and `PASS authorize-completed`. The read-back's download
   now runs inside `verify_conf.py copy <stamp>`, which prints only `PASS readback-downloaded` or a fixed code.
6. Minor, the "raw" descriptor has passed through .NET's normalization (a zero-mask callback entry disappears): not done,
   recorded as a residual. What that normalization drops cannot grant access: entries with no rights, inherit-only entries on
   files, entry types the access check ignores. Reading the Win32 descriptor needs compiled P/Invoke in every proof run.
7. Major, a failed `mktemp` in the live check: done. The base must exist and have the expected name and form, or the
   check stops before doing anything.
8. Minor, the live check's assertions: done. The fresh case asserts the exact descriptor (owner, protected, one explicit
   rule: the user, FullControl, CI|OI, propagation None); each descendant case also snapshots the descendant's descriptor.
9. Minor, the runbook said macOS: done, Linux and Windows only.

### PR review bots (reviewer-codex, reviewer-claude) and what was done

At 573a344bb, besides findings the Codex round 2 also raised (the Linux path, the live check's `mktemp`), and at fad3667ec
(reviewer-codex APPROVED, with a nit):

1. The crypt values went to `rclone obscure -` with a line end, and the builder's tests stub `obscure`: done. The value
   alone is sent (a value holding a line break refuses), a test pins the exact stdin, and a test in the helper image
   round-trips fake values through the real rclone's `reveal`. The offline rehearsal built a config from a fake escrow and
   both values revealed to it byte for byte. (rclone reads the first line of stdin, so the old form was also correct;
   nothing now depends on that.)
2. tokeninfo has never been observed live, and a mismatch deleted the fresh config: done. A mismatch (verify exit 3) now
   keeps the file, never published or used, and prints what Google reported: the scope names and the client id (public
   identifiers, in a fixed character set). The message tells the owner how to tell a wrong grant (delete, revoke,
   authorize again) from a misread answer (report it; no second sign-in).
3. The read-back built its image from a tag-pinned base and unpinned `apk` packages, in the container that holds the
   token and the crypt keys: done. Both bases are pinned by digest and nothing is installed: the pinned rclone binary on
   the pinned python. socat is replaced by a byte-for-byte forwarder in `authorize.py` (unit-tested, and rehearsed offline
   through the real `127.0.0.1` publish). The read-back still needs Docker Hub for the two bases if they are not cached, as
   the earlier `rclone/rclone:1.76.1` did.
4. The fixed network name let a second run remove a first run's network: done. The network carries the creating run's
   host and PID; only the run that made it removes it at exit, and a leftover is removed only if nothing is attached and
   that run is gone (`kill -0`), else the run refuses. The subnet stays fixed in 10.251.x (a Docker pool must never land in
   192.168), so two runs cannot coexist; the second refuses.
5. Every PowerShell exception was `state-acl-error`: done. It is now `state-acl-error (<.NET type name>)`, no message; the
   bash side accepts only that form (anything else is `state-acl-unverifiable`). Checked on the workstation:
   `state-acl-error (System.Management.Automation.MethodInvocationException)`.
6. The repository check used a logical `cd`: done, `cd -P` on the checked path.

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
bind-mount case). Run 2026-12-15 on the workstation after implementation review round 2: 36 passed, 0 failed, including the
two callback-entry cases and the trailing-dot and trailing-space cases. Since plan round 2 that includes: a descendant directory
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
- The DACL is read through .NET's security model, which drops entries that cannot grant access (implementation review
  round 2, item 6).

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
- **Helper `scripts/specpulse-readback-auth.sh`** (image `scripts/specpulse-readback-auth/`: the `rclone/rclone:1.76.1`
  binary on `python:3.14-alpine`, both pinned by digest, no package manager; `authorize.py`, `build_conf.py`,
  `verify_conf.py`). Three containers, the same hygiene flags as the recipes:
  - auth: `authorize.py` runs `rclone authorize drive <blob {"scope":"drive.readonly"}> --auth-no-open-browser`. rclone
    listens on the container's 127.0.0.1:53682 only, so authorize.py's forwarder relays a published `127.0.0.1:53682` (host
    loopback only) to it, byte for byte. Of rclone's logs only the link reaches the terminal; its stdout (the paste block
    holding the token) goes only into the next container's stdin. No escrow, no output directory.
  - build: `--network none`; the escrow file read-only (its path made absolute first); writes
    `<dir>/rclone.conf.unverified` exclusively (`O_EXCL`, 0600): `[gdrive]` (`type = drive`, `scope = drive.readonly`, a
    token holding the refresh token only, beside a fixed expired placeholder) and `[gdrive-crypt]`
    (`remote = gdrive:ailab-backups`, `filename_encryption = standard`, `directory_name_encryption = true`, the password and
    salt obscured by `rclone obscure -` on stdin), the same layout as the cluster's (checked: no `root_folder_id`, no team
    drive). Prints only lengths.
  - verify (`verify_conf.py`; also `verify` alone, to re-check and keep the token alive): the file must have exactly the
    shape the build writes; then on a tmpfs copy `rclone lsf gdrive-crypt:` must refresh through the refresh token and list
    the DECRYPTED `velero/`; the refreshed access token must be new; tokeninfo (POST, token in a header) must report exactly
    `drive.readonly` and rclone's client. The build's `rclone.conf.unverified` becomes `rclone.conf` only on a pass (see
    Round 2, item 1).
  - The network is the helper's own (a leftover with nothing attached is replaced, one in use refuses), removed at exit.
  - `<dir>` = `SP_READBACK_DIR` (default `~/.sp-readback`), proved by `sp_owner_only_dir`, never inside the state directory
    (which the tooling containers mount) or a repository. A second authorize refuses while the file exists.
- **Where it goes, how it is used:** the owner attaches the file to the password-manager entry. For a read-back it sits in
  that owner-only directory and `SP_RCLONE_CONF=<dir>/rclone.conf just sp-backup-readback <stamp> <manifest-sha256>` mounts it
  read-only into the helper's image, where `verify_conf.py` verifies it on the tmpfs copy and only then
  `rclone copy gdrive-crypt:specpulse-backups/<stamp>` runs with that copy (the remote names match). Google expires a
  refresh token unused for six months: run `verify` at least every few months (each read-back refreshes it too).
- **Rehearsed offline** (2026-12-15): the same containers against a fake OAuth provider (the blob's `auth_url`/`token_url`
  pointed at it; nothing reached Google): the link printed on stderr; the request asked for
  `https://www.googleapis.com/auth/drive.readonly` with rclone's client `202264815644.apps.googleusercontent.com`; the
  "browser" went through the real host publish (`docker port`: `127.0.0.1:53682` only); the paste block reached the build;
  the config was written with the expected layout into an ACL-proved directory, which still proved owner-only with the file
  inside; a second build refused. No real sign-in was started.
- **Tests** (`scripts/tests/test_specpulse_readback_auth.py`): the built config (both paste forms) has no client id, scope
  `drive.readonly`, the refresh token only, the escrowed crypt values obscured, mode 0600, the shape the verifier accepts,
  and nothing secret on stdout; an existing file is never replaced; bad input refuses and writes nothing; an unexpected
  error prints only its class. The verifier: the forced refresh, the shape refusals, malformed input, wrong grants, revoked
  grants and network failures with fixed codes, tokeninfo by POST. The script, run against a stub `docker` (Implementation
  review, round 1, item 7). And the read-back verifies in the container that downloads.
