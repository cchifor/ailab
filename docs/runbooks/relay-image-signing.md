# Relay release image signing

Relay's environment tool (relay-connector) and the hub refuse an image digest unless it carries a
cosign signature from a pinned public key. The operator signs each Relay release's images by hand
(the release line's set; see [Signed images per release line](#signed-images-per-release-line));
the private keys never leave OpenBao. Design v2 was cross-reviewed (codex and Fable) and approved by the
owner on 2026-12-01.

What a signature means: **the reviewed release's tag-push CI run produced this digest.** It does not
mean the image is free of defects, and it does not cover a compromised signing host.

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
| v0.30 | the same four, then `relay/vm-guest` (last): five |
| v0.31 | the same four, then `relay/vm-agent`, `relay/vm-agent-install` and `relay/vm-guest` (last): seven |
| v0.32 | the same seven as v0.31, in the same order |

The three after the four are the VM-per-agent provider's (relay#1051):

| Repository | From | What it is | What its digest names |
|---|---|---|---|
| `relay/vm-guest` | v0.30 | the guest artifact: what an agent VM image is built from | one OCI manifest that is no image (`artifactType: application/vnd.relay.vm-guest.v1`) |
| `relay/vm-agent` | v0.31 | the agent of a VM site, one for each site | the one linux/amd64 image manifest, never an image index |
| `relay/vm-agent-install` | v0.31 | what installs that agent | the same |

The signer treats all three alike: it compares the digest that the registry answers, and cosign signs that manifest.
It does not look at the kind. That no digest is an index is the release's own check (`import_image` in relay
`deploy/ci/publish-relay.py`); a signature on an index would not cover the images below it.

The set and its order are the release's own fixed list, also in that file, and `plan` refuses an asset with
another one. **A v0.30 release that names the seven cannot be signed, and neither can a v0.31 release that names the
five** (cut from a tree whose list has not got the two of the VM agent yet). A new release takes hours: read the list at
the release commit before the tag.

**Before the first v0.31 release is signed, the operator deploys the wider scope of `relay-signer`**, once: the two
repositories that this line adds. The registry's list is the union of all lines, so the play takes nothing from v0.30.

```sh
just registry --check                                          # what it would change; `mode` says reload or restart
just registry                                                  # when `mode` is reload
just registry -e registry_zot_config_allow_restart=true        # after the notice, when `mode` is restart
```

