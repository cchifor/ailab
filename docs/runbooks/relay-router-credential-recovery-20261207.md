# Router credential recovery release (2026-12-07)

Status: published image; deployment PR held for the owner's merge.

## Why

A single upstream HTTP 401 (`authentication_error`) on the router-owned Codex login `codex-3` marked the account
`reauth_required` three times on 2026-12-06/07 (21:38Z, 07:02Z, 08:46Z), while the ChatGPT account's "Active sessions"
page still listed the router's sign-in as active and the login had never been refreshed. Each time, Codex capacity went to
zero (the other accounts were at 100 % of their windows) and every bot review and merge stopped.

## Change and source binding

- [llm-router PR 215](https://git.chifor.me/cchifor/llm-router/pulls/215) (head `701f89e554ff6a169c0109fd31604a2e4e0da396`,
  approved by both review bots): behind `ROUTER_CREDENTIAL_RECOVERY=1`, a 401 on a router-owned Codex login first tries ONE
  refresh-token renewal (the existing `CodexRenewer.renew`, on its existing chain), off the request path, before the account
  is marked `reauth_required`. Per sign-in (provider, account, secretRef, credentialGeneration): single-flight, one completed
  renewal per 15 minutes, 60 s spacing after an unreachable token endpoint. A refused renewal makes exactly the previous
  guarded write. Plan: `docs/plans/2026-12-07-credential-recovery.md` in llm-router.
- Released source: `1a8090caf0877b5d5fa589d9ebfc1583f6a52343` on `release/router-20261207-credential-recovery`, which is the
  LIVE source `4e4bb34e2f968f9450aabe9cf228d3e70c8bab71` plus this change only (llm-router `main` carries unreleased commits
  that do not ship here). The change is identical to the PR's apart from main's `monotonicNs` context.
- **How the released source was checked against the reviewed PR.** #215 merged into llm-router `main` as `79b6024` from
  reviewed head `701f89e` (base `4a469c0`). Comparing the PR's change (`4a469c0..701f89e`) with the release change
  (`4e4bb34..1a8090ca`): the same 19 files. 17 are byte-identical at `701f89e` and `1a8090ca` (`git rev-parse <commit>:<path>`
  blob ids equal). `packages/plugins/router-engine/index.ts` differs only in unchanged context: its changed lines are identical
  (SHA-256 of the `+`/`-` lines `0625fd5a22a11c03` on both). `packages/modules/inference/index.ts` differs in one changed line, the
  `Options` interface, which on `main` also carries the unreleased `monotonicNs` field; the edit itself (adding
  `attemptStartedAt?: number` to `observeFault`'s `used` type) and the call-site change are the same.
- Tests (Docker, Node 26.10, pnpm 10.32.1) on the released source: typecheck OK, 49/49 and 3281 passed / 21 skipped (base
  3250/21), build OK, `check:architecture` (known #79 only), `test:production` passed.

## Archive and image

- Archive `router-0.1.0-20261207-credential-recovery-r2.tar.gz` (Relay release `v0.2.0` asset 1575), 29,457,740 bytes,
  SHA256 `b80ea1d1730686c543ef0a8bdd736757ba7a5a86f98ba0ffa42eb8ad163e35c2`; authenticated readback matched. Built with
  the same packaging that rebuilds the live 4e4bb34 archive with all 880 non-dependency files byte-identical. Against the live
  archive, only the touched modules' `dist` files, `SOURCE_COMMIT` and the scripts manifest's source change, plus the new
  contract, plugin and registry files; the web UI is unchanged.
- Packaging commit `c2562d55c42b4577ffb7100b663ff9bd5a2d2e2e` on Relay `packaging/router-credential-recovery-20261207`
  (Relay `release/*` is owner-only since 2026-12-01, so router packaging no longer uses `release/router-*`); it changes only
  the router entry of `deploy/ci/releases.json`.
- [Publication 174098](https://git.chifor.me/cchifor/relay/actions/runs/174098) passed. Receipt
  `deployment-images-174098.json` (SHA256 `d39de4be361ebbb9e71cc829ea409ed52eeafc4f29b593182c125fb4037bb3f3`) binds the
  packaging commit, archive, source and runtime
  `docker.io/library/node@sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0` to image
  `registry.chifor.me/llm-router/router@sha256:a73534357fe296a5ead700dbe09211d54fe6475076eb35e822f49b15b285a89a`
  (anonymous pull of the index and its child: 200).

## Deployment change

`kubernetes/apps/apps/llm-router/router.yaml`: the router and backup-init image pins, the source/release annotations, and
`ROUTER_CREDENTIAL_RECOVERY: "1"`. Nothing else: trust, routes, accounts, credentials, storage, resources, mounts and the
backup label are unchanged. No storage or migration change, so no new backup label.

## Rollout and rollback

Owner merge (protected path), then the existing [router rollout procedure](llm-router.md): one Ready router (Recreate,
about 20 s without routing), backup init successful, the new image and source, `credential-recovery` in the plugin list.
After rollout: a Codex request through the router completes; the next 401 on a router-owned Codex login should audit
`account.credential_recovered` (or `account.health_changed` if OpenAI refuses the renewal).

Rollback: revert this deployment commit. That restores all four pinned fields together (the router and backup-init images
`registry.chifor.me/llm-router/router@sha256:f180cf7f1f960782a46dff6bb73cb955ce34dcb6e083daed0b1202f58753b457`, and the
`chifor.me/source-commit` 4e4bb34 / `chifor.me/release` router-0.1.0-20261126-messages-native-output annotations), so the pod is
not labelled with this release, and it removes `ROUTER_CREDENTIAL_RECOVERY` (the old image would ignore it anyway). Nothing was
migrated.
