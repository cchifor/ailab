# Claude Code 2.1.321 and Fable 5.2 on `claude-4` (2026-12-18)

**Planned for about 12:15Z · `no-automerge`.** Hold for the operator's notice and the traffic decision below.
[Deploy 12](relay-router-main-6b77f83-20261218.md) stays on both containers. The sole Deployment change is
`ROUTER_CLAUDE_CLI_CANARY=claude-4=2.1.321` on `router`. Leave `ROUTER_CLAUDE_MODEL_ALIASES` unset,
model-scoped limits on and the saved installation pin at 2.1.283. No automatic expiry or fleet rollout.

Source references are to llm-router `6b77f83`. The [operator plan](https://git.chifor.me/cchifor/llm-router/src/commit/6b77f839acd2dbcbf3529b0598b03710896d5039/docs/plans/2026-12-16-claude-models.md)
is `docs/plans/2026-12-16-claude-models.md`. The ailab manifests here are under `kubernetes/apps/apps/llm-router/`.

## How the pod gets 2.1.321

**Deploy 12 ships without the Claude CLI.** The first inference request or manual usage check installs
2.1.321 if it is missing. Startup registers the provider without calling `ensure`. Saving changed
`provider-claude` settings with `sdk-resume` also calls `ensure` once per distinct managed version.
Automatic checks only use an existing installation.
See `packages/plugins/provider-claude/index.ts:203–218,251–259,400–430,463–468`,
`packages/kernel/settings.ts:28–31,133–156` and `packages/plugins/subscription-login/cli.ts:192–201,236–243`.

- At boot `apps/router/main.ts:58–63` parses the overrides. A binding needs a unique account ID and an exact
  key in `CLAUDE_PROFILES`. Only 2.1.283 and **2.1.321** qualify. Legacy SDK support for 2.1.281 does not qualify it.
  The account binding takes precedence over the saved pin and enables exact catalogue handling for that seat
  (`packages/modules/claude-models/index.ts:9–28,149–169,181–192,216–226`).
- With no `claudeCommand`, `CliInstaller.ensure` reuses a readable regular file at
  `/data/tools/_anthropic-ai_claude-code_2.1.321/node_modules/@anthropic-ai/claude-code-linux-x64/claude`.
  The database directory determines the tools directory. Both versions can coexist on the `llm-router-data` PVC
  (`router.yaml:192–193,371–387`, `packages/plugins/subscription-login/index.ts:20–29,87–98` and
  `packages/plugins/subscription-login/cli.ts:28–36,83–89,245–257,294–300`).
- On a miss, `npm view` checks the exact wrapper version and Node engine. npm installs
  `@anthropic-ai/claude-code@2.1.321` and its platform package from the default `https://registry.npmjs.org/`
  into a private staging tree with `--ignore-scripts --engine-strict`. npm checks registry tarball integrity.
  Both packages passed separate SHA-512 checks during qualification (plan lines 225–231). The router pins
  no independent hash. It checks the staged binary's `--version` before publishing by rename and verifies
  the required version at use, caching checks by native file identity. See `packages/plugins/subscription-login/cli.ts:51–81,146–159,294–320`
  and `packages/adapters/claude-sdk/index.ts:90–94,172–206,217–234`.
- **Egress permits the fetch.** The router policy allows cluster DNS on UDP/TCP 53 and public IPv4 HTTPS on
  TCP 443 excluding RFC1918 (`router.yaml:402–407,433–457`). The edge policy selects the proxy and retirement
  adds ingress only (`edge.yaml:205–220`, `retirement-transport.yaml:24–36`). No namespaced Cilium policy applies.
  The cluster-wide rules select Relay agents and proxies (`kubernetes/apps/relay-internal-tls/environment-cilium.yaml:21–35,42–55`).
  Registry availability and free PVC space still matter on a miss. Allow for staging and npm's temporary cache
  in addition to the installed profile (about 230–330 MiB, `docs/subscriptions.md:16`).

**Check the volume before the roll.** December 16's 502 was a 5.2 request on **2.1.283** (plan lines 5–7).
It establishes neither a 2.1.321 cache hit nor access to 5.2. The operator can check both paths as the router
user on the mounted PVC. A readable file with the wrong version will fail verification.

```sh
df -h /data
for v in 2.1.283 2.1.321; do
  cli="/data/tools/_anthropic-ai_claude-code_${v}/node_modules/@anthropic-ai/claude-code-linux-x64/claude"
  if test -f "$cli" && test -r "$cli"; then "$cli" --version
  else echo "$v missing or unreadable"; fi
done
```

**Offline check.** The [deploy 12 archive](relay-router-main-6b77f83-20261218.md#archive-and-image)
matched SHA-256 `17efa8c8…7e7e8` and contained neither a Claude binary nor a Claude Code package dependency.
With that archive on Node 26.10.0, networking disabled and two synthetic alias-only seats, baseline, canary
and revert boots left the tools directory absent. The two fixed routes below each selected one target.
The resolver returned the table below and reverted to its left column. No live install, subscription call,
production cache inspection or cluster rehearsal was performed.

## Who gets the new models

**Decide before the roll.** Isolate `claude-4` per step 2, or explicitly accept that **every request placed
on `claude-4`**, including ordinary `pool-claude` traffic, uses 2.1.321 for the hour and until removal.
A test route alone leaves that traffic in place. A retry in a mixed pool can switch model IDs. The other
managed seats, including `claude-5`, and sign-in stay on 2.1.283.

| Alias | Saved 2.1.283 | `claude-4` on 2.1.321 |
|---|---|---|
| `fable` | `claude-fable-5-1` | `claude-fable-5-2` |
| `sonnet` | `claude-sonnet-5` | `claude-sonnet-5-5` |
| `haiku` | `claude-haiku-4-5-20251001` | `claude-haiku-5-5` |
| `opus` | `claude-opus-5-5` | `claude-opus-5-5` |

**An enabled `fable` grant suffices.** Routing and provider admission check the deployment spelling first.
The provider then resolves the alias to the highest eligible release for that seat. Step 4's extra
`allowedModels` grant is for a literal `claude-fable-5-2` target. Leave grants alone for the alias probes.
Check for disabled-model replacements and custom spellings before switching into exact mode.
See `packages/modules/routing/index.ts:208–225,411–413`, `packages/plugins/provider-claude/index.ts:203–210,236–253`,
`packages/modules/claude-models/index.ts:52–74,86–109`, `packages/plugins/subscription-login/logins.ts:191–198`
and the plan's CLI evidence at lines 266–271.

**Operator preparation is separate from this change** (plan lines 297–377). Rehearse on staging and snapshot
accounts, policies, effective pools, deployment variables, saved and active plugins, key IDs and scopes without
key material. Confirm the saved and active 2.1.283 pin, no command override, cached rollback binary, existing
`sdk-resume`, active `api-anthropic`, tools, output limits, distinct identities and quota pools, Fable headroom
on both seats and enough capacity left for ordinary callers.

For isolation, freeze edits and key approvals. Set `exposeModels: false`, remove manual deployments and
exclude the seat from **every** ordinary Claude pool, including mixed, disabled, fixed and wildcard pools.
Apply this to `claude-5` too for an isolated control. Keep `pool-claude` alias-only or narrower. Check
incoming fallbacks, pointers, Assistant selection and unrestricted credentials. Wait for sync and drain.
Require the plan's six-response `scripts/check-claude-canary.jq:12–38` check to pass before switching and
again before publishing isolated routes. Leaving the seats in ordinary pools is a departure from that plan.
Exposure governs direct lookup independently of membership (`packages/modules/routing/index.ts:31–38`,
`packages/plugins/smart-pools/pools.ts:112–120`).

## Restart and gap

**The operator's restart notice applies to all router users.** Flux changes the pod template. One
`Recreate` replica drains for up to 20 s, releases the RWO volume and starts a replacement. Budget **about
70–78 s with no Ready router** each way. Deploys 7 and 8 saw [75 s](relay-router-main-cbf55fd-20261216.md#results)
and [76 s](relay-router-main-a3234ec-20261217.md). The edge can hold new connections for 85 s (images 10 s).
Streams can break and clients can time out. A cold CLI install adds latency after readiness.
See `router.yaml:51–63,95–109,121–136,196–209` and `edge.yaml:41–55`.

Wait for the new binding in the Deployment and replacement pod since the digest stays the same. Check
`Previously completed router backup verified`, `/ready` 200 and [deploy 12's startup report](relay-router-main-6b77f83-20261218.md#after-the-roll).
Stop on log event `claude.invalid_overrides` or `claudeOverrideError: true` in admin `GET /admin/v1/status`.
Both overrides are discarded together and the pod can still be Ready
(`packages/runtime/cordis.ts:8–11`, `packages/plugins/api-admin/index.ts:48–55`).

## Rollback

**Revert this canary PR.** Stop new test traffic, drain, revoke disposable keys and keep exclusions in
place. Confirm the cached 2.1.283 and its saved pin first. Removing the binding triggers another Recreate
gap. With no override, `claude-4` again selects 2.1.283 and `fable` resolves to 5.1. Confirm `values.claudeVersion`
and `active.claudeVersion` in `GET /admin/v1/plugins/subscription-login/config` are both `2.1.283` with
`pending: false`. Check the first restored Fable attempt. No image change or database restore is needed.

The unused 2.1.321 tree can stay on the PVC. Saved routes, exclusions, grants and key scopes survive the
revert. After the restart remove temporary route references and routes, undo any temporary grants, then
restore membership, exposure and access from the snapshot. Verify effective settings before resuming.
See plan lines 471–508, `packages/modules/claude-models/index.ts:151–160`,
`packages/plugins/subscription-login/cli.ts:245–257,294–300` and `packages/kernel/settings.ts:156–164`.

## Fable probes

**Operator decision, 2026-12-18:** ordinary `pool-claude` traffic placed on `claude-4` runs the new profile during
the canary (option 2, no isolation). The proof uses a temporary single-seat route, `claude-4-canary`, added after
the roll and removed at the end of the canary watch.

### Add the route (after the roll)

The route is a smart-pools pool; its managed route has one target per member (`packages/plugins/smart-pools/pools.ts:116–139`).
`models.claude: "*"` passes the requested alias through, as `pool-claude` does, and `allow` limits it to two aliases.

```json
{
  "name": "claude-4-canary", "providers": ["claude"], "include": ["claude-4"],
  "access": ["subscription"], "models": { "claude": "*" }, "allow": ["fable", "sonnet"],
  "fallbacks": [], "maxAttempts": 1, "anthropicMessages": true
}
```

1. As admin, `GET /admin/v1/plugins/smart-pools/config`. Keep the response (values and ETag) for the removal.
2. Append the entry to `.values.pools` and `PATCH` the same URL with `{"values": <complete edited values>}` and the
   ETag in `If-Match` (browser sessions also send `X-Router-Client: web`). Omitted fields take their defaults:
   namespace `default`, enabled, `credits: last` (`pools.ts:20–42`).
3. After sync, `GET /admin/v1/pools`: exactly one target `claude-4-canary:claude-4`, `models: ["fable","sonnet"]`,
   `maxAttempts: 1`, `fallbackAliases: []`.
4. Add `claude-4-canary` to the routes of the probe key (`key:key_23f0823b6934`); record its previous route list.
   That key is route-scoped (today: `dw-3`, `pool-claude`, `pool-claude-api`, `pool-codex-api`, `qwen-27b`).

### Probes

1. **Baseline, already taken:** 2026-12-18 02:07Z, `fable` via `pool-claude`, `x-request-id`
   `987df1c8-8253-4e6f-8c72-53c071ecbc32`, expected `claude-fable-5-1` on 2.1.283.
2. **Canary:** `fable`, then `sonnet`, with `X-Router-Route: claude-4-canary` (#301 helper, `max_tokens` 32). Require
   on the admin trajectory `claudeLaunch.version = 2.1.321` and `claudeLaunch.model = claude-fable-5-2`, then
   `claude-sonnet-5-5`. The first request also installs 2.1.321 (see below); allow it the install time.
3. **Control:** `fable` with `X-Router-Route: pool-claude`. Read the seat from the trajectory: on any seat other than
   `claude-4` require `claude-fable-5-1` / 2.1.283 (claude-5 is the usual one). If it lands on `claude-4`, it is a
   second canary sample, not a control; repeat once.

Match `attempt.started.data.accountId` to `attempt.completed` by `attemptId` and read `data.claudeLaunch`
(`packages/modules/inference/index.ts:933–956`). Check admin Status for `claude.invalid_overrides` /
`claudeOverrideError` once after the roll.

### Remove the route (end of the canary watch)

Order matters: a pool's route is refused removal while a key uses it (`pools.ts:23`).
1. Restore the probe key's previous route list.
2. `GET /admin/v1/plugins/smart-pools/config` for a fresh ETag, delete the `claude-4-canary` entry from
   `.values.pools`, `PATCH` with `If-Match`. Check `/admin/v1/pools` no longer lists it.

## If installing 2.1.321 fails

There is **no fallback to 2.1.283** and **no failover to another seat**:
- `CliInstaller.ensure` runs one install job per version (`packages/plugins/subscription-login/cli.ts:249–270`),
  bounded by `installTimeoutMs`. An npm or registry failure, a timeout or a missing binary raises
  `RouterError('CLI_INSTALL_FAILED', …, 503)` (`cli.ts:48–76`), whose `retryable` is false by default
  (`packages/contracts/index.ts:835`).
- The inference loop rethrows a non-retryable fault instead of trying another target
  (`packages/modules/inference/index.ts:1390`). So **every request placed on `claude-4` fails with 503
  `CLI_INSTALL_FAILED`**, `pool-claude` traffic included, and the next request on `claude-4` tries the install again.
- **Settings saves too:** while the canary is on, a `provider-claude` save with `sdk-resume` verifies every seat's
  installed binary (`packages/plugins/provider-claude/index.ts:413–430`), so it also runs the 2.1.321 install and is
  **refused** if that fails. Today's switch-ons come before the canary; a later save (session storage) needs 2.1.321
  installed first.

So the canary probe goes first, right after the roll, before ordinary traffic is likely to land on `claude-4`
(about one Claude request an hour). **If it fails with `CLI_INSTALL_FAILED`, revert this pin at once**: `claude-4`
returns to the cached 2.1.283 and nothing else changes.

## First hour on `claude-4` only

- **Attempts.** Match each attempt by seat, including failed attempts before pool failover. Check the launch
  pairs against the right column. Record `attempt.failed` code, status, phase and `claudeResultCategory`.
  Watch for `CLI_INSTALL_FAILED`, `CLI_ENGINE_MISMATCH`, `UNSUPPORTED_CLAUDE_CLI`, `SEAT_EXEC_FAILED`,
  `SEAT_PROTOCOL_ERROR`, `TIMEOUT`, 401 `REAUTH_REQUIRED`, 403 model denial, 404 `MODEL_NOT_AVAILABLE`
  and 429 `RATE_LIMITED` with any `limitScope` and `pausedUntil`. Stop on refusal, unexpected retry,
  wrong seat or pair, missing terminal evidence or install failure. See `packages/modules/inference/index.ts:1357–1367`,
  `packages/adapters/seat-host/claude-result.ts:9–30,42–71` and `packages/adapters/claude-sdk/index.ts:23–24`.
- **Fable quota.** In `GET /admin/v1/usage` compare fresh `claude-4` readings before and after 5.2. Check
  `seven_day_overage_included` (`limits.windows[].model = overage_included`, scope `Fable`), `usedPercent`,
  reset and account-wide weekly headroom. A retained display row or unchanged rounded percentage cannot
  confirm consumption. Record uncertainty and hold expansion. The `overage_included` window alone cannot
  block `fable` because routing compares model names literally.
  See `packages/plugins/provider-claude/index.ts:64–103,298`, `packages/plugins/usage/index.ts:56–68,840–857`
  and `packages/modules/routing/index.ts:370–373`.
- **One usage check.** Wait at least a minute after the last reading or attempt. Confirm enabled `haiku`
  first so the probe selects Haiku 5.5. If Haiku is unavailable, check the grant order to avoid Sonnet. Send
  `POST /admin/v1/usage/refresh` with `{"accountId":"claude-4","force":true}`. Require `claude-4` in
  `probed`, `probe.ok`, a new `probe.lastAttemptAt` and fresh `limits.observedAt` with source `probe`.
  Check skips, backoff and `probe.error` before drawing conclusions. See `packages/plugins/provider-claude/index.ts:439–468,481–495`
  and `packages/plugins/usage/index.ts:151–157,528–566,676–682,870–880`.
- **Memory.** Correlate the seat's runs with router container working set, restarts, OOM kills and
  `claude.run_unreaped`. Memory is shared. Keep `maxRunning` at 8, with room for one automatic check
  outside that cap. Request 2816Mi, limit 4096Mi (`router.yaml:353–370`,
  `packages/plugins/provider-claude/index.ts:160–181`). Roll back on lost headroom, stalls or restarts.
  At the hour mark report the evidence and keep the saved pin unchanged.
