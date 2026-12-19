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
| `try-pass.py` | `escrow` | yes | MATCH or NO MATCH against the identity |
| `mk-bundle.py` | `escrow-k` (checkout, SSH key, cluster) | **no** | Builds the bundle, encrypted to the public recipient |
| `verify-bundle.py <bundle>` | `escrow` | yes | Unlocks the identity, decrypts in memory, checks everything |
| `upload.sh put\|move\|sums` | `escrow-up` (encrypted outputs + kubeconfig only) | no | Drive, through a throwaway rclone pod; sha256 read-back |
| `selftest.py` | `escrow` | dummy | Every tool above with dummy data, including the refusal and tamper cases |

`mk-bundle.py` builds the bundle in memory and never writes plaintext to disk. It holds:
- `_out/` small files: the SOPS age key, kubeconfig, talosconfig and the other keys there.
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
<clipboard> | docker compose run --rm -T escrow python -I /tools/verify-bundle.py tier0-<UTC>.tar.age
docker compose run --rm -T escrow-up sh /tools/upload.sh put gdrive:ailab-escrow tier0-<UTC>.tar.age tier0-<UTC>.names.txt
```

Upload only a bundle that `verify-bundle.py` passed. If the owner is not available to verify, upload it anyway; it is
encrypted to the same recipient. Keep the previous bundle on Drive until the new one has been verified. The newest
*verified* bundle is current.

## Check a passphrase without seeing it

```powershell
<clipboard> | docker compose run --rm -T escrow python -I /tools/try-pass.py      # MATCH / NO MATCH only
```

## Re-key (lost passphrase, or the owner wants a new one)

The old escrow cannot be opened without its passphrase. The bundle's sources are all still live, so re-keying means
building a new escrow, not recovering the old one. The new set is staged and verified BEFORE the old one moves.

1. Locally, move the old identity, recipient and bundles into `ESCROW_DIR/superseded-<UTC>/`. Copy
   `RECOVERY-README.txt` into `ESCROW_DIR`.
2. Create, then verify in a separate run (the owner puts the NEW passphrase on the clipboard):
   `<clipboard> | ... escrow python -I /tools/mk-escrow.py create`, then the same with `verify`.
3. Build the bundle, then run `verify-bundle.py` on it with the new passphrase.
4. Stage on Drive: `... escrow-up sh /tools/upload.sh put gdrive:ailab-escrow/next-<UTC> RECOVERY-README.txt escrow-recipient.txt escrow-identity.age tier0-<UTC>.tar.age tier0-<UTC>.names.txt`
5. Move the old set aside. It checks every source before moving anything:
   `... upload.sh move gdrive:ailab-escrow gdrive:ailab-escrow/superseded-<old UTC> <the old file names>`
6. Promote the staged set: `... upload.sh move gdrive:ailab-escrow/next-<UTC> gdrive:ailab-escrow <the new file names>`
7. Update `scripts/escrow/recipient.txt` in a PR.
8. Delete the superseded folder only after the owner has test-opened the new escrow, and with the owner's OK.

History:
- 2026-12-19 10:49Z: created.
- 2026-12-19 13:47Z: re-keyed after the first passphrase was lost.

## Recover

Follow `RECOVERY-README.txt` in the Drive folder; it needs only the `age` tool (v1.1 or newer) and the passphrase. Work
in a private, unsynced folder and delete the plaintext afterwards. Then:
- restore the age key to `kubernetes/infra/_out/age.agekey`;
- bring OpenBao back with `docs/runbooks/openbao-recovery.md`, using the unseal key and root token from
  `cluster/secrets.json`, or the raft snapshot;
- Velero restores need the repository password from `cluster/secrets.json`.

The repo's own SOPS escrow of the unseal key (`kubernetes/infra/openbao-unseal.sops.yaml`) covers the case where only
the cluster is lost; it needs the workstation's age key, not the owner.