Alone this is an access-control change, which zot reloads in place. Something else of the registry's role that was
merged since the last play goes with it, and may need a restart: the check says so (`registry-cache.md`, "Reload or
restart").

If the play is forgotten, every image whose repository the running registry does not grant yet ends with `sign-failed`,
the others are signed, and the run ends with `ok: false` and a non-zero exit. Nothing has to be undone: run the play,
then the same `sign` command again, which skips what is signed and signs the rest.

The control-plane (hub) image is never signed. A tag whose line is not in the table is **refused** before any
credential or network call. Lines are never inherited, so each new minor line is a reviewed decision. To add one,
agree the set and its order with the console owner, then change, in one PR:

1. `SIGNED_REPOS_BY_LINE` in `scripts/relay-image-sign.py`;
2. its copy `REPOS_BY_LINE` in `scripts/relay-image-sign-driver.py`
   (`test_driver_and_signer_agree_on_the_repositories` keeps them equal);
3. if it adds a repository, `relay-signer`'s list in `ansible/roles/registry_zot/defaults/main.yml`, which is the
   union of every line's set (the zot tests read it from the signer). Deploy it with `just registry` before
   signing: an access-control change reloads zot in place;
4. if the line gets the VM agent while `ansible/relay-agent-vm-image-inputs.yml` pins a release of it, that release's
   values in `vm-guest-release.json`: `relay_agent_runtime.py check` refuses the change without them, and the job
   `relay-agent-site-render` prints them on that pull request.

Nothing else holds a copy: the e2e test (`request()` and its push fixture) and the zot tests read
`SIGNED_REPOS_BY_LINE` from the planner, and `HostToDriverTest` checks that the request the host builds for each line
passes the driver's own checks. Do add the new line's own cases to `scripts/tests/test_relay_image_sign.py`.

## Signing a release

**The operator's workstation signs, by the operator's ruling of 2026-12-17, with one condition** (the record: a comment
on #2748, 2026-12-26). Its RAM is suspected of flipping a bit (`talos-upgrade.md`), and the digests that get a signature
pass through that memory. The signature itself is made in OpenBao. The condition is a second pair of eyes: **before the
pull request that pins a release is merged, a second host (dev-worker-4) verifies every digest of the release line with
cosign against the receipt**, with the digests from its own fetch of the release asset. A digest that it cannot verify
stops the pin. It did so for v0.28.0 (#2124) and v0.29.0 (#2664), four each; it is five from v0.30, seven from v0.31. Its
result goes on the pull request of the pin. The exception ends, and its condition with it, when the workstation passes a
memory test (then nothing is suspected any more), or when the owner rules otherwise.

The second host verifies with the signer's cosign, v2.6.5, once for each entry of `signedImages` in the release asset
that it fetched itself, in its own checkout of `main`:

```sh
cosign verify --key docs/keys/relay-image-signing.pub --insecure-ignore-tlog=true --offline=true \
  -a repo=<repo> -a version=<tag> -a commit=<sourceCommit> registry.chifor.me/<repo>@<digest>
```

Then the asset's repositories and digests must be the same, in the same order, as `plan.images` in the receipt, and its
`sourceCommit` the same as `plan.commit`. (cosign 3 has no `--offline`; leave it out there.)

A dev-worker or a CI runner never signs: the code of agents and of pull requests runs there. Verifying needs only the
public key.

The script needs this, and stops at the first that is missing:

- a checkout of ailab on a reviewed `main`, with python 3, git, docker, kubectl and sops;
- the operator's own logins, with the kubectl context named `admin@ai` and the SOPS key where the script looks for it
  (it sets that path itself, in the main checkout, also when the run is in a worktree);
- a way to `registry.chifor.me` and to OpenBao, and to `ghcr.io` and Docker Hub, where the two pinned images come from
  that the signer image is built of.

After a play that widened the registry's list, repeating the newest signed release is a cheap check. When this was
written that was v0.30.0 (`sign v0.30.0 --execute`): the run mints a token and revokes it, finds all five of its line
`already-signed`, `relay/vm-guest` among them, and ends with `ok: true`. An older line does not read every repository:
v0.29 signs four and has no `relay/vm-guest`. It is the live command and has no mode that only verifies: an image whose
first check fails is signed again and pushed. Where all is signed it never logs in as `relay-signer`, so it proves no
push, neither into the old repositories nor into the new ones. A second plain `just registry`, once zot serves again,
logs every scoped user in; it restarts nothing.

Each run of the script, also a second one after a failure, reads the job logs of the release run, and Gitea keeps those
for 14 days. After that it refuses, before it mints anything.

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
  asset, missing, repeated or with another digest in the run's `IMAGE` lines, or absent from the registry); the same
  kind of refusals for v0.30's five and v0.31's seven, and that a v0.30 release or request which offers v0.31's two is
  refused before a token is minted or cosign runs; unlisted lines refused before any forge call or credential; the
  driver's input checks for each of these lines.
- `scripts/tests/test-relay-image-sign-e2e.sh`: runs real OpenBao, configured by the provision Job's own script,
  a throwaway registry and the pinned cosign. It checks that the sign-only token signs, that each signature
  verifies with the active key and not the standby, the `.sig` tags, idempotence, that the annotations bind the
  version, that a token without the policy cannot sign, and the per-line sets: v0.17 signs three and leaves the Pi
  image alone, v0.18 signs four with the Pi image last, v0.30 signs five with the guest artifact last (a manifest
  that is no image) and signs nothing when it is offered v0.31's two as well, v0.31 signs seven, and other sets or
  lines are refused.

## Registry

`relay-signer` (`registry_zot_scoped_push_users`) may read, create and update exactly the union of every line's
images: `relay/worker-runtime`, `relay/infrastructure-agent`, `relay/egress-proxy`, `relay/worker-runtime-pi`,
`relay/vm-guest`, `relay/vm-agent` and `relay/vm-agent-install`.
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
- 2026-12-26: v0.30 adds `relay/vm-guest`, last (#2710): five. The same day v0.31 gets its entry, with
  `relay/vm-agent` and `relay/vm-agent-install` before the guest artifact: seven. The registry was
  played with v0.30's list, and v0.30.0 is released, signed and pinned (its five digests, on #2124). Nothing of v0.31 is
  released yet, and the registry has not been played with its two repositories.
