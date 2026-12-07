# Qwen on cloud only: retire the ailab qwen, and fix the validated failure modes

## Context

**The RCA (2026-12-07, this session).** Over 2026-11-30 17:03Z to 2026-12-07, the router journal holds 1,986 qwen
requests. The failures the owner saw ("starts a task, outputs nothing for a long time, ends in an error or a
timeout") came from one session on 12-05 09:19-12:01Z. In it, a kartra-ai Claude session drove two opencode
"qwen subagents" on `qwen3.8-27b-ailab`, the on-prem Strix Halo backend (`.45`, llama.cpp Vulkan). There were four
attempts over about 2.5 h, and none wrote a file. Haiku did the same work in 5 minutes. The causes chained:

1. **Wrong backend.**
   - The router's `/v1/models` lists `qwen3.8-27b-ailab` but hides the cloud alias `qwen3.8-27b`, so the session
     picked `-ailab`.
   - Measured during the session: prefill 107 tok/s and decode 8.2 tok/s per stream. The cloud route was healthy
     at the same time: 42 of 42 requests completed, p50 4.9 s.
2. **Silence.**
   - The `.45` account has none of the November hardening: no `forwardReasoning`, `replayReasoning`, guard or
     `queue`, and concurrency 4 against 2 slots.
   - Qwen thinks thousands of tokens per turn, so the client received zero bytes for up to 820 s.
3. **The output cap was below the thinking budget.** opencode's output limit of 8192 is below
   `--reasoning-budget 16384`. Three turns thought for 18-19 min and were cut with no text and no tool call.
4. **Context.**
   - The slot is 65,536 tokens. opencode was first configured at 131072, which gave `exceed_context_size_error`
     and a cut at 65,535 tokens.
   - It was then set to 32000. opencode's fixed prompt is about 16.7k tokens, so one think pushed it past its
     compaction threshold. It compacted after almost every turn: 10 times, at 5-15 min each.
   - 56 % of model time produced nothing usable.

**Owner decisions, 2026-12-07:**
- "Decommission the ailab qwen, we will keep only the cloud ones." That is Part A.
- "Validate that the other issues are real and provide an improvement plan, cross validate the plan with fable
  and codex." That is the validation table and Part B.

## Validation of the remaining issues

Evidence was gathered read-only on 2026-12-07 from these sources:
- the router journal (`/admin/v1/trajectories`);
- Loki;
- Prometheus;
- cloud1's llama-swap upstream log buffer (06:02-08:09Z);
- cloud2's journal;
- the llama-swap journals on `.45` and `.46` since 11-01;
- the llm-router source at `f422bf4`.

| # | Claim | Evidence | Verdict |
|---|---|---|---|
| V1 | `/v1/models` hides the cloud qwen | `llm-router` `packages/modules/routing/index.ts:96-103`. `directModels` lists account models "minus names a configured route overrides". `qwen3.8-27b` is a policy alias, so it is excluded. It appears only at `/v1/routes`. A live `/v1/models` call gives `qwen3.8-27b-ailab`, `qwen-image-*` and no cloud qwen. | **REAL, by design.** After Part A, `/v1/models` lists **no** qwen text model at all. |
| V2 | Eval calls cancelled (21-250 s) | The journal shows 2-5 per daily run. The `cchifor/platform` `eval-nightly` job `qwen eval (homelab catalog)` logs for 12-02, 12-03, 12-04, 12-06 and 12-07 show the cancels sit inside its `autonomy/` step. That step ends at **304-305 s every day**: deepagent's CI default run budget `DEEPAGENT_RUN_TIMEOUT_SECONDS` = 300 (`services/deepagent/src/web/config.py:235`), with 5 cases in parallel (`tests/eval/autonomy/test_autonomy.py:89`). The cancels end within seconds of the step's end (12-07: three at 07:03:40, step end 07:03:41). The per-call limit is 60 s (`config.py:237`). The ailab helm values already set 180 s/900 s for qwen (`deploy/helm/values/providers/ailab.yaml:2579-2580`), but **CI never got them**. Prefill-bound waits make the deadlines bite: cloud2 on 12-02 had 1 running, KV 17→31 %, 0 tokens. | **REAL. The client-side deadline is CI's default, not a router or engine fault.** The exact 124.9-125.0 s value is not tied to a setting (inferred to come from the same step's deadlines). |
| V3 | Eval `400 BadRequestError`, about 1 a day | Journal. cloud1 llama-swap logged `status=400` at 07:01:30. Every 400 falls inside the autonomy step (12-04 06:16:45, 12-06 06:17:59, 12-07 07:01:29). vLLM logs nothing: the request is refused before scheduling. The router keeps only `upstreamCode` by invariant (`adapters/providers/errors.ts:21-22, 68-77`). **Candidates, from reading the platform code, unverified:** (1) after compaction the history keeps no user message (`processor.py` ~395-415), and Qwen's template rejects it; (2) a tool call's non-JSON arguments are echoed back. | **REAL, cause unknown.** The existing router `capture.level: content` with `expiresAt` can recover the bodies (B7b). |
| V13 | The eval's LLM judge is broken | 12-02..12-07 job logs: **32 × `401 Incorrect API key`** per run from the judge `gpt-4.1-mini` (`OPENAI_API_KEY`). `test_autonomy_dataset` FAILS every day on judge errors whatever qwen does. | **REAL, new, not qwen.** The eval signal is unusable until fixed. |
| V14 | Eval prompts grow to 186k | deepagent's compactor falls back to a 200,000-token window when `genai-prices` has no entry for `qwen3.8-27b`, at a 0.9 threshold (`pydantic_ai_summarization` `capability.py:255-290`), while `models.yaml` sets `context_window: 81920` (used only for the tool budget). The journal shows 136k/186k-token eval prompts. | **REAL (code plus journal).** It drives the long prefills behind V2. |
| V4 | cloud1 "engine stall" | cloud1 vLLM log, 06:55:41-06:57:41, for the 12-07 06:55:37 request: 1 running, steady **92-96 tok/s generated**, MTP per-position acceptance `1.000, 0.000, 0.000, 0.000` (mean 2.00). The router got **no bytes** for 120 s and raised `TIMEOUT/IDLE`. Its idle timer resets on any upstream byte, reasoning included (`inference/index.ts:103-125,595`; `sse.ts:161`). | **REAL, but not a stall.** It was a **silent runaway generation**: tokens were generated but not streamed. The router's idle timer was the only protection, and it worked. The 12-03 case had the same shape (no vLLM log survives for it). |
| V5 | Prefill throughput is capped | All three engines run `--max-num-batched-tokens 2048` with MTP k=4. On boot, vLLM warns that `max_num_scheduled_tokens is set to 2048 based on the speculative decoding settings. This may lead to suboptimal performance`. Effective prefill measured from TTFT is about 1,000 tok/s. | **REAL lever, unmeasured.** |
| V6 | Only cloud2's vLLM is scraped | Prometheus: `vllm:*` has only `192.168.0.28:18020`. cloud1 and cloud3 run vLLM behind llama-swap. | **REAL.** It is why V4 needed a live log buffer. |
| V7 | Dev-worker conversation hit the context window | Journal 12-02 18:04Z: 248,725 input, `finish: length`, 0 text. The previous turn had 228,661 input and +18k output, with no compaction between. `ansible/roles/dev_worker/defaults/main.yml:201`: `{ name: qwen-27b, model: qwen-27b, context_window: 262144 }` with **no `auto_compact_token_limit`**. | **REAL**, 1 in 7 days. |
| V8 | Dev-worker requests refused at night | 4 `CAPACITY_UNAVAILABLE` (04:34Z, 21:42Z ×2, 23:05Z). The cloud hosts are off about 20:00-06:00Z. | **REAL, by design.** |
| V9 | Long thinking turns on dev-workers | 10k-44k reasoning tokens per turn, 100-450 s. All completed; forwarding is on, so no client timeouts. | **REAL, benign.** No action. |
| V10 | The `!` degeneration | `llm_router_stream_inspector_marks_total` increase over 7 days = 0. | **Not recurring.** No action. |
| V11 | `.45` account lacks the hardening, and is over-admitted | Router config. | **Moot after Part A.** |
| V12 | Docs drift | The skill and role docs say qwen-27b is "cloud2 and cloud3". The live route has three backends (`.26`, `.27`, `.28`). | **REAL**, minor. |

