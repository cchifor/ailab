# Runbook: the owner escrow (tier 0)

The owner escrow is the off-site, owner-only copy of everything needed to rebuild the estate when the cluster, the NAS
and the workstation are all lost. Everything else (OpenBao, SOPS, Velero) depends on keys that live inside one of those.

| Piece | Where | Who can open it |
|---|---|---|
| `escrow-identity.age`: an age X25519 identity, encrypted with the owner's passphrase (age scrypt) | Google Drive `My Drive/ailab-escrow`, plus the operator's private `ESCROW_DIR` | The owner, with the passphrase |
| `escrow-recipient.txt` = `scripts/escrow/recipient.txt`: the public key | Same places, and this repo | Public. Anyone can encrypt TO it |
| `tier0-<UTC>.tar.age`: the bundle, encrypted to the recipient | Drive; the newest is current | Whoever opens the identity |
| `RECOVERY-README.txt` = `scripts/escrow/RECOVERY-README.txt` | Drive | Public text, no secrets |

The passphrase exists only with the owner: a password manager and a paper copy. It must be printable ASCII; the tools
refuse anything else, so that a Windows shell and the age CLI on a recovery machine produce the same bytes. The
operator never prints, stores or logs it. It reaches a tool only on stdin, and only a tool in the `escrow` service,
which has no network. The tools print nothing about it: no length, no shape, only OK, MATCH or NO MATCH, or a refusal.

**Why Drive's plain remote.** The off-site rclone config (`backup-offsite/rclone-offsite-config`) also has a crypt
remote, but that remote's key is in SOPS. A crypt copy would need the age key in order to open the thing that holds the
age key. The files are age-encrypted before they leave the workstation. Cloudflare R2 was not possible: the Cloudflare
token is scoped to DNS and Access.

## The tools (`scripts/escrow/`)

| Tool | Service | Passphrase | Does |
|---|---|---|---|
| `mk-escrow.py create\|verify` | `escrow` (no network) | yes | Makes or checks the identity. `create` refuses to overwrite |
| `try-pass.py` | `escrow` | yes | MATCH or NO MATCH against the identity, after checking it against `identity.sha256`; FAILED for a damaged or different identity file |
| `mk-bundle.py` | `escrow-k` (checkout, SSH key, cluster) | **no** | Builds the bundle, encrypted to the public recipient. Refuses unless `ESCROW_DIR/escrow-recipient.txt` equals the reviewed `scripts/escrow/recipient.txt` (`ESCROW_REKEY=1` during a re-key only) |
| `verify-bundle.py <bundle>` | `escrow` | yes | Unlocks the identity, decrypts in memory, checks everything |
| `upload.sh localsums\|sums\|put\|move` | `escrow-up` (encrypted outputs + kubeconfig only) | no | Drive, through a throwaway rclone pod; sha256 read-back. `sums` is all-or-nothing, `put` never overwrites, `move` is resumable; nothing deletes |
| `selftest.py` | `escrow` | dummy | Every tool above with dummy data and kubectl/rclone stubs (`test/`), including refusals, tampering, partial reads and an interrupted move |

`mk-bundle.py` builds the bundle in memory and never writes plaintext to disk. It holds:
- `_out/` small files: the SOPS age key, talosconfig, the live talos-backup age key (tier C, ADR 0021 §5) and the other
  keys there. NOT the admin@ai kubeconfig: ADR 0021 §5 keeps no standing copy of it, because `talosctl kubeconfig`
  regenerates it from the escrowed talosconfig.
- Every `terraform.tfstate` and non-example `*.tfvars` under `kubernetes/infra/` and `tofu/`, and `.env` if present.
- The workstation SSH key pair and `known_hosts`.
- `cluster/secrets.json`: Secrets `openbao/openbao-keys`, `openbao/openbao-breakglass-token` and
  `velero/velero-repo-credentials`.
- `cluster/openbao-raft-<UTC>.snap`: a fresh raft snapshot. The root token goes to the pod on stdin. The pod's copy sits
  in `/dev/shm` and is removed on exit.

It fails, and writes nothing, when:
- a required member is missing or empty (`REQUIRED` in `escrow_common.py`), or a directory cannot be read;
- a Secret value is not exact UTF-8;
- the snapshot is not exactly `meta.json`, `state.bin`, `SHA256SUMS` and `SHA256SUMS.sealed` with matching sums;
- any source file or Secret changes between two reads.

`verify-bundle.py` checks:
- unique names, and membership equal to `MANIFEST.json`;
- every size and sha256, and the manifest's recipient;
- the required members and the required Secret keys;
- exactly one consistent raft snapshot;
- the names file.

Not in the bundle yet: the cloudlab tofu states (`../cloudlab`) and any key the Work-folder scan moves into OpenBao.
OpenBao data is covered by the raft snapshot, but only as of the bundle's time.

