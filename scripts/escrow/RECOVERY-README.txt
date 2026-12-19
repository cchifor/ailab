ailab OWNER ESCROW (no secret is readable in this file)

FILES
  escrow-identity.age        The escrow private key (an age X25519 identity), encrypted with the OWNER'S PASSPHRASE
                             (age scrypt). Without the passphrase nothing here can be opened.
  escrow-recipient.txt       The matching PUBLIC key. Automation encrypts TO it; only the passphrase holder can decrypt.
  tier0-<UTC time>.tar.age   The tier-0 bundle, encrypted to the escrow recipient. Only verified bundles are kept in this
                             folder, and the newest is current.
  tier0-<UTC time>.names.txt Member names and sizes only.
  unverified/                Newer bundles not yet checked with the passphrase. Use one only if the current bundle fails.
  next-<UTC time>/           A new escrow being put in place by a re-key (it may be partial or empty).
  superseded-<UTC time>*/    Older escrows, kept until the owner has test-opened the current one. Then deleted.

WHICH ONE IS CURRENT
  The current escrow-recipient.txt equals scripts/escrow/recipient.txt in the ailab repo (GitHub mirror). Normally that
  is the top folder. If a re-key was interrupted, files can be split across the top folder and next-*/; then just try:
  a bundle opens only with its own identity, and age says "no identity matched" otherwise, so trying the wrong pair is
  harmless. Prefer the newest bundle that opens.

RECOVER (any machine with the age tool v1.1 or newer, https://age-encryption.org, e.g. `winget install FiloSottile.age`)
  Work in a private folder that is not synced to any cloud, and delete it afterwards.
  age -d -i escrow-identity.age -o tier0.tar.gz tier0-<time>.tar.age     (asks for the passphrase, then decrypts)
  tar -xzf tier0.tar.gz                                                 (MANIFEST.json holds every member's sha256)
  When you are done, delete tier0.tar.gz AND every extracted file: they are the plaintext keys.

WHAT THE BUNDLE HOLDS
  - files/kubernetes/infra/_out/age.agekey: the SOPS age key. It decrypts every *.sops.yaml in the ailab repo
    (GitHub mirror github.com/cchifor/ailab), including the Talos secrets bundle and the OpenBao estate seeds.
  - talosconfig (regenerate the admin kubeconfig with `talosctl kubeconfig`), the live talos-backup age key (it decrypts
    the etcd snapshots), the OpenTofu state and tfvars of every local module, .env, the workstation SSH key.
  - cluster/secrets.json: the OpenBao unseal key and root token, and the Velero repository password (plain text).
  - cluster/openbao-raft-<time>.snap: an OpenBao raft snapshot (restore: docs/runbooks/openbao-recovery.md).

The passphrase itself is held by the owner only (password manager + an offline paper copy).
How the escrow is made and refreshed: docs/runbooks/owner-escrow.md in the ailab repo.
