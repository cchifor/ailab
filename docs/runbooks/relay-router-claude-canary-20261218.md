# Claude Code 2.1.321 and Fable 5.2 on `claude-4` (2026-12-18)

## Operator decision

**2026-12-18 · Option 2, no isolation.** The operator accepted that **every request placed on
`claude-4`**, including ordinary `pool-claude` traffic, uses 2.1.321 from restart until revert. The usage
probe follows the same selection. Other managed seats and sign-in stay on 2.1.283. A retry in a mixed
pool can switch model IDs.

| Alias | Saved 2.1.283 | `claude-4` on 2.1.321 |
|---|---|---|
| `fable` | `claude-fable-5-1` | `claude-fable-5-2` |
| `sonnet` | `claude-sonnet-5` | `claude-sonnet-5-5` |
| `haiku` | `claude-haiku-4-5-20251001` | `claude-haiku-5-5` |
| `opus` | `claude-opus-5-5` | `claude-opus-5-5` |

Pre-warm the CLI as soon as the pod is Ready. Then add `claude-4-canary` for the single-seat probes.
Use `fable` via `pool-claude` on another seat as the control. Keep the temporary route through
[rollback verification](#rollback) if reverting during the watch.

**Planned for about 12:15Z · `no-automerge`.** Hold for the operator's restart notice.
[Deploy 12](relay-router-main-6b77f83-20261218.md) stays on both containers. The sole Deployment change is
`ROUTER_CLAUDE_CLI_CANARY=claude-4=2.1.321` on `router`. Leave `ROUTER_CLAUDE_MODEL_ALIASES` unset,
model-scoped limits on and the saved installation pin at 2.1.283. No automatic expiry or fleet rollout.

Source references are to llm-router `6b77f83`. The [operator plan](https://git.chifor.me/cchifor/llm-router/src/commit/6b77f839acd2dbcbf3529b0598b03710896d5039/docs/plans/2026-12-16-claude-models.md)
is `docs/plans/2026-12-16-claude-models.md`. The ailab manifests here are under `kubernetes/apps/apps/llm-router/`.

## How the pod gets 2.1.321

**Deploy 12 ships without the Claude CLI.** Startup registers the provider without calling `ensure`.
The [manual usage check](#pre-warm-at-readiness) installs 2.1.321 on a cache miss. Saving changed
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
  (`router.yaml:195–196,382–392`, `packages/plugins/subscription-login/index.ts:20–29,87–98` and
  `packages/plugins/subscription-login/cli.ts:28–36,83–89,245–257,294–300`).
- On a miss, `npm view` checks the exact wrapper version and Node engine. npm installs
  `@anthropic-ai/claude-code@2.1.321` and its platform package from the default `https://registry.npmjs.org/`
  into a private staging tree with `--ignore-scripts --engine-strict`. npm checks registry tarball integrity.
  The plan's **CLI evidence** (lines 225–231) reports SHA-512 verification of both packages but records
  no 2.1.321 integrity values to compare against the installation. The router pins no independent hash.
  It checks the staged binary's `--version` before publishing by rename and verifies
  the required version at use, caching checks by native file identity. See `packages/plugins/subscription-login/cli.ts:51–81,146–159,294–320`
  and `packages/adapters/claude-sdk/index.ts:90–94,172–206,217–234`.
- **Egress permits the fetch.** The router policy allows cluster DNS on UDP/TCP 53 and public IPv4 HTTPS on
  TCP 443 excluding RFC1918 (`router.yaml:407–412,438–462`). The edge policy selects the proxy and retirement
  adds ingress only (`edge.yaml:205–220`, `retirement-transport.yaml:24–36`). No namespaced Cilium policy applies.
  The cluster-wide rules select Relay agents and proxies (`kubernetes/apps/relay-internal-tls/environment-cilium.yaml:21–35,42–55`).
  Registry availability and free PVC space still matter on a miss. Allow for staging and npm's temporary cache
  in addition to the installed profile (about 230–330 MiB, `docs/subscriptions.md:16`).

**Offline check.** The [deploy 12 archive](relay-router-main-6b77f83-20261218.md#archive-and-image)
matched SHA-256 `17efa8c8…7e7e8` and contained neither a Claude binary nor a Claude Code package dependency.
On Node 26.10.0 with networking disabled, both synthetic alias-only seats stayed in `pool-claude`.
Adding the [pool below](#add-the-route) after the canary boot gave `fable` and `sonnet` exactly one
target each, `claude-4-canary:claude-4`, with one attempt and no fallbacks. Only `claude-4` advanced
as in the [table](#operator-decision). The pool survived the revert boot, which restored 2.1.283 and
Fable 5.1 on that seat. Removing it left both ordinary members in place. All three boots left the tools
directory absent. This tested routing and alias resolution only. No live install, subscription call,
production cache inspection or cluster rehearsal was performed.

## Before the roll

**An enabled `fable` grant suffices.** Routing and provider admission check the deployment spelling first.
The provider then resolves the alias to the highest eligible release for that seat. Step 4's extra
`allowedModels` grant is for a literal `claude-fable-5-2` target. Leave grants alone for the alias probes.
Check for disabled-model replacements and custom spellings before switching into exact mode.
See `packages/modules/routing/index.ts:208–225,411–413`, `packages/plugins/provider-claude/index.ts:203–210,236–253`,
`packages/modules/claude-models/index.ts:52–74,86–109`, `packages/plugins/subscription-login/logins.ts:191–198`
and the plan's CLI evidence at lines 266–271.

**Prepare for the roll** (plan lines 297–323). Rehearse on staging and snapshot
accounts, policies, effective pools, deployment variables, saved and active plugins, key IDs and scopes without
key material. Confirm the saved and active 2.1.283 pin, no command override, cached rollback binary, existing
`sdk-resume`, active `api-anthropic`, tools, output limits, distinct identities and quota pools, Fable headroom
on the canary and control seats and enough capacity for ordinary callers. Check that `haiku` is enabled
on `claude-4` for the usage probe. Have the manual refresh ready to send and check for probe backoff.

**Check the volume before the roll.** December 16's 502 was a 5.2 request on **2.1.283** (plan lines 5–7).
It establishes neither a 2.1.321 cache hit nor access to 5.2. Check both paths as the router user on
the mounted PVC. A readable file with the wrong version will fail verification.

```sh
df -h /data
for v in 2.1.283 2.1.321; do
  cli="/data/tools/_anthropic-ai_claude-code_${v}/node_modules/@anthropic-ai/claude-code-linux-x64/claude"
  if test -f "$cli" && test -r "$cli"; then "$cli" --version
  else echo "$v missing or unreadable"; fi
done
```

## Restart and gap

**The operator's restart notice applies to all router users.** Flux changes the pod template. One
`Recreate` replica drains for up to 20 s, releases the RWO volume and starts a replacement. Budget **about
70–78 s with no Ready router** each way. Deploys 7 and 8 saw [75 s](relay-router-main-cbf55fd-20261216.md#results)
and [76 s](relay-router-main-a3234ec-20261217.md). The edge can hold new connections for 85 s (images 10 s).
Streams can break and clients can time out. A cold CLI install adds latency after readiness.
See `router.yaml:51–63,95–109,121–136,195–209` and `edge.yaml:41–55`.

While the replacement starts, check the new binding in both the Deployment and pod since the digest
stays the same. Record the canary pod UID for rollback. Look for `Previously completed router backup verified`
and check [deploy 12's startup report](relay-router-main-6b77f83-20261218.md#after-the-roll) and `/ready` 200.
Stop on log event `claude.invalid_overrides` or `claudeOverrideError: true` in admin `GET /admin/v1/status`.
Both overrides are discarded together and the pod can still be Ready
(`packages/runtime/cordis.ts:8–11`, `packages/plugins/api-admin/index.ts:48–55`).

## Pre-warm at readiness

**Within seconds of Ready**, before adding the route or sending inference traffic, the operator sends
`POST /admin/v1/usage/refresh` with `{"accountId":"claude-4","force":true}`. Ordinary traffic remains
eligible (about one Claude request an hour). Until pre-warm finishes, a live request on `claude-4` can
start or join the install and pay the download and verification cost.

1. Require `claude-4` in `probed`. In its `accounts` row require `probe.ok`, a new `probe.lastAttemptAt`
   and fresh `limits.observedAt` with `limits.source = probe`. Keep this reading for the Fable comparison.
   A successful HTTP response alone is insufficient. If skipped, check the last reading and attempt.
   Even `force` respects a one-minute minimum and failure backoff. Hold the route until a fresh check succeeds.
2. As the router user, confirm the installed tree with this read-only listing on the PVC.

   ```sh
   ls -ld /data/tools/_anthropic-ai_claude-code_2.1.321/
   ```

**On `CLI_INSTALL_FAILED`, [revert immediately](#rollback) before sending any inference traffic.**
A failed refresh can list `claude-4` in `failed` with only `the check failed` in `probe.error`. Revert on
failure or a missing tree without waiting for a more specific code.
See `packages/plugins/usage/index.ts:151–157,247–259,528–552,676–681,706,724–744,873–880`.

The manual probe calls `launchFor`, then `getCommand()`. `launchFor` resolves the account's seat and
returns a command that calls `installer.ensure('claude', seat.version, …)`. The binding selects 2.1.321
for `claude-4`. Automatic probes call `installedClaude` and cannot pre-warm a missing CLI.
See `packages/plugins/provider-claude/index.ts:203–218,439–468`,
`packages/plugins/subscription-login/cli.ts:174–177,206–243,249–270` and `packages/modules/claude-models/index.ts:151–160`.

## If installing 2.1.321 fails

There is **no fallback to 2.1.283** and **no failover to another seat**.

- `CliInstaller.ensure` runs one install job per version (`packages/plugins/subscription-login/cli.ts:249–270`),
  bounded by `installTimeoutMs`. An npm or registry failure, a timeout or a missing binary raises
  `RouterError('CLI_INSTALL_FAILED', …, 503)` (`cli.ts:48–76`), whose `retryable` is false by default
  (`packages/contracts/index.ts:835`).
- The inference loop rethrows a non-retryable fault instead of trying another target
  (`packages/modules/inference/index.ts:1390`). While installation fails, **every request placed on
  `claude-4` fails with 503 `CLI_INSTALL_FAILED`**, including `pool-claude` traffic. The next request
  on `claude-4` tries the install again.
- **Settings saves.** While the canary is on, a `provider-claude` save with `sdk-resume` verifies every seat's
  installed binary (`packages/plugins/provider-claude/index.ts:413–430`), so it also runs the 2.1.321 install and is
  **refused** if that fails. Today's switch-ons come before the canary. Install 2.1.321 before a later save for
  session storage.

## Fable and Sonnet probes

### Add the route

For the canary, wait for a successful pre-warm. This temporary smart-pools pool has one target per
member (`packages/plugins/smart-pools/pools.ts:116–139`). `models.claude: "*"` passes the requested alias
through, as `pool-claude` does, and `allow` limits it to two aliases.

```json
{
  "name": "claude-4-canary", "providers": ["claude"], "include": ["claude-4"],
  "access": ["subscription"], "models": { "claude": "*" }, "allow": ["fable", "sonnet"],
  "fallbacks": [], "maxAttempts": 1, "anthropicMessages": true
}
```

1. As admin, `GET /admin/v1/plugins/smart-pools/config`. Save the values and ETag.
2. Append the entry to `.values.pools` and `PATCH` the same URL with `{"values": <complete edited values>}`
   and the ETag in `If-Match` (browser sessions also send `X-Router-Client: web`). The defaults are
   namespace `default`, enabled and `credits: last` (`pools.ts:20–42`).
3. After sync, check `GET /admin/v1/pools` for an active pool with exactly one target,
   `claude-4-canary:claude-4`. In `GET /admin/v1/config` check the route policy for
   `models: ["fable","sonnet"]`, `maxAttempts: 1`, `fallbackAliases: []` and `anthropicMessages: true`.
4. Record the current routes of probe key `key:key_23f0823b6934` from `GET /admin/v1/keys`. Today they
   are `dw-3`, `pool-claude`, `pool-claude-api`, `pool-codex-api` and `qwen-27b`. Append `claude-4-canary`
   to that list and send the full `routes` array in `PATCH /admin/v1/keys/key_23f0823b6934`. Leave the
   default route unchanged (`packages/plugins/api-keys/index.ts:104–107,127–133`).

### Probes

For each request, read the admin trajectory with `GET /admin/v1/trajectories/:id`. Match
`attempt.started.data.accountId` to `attempt.completed` by `attemptId` and read `data.claudeLaunch`
on the completed event (`packages/modules/inference/index.ts:944–956,1001,1329`).

1. **Baseline.** On 2026-12-18 at 02:07Z the `fable` request via `pool-claude` had `x-request-id`
   `987df1c8-8253-4e6f-8c72-53c071ecbc32`. The expected pair was `claude-fable-5-1` on 2.1.283.
2. **Canary.** Send `fable`, then `sonnet` with `X-Router-Route: claude-4-canary` (#301 helper,
   `max_tokens` 32). Require `claude-4` and `claudeLaunch.version = 2.1.321` on both. Expect
   `claudeLaunch.model = claude-fable-5-2`, then `claude-sonnet-5-5`.
3. **Control.** Send `fable` with `X-Router-Route: pool-claude`. Require a seat other than `claude-4`
   and `claude-fable-5-1` on 2.1.283. If it lands on `claude-4`, count another canary sample and repeat
   once. If both land there, record the missing control.

## First hour on `claude-4` only

- **Attempts.** Match each attempt by seat, including failed attempts before pool failover. Check the launch
  pairs against the [canary column](#operator-decision). Record `attempt.failed` code, status, phase and `claudeResultCategory`.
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
- **Follow-up usage check.** Wait at least a minute after the last reading or attempt. Confirm enabled `haiku`
  first so the probe selects Haiku 5.5. If Haiku is unavailable, check the grant order to avoid Sonnet. Send
  `POST /admin/v1/usage/refresh` with `{"accountId":"claude-4","force":true}`. Require `claude-4` in
  `probed`, `probe.ok`, a new `probe.lastAttemptAt` and fresh `limits.observedAt` with source `probe`.
  Check skips, backoff and `probe.error` before drawing conclusions. See `packages/plugins/provider-claude/index.ts:439–468,481–495`
  and `packages/plugins/usage/index.ts:151–157,528–566,676–682,870–880`.
- **Memory.** Correlate the seat's runs with router container working set, restarts, OOM kills and
  `claude.run_unreaped`. Memory is shared. Keep `maxRunning` at 8, with room for one automatic check
  outside that cap. Request 2816Mi, limit 4096Mi (`router.yaml:358–375`,
  `packages/plugins/provider-claude/index.ts:160–181`). Roll back on lost headroom, stalls or restarts.

At the hour mark report the evidence and keep the saved pin unchanged. If the watch ends without a
revert, [remove the route](#remove-the-route). That leaves the seat binding in effect. If reverting,
keep the route and key access until the checks below pass.

## Rollback

**Revert this canary PR.** Stop new tests and drain in-flight requests. Keep `claude-4-canary` and
the probe key's access for verification. Flux removes the binding and triggers another `Recreate` gap.
Saved settings survive. Both `values.claudeVersion` and `active.claudeVersion` stay at 2.1.283 with
`pending: false` throughout the canary, so they cannot prove rollback.

1. Wait for Flux to reconcile the revert. Require `ROUTER_CLAUDE_CLI_CANARY` to be **absent** from the
   Deployment template and the replacement pod spec. Check the environment names in both outputs.
   Require a successful rollout, exactly one Ready pod with a new UID and `ROUTER_DATABASE` visible
   in both lists. An empty result or failed command proves nothing.

   ```sh
   kubectl --context admin@ai -n llm-router get deploy llm-router -o jsonpath='{.spec.template.spec.containers[?(@.name=="router")].env[*].name}{"\n"}'
   kubectl --context admin@ai -n llm-router rollout status deploy/llm-router
   kubectl --context admin@ai -n llm-router get pods -l app=llm-router -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.metadata.uid}{" Ready="}{.status.conditions[?(@.type=="Ready")].status}{" "}{.spec.containers[?(@.name=="router")].env[*].name}{"\n"}{end}'
   ```

2. If the route is absent because pre-warm failed or the watch already ended, [add the route](#add-the-route)
   and key access on the restored pod for this check. Send a fresh `fable` request with
   `X-Router-Route: claude-4-canary`. In the [admin trajectory](#probes), require `attempt.started.data.accountId = claude-4`.
   For that same `attemptId` require `attempt.completed` with `claudeLaunch.version = 2.1.283` and
   `claudeLaunch.model = claude-fable-5-1`. A `pool-claude` result on another seat proves nothing
   about `claude-4`.
3. Only after both checks pass, [restore the key's routes, then delete the pool](#remove-the-route).
   Nothing else needs restoring.
   Ordinary pool membership, exposure and grants never changed. Leave the unused 2.1.321 tree on the
   PVC. No image change or database restore is needed.

See `packages/modules/claude-models/index.ts:151–160`, `packages/plugins/subscription-login/cli.ts:245–257,294–300`
and `packages/kernel/settings.ts:156–164`.

## Remove the route

The router refuses to remove a route while a key uses it (`packages/plugins/smart-pools/pools.ts:23`).

1. Restore the probe key's previous `routes` array with `PATCH /admin/v1/keys/key_23f0823b6934`.
   Confirm the original list in `GET /admin/v1/keys`.
2. `GET /admin/v1/plugins/smart-pools/config` for current values and a fresh ETag. Delete only
   `claude-4-canary` from `.values.pools` and `PATCH` the complete edited values with `If-Match`.
   After sync, verify that `GET /admin/v1/pools` and `GET /admin/v1/config` no longer list the route.

## Step 6: every seat on 2.1.321

**Owner decision, 2026-12-18 ~12:45Z:** move all five Claude seats to CLI 2.1.321 (plan step 6). The canary binding
becomes redundant and goes; the saved pin carries every seat.

1. **Save the pin first.** `GET /admin/v1/plugins/subscription-login/config` (expect `source: plugin`, no
   `claudeCommand`, `claudeVersion: "2.1.283"`; production's `ROUTER_PLUGIN_CONFIG` has no subscription-login entry).
   `PATCH` the same path with `If-Match` and the complete values, changing only `"claudeVersion": "2.1.321"`.
   Expect `values` 2.1.321, `active` 2.1.283, `pending: true`: subscription-login saves take effect on restart
   (llm-router `packages/plugins/subscription-login/index.ts:77`). Validation passes for every seat under
   `sdk-resume`, since a 2.1.321 pin resolves to an exact SDK profile (`packages/modules/claude-models/index.ts:151–160`,
   `packages/adapters/claude-sdk/index.ts:237–257`). No binary check runs and nothing installs at save time; the
   2.1.321 binary in `/data/tools/` is shared by all seats.
   **Pending window:** while `pending: true`, any unplanned restart (crash, node drain, eviction) activates 2.1.321
   on every seat before the announced roll. Keep the window between the save and the merge short.
2. **Merge gate, then merge this change.** Immediately before merging, re-`GET` the subscription-login config and
   require `values.claudeVersion: "2.1.321"` with `pending: true` and `active` 2.1.283; post that output on the PR.
   If `values` is not 2.1.321 (the PATCH failed, for example on a stale ETag), do not merge: the restart would put
   every seat, `claude-4` included, on 2.1.283. If `active` is already 2.1.321 (an unplanned restart happened), the
   merge only removes the redundant binding; merge, and run step 3 now. The merge removes
   `ROUTER_CLAUDE_CLI_CANARY`; its roll is the one restart (about 75 s gap) that makes the saved pin active.
3. **Verify** (plan step 7): `values` and `active.claudeVersion` both 2.1.321 with `pending: false`; no
   `claudeOverrideError` on Status and no `claude.invalid_overrides` in the log; `POST /admin/v1/usage/refresh`
   with `{"accountId":"<seat>","force":true}` for each of `claude`, `claude-2`, `claude-3`, `claude-4` and
   `claude-5`, each in `probed` with `probe.ok: true`; then one `fable` request per seat through temporary
   single-seat pools (and `sonnet`, `opus`, `haiku` once), reading `claudeLaunch` (expected `claude-fable-5-2`,
   `claude-sonnet-5-5`, `claude-opus-5-5`, `claude-haiku-5-5` on 2.1.321). Remove the pools afterwards: key routes
   first, then the pools. Watch Claude traffic for 20 minutes from the log store.

**Stop conditions.**
- **All-seat way back, at once:** after the roll `active` is not 2.1.321 or `pending` is still true; any
  `claudeOverrideError` or `claude.invalid_overrides`; any `CLI_INSTALL_FAILED`; `claudeLaunch` versions or models
  other than expected on two or more seats; Claude 404 `MODEL_NOT_AVAILABLE` or 5xx responses on two or more seats
  in the watch (the morning's baseline since deploy 12 is zero non-2xx Claude responses).
- **One seat, investigate first:** a single seat whose forced probe is not `probe.ok: true`, or whose requests fail
  while the others serve. That points at its subscription (sign-in, quota, Fable 5.2 access), not at the CLI. Take
  that seat out of `pool-claude` (exclude it) while you look; roll back all seats only if the cause is the CLI.

**Way back.** Both versions were cached with matching `--version` at 12:48Z on 2026-12-18; check again first:
`/data/tools/_anthropic-ai_claude-code_2.1.283/` and its `claude --version`.
- **All seats back to 2.1.283:** save `claudeVersion: "2.1.283"` the same way (expect `pending: true`), then
  restart: `kubectl --context admin@ai -n llm-router rollout restart deploy/llm-router` (the single Recreate replica:
  another ~75 s gap; announce it). End state: `values` and `active` both 2.1.283, `pending: false`; a forced usage
  check per seat with `probe.ok: true` and a `claudeLaunch` of 2.1.283.
- **Back to the canary only (`claude-4` on 2.1.321, the rest on 2.1.283):** this needs **both** changes, in this
  order. First save `claudeVersion: "2.1.283"` (expect `pending: true`), then merge the restore of
  `ROUTER_CLAUDE_CLI_CANARY=claude-4=2.1.321` in Git; that rollout is the restart that activates both. Restoring the
  binding alone leaves every seat on the 2.1.321 pin. Verify per seat: `claude-4` launches on 2.1.321, every other
  seat on 2.1.283.
- **If the 2.1.283 binary is gone:** the router reinstalls any pinned version on first use (`CliInstaller.ensure`,
  `packages/plugins/subscription-login/cli.ts:249–270`), from npm, as the canary's 2.1.321 was. Right after the
  rollback restart, pre-warm with a forced usage check on one seat and require `probe.ok: true` and the directory
  present before traffic. If that install fails (`failed`, generic "the check failed"), every seat fails its requests
  with 503 `CLI_INSTALL_FAILED`, without fallback: save `claudeVersion: "2.1.321"` again (still cached) and restart.
