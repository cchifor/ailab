# Relay release image signing

Relay's environment tool (relay-connector) and the hub refuse an image digest unless it carries a
cosign signature from a pinned public key. The operator signs each Relay release's three images
(`registry.chifor.me/relay/{worker-runtime,infrastructure-agent,egress-proxy}`) from the workstation;
the private keys never leave OpenBao. Design v2 was cross-reviewed (codex and Fable) and approved by the
owner on 2026-12-01.

What a signature means: **the reviewed release's tag-push CI run produced this digest.** It does not
mean the image is free of defects, and it does not cover a compromised workstation.

## Keys

Two OpenBao Transit keys, ecdsa-p256, `exportable=false`, `allow_plaintext_backup=false`,
`deletion_allowed=false`, created and checked daily by `openbao-relay-image-signing-provision`
(`kubernetes/apps/infrastructure/security/openbao/relay-image-signing-provision-job.yaml`):

| Key | Use |
|---|---|
| `transit/keys/relay-image-signing` | signs every release |
| `transit/keys/relay-image-signing-standby` | never used. It exists so that a compromise of the active key can be answered with a key every verifier already trusts. |

Relay pins BOTH public keys in its source (the key list is an owner-protected path). Read a public key
(PEM; public, safe to print) with the admin token, over the LAN NodePort or a port-forward, as
`openbao-estate-credentials.md` § "Reading a value" sets up:

```sh
bao read -format=json transit/keys/relay-image-signing | jq -r '.data.keys | to_entries[] | "\(.key)\n\(.value.public_key)"'
```

Each key has version 1 until someone rotates it. A rotation adds a version, and cosign signs with the
newest version, so **never rotate before Relay pins the new public key** (Rotation below).

## The signing token

Policy `relay-image-signer` grants exactly: `update` on `transit/sign/relay-image-signing/sha2-256`
(the one path cosign's hashivault signer writes), `read` on both keys (public keys), and
`auth/token/revoke-self`. Nothing signs with the standby key, nothing verifies, exports, backs up,
rotates, configures, trims or deletes a key, and the token reads no KV.

Token role `relay-image-signer` is the only way to mint one: an orphan service token carrying that
policy alone (no `default`), not renewable, with an explicit maximum TTL of 30 minutes. The signer asks
for 15 minutes and revokes the token when it finishes. Mint it with the admin token, and pipe it
straight to its consumer, never to the terminal or a file:

```sh
bao write -format=json auth/token/create/relay-image-signer ttl=15m | jq -r .auth.client_token | <consumer on stdin>
```

Every signature is an audited Transit call (the OpenBao audit log records the token's accessor and the
`sign` path).

## Rotation and compromise

- **Rotation (planned).** Distribute trust first: send the new public key (a new key version or a new
  key) to the console owner; Relay ships a release that pins old and new. Then sign with both until
  every verifier carries the new key, then drop the old one from Relay's list. Rotating the key in
  OpenBao before Relay pins the new version makes every new signature fail verification (fail closed,
  but a release cannot ship).
- **Compromise of the active key.** Sign the transition release with the standby key, which every
  verifier already trusts: a reviewed change to the `relay-image-signer` policy grants
  `transit/sign/relay-image-signing-standby/sha2-256` instead. Relay revokes the compromised key
  through its protected update path, a new standby is created, and every digest still deployed is
  re-signed.
- **Loss (a vault wipe without a snapshot).** `openbao-recovery.md`, the TRANSIT row: the Job creates new
  keys, which verify nothing until Relay pins them. Do not sign until it does.

## Status

The signer itself (`scripts/relay-image-sign.py`), the scoped registry user `relay-signer` and the
registry rule that takes `delete` on `relay/**` away from the shared CI user land in follow-up
changes; this page gains their sections then. Relay's side (pinned keys, owner-protected key list
and verifier, annotation and minimum-version checks, no-cache builds, `IMAGE <repo> <digest>` log
lines in the tag-push run) is the console owner's, agreed on the bus 2026-12-01.
