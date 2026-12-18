# Router release of `main` c0ba2db (2026-12-18)

**Deploy 11** goes on top of [deploy 10](relay-router-main-a3234ec-20261217.md) (`a3234ec`, ailab #2443).
**Rolling back to a3234ec takes only a revert**, even if someone saved `provider-claude` on this release.
Going back further to `16a1f62` still needs the [saved entry check](#rollback).

## What ships

llm-router `main` at `c0ba2db7db645b1a0eeb3f5026f93c54534b90f0` adds two merges to `a3234ec`.

| PR | Change |
|---|---|
| #297 (`67d0315`) | The router logs a reason for each saved plugin entry it refuses at startup. The summary distinguishes refused entries from disabled ones. |
| #296 (`c0ba2db`) | On defaults epoch 0, saving `provider-claude` omits `sessionStorage`, `thinking`, `contextManagement` and `promptCache` while they are off. A save also removes disabled keys left by an earlier save. |

The roll itself saves no settings. The editor sends `X-Router-Settings-Save: editor` so that submitting an unchanged
default leaves a previously absent field out of `plugins.yml`. API saves without that header persist supplied values,
including explicit pins. Both paths omit the four switches when off on epoch 0. Later epochs retain explicit opt-outs.

## Storage

**The backup label stays `pre-status-hours-20261217`**, from deploy 9. Neither merge changes the SQLite schema or adds
a migration. `user_version` stays 9. On both the roll and the rollback the init container verifies the existing snapshot
and takes no new one.

## Archive and image

- **Archive** `router-0.1.0-20261217-main-c0ba2db.tar.gz`, Relay release `v0.2.0` asset 2022, SHA-256
  `191df62954734694420e9fee5daa0e35ce55435fd3a548dccebc40fc968375b3`, `sourceDateEpoch` 1797522235.
- **Image** `registry.chifor.me/llm-router/router@sha256:01390ab0122bc440242d68573502bdaf49a7f601dce2cbf115014308c2fd34f5`
  (tag `parity-fa7fda797668-196241`) for both the backup init and the router.
- **Publication** by Relay run 196241 (#6475) from `packaging/router-main-c0ba2db-20261217` at
  `fa7fda79766896e940654d8641ff896786ee0a85` with BuildKit v0.33.0. Its receipt on Relay release `v0.2.0` is
  `deployment-images-196241.json`, SHA-256 `d300bf7eb806486eebd0f8b9823d3088739f9430325080ebd74b6b1be50dfa02`.

**Two independent builds on dev-worker-3** started on 2026-12-17 at 16:21:08Z and 16:24:08Z. Both produced the archive
SHA-256 above and the same image config (`248b7b4621f1…`). A later clean build from `fa7fda797` with CI's mirror base
and then CI itself reproduced the same manifest. The build recipe merged in Relay #981.

| Build | OCI manifest SHA-256 |
|---|---|
| dev-worker-3, 16:21:08Z | `01390ab0122bc440242d68573502bdaf49a7f601dce2cbf115014308c2fd34f5` |
| dev-worker-3, 16:24:08Z | `01390ab0122bc440242d68573502bdaf49a7f601dce2cbf115014308c2fd34f5` |
| Relay CI, run 196241 | `01390ab0122bc440242d68573502bdaf49a7f601dce2cbf115014308c2fd34f5` |

## Staging

Relay run 196241 passed its production smoke and backup test. **No cluster rehearsal or ailab end-to-end test ran.**

The production-shaped startup smoke ran the exact archive above in the pinned Node runtime as UID 1000 with
`--network none`. The epoch-0 data directory held a 57-entry composition. The only saved `provider-claude` inputs
were `transport: sdk-resume`, `warmSessions: false`, `maxRunning: 8` and `clientHints: drop`. All four new keys were absent.

```json
{"event":"plugins.startup","active":54,"refused":[],"disabled":["provider-mock","server-registration","worker-budget-authority"],"saved":57,"msg":"54 of 57 saved plugins active."}
```

The fixture deliberately disabled `provider-mock`. A fresh data directory gave 55 of 57 active. Neither run logged
a `plugin.refused` event.

## After the roll

Check both image digests, the source and release annotations, and the init log for `Previously completed router backup verified`.
Compare production's `plugins.startup` line with the one above. **Look for an empty `refused` list.** For each name in
`refused`, read its `plugin.refused` line for the reason, even if the pod is Ready. Compare `disabled` with the plugins
intentionally switched off in production. Differences from the fixture are expected and can change the active count.

## Rollback

**To deploy 10 (`a3234ec`), revert this pin.** This restores both images to
`registry.chifor.me/llm-router/router@sha256:ad238e872f8875956d87b91aa563ac0fe7bf6315fef2007c24bd1edfeff18758`,
`chifor.me/source-commit` to `a3234ecd600a0d8f549a500deb275994d318a3ba` and `chifor.me/release` to
`router-0.1.0-20261217-main-a3234ec`. No database restore or settings edit is needed. Deploy 10 already understands
all four keys and reads **any** `provider-claude` save made on c0ba2db, even with a switch on. Check the active plugins
through `GET /admin/v1/plugins` after the revert. Deploy 10 lacks the new startup diagnostics.

**Before starting deploy 9 (`16a1f62`, image `sha256:1f63f102…`), check `provider-claude` in `/data/plugins.yml`.**
Starting with c0ba2db, an epoch-0 editor save is safe for deploy 9 with all four switches off and `clientHints: drop`.
An enabled switch is saved. Deploy 9 rejects the whole entry if any of the four keys is present, even set to false,
or if `clientHints` is `keep`. Remove the four keys and restore the previous hint policy (`drop` here) before starting
that image. Use [deploy 10's rollback procedure](relay-router-main-a3234ec-20261217.md#rollback) and recheck the file,
especially after a save in deploy 10's editor, which still writes `sessionStorage: false`.