## Part A — Retire the ailab qwen (owner decision)

**What the decision accepts. These are stated, not re-asked.**
- **No qwen at night.** The cloud hosts power off about 20:00-06:00Z. The main LiteLLM gateway's only fallback,
  `qwen3.8-27b-vllm-cloud → qwen3.8-27b-ailab` (`litellm.yaml:1008-1009`), disappears. Evidence that nobody
  depends on it: since 11-01, `.45` received 76 POSTs and `.46` received 2, **all** from the router's nodes (UA
  `node`) or a LAN client. None came from LiteLLM, so the fallback has not fired in 5+ weeks. The router saw only
  the 12-05 opencode session.
- **`litellm-local` keeps only its diagnostic cloud route.** Its tenant role is already unused: the vkeys file is
  operator-run, never applied, and `example` is a placeholder. Whether to retire `litellm-local` entirely is a
  separate follow-up, out of scope here.
- **Gains:**
  - ai-node2 and ai-node3 each free a lazy 22.5 GiB GTT load, a 160 GiB local-lvm volume and the LXC baseline;
  - the amdgpu page-table wedge risk (512 MiB carve) goes away;
  - `.45` and `.46` return to the IPAM, which has no free statics.

**Order: consumers → router → monitoring → serving → docs.** Nothing may route to a dead backend at any step.