## Setup (operator, PowerShell 7, from the MAIN checkout)

```powershell
cd scripts/escrow
$env:ESCROW_DIR = "<a private local directory>"   # identity, recipient, bundles, README copy; never in a repo
$env:SSH_DIR = "$HOME/.ssh"
docker compose build
docker compose run --rm -T escrow python -I /tools/selftest.py      # must end "selftest: OK"
```

"Clipboard" below means `Get-Clipboard -Raw | docker compose run --rm -T ...`: the owner copies the passphrase and the
operator runs the command. Clear the clipboard afterwards. Use PowerShell 7 (`pwsh`); Windows PowerShell 5.1 re-encodes
native pipes.

## Refresh the bundle (when tier 0 changes)

Refresh after a root-token or unseal rotation, a Velero repository password change, a new tofu module or state, or a
new SSH key. Building needs no passphrase; verifying does.

```powershell
docker compose run --rm -T escrow-k python -I /tools/mk-bundle.py                  # prints the bundle name
<clipboard> | docker compose run --rm -T escrow python -I /tools/verify-bundle.py tier0-<UTC>.tar.age &&
  docker compose run --rm -T escrow-up sh /tools/upload.sh put gdrive:ailab-escrow tier0-<UTC>.tar.age tier0-<UTC>.names.txt
```

Keep the `&&`: PowerShell runs the next line even when a native command fails, so two separate lines would publish a
bundle that `verify-bundle.py` rejected.

The top folder holds only verified bundles, and its newest one is current. If the owner is not available to verify,
stage the bundle in `gdrive:ailab-escrow/unverified` instead (`put gdrive:ailab-escrow/unverified ...`; it is encrypted
to the same recipient, so it is still useful). Promote it after `verify-bundle.py` passes. The digests come from the
LOCAL files that passed, so `move` refuses a Drive copy that differs from what was verified:

```powershell
<clipboard> | docker compose run --rm -T escrow python -I /tools/verify-bundle.py tier0-<UTC>.tar.age &&
  docker compose run --rm -T escrow-up sh /tools/upload.sh localsums tier0-<UTC>.tar.age tier0-<UTC>.names.txt > $env:ESCROW_DIR/promote-<UTC>.sha256 &&
  docker compose run --rm -T escrow-up sh /tools/upload.sh move gdrive:ailab-escrow/unverified gdrive:ailab-escrow promote-<UTC>.sha256
```

### How `move` works

`move FROM TO SUMSFILE` moves every file listed in `ESCROW_DIR/SUMSFILE` (`<sha256>  <name>` lines, the output of
`localsums` for files verified locally, or of `sums` for files that are only on Drive). `sums` and `localsums` print
nothing unless every file was read, so a redirect never leaves a partial list. Before `move` moves anything, it checks
every file, and it refuses:
- a file that is at both ends;
- a digest that differs from the sums file;
- a file that is at neither end.

A file already at `TO` with the right digest counts as done. So after an interruption, run the same command again. It
never deletes.

## Check a passphrase without seeing it

```powershell
<clipboard> | docker compose run --rm -T escrow python -I /tools/try-pass.py      # MATCH / NO MATCH only
```

FAILED (not NO MATCH) means the local `escrow-identity.age` is damaged or the wrong file. Fetch the Drive copy and
compare its digest (`upload.sh sums`) before concluding anything about the passphrase.

## Re-key (lost passphrase, or the owner wants a new one)

The old escrow cannot be opened without its passphrase. The bundle's sources are all still live, so re-keying means
building a new escrow, not recovering the old one. The new set is staged and verified BEFORE the old one moves.

1. Locally, move the old identity, recipient and bundles into `ESCROW_DIR/superseded-<UTC>/`. Copy
   `RECOVERY-README.txt` into `ESCROW_DIR`.
2. Create, then verify in a separate run (the owner puts the NEW passphrase on the clipboard):
   `<clipboard> | ... escrow python -I /tools/mk-escrow.py create`, then the same with `verify`.
