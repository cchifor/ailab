# Relay release image signing

Relay's environment tool (relay-connector) and the hub refuse an image digest unless it carries a
cosign signature from a pinned public key. The operator signs each Relay release's images from the
workstation (the release line's set; see [Signed images per release line](#signed-images-per-release-line));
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

## Signed images per release line

Which images a release signs is decided per release line (`v<major>.<minor>`) in
`SIGNED_REPOS_BY_LINE` (`scripts/relay-image-sign.py`), in the order the release asset's `signedImages` lists them:

| Line | Signed images, in order |
|---|---|
| v0.17 | `relay/worker-runtime`, `relay/infrastructure-agent`, `relay/egress-proxy` |
| v0.18 | the same three, then `relay/worker-runtime-pi` (last) |
| v0.19 | the same four as v0.18, in the same order |
| v0.20 | the same four as v0.18, in the same order |
| v0.21 | the same four as v0.18, in the same order |
| v0.22 | the same four as v0.18, in the same order |
| v0.23 | the same four as v0.18, in the same order |
| v0.24 | the same four as v0.18, in the same order |
| v0.25 | the same four as v0.18, in the same order |
| v0.26 | the same four as v0.18, in the same order |
| v0.27 | the same four as v0.18, in the same order |
| v0.28 | the same four as v0.18, in the same order |
| v0.29 | the same four as v0.18, in the same order |
| v0.30 | the same four, then `relay/vm-guest` (last) |

`relay/vm-guest` is the guest artifact of the VM-per-agent provider (relay#1051): what an agent VM image is built
from. It is one OCI manifest and is signed like an image. It is in the table because the release's own fixed list
holds it (relay `deploy/ci/publish-relay.py`, `SIGNED_REPOS`), and `plan` refuses an asset with another set: a v0.30
release cut before relay publishes the artifact cannot be signed. **Before the first v0.30 release is signed, the
operator deploys this scope with `just registry`.** Alone it is an access-control change, which zot reloads in place;
zot restarts only when the same play carries a change that is not reload-safe (`registry-cache.md`, "Reload or
restart"). If the step is forgotten, the first four are signed, the registry refuses the push for `relay/vm-guest`,
and the run ends with `sign-failed` for it, `ok: false` and a non-zero exit. Nothing has to be undone: run
`just registry`, then the same `sign` command again, which skips the four and signs the fifth. The provider's other two images,
`relay/vm-agent` and `relay/vm-agent-install`, are not released yet and get their own row with the release that
holds them.

The control-plane (hub) image is never signed. A tag whose line is not in the table is **refused** before any
credential or network call. Lines are never inherited, so each new minor line is a reviewed decision. To add one,
agree the set and its order with the console owner, then change, in one PR:

1. `SIGNED_REPOS_BY_LINE` in `scripts/relay-image-sign.py`;
2. its copy `REPOS_BY_LINE` in `scripts/relay-image-sign-driver.py`
   (`test_driver_and_signer_agree_on_the_repositories` keeps them equal);
3. if it adds a repository, `relay-signer`'s list in `ansible/roles/registry_zot/defaults/main.yml`, which is the
   union of every line's set (the zot tests read it from the signer). Deploy it with `just registry` before
   signing: an access-control change reloads zot in place.

Nothing else holds a copy: the e2e test (`request()` and its push fixture) and the zot tests read
`SIGNED_REPOS_BY_LINE` from the planner, and `HostToDriverTest` checks that the request the host builds for each line
passes the driver's own checks. Do add the new line's own cases to `scripts/tests/test_relay_image_sign.py`.

## Signing a release

From an ailab checkout on a reviewed `main`, with docker running and `kubectl --context admin@ai` working:

```sh
python scripts/relay-image-sign.py plan v0.18.0              # every check; prints the frozen plan
python scripts/relay-image-sign.py sign v0.18.0 --execute    # the same, then sign and verify
```

`plan` touches no secret. It FREEZES each input once and refuses (exit 1, `REFUSED: <reason>`) unless every
check holds:

1. **Tag.** `v<major>.<minor>.<patch>` on a line in the table above, annotated, resolved once to its tag object
   and commit SHA. Only the SHA is used after that.
2. **Release PR.** The commit is the merge of a PR into `release/v<major>.<minor>`. That branch must be
   protected (the `release/*` rule, `scripts/owner-ops/relay-release-protection.ops`, applied 2026-12-01). A
   review bot or the owner merged the PR (a release PR that changes `keys.rs` or `cosign.rs`, protected files, can
   only be owner-merged; the plan records who merged), and the PR's head is the merge commit's second parent. Each bot's last verdict
   (reviewer-claude id 47, reviewer-codex id 48, matched by account ID) is an approval of that exact head, neither
   dismissed nor stale.
3. **Asset.** Exactly one `deployment-images-<run>.json` on the published release. It is downloaded once by its
   attachment UUID, size-checked and hashed. `version` must be the tag, `sourceCommit` the SHA and `runId`
   `<run>`. Its `signedImages` must list exactly the line's images, in the table's order. Each entry is
   `{repo, digest, image}`: `digest` is `sha256:<64 hex>`, and
   `image` is exactly `registry.chifor.me/<repo>@<digest>`. The top-level `image`/`tag` belong to the
   control-plane image, which is not signed. A release without `signedImages` (anything before v0.17.0) is refused.
4. **Provenance.** Run `<run>` is a successful `push` run of `release.yaml@refs/tags/<tag>` at the SHA, with every
   job successful. From v0.17.0 that run builds every signed image from the tag commit with `--no-cache`. Its job
   logs carry exactly one `IMAGE <repo> <digest>` line per signed image, with the asset's digest, and no other
   `IMAGE` line.
5. **Key list.** Relay's `connector/src/cluster/keys.rs` at the SHA has a `PRODUCTION_KEYS` array of exactly two
   `PinnedKey` entries: `relay-image-signing` (`KeyRole::Active`), then `relay-image-signing-standby`
   (`KeyRole::Standby`). Their `spki` values (one base64 line each), as DER, must equal ailab's
   `docs/keys/relay-image-signing{,-standby}.pub`. The cfg(test)-only `TEST_KEY` is ignored.
6. **Registry.** Each `repo@digest` answers an anonymous manifest read with that digest.

`sign --execute` then:

- mints a token from role `relay-image-signer` (15 minutes) with the breakglass token, and checks it (orphan,
  non-renewable, that policy only);
- reads both public keys from OpenBao with it, which must equal `docs/keys/`;
- reads the `relay-signer` registry password from SOPS;
- builds the signer image (`relay-image-signer:cosign-v2.6.5`: cosign v2.6.5 pinned by digest, copied onto a
  digest-pinned python base);
- starts the container with both secrets on STDIN: read-only root, a 16 MiB tmpfs, no capabilities, no core dumps,
  nothing secret in its environment, argv or a file outside the tmpfs.

`scripts/relay-image-sign-driver.py`, inside the container, checks the request names exactly the line's images in
order (its own copy of the table), then verifies FIRST (anonymously, with the active key and
the annotations `repo`, `version` and `commit`) and skips an image that is already signed. It signs the rest with
`cosign sign --key hashivault://relay-image-signing --tlog-upload=false` in the legacy `sha256-<digest>.sig` tag
format, as `relay-signer`, then verifies each image again, anonymously. The token is revoked when the run ends,
whatever happened. A partial failure leaves the release partly signed, and a re-run is safe (verify-first).

The run prints a JSON **receipt**: the frozen plan, each image's action and verify results, the token accessor,
and the signer's images and ailab commit. Post it, unchanged, as a comment on ailab issue #2124 (the receipts
log, which Relay writers cannot edit) and on the Relay release PR. Then send
`SIGNED <tag>` with the signed digests to the console owner on the bus; their release receipt waits for it.

Tests:

- `scripts/tests/test_relay_image_sign.py`: every freeze check, each broken in turn against a fake forge, for a
  v0.17 release; for v0.18, the four-image plan and targeted refusals (the Pi image missing or misplaced in the
  asset, missing, repeated or with another digest in the run's `IMAGE` lines, or absent from the registry); unlisted
  lines refused before any forge call or credential; the driver's input checks for both lines.
- `scripts/tests/test-relay-image-sign-e2e.sh`: runs real OpenBao, configured by the provision Job's own script,
  a throwaway registry and the pinned cosign. It checks that the sign-only token signs, that each signature
  verifies with the active key and not the standby, the `.sig` tags, idempotence, that the annotations bind the
  version, that a token without the policy cannot sign, and the per-line sets: v0.17 signs three and leaves the Pi
  image alone, v0.18 signs four with the Pi image last, v0.30 signs five with the guest artifact last (a manifest that is no
  image), and other sets or lines are refused.

## Registry

`relay-signer` (`registry_zot_scoped_push_users`) may read, create and update exactly the union of every line's
images: `relay/worker-runtime`, `relay/infrastructure-agent`, `relay/egress-proxy`, `relay/worker-runtime-pi`
and `relay/vm-guest`.
The shared `ci` user cannot delete under `relay/**`
(`registry_zot_ci_no_delete_repositories`). It can still overwrite a tag, which makes verification fail closed
but cannot forge a signature. Retention keeps every `relay/**` tag, signatures included
(`docs/runbooks/registry-cache.md`).

## Status

- 2026-12-01: keys created (12:18Z, ailab #2120); public keys pinned in `docs/keys/` and sent to the console owner
  for Relay's `keys.rs`. `release/*` protected in cchifor/relay (owner op `relay-release-protection.ops`, 11:59Z).
  `relay-signer` and the `relay/**` no-delete rule: #2121 plus its Ansible-templating fix.
- Relay's side (pinned keys, owner-protected `keys.rs` and `cosign.rs`, annotation and minimum-version checks,
  no-cache builds, `IMAGE <repo> <digest>` lines in the tag-push run) lands with the Kubernetes-environments PRs.
  Until a release tag carries all of it, `plan` refuses, by design.
- 2026-12-03/04: v0.17.0 and v0.17.1 signed (receipts on #2124).
- 2026-12-04: per-line image sets; v0.18 adds `relay/worker-runtime-pi`, last. The planner, the driver and
  `relay-signer`'s scope changed together; unlisted lines are refused.
- 2026-12-26: v0.30 adds `relay/vm-guest`, last. Nothing of that line is released or signed yet, and the registry has
  not been reloaded with the wider `relay-signer` list.