- **A0, pre-flight (read-only):**
  - Re-run the 7-day journal and llama-swap POST tally, to confirm zero new consumers.
  - List router keys and policies whose routes or fallbacks name `qwen3.8-27b-ailab`, `lan-192.168.0.45-8082` or
    `lan-192.168.0.46-8082`.
  - Read OpenBao `af/dev-workers/common` field `litellm_diag_models` (its name only, never values).
  - Check `df` on the router's `/data` before its backup (the floor is 1 GiB).
  - **Done read-only on 2026-12-07, config revision 2904.** Only the two account objects reference the ailab qwen.
    No policy, key, pointer or fallback names them. The `qwen3.8-27b-ailab` "policy" seen in the journal is the
    router's synthetic `direct:` route (`routing/index.ts:83`), not a stored policy.
- **A1, router live config.** One `PUT /admin/v1/config` with `If-Match`:
  - It removes accounts `lan-192.168.0.45-8082` and `lan-192.168.0.46-8082`, plus any reference found in A0.
  - Network discovery cannot bring them back: it scans only when asked (`intervalMinutes` default 0), and its
    results are suggestions.
  - Save both account objects to the runbook record first, for rollback.
  - Verify the name now answers `404 MODEL_NOT_FOUND` and `/v1/models` lists no `-ailab`.
  - Record the revision in `docs/runbooks/llm-router.md`.
- **A2, PR 1 (Flux, `kubernetes/apps`):**
  - `litellm.yaml`: remove both model_list entries and the fallback. Rewrite the `router_settings` comments to
    "no fallback: cloud-only by owner decision 2026-12-07".
  - `litellm-local.yaml`: remove both entries.
  - `litellm-vkeys.yaml`: delete the `example` template org, and set `dev-workers-diag` to the cloud route only.
    `check-vkey-models.py` must pass.
  - `open-webui.yaml` `model_ids` and both `checksum/config` stamps: regenerate with `just af-gen-litellm`.
    Hand edits fail CI.
  - `dsh/settings.seed.yaml:155`: remove the row.
  - `llm-router/router.yaml:277`: remove the two discovery `servers` entries. Also remove port 8082 from discovery
    `ports` and from NetworkPolicy egress, since nothing else uses it.
    - Editing `ROUTER_PLUGIN_CONFIG` rolls the router pod: a Recreate with a drain of up to about 50 s.
    - It has no routing effect once A1 is done, so carry it in the same PR as B1's image pin, giving one router
      restart, or merge it in a quiet window. It must not make PR 1 restart the router on its own.
  - `ai/llm-service.yaml`: remove the `llm-qwen38` Services and Endpoints (the whole file), and its
    `kustomization.yaml` line.
  - Update the OpenBao `litellm_diag_models` value through `devworker-seeds.sops.yaml` if it names `-ailab`.