3. Build the bundle with `ESCROW_REKEY=1` (the repo's `recipient.txt` still names the old key until step 9), then run
   `verify-bundle.py` on it with the new passphrase.
4. Stage on Drive: `... escrow-up sh /tools/upload.sh put gdrive:ailab-escrow/next-<UTC> RECOVERY-README.txt escrow-recipient.txt escrow-identity.age tier0-<UTC>.tar.age tier0-<UTC>.names.txt`
5. Record the digests. The new set comes from the LOCAL verified files; the old sets exist only on Drive:
   - `... upload.sh localsums <the new file names> > $env:ESCROW_DIR/new-<UTC>.sha256`
   - `... upload.sh sums gdrive:ailab-escrow <the old top-level file names> > $env:ESCROW_DIR/old-<UTC>.sha256`
   - if `unverified/` holds bundles, they are encrypted to the OLD key:
     `... upload.sh sums gdrive:ailab-escrow/unverified <their names> > $env:ESCROW_DIR/old-unverified-<UTC>.sha256`
6. Move the old sets aside:
   - `... upload.sh move gdrive:ailab-escrow gdrive:ailab-escrow/superseded-<old UTC> old-<UTC>.sha256`
   - `... upload.sh move gdrive:ailab-escrow/unverified gdrive:ailab-escrow/superseded-<old UTC>-unverified old-unverified-<UTC>.sha256`
     (a location allows one subdirectory level, hence the suffix).
7. Promote the staged set: `... upload.sh move gdrive:ailab-escrow/next-<UTC> gdrive:ailab-escrow new-<UTC>.sha256`

   If a move is interrupted, run the same command again. Until step 7 finishes, the set may be split between folders;
   recovery then follows the README's rule (try each identity; a bundle opens only with its own).
8. Run `verify-bundle.py` once more on the local set, then confirm the top folder with `upload.sh sums`.
9. Update `scripts/escrow/recipient.txt` and `scripts/escrow/identity.sha256` (the new identity's digest) in one PR,
   with the `RECIPIENT` of the nightly OpenBao snapshot (`security/openbao/raft-snapshot.yaml`; the script test
   fails while the two differ). Snapshots taken before the merge stay encrypted to the old identity: keep it.
   Merge it the same day. Until it merges, every nightly snapshot (00:30Z) is encrypted to the old identity, which after
   a lost passphrase nobody can open. Do not wait for 00:30Z: once Flux has applied the merge (the CronJob's script
   shows the new `RECIPIENT`), run one snapshot at once with
   `kubectl --context admin@ai -n openbao create job --from=cronjob/openbao-snapshot openbao-snapshot-rekey-<date>`.
   That run proves the new recipient by its own envelope check: its log has no
   `FAIL the envelope's recipients are not exactly the pinned one`, and the job succeeds. If it fails, the recipient
   is wrong; fix it before the next 00:30Z run.
   Until it merges, every `mk-bundle.py` run needs `ESCROW_REKEY=1`, and `try-pass.py` FAILS on the new identity
   unless run with `ESCROW_REPO_IDENTITY_SHA256=` empty (its NO MATCH is then UNCONFIRMED).
10. Delete the superseded folders only after the owner has test-opened the new escrow, and with the owner's OK.

History:
- 2026-12-19 10:49Z: created.
- 2026-12-19 13:47Z: re-keyed after the first passphrase was lost.
- 2026-12-22 07:26Z: re-keyed after the second passphrase was lost (bundle tier0-20261222T072647Z; the 12-19 and 12-21 sets moved to `superseded-20261219T134742Z/` and `superseded-20261219T134742Z-unverified/`).
  Its step 9 PR (#2603) was not merged the same day. Every nightly snapshot from 2026-12-23 up to the first snapshot
  run that passes its envelope check on the new recipient is encrypted to the 12-19 identity, whose passphrase is
  lost, so the escrow cannot open them. The 12-22 bundle holds a
  raft snapshot of its own. The owner test-opened the 12-22 escrow with its passphrase on 2026-12-26 (step 10).
- 2026-12-28: a snapshot on the 12-22 recipient is proved, up to its copy off-site. The operator started both jobs by
  hand, after the first run of `openbao-relay-agent-iac-provision` had ended (09:51:31Z).
  - `openbao-snapshot-b8-0951`, 09:51:40Z to 09:51:47Z: it passed its envelope check. The file is
    `openbao-20261228T095142Z-8c7d5df1.snap.sops`, encrypted to
    `age19376n7gyfnrl0tfwzjwxu5mfjqr89ls53fjq5r34ewltlcrwmy5q9dnjdw`, the recipient of
    `scripts/escrow/recipient.txt`. The ciphertext's sha256 is
    `e7dcb0f59c303b2330b7d13dd18ef2d1c3aff1cd8c1a378c108ffdf7614f9504`.
  - `rclone-openbao-b8-0951-1`, 09:51:51Z to 09:52:09Z: `verified and copied` for the same file with the
    same ciphertext sha256, and `RESULT: OK` at the end.

## Recover

Follow `RECOVERY-README.txt` in the Drive folder; it needs only the `age` tool (v1.1 or newer) and the passphrase. Work
in a private, unsynced folder and delete the plaintext afterwards. Then:
- restore the age key to `kubernetes/infra/_out/age.agekey`;
- bring OpenBao back with `docs/runbooks/openbao-recovery.md`, using the unseal key and root token from
  `cluster/secrets.json`, or the raft snapshot;
- Velero restores need the repository password from `cluster/secrets.json`.

The repo's own SOPS escrow of the unseal key (`kubernetes/infra/openbao-unseal.sops.yaml`) covers the case where only
the cluster is lost; it needs the workstation's age key, not the owner.
