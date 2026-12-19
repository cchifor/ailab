# Runbook: the owner escrow (tier 0)

The owner escrow is the off-site, owner-only copy of everything needed to rebuild the estate when the cluster, the NAS
and the workstation are all lost. Everything else (OpenBao, SOPS, Velero) depends on keys that live inside one of those.

| Piece | Where | Who can open it |
|---|---|---|
| `escrow-identity.age`: an age X25519 identity, encrypted with the owner's passphrase (age scrypt) | Google Drive `My Drive/ailab-escrow`, plus the operator's private `ESCROW_DIR` | The owner, with the passphrase |
| `escrow-recipient.txt` = `scripts/escrow/recipient.txt`: the public key | Same places, and this repo | Public. Anyone can encrypt TO it |
| `tier0-<UTC>.tar.age`: the bundle, encrypted to the recipient | Drive (the newest is current) | Whoever opens the identity |
| `RECOVERY-README.txt` = `scripts/escrow/RECOVERY-README.txt` | Drive | Public text, no secrets |

The passphrase exists only with the owner: a password manager and a paper copy. The operator never prints, stores or
logs it. It reaches the tools only on stdin, from the clipboard, and the tools print nothing about it: no length, no
shape, only MATCH or NO MATCH, or a refusal.

**Why Drive's plain remote.** The off-site rclone config (`backup-offsite/rclone-offsite-config`) also has a crypt
remote, but that remote's key is in SOPS. A crypt copy would need the age key in order to open the thing that holds the
age key. The files are age-encrypted before they leave the workstation. Cloudflare R2 was not possible: the Cloudflare
token is scoped to DNS and Access.

## What the bundle holds

`mk-bundle.py` builds it in memory and never writes plaintext to disk.
- `_out/` small files: the SOPS age key, kubeconfig, talosconfig and the other keys there.
- Every live `terraform.tfstate` and `*.tfvars` under `kubernetes/infra/` and `tofu/`, and `.env`.
- The workstation SSH key pair and `known_hosts`.
- `cluster/secrets.json`: Secrets `openbao/openbao-keys`, `openbao/openbao-breakglass-token` and
  `velero/velero-repo-credentials`.
- `cluster/openbao-raft-<UTC>.snap`: a fresh raft snapshot. The root token goes to the pod on stdin, and the snapshot's
  internal SHA256SUMS are verified.

`MANIFEST.json` holds every member's sha256. After encrypting, the tool unlocks the identity with the passphrase,
decrypts, and checks every member against the manifest and against a second read of its source.

Not in it yet: the cloudlab tofu states (`../cloudlab`) and any key the Work-folder scan moves into OpenBao. OpenBao
data is covered by the raft snapshot, but only as of the bundle's time.

## Setup (operator, from the MAIN checkout)

```sh
cd scripts/escrow
export ESCROW_DIR=<a private local directory>   # holds the identity, recipient and bundles; never in a repo
export SSH_DIR=$HOME/.ssh
docker compose build
docker compose run --rm -T escrow python -I /tools/selftest.py     # a dummy passphrase, no owner secret
```

In PowerShell, feed the clipboard on stdin with `Get-Clipboard -Raw | docker compose run --rm -T ...`. Every command
below that says "clipboard" means that.

## Refresh the bundle (when tier 0 changes)

Refresh after a root-token or unseal rotation, a Velero repository password change, a new tofu module or state, or a
new SSH key. Building a bundle needs only the public recipient. Verifying it needs the passphrase, so ask the owner to
put it on the clipboard.

```sh
clipboard | docker compose run --rm -T escrow-k python -I /tools/mk-bundle.py
docker compose run --rm -T escrow-k sh /tools/upload.sh gdrive:ailab-escrow tier0-<UTC>.tar.age tier0-<UTC>.names.txt
```

Every upload is read back by sha256. Superseded bundles can stay; the newest is current.

## Check a passphrase without seeing it

```sh
clipboard | docker compose run --rm -T escrow python -I /tools/try-pass.py      # MATCH / NO MATCH only
```

## Re-key (lost passphrase, or the owner wants a new one)

The old escrow cannot be opened without its passphrase. The bundle's sources are all still live, so re-keying means
building a new escrow, not recovering the old one.

1. Move the local identity, recipient and bundles into `ESCROW_DIR/superseded-<UTC of the old bundle>/`.
2. Create the new identity. It refuses to overwrite.
   `clipboard | docker compose run --rm -T escrow python -I /tools/mk-escrow.py create`
3. Verify it in a separate run: `... mk-escrow.py verify`.
4. Build a new bundle (above). Its in-run verification uses the new passphrase.
5. On Drive, move the old files aside. Nothing is deleted:
   `docker compose run --rm -T escrow-k sh /tools/upload.sh --supersede gdrive:ailab-escrow superseded-<UTC> RECOVERY-README.txt escrow-recipient.txt escrow-identity.age tier0-<old>.tar.age tier0-<old>.names.txt`
6. Upload the new set: RECOVERY-README.txt, escrow-recipient.txt, escrow-identity.age and the new bundle with its
   names file.
7. Update `scripts/escrow/recipient.txt` in a PR.
8. Delete the superseded folder only after the owner has test-opened the new escrow, and with the owner's OK.

History: created 2026-12-19 10:49Z. Re-keyed 13:47Z the same day, after the first passphrase was lost.

## Recover

Follow `RECOVERY-README.txt` in the Drive folder; it needs only the `age` tool and the passphrase. Then:
- restore the age key to `kubernetes/infra/_out/age.agekey`;
- bring OpenBao back with `docs/runbooks/openbao-recovery.md`, using the unseal key and root token from
  `cluster/secrets.json`, or the raft snapshot;
- Velero restores need the repository password from `cluster/secrets.json`.