- **A3, PR 2 (monitoring). It merges and reconciles before A4.**
  - `ai/monitoring.yaml`: remove the `ai-llm-node` Service, Endpoints and ServiceMonitor, and
    `ai-llm-llamacpp`.
  - Remove `ai-llm-gpu-rules.yaml` and its test, `ai-llm-dashboard.yaml` and its generator
    `gen-ai-dashboard.py`, and the monitoring kustomization lines.
  - Regenerate the reporting dashboard without the AI row (`gen-reporting-dashboard.py`). Update its tests.
  - Check `thin-pool-rules.yaml:17`, which joins on `ai-llm-node`. Keep the rule if other guests still feed it, and
    fix the fixtures.
  - Alertmanager: confirm no silence or route names `AILlmGpuPageTableExhausted`.
- **A4, the serving teardown, `tofu` by hand (owner's module).**
  - Before destroying, list `/models-local` on both CTs to prove nothing unique is there. The copies of record are
    on the QNAP at `/models/`, which stays.
  - Set `ai_llm_nodes = {}`, then `tofu plan`, which should show exactly two containers to destroy, then
    `tofu apply`.
  - Then `pvesm list local-lvm | grep -E 'vm-500[23]'`. An orphaned `mp1` volume (it was added out-of-band with
    `pct set`, so tofu never tracked it) is removed with `pvesm free`, and recorded.
  - Then retire the module: `tofu destroy` removes the ai-lxc `debian_tmpl`. registry-lxc uses a distinct file
    name (`registry-…`), so it is safe. Delete `kubernetes/infra/ai-lxc/`, its `just` recipes,
    `scripts/lxc-exec.py`, `scripts/fetch-models.sh` and `scripts/bench-llm.py`.
  - Keep ai-node3's fstrim host_vars: the registry CT 5005 shares that sweep.
  - **No ai-node is rebooted or drained**, per the standing rule.
- **A5, PR 3 (docs and decision):**
  - ADR `0044-retire-the-on-prem-llm-appliance.md`, which supersedes the serving parts of 0008 and records the
    night-time trade-off.
  - `CLAUDE.md` and `README.md` inventory rows: remove ".45/.46 5002-5003" and the `lxc-exec.py` warning.
  - `docs/network-plan.md`: free `.45/.46`, as was done for `.44`.
  - Runbooks: `ai-host-setup`, `ai-model-swap`, `node-maintenance` (tables, trim slots, post-reboot check), `dsh`,
    `model-registration`, `openbao-dev-workers`, `relay-worker-capacity`.
  - RAM-budget comments in runner and dev-worker `variables.tf`.
  - Plans and benchmark records are history and stay.

**Rollback:**
- Before A4, revert the PRs and re-add the two router accounts from the saved JSON.
- After A4, rebuild from git history (`ai-lxc` at this plan's base sha, `provision.sh INSTANCE=qwen38`, the GGUF on
  the QNAP). That takes about 1 h per node.

## Part B — Improvements for the validated issues

Each item is a separate change with its own test. Router items follow the standing "architected first" rule: a
module, a typed extension point, a config slice, default-off.

**P0: stop the 12-05 failure class from recurring**
- **B1. Make the cloud qwen discoverable (V1), in llm-router.**
  - Add a per-policy flag, `catalog: { listInModels: true }`, default off. It lists that route alias in
    `/v1/models` as `{id, object:"model", owned_by:"route"}`, built from the same catalog module that serves
    `/v1/routes`. Set it on `qwen3.8-27b` (the `qwen-27b` pointer too).
  - Test: a direct-model listing test plus a route-listing test (`tests/direct-models.test.ts`).
  - Release through the usual router release, then roll it.
  - Until it ships, B2's recipe names the model explicitly.
- **B2. A tested recipe for qwen sub-agents (V1-V4 of the RCA).** It goes into a workstation Claude Code skill,
  `qwen-subagent`, alongside the dev-workers' `local-model-agent`, and `docs/runbooks/llm-router.md` points to it.
  - **Model:** `qwen3.8-27b`, never an on-prem name. Hours 06:00-19:30Z only; at night, refuse and use Haiku.
  - **opencode template** (no key in it; the key comes from `{file:…}`):
    - `limit.context 262144`;
    - `limit.output 65536`. The largest observed turn was 43,965 output tokens (43,477 reasoning), and opencode
      reserves the output limit before compacting.
    - One agent per task. No more than 2 concurrent agents per backend.
  - **Give-up rule:** no file written and no tool call within 10 min, or two compactions → stop and hand the task
    to Haiku. Record the outcome.
  - **Acceptance:** run the 12-05 `polling2` and `runbook2` briefs on the cloud route. Both must write their files
    and pass their guards. Report wall time and compactions.

**P1: evals and the engines**
- **B3. Dev-worker Codex compaction (V7, V12).**
  - Add `auto_compact_token_limit: 196608` (262144 − 64k) to the `qwen-27b` profile in
    `ansible/roles/dev_worker/defaults/main.yml`.
  - Fix the "cloud2 and cloud3" docs to the three backends.
  - Roll out with `-t codex`.
  - Test: one long `local-agent` session on one worker shows a compaction before 200k (journal `inputTokens` drops).
- **B4. Platform evals (V2, V3, V13, V14).** These are changes in the `cchifor/platform` repo, each its own PR through
  that repo's reviewers. This plan only records them.
  - **(a)** The `qwen-eval` job in `eval-nightly.yml` gets `DEEPAGENT_LLM_TIMEOUT_SECONDS=180` and
    `DEEPAGENT_RUN_TIMEOUT_SECONDS=900`, the values production ailab already runs. Check that the job's
    `timeout-minutes: 30` still holds.
  - **(b)** The deepagent compactor gets the real budget for qwen (`context_manager_max_tokens` from the catalog's
    `context_window`), so history compacts well before 180k tokens and prefill stays under about 60 s.
  - **(c) The judge (V13, owner credential).** Either rotate the `OPENAI_API_KEY` secret the judge uses, or move the
    judge to a router route on the eval key. Without one of them, `test_autonomy_dataset` cannot pass.
  - **(d) The 400s (V3)** are diagnosed through B7(b) step 1. The fix depends on the message: if it is a template
    refusal, keep a user turn after compaction; if it is tool JSON, repair or validate tool-call arguments before
    echoing them.
  - **Acceptance:** 3 consecutive nightly runs with 0 router `cancelled` on the eval key, judge errors at 0, and
    400s at 0, or explained.
- **B5. Prefill throughput (V5).**
  - A short test on **cloud1** first, by day, with the owner's OK, because it is an engine-flag change. Compare
    `--max-num-batched-tokens` 2048 (current) against 4096 and 8192.
  - **Measure:** TTFT for uncached 30k/100k/180k prompts; decode tok/s at N=1/4; the KV pool size on boot; and
    `#121`-style output sanity (the `!` check).
  - **Gate:** the KV pool stays ≥ 1.5× 262144, decode is at most 3 % worse, and TTFT at 100k improves ≥ 25 %.
  - If it passes, a cloudlab PR (owner merges) rolls the flag to the shared `qwen3.8-27b.yaml`, cloud3's inline
    entry and cloud2's unit.
- **B6. Silent runaway generations (V4).**
  - **Measure frequency:** count `attempt.failed` with `code TIMEOUT`, `cause IDLE` on the three qwen accounts over
    the journal's retention, and correlate them with vLLM MTP stretches of `1.000, 0.000, 0.000, 0.000` once B7(a)
    makes those visible.
  - **Bound the cost:** each runaway holds a slot until the 120 s idle timer fires. That is acceptable. Do **not**
    enable vLLM `--sse-keep-alive-interval`, because it would hide runaways from the idle timer. Record this as an
    explicit constraint in the cloudlab entry.
  - **Root cause, opportunistic:** two hypotheses.
    - (a) The `qwen3_coder` tool parser with `--tool-strict-level parameter` holds back a runaway argument.
    - (b) The tokens decode to empty text.
    - Test (a) offline on cloud1 with a prompt that elicits a very long tool argument, and watch whether deltas
      stop.

**P2: observability**
- **B7(a). Scrape cloud1 and cloud3 vLLM metrics.**
  - Use llama-swap's upstream passthrough. Verified on cloud1 on 2026-12-07:
    `GET :8080/upstream/qwen3.8-27b/metrics` → 200, 442 `vllm:` series.
  - **Constraint:** a request to `/upstream/<model>/…` can load that model. So cloud1, which swaps to Qwen-Image,
    must not be scraped that way while another model is resident. Gate the scrape on llama-swap `/running`, for
    example through a textfile collector in the LXC that copies the metrics only when qwen is running. Or prove
    that v250's passthrough does not trigger a load.
  - Add them to job `cloud-vllm` with the same night-time handling as cloud2's alerts.
  - Test: `vllm:num_requests_running` for all three instances, no alert at 20:00Z power-off, and no swap triggered on
    cloud1 while Qwen-Image is loaded.
- **B7(b). Make 400 causes recoverable (V3).** Smallest first:
  1. **No code. Use the router's existing diagnostic capture.** `RouterConfig.capture` = `{level: 'content',
     expiresAt, maxBytes}` stores the redacted request (`modules/trajectory/index.ts:28-34`). Live it is
     `baseline / 16384 / 7 d`.
     - Set `level: content` with `expiresAt` = a dispatched `qwen-eval` run's end plus 30 min, and `maxBytes` large
       enough for the eval prompts (a few MB; check `/data` free space first).
     - Then replay each failing request straight to its vLLM (`/v1/chat/completions`) to read the 400 message.
     - Then set `baseline` again and purge the captured rows.
     - **Privacy:** the capture is router-wide for that window, so other principals' prompts are stored too. The
       window is short and the owner is told first. If that is unacceptable, use option 2.
  2. **Router code, only if 400s persist after B4.** Journal `upstreamDetail`: the upstream `error.message`, with
     control characters stripped, redacted, and cut to 200 characters. It goes in `attempt.failed` only, is opt-in
     per account, and is default-off.
     - This bends the documented invariant "upstream bodies may echo prompts".
     - Test: a synthetic oversized request journals the context-length message, and no prompt text.

**P3**
- **B8. Night refusals (V8).** The router's `CAPACITY_UNAVAILABLE` for local accounts that are offline on schedule
  gets a hint naming the next online time. Low priority; docs first.

**Not doing:**
- V9 (benign);
- V10 (no recurrences; the guard stays at `enforce`);
- V11 (moot);
- retiring `litellm-local`, which is a separate decision.

## Critical files

- **Router live config** (runtime; recorded in `docs/runbooks/llm-router.md`).
- **`kubernetes/apps/apps/ai/`:**
  - `litellm.yaml`
  - `litellm-local.yaml`
  - `litellm-vkeys.yaml`
  - `open-webui.yaml`
  - `llm-service.yaml`
  - `kustomization.yaml`
  - `monitoring.yaml`
- **Other `kubernetes/apps/apps/`:** `dsh/settings.seed.yaml` and `llm-router/router.yaml`.
- **`kubernetes/apps/infrastructure/monitoring/`:**
  - `ai-llm-gpu-rules*.yaml`
  - `ai-llm-dashboard.yaml`
  - `kustomization.yaml`
  - `thin-pool-rules*.yaml`
- **Scripts:**
  - `scripts/gen-ai-dashboard.py`
  - `scripts/gen-reporting-dashboard.py` and its tests
  - `scripts/lxc-exec.py`
  - `scripts/fetch-models.sh`
  - `scripts/bench-llm.py`
- **Infra and Ansible:**
  - `kubernetes/infra/ai-lxc/` (the whole module)
  - `ansible/roles/dev_worker/defaults/main.yml` and its docs
- **Docs:**
  - `CLAUDE.md`
  - `README.md`
  - `docs/network-plan.md`
  - `docs/decisions/0044-*`
  - the runbooks listed in A5
- **Other repos:**
  - `llm-router`: the routing module and its tests (B1, B7b)
  - `cloudlab`: the engine flags (B5) and scrape targets (B7a)
  - `platform`: the eval clients (B4)
  - the workstation `~/.claude/skills/qwen-subagent` (B2)

## Verification

- **A:**
  - `/v1/models` and `/v1/routes` show no `-ailab`, and a request for it returns 404.
  - LiteLLM `/v1/models` on both gateways lists no `-ailab`. Open WebUI's model list drops it. `check-vkey-models`
    and `check-inline-hashes` pass in CI.
  - No `ai-llm-node` TargetDown and no stale panels.
  - `tofu plan` in `ai-lxc` is clean before the module is deleted. `pct list` on node2 and node3 shows no 5002 or
    5003, and `pvesm list` shows no orphan volume.
  - ai-node2 and ai-node3 `MemAvailable` before and after is recorded.
  - Router journal for 24 h after: zero requests naming `-ailab`.
- **B:** each item's test is listed with it. Plus a 7-day re-run of this RCA's journal analysis after B1-B4 land:
  - the eval failure rate drops from about 2.5 % to under 1 %;
  - no `length` with 0 text on agent traffic.

<!-- codex-review-status: pending -->
