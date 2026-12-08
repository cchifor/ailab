# Qwen on cloud only: retire the ailab qwen, and fix the validated failure modes

## Context

**The RCA (2026-12-07).** Over 2026-11-30 17:03Z to 2026-12-07, the router journal holds 1,986 qwen requests. The
failures the owner saw ("starts a task, outputs nothing for a long time, ends in an error or a timeout") came from one
session on 12-05 09:19-12:01Z. In it, a kartra-ai Claude session drove two opencode "qwen subagents" on
`qwen3.8-27b-ailab`, the on-prem Strix Halo backend (`.45`, llama.cpp Vulkan). There were four attempts over about
2.5 h, and none wrote a file. Haiku then did the same work in 5 minutes. The causes chained:

1. **Wrong backend.** `/v1/models` lists `-ailab` and hides the cloud alias `qwen3.8-27b`.
   - `.45` measured 107 tok/s prefill and 8.2 tok/s decode per stream.
   - The cloud route at the same time: 42 of 42 requests completed, p50 4.9 s.
2. **Silence.** The `.45` account had no `forwardReasoning`, so the client got zero bytes for up to 820 s while qwen
   thought.
3. **The output cap was below the thinking budget.** opencode `limit.output 8192` against `--reasoning-budget 16384`.
   Three turns thought for 18-19 min and returned nothing.
4. **Context.**
   - The slot is 65,536 tokens. opencode was configured first at 131072, which gave `exceed_context_size_error`.
   - It was then set to 32000. opencode's fixed prompt is about 16.7k tokens, so it compacted 10 times, at 5-15 min
     each.
   - 56 % of model time produced nothing usable.

**Owner decisions, 2026-12-07:**
- "Decommission the ailab qwen, we will keep only the cloud ones." That is Part A.
- "Validate that the other issues are real and provide an improvement plan, cross validate the plan with fable and
  codex." That is the validation table, Part B and the review record.

## Validation of the remaining issues

**Evidence (all read-only, 2026-12-07):**
- the router journal (`/admin/v1/trajectories`), Loki and Prometheus;
- cloud1's llama-swap upstream log buffer (06:02-08:09Z) and cloud2's journal;
- the llama-swap journals on `.45` and `.46` since 11-01;
- the llm-router source at `f422bf4`;
- `cchifor/platform` `origin/main` (`bb18e30c`) and the Gitea Actions logs of `eval-nightly` → `qwen eval (homelab
  catalog)` for 12-02, 12-03, 12-04, 12-06 and 12-07.

| # | Claim | Evidence | Verdict |
|---|---|---|---|
| V1 | `/v1/models` hides the cloud qwen | `llm-router` `modules/routing/index.ts:96-103`: it lists account models minus names that are configured route aliases, so `qwen3.8-27b` appears only at `/v1/routes`. A live `/v1/models` shows only `-ailab` and `qwen-image-*`. | **REAL, by design.** After Part A, no qwen text model is listed at all. |
| V2 | Eval calls cancelled (21-250 s) | The cancels sit inside the `autonomy/` step of the nightly `qwen eval` job. That step ends at **304-305 s every day**: deepagent's CI default run budget of 300 s (`services/deepagent/src/web/config.py:235`), with 5 cases in parallel (`tests/eval/autonomy/test_autonomy.py:89`). The cancels end within seconds of the step's end (12-07: three at 07:03:40, step end 07:03:41). The per-call default is 60 s (`config.py:237`). The router sends `: keepalive` every 15 s (`docs/runbooks/llm-router.md:570-572`), so read timeouts do not fire; these are total deadlines. The ailab helm values already set 180 s/900 s for qwen (`deploy/helm/values/providers/ailab.yaml:2579-2580`), but CI does not. cloud2 on 12-02 showed a single prefill (KV 17→31 %, 0 tokens) when a cancel landed. | **REAL. A client-side CI deadline, not a router or engine fault.** The exact 124.9-125.0 s value is not tied to a setting. |
| V3 | Eval `400 BadRequestError`, about 1 a day | Every 400 falls inside the autonomy step (12-04 06:16:45, 12-06 06:17:59, 12-07 07:01:29; cloud1 llama-swap `status=400` 07:01:30). vLLM logs nothing: the request is refused before scheduling. The router keeps only `upstreamCode` by invariant (`adapters/providers/errors.ts:21-22, 68-77`). **Candidates, unverified:** the compacted history keeps no user turn (`processor.py` ~395-415) and Qwen's template rejects it; non-JSON tool-call arguments are echoed back; prompt + max_tokens exceeds 262144. | **REAL, cause unknown.** |
| V4 | cloud1 "engine stall" | cloud1 vLLM log 06:55:41-06:57:41, the 12-07 06:55:37 request: 1 running, a steady **92-96 tok/s generated**, MTP per-position acceptance `1.000, 0.000, 0.000, 0.000` (a repetition signature). The router got **no bytes** for 120 s and raised `TIMEOUT/IDLE`. Its idle timer resets on any upstream byte (`inference/index.ts:103-125,595`; `sse.ts:161`). The abort propagated: `Running: 0` at 06:57:41, 2 s after the router's abort. | **REAL, but not a stall: a silent runaway generation.** The 12-03 case had the same shape (no vLLM log survives for it). |
| V5 | Prefill throughput is capped | All three engines: `--max-num-batched-tokens 2048`, MTP k=4, `max-num-seqs 8`. vLLM's boot warning: `max_num_scheduled_tokens is set to 2048 based on the speculative decoding settings. This may lead to suboptimal performance`. Effective prefill is about 1,000 tok/s. | **REAL lever, unmeasured.** It is not yet known whether the flag is the binding limit. |
| V6 | Only cloud2's vLLM is scraped | Prometheus has `vllm:*` for `192.168.0.28:18020` only. | **REAL.** |
| V7 | Dev-worker conversation hit the window | 12-02 18:04Z: 248,725 input, `finish: length`, 0 text. Codex compacts at 90 % by default, about 235.9k (`ansible/roles/dev_worker/defaults/main.yml:194-196`). The turn before was at 228,661, and one turn then added about 20k. | **REAL**, 1 in 7 days. The 90 % threshold leaves too little room for one turn's growth. |
| V8 | Dev-worker refusals at night | 4 `CAPACITY_UNAVAILABLE` (04:34Z, 21:42Z ×2, 23:05Z). The cloud hosts are off about 20:00-06:00Z. | **REAL, by design.** |
| V9 | Long thinking turns on dev-workers | 10k-44k reasoning tokens per turn, 100-450 s. All completed; forwarding is on. | **REAL, benign.** |
| V10 | The `!` degeneration | `llm_router_stream_inspector_marks_total` = 0 over 7 days. But the guard only sees streamed text, and V4 streamed nothing while showing a repetition signature. | **Not visible, NOT ruled out**: V4 may be the same fault, hidden. |
| V11 | `.45` lacks the hardening and is over-admitted | Router config. | **Moot after Part A.** |
| V12 | Docs drift | qwen-27b is described as "cloud2 and cloud3" (`defaults/main.yml:184,194`, `tasks/codex.yml:374,399`, `files/local-model-agent-skill.md:16`). The route has three backends. | **REAL**, minor. |
| V13 | The eval's LLM judge is broken | Every run 12-02..12-07: **32 × `401 Incorrect API key`** from the judge `gpt-4.1-mini` (`OPENAI_API_KEY`). `test_autonomy_dataset` fails every day whatever qwen does. | **REAL, new, not qwen.** The eval signal is unusable. |
| V14 | Eval prompts grow to 186k | deepagent's compactor uses a 200,000-token fallback when `genai-prices` lacks `qwen3.8-27b`, at a 0.9 threshold (`pydantic_ai_summarization` `capability.py:255-290`). `models.yaml` `context_window: 81920` feeds only the tool budget. The journal shows 136k/186k prompts. | **REAL.** It drives the long prefills behind V2. |
| V15 | Bound on runaways that stream | The qwen policy has `timeoutMs 300000`, `idleTimeoutMs 120000` and no `maxDurationMs` (live rev 2904). That is **owner decision D1 (2026-11-02): no wall-clock cap on the local routes** (`docs/runbooks/llm-router.md:3125-3130, 3518-3525`). A streaming runaway ends at the adapter's 16 MiB / 200,000-event stream limit, about 70k tokens or roughly 12 min at 93 tok/s. | **Bounded by design, not a gap.** No change (see B6). |

## Part A — Retire the ailab qwen (owner decision)

**What the decision accepts. These are stated, not re-asked.**
- **No qwen at night.** The cloud hosts power off about 20:00-06:00Z. The main LiteLLM gateway's only fallback,
  `qwen3.8-27b-vllm-cloud → qwen3.8-27b-ailab` (`litellm.yaml:1008-1009`), disappears.
  - Since 11-01, `.45` got 76 POSTs and `.46` got 2. All came from the router's nodes (UA `node`) or from
    `192.168.0.86`, which is **this workstation** (earlier sessions' tests). LiteLLM sent **none**: it only polls
    `/v1/models`.
  - Open WebUI and dsh users (the owner) get no qwen at night. ADR 0044 states it.
- **`litellm-local` keeps only its diagnostic cloud route.** Whether to retire `litellm-local` is a separate decision.
- **Gains:**
  - ai-node2 and ai-node3 free a lazy 22.5 GiB GTT load each, a 160 GiB local-lvm volume each, and the LXC
    baselines. Reallocating that capacity is out of scope.
  - The amdgpu page-table wedge risk goes away.
  - `.45` and `.46` return to the IPAM once the rollback window ends.

**Order: consumers → router → services and monitoring → soak → teardown → docs.** No step may leave a consumer pointing
at a dead backend. Every PR merges through the reviewer bots; tofu is applied by hand from the **main checkout**
(state and any local tfvars live only there).

- **A0, pre-flight (read-only).**
  - **Done 2026-12-07** (config revision 2904):
    - Only the two router account objects reference the ailab qwen. The journal's `qwen3.8-27b-ailab` "policy" is
      the synthetic `direct:` route.
    - dsh's live `agent-default-model` is `llm-router-local/qwen3.8-27b` (cloud). `-ailab` appears only as one
      provider row in dsh's `settings.yaml`.
    - The `litellm-vkeys` Secret **exists**, so the `dev-workers-diag` key is live. The "never applied" note in
      `litellm-vkeys.yaml:49-53` predates it. `docs/runbooks/openbao-dev-workers.md:150-155` says
      `litellm_diag_models` names `-ailab`.
  - **Repeat at execution:**
    - the journal and llama-swap POST tallies;
    - dsh's default;
    - Open WebUI saved defaults and pinned models (admin settings);
    - the router config revision;
    - `df` on the router's `/data`.
- **A1, PR 1: consumers. The serving Services are kept.**
  - `litellm.yaml`: remove both `-ailab` model_list entries and the fallback. Rewrite the `router_settings` and
    route comments to "no fallback; cloud-only by owner decision 2026-12-07 (ADR 0044)".
  - `litellm-local.yaml`: remove both entries. Rewrite the "local-only" comments (`:37-60`, `:115-125`).
  - `litellm-vkeys.yaml`: delete the `example` template org; `dev-workers-diag` → `["qwen3.8-27b-vllm-cloud"]`.
    Rewrite the header (`:42-58`).
  - `devworker-seeds.sops.yaml`: `litellm_diag_models` loses `-ailab` (`sops` editor, never a plaintext `sops set`).
  - Docstrings: `check-vkey-models.py:22,67`, `gen-litellm-consumers.py:63,236`, `check-litellm-mirrored-routes.py:25`.
  - `just af-gen-litellm` regenerates Open WebUI's `model_ids` and **litellm.yaml's** `checksum/config` only.
    `litellm-local.yaml:201`'s 12-character checksum is set separately. The checker's DRIFT line truncates both
    values to 8 characters (`scripts/check-inline-hashes.py:212`). So either compute it with the checker's own
    derivation (import its function), or extend the checker to print the full computed value, in the same PR.
  - Before merging, run `af-verify-litellm`, `check-inline-hashes`, `check-vkey-models` and
    `check-litellm-mirrored-routes`.
  - `dsh/settings.seed.yaml:155`: remove the row. The provider block reconciles at pod boot
    (`dsh/reconcile-provider.js`), so confirm the dsh pod restarts on the seed change, or restart it through its
    rollout.
  - **After the merge:**
    - Both LiteLLM deployments fully rolled, with every pod on the new checksum.
    - Re-run the vkeys seed Job, then read back the diag key's models.
    - Positive tests through **both gateways** and representative router keys (cloud qwen text, tool and stream) by
      day.
- **A2, router live config.** One `PUT /admin/v1/config` with `If-Match`:
  - It removes accounts `lan-192.168.0.45-8082` and `lan-192.168.0.46-8082`. Save both objects in the runbook record
    first.
  - **The router-ab gate runs before and after** (`llm-router.md:3827`, "a config change that touches a route or an
    account"). Finish it before about 19:30Z, when the cloud hosts power off.
  - Verify a request for `qwen3.8-27b-ailab` gets 404 and `/v1/models` lists no `-ailab`.
  - Network discovery cannot bring them back: it scans only when asked (`intervalMinutes` 0), and its results are
    suggestions.
- **A3, PR 2: Services, monitoring and router egress.** It merges only after A1's rollout gate.
  - `ai/llm-service.yaml`: remove the `llm-qwen38` / `llm-qwen38-node3` Services and Endpoints and the
    `kustomization.yaml` line. This is the two-step precedent at `llm-service.yaml:24-32`.
  - `ai/monitoring.yaml`: remove the `ai-llm-node` Service, Endpoints and ServiceMonitor, and `ai-llm-llamacpp`.
  - Remove `ai-llm-gpu-rules.yaml` and its test, `ai-llm-dashboard.yaml`, `gen-ai-dashboard.py`, and the monitoring
    kustomization lines.
  - Regenerate the reporting dashboard without the AI row (`gen-reporting-dashboard.py:45,561,731-738`) and update
    its test fixtures.
  - **Keep** the thin-pool rule (`thin-pool-rules.yaml:100-110` joins on `device`); fix only fixtures that name the
    retired job.
  - Fixtures: `control-plane-storage-rules.test.yaml:32`, `pve-ec-fan-rules.test.yaml:101`,
    `test_local_drives_dashboard_promql.py`.
  - `llm-router/router.yaml`: **the NetworkPolicy egress `port: 8082` (`:439`) stays until A6**, so the soak's
    rollback (re-adding the accounts) can still reach `.45/.46`.
  - The discovery `servers` entries (`:282-283`), the `ports` list and the `:255` comment are in
    `ROUTER_PLUGIN_CONFIG`. Changing them rolls the router (a drain of about 50 s), so they go with A6 or the next
    router image roll.
  - Confirm no Alertmanager silence or route names `AILlmGpuPageTableExhausted`.
- **A4, soak for at least 7 days.** The backends are stopped, not destroyed.
  - **Preserve the in-CT state first, while the CTs still run:**
    - each CT's `/etc/llama-swap-qwen38/config.yaml`;
    - the systemd units and timers `provision.sh` installed;
    - `pct config 5002/5003`;
    - into `docs/runbooks/evidence/ai-lxc-retirement-2026-12/` (no secrets).
  - **A module change (PR, reviewed) before any apply.** `ai_llm_nodes` is
    `map(object({node_name, vm_id, ip, hostname}))` (`variables.tf:123-129`), and `start_on_boot = true` is
    hard-coded (`main.tf:28`).
    - Add `started = optional(bool, true)` and `start_on_boot = optional(bool, true)` to the object.
    - Wire both into the resource (`started = each.value.started`, `start_on_boot = each.value.start_on_boot`).
    - Then set both to `false` for `ai-llm-2` and `ai-llm-3`.
  - **Apply from the main checkout.** The `tofu plan` must show an **in-place update** of both CTs, never a replace.
    If it shows a replace, or bpg `~> 0.125` cannot stop a container through `started`, stop and ask.
    - Verify `pct status` shows stopped, `onboot` is 0, and nothing restarts them: `pve_nfs_guest_autostart`
      honours `onboot`, so check it.
  - During the soak, watch for any client error naming `-ailab` or `.45/.46:8082`: the router journal, LiteLLM logs
    in Loki, dsh and Open WebUI.
- **The rollback order during the soak (A1-A4), one sequence:**
  1. Set `started` and `start_on_boot` back to `true` and apply. Verify running and `onboot=1`.
  2. Revert PR 2, which restores the Services and monitoring.
  3. Re-add the two router accounts (`PUT`, `If-Match`) and run the router-ab gate. The 8082 egress is still in
     place.
  4. Revert PR 1, revert the SOPS field, and re-run the seed Job.
  - After A5 the rollback is a rebuild from the preserved record.
- **A5, teardown (after the soak, at a time the owner approves).**
  - **Preserve first** (the in-CT files were taken in A4):
    - a copy of `terraform.tfstate`;
    - sha256 of the GGUF and mmproj under the QNAP `/models/qwen3.8-27b/`.
    - Store them under `docs/runbooks/evidence/ai-lxc-retirement-2026-12/` (no secrets).
  - **Rebuild note:** `provision.sh INSTANCE=qwen38` alone skips base packages and the service user on a fresh CT
    (`provision.sh:187`). The record states the base-then-instance order. The rebuild time is unverified.
  - From the main checkout, run one `tofu destroy` of the `ai-lxc` module after reading its plan. It should show the
    2 CTs and the `debian_tmpl` (registry-lxc uses a distinct file name, so that is safe).
  - **Verify:**
    - `tofu state list` is empty;
    - `pct list` on node2 and node3 has no 5002/5003;
    - `pvesm list local-lvm` has no `vm-500[23]`.
    - The bpg provider stops a running CT before destroying it; the CTs are already stopped by A4.
  - **No ai-node is rebooted, drained or reconfigured.**
    - Host-level leftovers stay as they are and are recorded: the iGPU kernel parameters and the models NFS path.
    - The QNAP `/models/qwen3.8-27b/` stays through the rollback window (30 days). The owner then decides.
- **A6, PR 3: remove the module, then docs and the decision.**
  - `llm-router/router.yaml`: remove the 8082 egress (`:439`), the discovery `servers` (`:282-283`), the `ports`
    list entry and the `:255` comment. This one change rolls the router, so merge it in a quiet window or with a
    router image roll.
  - Delete `kubernetes/infra/ai-lxc/` and `scripts/lxc-exec.py`, `scripts/fetch-models.sh`, `scripts/bench-llm.py`.
    `bench/README.md` and `bench/results` are kept as history, with a note. The justfile has no ai-lxc recipes.
  - `ansible/host_vars/ai-node2.yml`: `pve_lxc_fstrim_enabled: false` (no containers left).
  - ai-node3 keeps it: registry CT 5005.
  - ADR `0044-retire-the-on-prem-llm-appliance.md`: it supersedes the serving parts of 0008, and records the
    night-time trade-off and the rollback window.
  - `CLAUDE.md`: the inventory row and the `lxc-exec.py` warning. Update "Free static space" only when the IPs are
    freed.
  - `README.md` and `docs/network-plan.md`: `.45/.46` are marked "released 2026-12-xx, reserved until <rollback
    end>". They are freed after the window.
  - Runbooks:
    - `ai-host-setup`, `ai-model-swap`, `node-maintenance`, `dsh`, `model-registration`;
    - `openbao-dev-workers`, `relay-worker-capacity`, `relay-worker-kubevirt-feasibility`;
    - `llm-router`, `registry-cache`, `openbao-estate-credentials`.
  - Comments:
    - `inventory/hosts.yml:79,110`;
    - runner and dev-worker `variables.tf`;
    - `gatus/configmap.yaml:193`;
    - `monitoring/ci-runners-node.yaml:43-47`;
    - registry-lxc's "matches ai-lxc".
  - ADR 0015 and 0039 get notes.
  - Plans, `docs/superpowers` and benchmark records are history and stay.

## Part B — Improvements for the validated issues

Each item is its own change, with its own test and a rollback. Router code follows the standing "architected first"
rule: a module, a typed extension point, a config slice, default-off, and journal markers. Changes in the
`cchifor/platform` repo go through that repo's reviewers. cloudlab PRs are merged by the owner (cloudlab has no
reviewer bots).

**P0**
- **B4. Platform evals (V2, V3, V13, V14). Platform repo, separate PRs.**
  - **(c) The judge first (V13, owner credential).** Either rotate the `OPENAI_API_KEY` the judge uses, or move the
    judge to a router route on the eval key. Until then no autonomy result means anything.
  - **(b) The compactor.** Set deepagent's `context_manager_max_tokens` from the catalog's `context_window` for qwen.
    81,920 × 0.9 ≈ 74k tokens, which is about 75-100 s of uncached prefill at the measured rate. Keep the eval-quality
    baseline while changing it, because shorter histories can change answers.
  - **(a) The deadlines, derived from measurement and not guessed.** After (b), measure per-call TTFT plus
    generation, and per-case run time, for 3 nights. Set the `qwen-eval` job's `DEEPAGENT_LLM_TIMEOUT_SECONDS` above
    the measured p99 per call, and `DEEPAGENT_RUN_TIMEOUT_SECONDS` above the per-case p99.
    - The starting values are production ailab's 180 s/900 s, except the per-call value. It starts at 300 s, because
      188 s TTFT was observed before the compactor fix.
    - Check the job's `timeout-minutes: 30`.
    - Confirm one case's deadline cannot cancel sibling cases' calls (`autonomy/_harness.py`).
  - **(d) The 400s (V3)** are diagnosed through B7(b) step 1. The fix follows the message (keep a user turn after
    compaction, or validate tool-call JSON before echoing).
  - **Acceptance, per cause, over 3 consecutive nightly runs:**
    - judge errors 0;
    - router `cancelled` on the eval key 0;
    - 400s 0, or explained with a fix scheduled;
    - autonomy case quality not below the recorded baseline.
- **B2. A tested qwen sub-agent recipe (the 12-05 failure class).**
  - The source is versioned in this repo (`scripts/qwen-subagent/`: a skill, an opencode template, an installer, as
    `scripts/dw-paste` does). It installs into the workstation's `~/.claude/skills`. No key is ever in it: the key
    comes from `{file:…}`.
  - **Model:** `qwen3.8-27b`. Check availability first: a 1-token request, or `CAPACITY_UNAVAILABLE` → use Haiku.
    This replaces the clock hours.
  - **Limits:**
    - opencode 1.18.30 caps output at `OUTPUT_TOKEN_MAX = 32000` unless `OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX`
      is set (read from the binary on 2026-12-07).
    - The recipe sets that env var to 49152, `limit.output 49152` (the estate's reserve, above the 43,965 worst
      turn), and `limit.context 245760` (262144 − 16384 margin). Compaction then fires near 196,608, and a request
      stays under 262,144 unless one turn adds more than about 16k.
    - **These numbers are hypotheses until wire-verified:** a local logging proxy records the `max_tokens` sent and
      the compaction point, and a boundary test with a large tool result.
  - **Deadlines:**
    - a total task deadline (45 min);
    - a no-progress deadline: no file created or edited for 15 min;
    - on either, stop and hand the task to Haiku, and record the outcome.
  - **Concurrency:** at most 2 qwen agents per orchestrating session (client-side). Router placement and its
    per-account queue bound the rest.
  - **Acceptance:**
    - rerun the 12-05 `polling2` and `runbook2` briefs on the cloud route, 3 runs each;
    - all six write their files and pass their guards;
    - report wall time, compactions and the sent `max_tokens`.
  - Alternative noted (Fable): delegate to a dev-worker's proven `local-agent` (`codex exec -p qwen-27b`) when the
    target repository is reachable there.

**P1**
- **B6. Runaway generations (V4, V10, V15).**
  - **(1) No wall-clock cap. Owner decision D1 stands.**
    - Silent runaways end at the 120 s idle timer. Streaming runaways end at the adapter's stream limits (about
      70k tokens).
    - If (2) shows runaways are frequent, bring the owner a sized proposal that would revise D1: the cap must cover
      queue wait plus the p100 completion, and the client retry behaviour is measured first.
  - **(2) Frequency, with durable evidence:**
    - count `TIMEOUT/IDLE` on the three qwen accounts per day from the journal, together with retries and attempts per
      request;
    - correlate them with the per-position MTP rates: vLLM exports
      `vllm:spec_decode_num_accepted_tokens_per_pos_total{position}`, verified live on cloud2, and B7(a) makes it
      durable for cloud1 and cloud3;
    - make the vLLM stats lines persistent on the llama-swap hosts: llama-swap sends upstream output to stdout, so
      the journal keeps it (check the v250 option on cloud1 first), instead of the in-memory buffer.
  - **(2b) Cancellation on every path.** On cloud2 (vLLM direct), cloud3 and cloud1 (llama-swap), abort a streaming
    request mid-generation through the router. Check that vLLM `Running` and KV usage drop within 5 s. This is proven
    so far only for cloud1 (V4).
  - **(3) Root cause.**
    - Replay a captured runaway request non-streamed, by day, in the isolated reproduction of B7(b), to see what it
      generates.
    - Hypotheses: a buffered tool argument (`qwen3_coder` parser with `--tool-strict-level parameter`), or tokens
      that decode to empty text, i.e. the `!` fault hidden.
    - V10 stays open until this is answered.
  - **(4) Constraint, recorded in cloudlab's qwen entry:** upstream SSE keep-alives
    (`--sse-keep-alive-interval`) stay **off**. They would hide runaways from the router's byte-idle detector.
    - Optional router hardening (P2, architected): count only data events for the idle timer, as Codex's client
      does. That removes the constraint.
- **B7(b). Make 400 causes recoverable (V3), without breaking the privacy invariant.**
  1. **Isolated reproduction first, no router capture.**
     - Run the platform eval stack in Docker, with deepagent's LLM base URL pointed at a local logging proxy in front
       of the router. It records request bodies, and the full upstream error body for non-2xx responses only.
     - Only synthetic eval data is captured. The capture is deleted after diagnosis.
     - Replay the failing bodies straight to a cloud vLLM by day to read the message.
  2. **Durable telemetry, P2 router module.** A closed enum `upstreamReason`, parsed from known message shapes:
     - `context_length_exceeded{requested,limit}`;
     - `chat_template_rejected`;
     - `invalid_tool_arguments`;
     - `unsupported_parameter{name}`;
     - `other`.
     - Unknown text is discarded. The message is never journaled.
     - Tests: prompt echoes, tool arguments, secrets and malformed bodies never reach the journal.
- **B3. Dev-worker Codex compaction (V7, V12).**
  - Add `auto_compact_token_limit: 196608` to the `qwen-27b` profile, rendered by `tasks/codex.yml:327-328`.
    Rewrite the 90 % rationale comment and the `docs/runbooks/dev-workers.md:474-476` paragraph.
  - Fix the "cloud2 and cloud3" text (V12).
  - **Test:**
    - first a temporary low limit on one worker, which proves the installed CLI honours it on this route;
    - then the real value, with a large tool result crossing the threshold.
    - Require an actual compaction event, retained task information and useful output afterwards.
  - Roll out with `-t codex`.
- **B5. Prefill throughput (V5). Owner's OK required:** it restarts an engine that is a production route member.
  1. **Isolate cloud1 on every serving path.**
     - Disable its `qwen3.8-27b` deployment.
     - Block image admissions too, because images would evict qwen:
       - the router's `qwen-image` account;
       - the main LiteLLM gateway's direct image routes (`litellm.yaml:460`), through a temporary reviewed change or
         the LiteLLM admin model-disable, recorded.
     - Use recorded router `PUT`s, with the router-ab gate before and after.
     - Drain until llama-swap `/running` lists no image job, and vLLM shows `Running: 0`.
     - Restore every path after the test.
  2. **Step 0, one 15-min test at `--max-num-batched-tokens 4096`.** Confirm in the boot log that the effective
     scheduled-token budget actually changed. If it did not, the flag is not the lever: stop.
  3. **Measure** at the admitted concurrency (4), on a mixed workload (one 100k uncached prefill while 3 streams
     decode):
     - peak GPU memory, OOM and preemptions;
     - inter-token latency p95 of the running streams;
     - TTFT at 30k/100k/180k;
     - MTP acceptance;
     - output correctness (#121 `!` check).
  4. **Gate:** no OOM, no new preemptions, decode ITL p95 at most 5 % worse, TTFT at 100k at least 25 % better.
     **Rollback criteria:** any of these fail → revert the flag and re-enable cloud1.
  5. If it passes, 8192 gets the same test. Then one host at a time through a cloudlab PR, each host qualified
     before it rejoins the route.

**P2**
- **B7(a). vLLM metrics for cloud1 and cloud3 (V6).**
  - **cloud3 preloads qwen** (`litellm.yaml:350`): scrape it through llama-swap's passthrough. Verified on cloud1:
    `GET /upstream/qwen3.8-27b/metrics` → 200 with 442 `vllm:` series.
  - **cloud1 swaps models,** so the passthrough could load qwen. Use the repo's proven pattern instead: discover the
    child port and copy its metrics into a textfile, deleting stale files when the child is absent
    (`kubernetes/infra/ai-lxc/provision.sh:454` before its removal; port it to cloudlab first).
  - The existing `cloud-llama-swap` job and the `cloud-.+` night mute (`target-down-rules.yaml:10-17`) handle the
    nightly power-off.
  - **Test:**
    - `vllm:num_requests_running` for all three instances;
    - no swap triggered on cloud1 during an image request;
    - stale-file cleanup works;
    - no alert at 20:00Z.
- **B1. Router `/v1/models` lists the routes a key may call (V1).** This is a router feature, not a decommission
  dependency. The recipe names the model explicitly meanwhile.
  - **Design first:**
    - filter by the caller's allowed routes and pointers;
    - name collisions with direct models;
    - routes selected by header;
    - precedence of native catalogs (Codex);
    - an opt-in flag per policy, default off.
  - **Tests:** listing **and** invoking with restricted keys; clients that decode `/v1/models` (Codex
    `tasks/codex.yml:207`, dsh, Open WebUI) still parse it.

**Docs only**
- **B8. Night refusals (V8):** document in the qwen recipe and the dev-worker skill. No router change.

**Not doing:**
- V9 (benign);
- V11 (moot);
- retiring `litellm-local` (a separate decision);
- reallocating the freed ai-node capacity (a separate decision).

## Critical files

- **Router live config** (recorded in `docs/runbooks/llm-router.md`).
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
  - `ai-llm-gpu-rules*`
  - `ai-llm-dashboard.yaml`
  - `kustomization.yaml`
  - the test fixtures
- **Secrets:** `devworker-seeds.sops.yaml`.
- **Scripts:**
  - `gen-ai-dashboard.py`
  - `gen-reporting-dashboard.py`
  - `check-vkey-models.py`
  - `gen-litellm-consumers.py`
  - `check-litellm-mirrored-routes.py`
  - `lxc-exec.py`
  - `fetch-models.sh`
  - `bench-llm.py`
- **Infra and Ansible:**
  - `kubernetes/infra/ai-lxc/` (A4 edit, A5 destroy, A6 delete)
  - `ansible/host_vars/ai-node2.yml`
  - `ansible/roles/dev_worker/` (B3)
- **Docs:**
  - `CLAUDE.md`
  - `README.md`
  - `docs/network-plan.md`
  - `docs/decisions/0044-*`
  - the runbooks in A6
- **Other repos:**
  - `cchifor/platform` (B4, B7b reproduction)
  - `cloudlab` (B5, B6 constraint, B7a)
  - `llm-router` (B1, B7b enum, B6 optional)
- **New:** `scripts/qwen-subagent/` (B2).

## Verification

- **A1:**
  - Both gateways rolled, with no old-checksum pod.
  - The diag key reads back cloud-only.
  - Positive cloud tests pass through both gateways and representative router keys.
- **A2:**
  - The router-ab gate passes before and after.
  - `-ailab` returns 404, and `/v1/models` and `/v1/routes` do not list it.
- **A3:** no `ai-llm-node` TargetDown, no stale panels, and the CI fixture tests pass.
- **A4:**
  - The plan showed an in-place update.
  - The CTs are stopped with `onboot=0`, and the in-CT evidence was taken.
  - 7 days with no client error naming `-ailab` or `.45/.46`.
- **A5:**
  - `tofu state list` is empty.
  - No 5002/5003 and no `vm-500[23]` volumes.
  - The evidence directory is complete.
  - ai-node2 and ai-node3 `MemAvailable` before and after is recorded.
- **B:**
  - Each item's own acceptance is listed with it.
  - After B4 and B2, re-run this RCA's journal analysis for 7 days with per-cause counts: eval cancels, 400s,
    `TIMEOUT/IDLE`, and agent `length` with 0 text.

## Review record (round 1: codex `gpt-6-astra` on `684f128ad`; Fable on `3a75e1c1e` → working tree)

**Accepted, with the plan changed:**
- Codex 1 (Services retained one reconcile) → A1/A3.
- Codex 2 and Fable 2 (no router-wide capture, no free-text journaling) → B7(b).
- Codex 3 and Fable 8 (soak, preservation, rebuild order, one destroy from the main checkout, IPs reserved) → A4/A5.
- Codex 4 and Fable 5 (litellm-local checksum is separate, plus docstrings and comments) → A1.
- Codex 6 (no `/running` race; child-port pattern) → B7(a).
- Codex 7 and Fable 9 (isolate cloud1, verify the effective budget, mixed workload, rollback criteria, 4096 first) →
  B5.
- Codex 8 and Fable 11 (B1 semantics, invocation tests, demoted to P2) → B1.
- Codex 9 and Fable 3:
  - the opencode cap was verified: `OUTPUT_TOKEN_MAX = 32000` plus an env override;
  - margins, deadlines, client-side concurrency, a versioned skill source, availability probing.
  - → B2.
- Codex 10 and Fable 12 (Codex already compacts at 90 %; verify the CLI and the compaction event) → V7/B3.
- Codex 11 (cancel propagation) → partly answered in V4 (`Running: 0` 2 s after the abort). Retries are counted in
  B6(2).
- Codex 12 and Fable 10 (budget derived from measurement, per-cause targets, sibling isolation, quality baseline) →
  B4 and Verification.
- Codex 13 (pre-destroy soak and functional gates; `.86` resolved: it is this workstation) → A1/A4.
- Fable 1 (V10 reopened; a duration cap; runaway root cause raised to P1) → V10/V15/B6.
- Fable 4 (the diag key is live: SOPS plus seed re-run) → A0/A1, verified (the Secret exists).
- Fable 6 (consumers before the router; discovery and egress after) → A1-A3.
- Fable 13 and Codex 14 (line references, missed files, the thin-pool rule is kept, ai-node2 fstrim off, `.44` was
  reassigned not freed) → A3/A6.
- Fable 14 (the night mute exists; only cloud1 needs the swap gate; B8 docs-only) → B7(a)/B8.

**Round 2** (codex on `d491c5980`, files `plans/2026-12-07-qwen-cloud-only-review-r2-*.md`; Fable on the same):
both reviewers **dropped both pushbacks**. Every new item was accepted and applied:
- **Fable A1:**
  - The duration cap contradicted owner decision D1 (`llm-router.md:3125-3130`), and V15 was overstated.
  - → V15 corrected to "bounded by the adapter stream limits". B6(1) is now "no cap, D1 stands; a sized proposal only
    if the frequency data justify it".
- **Fable A2 and Codex A2:** the module could not carry `started` or `start_on_boot`. → A4 now has a reviewed module
  change, plus an in-place-only plan gate.
- **Fable A3:** the rollbacks would break after PR 2. → The 8082 egress stays until A6, and one ordered soak rollback
  sequence is added.
- **Fable C1:** the in-CT files could not be preserved after the stop. → That preservation moved into A4, before the
  stop.
- **Fable C2:** the router-ab gate was in the wrong place. → It moved to A2 and B5's router changes.
- **Codex A1:** the checker prints 8-character truncations. → The checksum is computed with the checker's derivation,
  or the checker is extended.
- **Codex A3:** cloud1 still received image traffic during B5. → B5 now blocks and drains the router `qwen-image`
  account and LiteLLM's image routes.
- **Codex A4:** cancellation was proven only on cloud1, and the evidence was volatile. → B6(2b) tests every path.
  vLLM's per-position MTP metric, verified on cloud2, plus persistent llama-swap upstream logs make the evidence
  durable.
- **Codex C1:** the rollback restored only `started`. → Both attributes are restored, and running plus `onboot=1`
  are verified.

**Converged after round 2.** There are no open disagreements; the round-2 items were omissions, accepted with
evidence.

**Pushback (round 1; both dropped by the reviewers in round 2):**
- **Codex 5 (a dsh migration for a saved `-ailab` default).**
  - The live default is the cloud `llm-router-local/qwen3.8-27b`. dsh keeps one settings file for its one user, and
    `-ailab` appears there only as the provider row that A1 removes.
  - A re-check at execution (A0) replaces a migration. If it ever shows `-ailab`, the default is repointed through
    the picker.
- **Codex 14 ("owner merges" vs the reviewer-bot rule, for B5).**
  - cloudlab is not in the reviewer bots' repositories. Its PRs are merged by the owner (precedents: cloudlab #18,
    #54, #71).
  - The reviewer-bot rule applies to the ailab and platform PRs here.

## Implementation record (2026-12-07 / 12-08)

**Part A, done.** Owner decision: skip the soak.
- **A1 (#2196)** merged 12-07 20:30Z.
  - Both LiteLLM deployments rolled.
  - The vkeys seed Job reconciled `dev-workers-diag` to cloud-only, read back with the live key.
  - Positive text/tool/stream tests: 9/9 through the main LiteLLM, `litellm-local` and the router.
- **A2.** Config revision 2904 → 2905 removed the two accounts. The router-ab gate on the qwen providers:
  - before: `qwen` and `qwen-cloud1` PASS at 3 pairs; `qwen-cloud3` RERUN at 3, PASS at 6.
  - after: all three PASS at 6 pairs.
- **A3 (#2198)** merged once A1 had rolled. Flux pruned the Services, the monitoring and the GPU rule.
- **A5** on 12-08 ~07:45Z:
  - evidence preserved; `/models-local` was empty;
  - saved `plan -destroy` (3 resources) applied; state is empty;
  - hosts verified; no ai-node touched.
- **A6:** #2200 (module, docs, ADR 0044, evidence). The router's `:8082` discovery and egress are in #2201, held for a quiet
  window and the owner's Approve.

**B6, measured.**
- **Frequency:** 1 `TIMEOUT/IDLE` in 1,930 cloud-qwen requests over 7 days.
- **Cancellation:** a client disconnect frees the vLLM slot in 0.5 s on cloud2 (direct), cloud3 and cloud1 (llama-swap).

**B5: FAIL; the flag stays at 2048.**
- **Isolation:** cloud1 was taken out of the route and its image account disabled (rev 2906). Its image model was
  withheld through a runtime-only llama-swap test config.
- **Gate on the remaining backends:** `qwen` PASS at 3 pairs; `qwen-cloud3` RERUN at 3, PASS at 6.
- **Step 0 passed:** at 4096 vLLM reported `max_num_scheduled_tokens=4096`, so the flag binds.

  | cloud1, thinking off | 2048 | 4096 |
  |---|---|---|
  | TTFT, 30k uncached | 19.6 s | 20.1 s |
  | TTFT, 100k uncached | 79.4 s | 80.5 s |
  | Decode ITL p95 (3 streams), idle | 30.5 ms | 29.9 ms |
  | Decode ITL p95 during a 100k prefill | 1,716 ms | 3,770 ms |
  | KV pool (blocks of 432) | 996 | 973 (−2.3 %) |
  | Preemptions, degenerate output, OOM | 0, none, none | 0, none, none |

- **Result:** prefill is compute-bound at about 1,250-1,500 tok/s, whatever the chunk size. A larger chunk only
  lengthens the step that every decoding stream waits on.
- **Rolled back:** the production config is restored (996 blocks again), the router is back to rev 2907 (identical to
  2905), and cloud1 was gated after re-enabling it: `qwen-cloud1` PASS at 3 pairs, 08:26Z.
- **The eval timeouts are fixed by B4's compaction, not by this flag.**
- **Follow-up, not in this plan:** even at 2048, concurrent streams stall about 1.7 s per token while a long prompt
  prefills. A smaller budget (e.g. 1024) could trade some TTFT for interactivity; it needs its own measurement and the
  owner's call.

### 12-08 follow-through (owner: "Merge cloudlab", "2201 approved, do it now", "use llm router instead of openapi secret", "Do not run long tests", "complete all steps within the next hour")

- **A6:**
  - #2201 merged 08:31Z by the owner's go; the router rolled with no :8082 entries.
  - #2200 merged.
  - Part A is complete.
- **A4 check (partial):** 0 requests naming `-ailab`, and 0 on the `.45`/`.46` accounts, in the router journal from
  07:57Z to 09:53Z. The 7-day window closes on 12-15.
- **B7a, live:**
  - cloudlab #72: the collector is on CT 5101 and 5102 (379 `vllm:` series each).
  - `logToStdout` is on both: each host was drained in the router, then llama-swap restarted. Gates PASS: cloud3 and
    cloud1 at 3 pairs. Router config is back to rev-2907 content.
  - ailab #2199 merged: job `cloud-vllm-lxc` is scraped, and the 5 rules are loaded and healthy.
  - cloudlab #73 (the heartbeat, two Codex rounds addressed) is merged by the owner and applied. The heartbeat is
    fresh on both hosts.
- **B3, done fleet-wide:**
  - With a 10,600-token limit, Codex on `qwen-27b` compacted 18 times through the router: 62 tool calls, exit 0, and a
    correct answer.
  - All four workers were converged with `-t codex` from the pristine clone: `model_auto_compact_token_limit =
    196608`.
- **#2206 (found while verifying B3), done:** a direct `codex -p qwen-27b` had always been refused with `tools must be
  a bounded array`.
  - Cause: the ChatGPT apps connectors (~129 tools) brought a request to 146 tools, over the router's 128 cap.
  - Fix: `[features] apps = false` in the profile file only. Plain `codex` keeps its apps.
  - It is live on all four workers, and dev-worker-2 answered.
- **B4:**
  - #3448 merged.
  - **#3472:** every eval lane goes through the router: `gpt-6-luna` runs the agent and smoke lanes, and
    `claude-sub-opus` judges. CI no longer reads `OPENAI_API_KEY`.
  - Review found a hidden direct `openai:gpt-4.1-mini` call: deepagent's history summarizer, keyed by the invalid
    secret. Compaction now summarizes with the agent's router model.
  - `vars.EVAL_NIGHTLY_HARD_GATE` is unset (read from Gitea's DB), so the nightly score gate is `soft`. The promotion
    gate runs only on manual dispatch.
  - Deadlines stay at 300 s per call and 900 s per run until 3 nights of data. The acceptance (3 clean nightlies) closes
    12-11.
- **B7b:**
  - The eval key's last failures are 12-04/06/07: vLLM `BadRequestError` on cloud1 and cloud2, all on long histories
    (16-39 messages).
  - The 12-08 nightly had **0** 400s: 128 qwen calls, 3 cancelled, from before #3448's deadline fix.
  - vLLM's own error text now reaches journald (`logToStdout`). The next occurrence is diagnosable there
    (`journalctl -u llama-swap`), so no isolated repro was run (owner: no long tests). **Corrected below ("12-08 eval
    run and a correction"):** journald gets only the 400 status line, not its cause.
- **B2:** the 12-05 `polling2` and `runbook2` briefs ran 3 times each on cloud `qwen3.8-27b`.

  | | polling2 r1 / r2 / r3 | runbook2 r1 / r2 / r3 |
  |---|---|---|
  | wall | 4m34s / 2m19s / 2m50s | 6m00s / 4m38s / 6m37s |
  | compactions | 0 / 0 / 0 | 0 / 0 / 0 |
  | files written | 3 / 3 / 3 | 2 / 2 / 2 |
  | guards | pass / pass / pass | pass / one line-wrap defect / pass |

  - On 12-05 the same briefs took 2.5 h and wrote 0 files.
  - Every request was HTTP 200.
  - `max_tokens` 49152 is verified on the wire. A control without the env var sent 32000, and one turn produced
    32,157 tokens.
  - The compaction point (~196,608) is not verified: that needs a long test, which the owner ruled out.
  - The runs found the wrapper broken under Windows Git Bash. opencode got a `/c/...` key path. This PR fixes it, and a
    live smoke returned `outcome=ok`.

### 12-08 closing (owner: "provide the updated plan that completes everything within an hour", "go ahead with the rest")

The items that waited on calendar time were closed on evidence available now. Each one's monitor is named.

- **B2, the compaction point, verified offline:**
  - A local stub server reported chosen `usage.prompt_tokens` to opencode 1.18.30 running the recipe's template. No GPU
    was used.
  - Four probes run in Docker Compose pinned the trigger. opencode compacts when the last turn's prompt plus
    completion tokens exceed **196,608**: at 196,600 it did not, at 196,610 it did.
  - That is context 245,760 minus output 49,152. Earlier probes at 190,000 (no) and 200,000 (yes) agree. B2 is
    complete.
- **A4, closed on the journal since the retirement:** 1,967 requests from 12-07 19:21Z to 12-08 09:58Z.
  - 0 requests reached the `.45`/`.46` accounts.
  - The one `-ailab` request was the deliberate `MODEL_NOT_FOUND` proof at 07:26Z. It is a qwen model, so the same
    request is also one of the 4 qwen failures below. That is one request, counted in both views.
  - qwen: 990 requests, of which 982 completed.
  - 4 were cancelled:
    - 3 by the nightly eval. They started between 06:40:11 and 06:41:21Z and all ended at 06:42:03Z, after 42 s, 92 s
      and 112 s; none reached the 300 s per-call deadline.
    - The cause: that nightly (run 176335) ran at `e79433334c`, before #3448 (merged 08:22Z) and #3472 (10:00Z). Its
      qwen lane was still judged by direct `openai:gpt-4.1-mini`, which got 401 on the invalid key. The lane failed
      at 06:42:04Z, and its teardown cancelled the in-flight calls.
    - Both PRs move the judge to the router. The 12-09 nightly is the first to run on that code.
    - 1 was a workstation run stopped on purpose.
  - 4 failed:
    - the proof;
    - 3 `INVALID_REQUEST` from dev-worker-1's Codex at 08:29-08:37Z. That is the 146-tool cap. They came before #2206
      (merged 09:39Z, then converged to all four workers). dev-worker-1 has had no failures since.
  - Outside the window, at 10:17-10:18Z: 4 requests from dev-worker-4's key (model alias `qwen-27b`) were rejected
    with `UNSUPPORTED_PARAMETER: include`. They are Responses-API requests; a chat request just before them completed.
    The cause is not the tool cap, and the client was not running when checked. It is a follow-up.
  - The monitor is the existing router alerts. There is no separate 7-day soak.
- **B4, closed:**
  - #3472 merged: every eval lane goes through the router, and the summarizer fix is in.
  - The deadlines stay at 300 s per call and 900 s per run. The eval key's qwen calls in the 12-08 nightly measured
    n=128, p50 4.1 s, p90 29.2 s, p99 162 s, max 178 s: all under 300 s.
  - The "3 clean nightlies" acceptance and the score re-baseline need ~2 h eval runs each (owner: no long tests). They
    become a monitor: the nightly's soft score gate, plus the re-baseline TODO in `nightly_scores.json`.
- **The RCA re-run:** the A4 counts above are the re-run. In that window (to 09:58Z), every qwen failure has a known
  cause. One failure class appeared after it and is still open: the dev-worker-4 `include` rejections above.
- **Opencode vs Pi, a short A/B in Docker Compose:** one run of each brief per harness, with an 8-minute cap.

  | | opencode | Pi |
  |---|---|---|
  | polling2: wall | 324 s (~184 s without a first-run download gap) | 130 s |
  | polling2: guards, strict | pass | pass |
  | median prompt per request | 37.3k tokens | 25.1k tokens |
  | tools; schema tokens | 9; ~5.0k | 4; ~0.9k |
  | side requests | 1 (title) | 0 |
  | runbook2 | 8-min cap, 0 files: inconclusive | 8-min cap, 0 files: inconclusive |

  - runbook2 is not a tie. Both runs were still inside one long model request when the cap hit. This brief needs
    replies of up to ~32k tokens, as B2 recorded, so 8 minutes is too short for it.
  - The A/B installed `@mariozechner/pi-coding-agent` 0.73.1. That package is deprecated, frozen since 2026-05-07,
    and caps output at 32,000 tokens (`pi-ai/dist/providers/simple-options.js:4`, `Math.min(model.maxTokens,
    32000)`).
  - The successor `@earendil-works/pi-ai` dropped the cap in 0.74.1. On `@earendil-works/pi-coding-agent` 1.8.0,
    `maxTokens: 49152` in `models.json` puts `max_tokens` 49152 on the wire (checked with a logging proxy).
  - 1.8.0 needs one more setting: `compaction.reserveTokens` 77824. Otherwise it compacts only at 245,760 tokens and
    shrinks `max_tokens` from about 185k tokens of context onward.
  - The recipe stays on opencode for now. A switch to Pi 1.8.0 is a separate change: about 8 files in
    `scripts/qwen-subagent/`. It needs a polling2 re-run on 1.8.0 and the owner's approval to install Pi on the
    workstation.
- **Still open, owner decisions:**
  - The QNAP model files.
  - Releasing `.45`/`.46`. They stay reserved until 2027-01-07, as planned.

### 12-08 Pi switch and decisions (owner: "switch the agent to pi now", "release the changes now", "on QNAP models, keep them")

- **The qwen sub-agent recipe now runs Pi**, `@earendil-works/pi-coding-agent` 1.8.0, pinned. It replaces opencode in
  `scripts/qwen-subagent/`:
  - `pi-models.json.template` sets `maxTokens` 49152 and reads the key with `!cat '<path>'`.
  - `pi-settings.json` sets `compaction.reserveTokens` 77824.
  - The runner calls `pi -p --offline` with the brief on stdin.
  - The probe, the deadlines, the watcher and the Haiku handoff are unchanged.
- **Checks before release:**
  - The suite passes under Git Bash and on Linux in Docker Compose.
  - A live Windows run returned `outcome=ok` and wrote its file; the key was absent from every output.
  - On the wire, 1.8.0 sends `max_tokens` 49152.
  - Not yet run on 1.8.0: the polling2/runbook2 acceptance briefs.
- **The QNAP model files are kept** (owner). `.45`/`.46` stay reserved until 2027-01-07.

### 12-08 eval run and a correction (owner: "run the eval now, do not wait on tonight")

- **Correction to B7b above:** `logToStdout` puts only vLLM's status line in journald, not its error text.
  - The first 400 since then came at 12:20:32Z on cloud1, in eval run 177155. It has no recorded cause: llama-swap
    and vLLM log `400 Bad Request` (a 338-byte body), and the router journal has only `upstreamCode:
    BadRequestError`.
  - The request had 18 messages, and the router noted `input:reasoning_replayed:3`.
  - To capture the reason, the router must journal the upstream error body (a router change, to be designed), or vLLM
    must log failed requests.
- **Eval run 177155** (dispatched by hand 12:05-12:32Z, the first on #3448 + #3472):
  - The judge works: 30 `claude-sub-opus` calls, 0 judge 401s.
  - qwen: 76 calls completed, 11 cancelled, 1 failed. 10 of the cancels came at exactly 125 s.
  - **The 125 s cancels:** CI runners resolve `router.chifor.me` through public DNS, i.e. Cloudflare. Verified the
    same day from the workstation with one non-streaming qwen call per path:
    - through Cloudflare (`--resolve router.chifor.me:443:104.21.86.245`): **HTTP 524 after 126 s**;
    - through the LAN edge VIP (`--resolve ...:192.168.0.51`): **200 after 166 s**;
    - a 103 s call through Cloudflare succeeded.
    So the cut on this path is ~125 s, not the 100 s Cloudflare documents. The fix is LAN-direct DNS for LAN clients
    (CI runners and their containers, cluster pods), per the owner's "only the external calls should use Cloudflare".
  - **The smoke lane (25 of 49 cases failing):** its fixture serves `/workflows` and `/data-sources`, but the tools
    read `/workflows/search` and `/data/sources`. Unknown paths return `[]`, so the agent saw an empty tenant. That is
    a harness defect, not agent behaviour.
  - No score baseline is taken from this run.
  - The eval fixes were cross-checked with Fable and Codex. Status when this was written (all open, in review):
    - smoke fixture repair: platform #3482;
    - the 125 s cut, for the CI runners and their containers: ailab #2217, rolling out host by host;
    - for in-cluster pods: the edge cluster tier, ailab #2218, and the Talos static hosts, ailab #2219.

### 12-08 plan CLOSED (owner: "only the external calls should use Cloudflare", "go ahead with b", "go ahead, finalize the work and close the plan")

**The 125 s cut, root cause proven and fixed for every LAN client**
- **Cause:** Cloudflare's origin timeout. The same non-streaming qwen call got 524 at 126 s through Cloudflare and 200
  at 166 s through the LAN edge VIP .51.
- **CI runners, ailab #2217** (merged; live on all 22: 8 ailab, 14 cloud):
  - role `lan_direct_dns`: an `/etc/hosts` block from `kubernetes/edge/lan-hosts.json`, and a resolved stub on docker0;
  - dockerd `dns` points at that stub, so containers get the same answers;
  - each runner was drained, then verified: host and container resolve to .51, `/ready` returns 200.
- **Pods: edge cluster tier, ailab #2218** (merged; ADR 0040 amendment):
  - `cluster_sources: [10.244.0.0/16]`. Pods reach the VIP with their pod IP (measured, no SNAT).
    - If a future Cilium change ever SNATed them to node IPs (which are excluded), router and relay would answer 403 at
      .51. That fails loudly; nothing would fall back to Cloudflare.
    - Re-measure the peer address after any Cilium datapath change.
  - `cluster_access` is set on router and relay only. Only their direct-listener handlers changed; the tunnel listener
    is byte-identical.
  - Additive egress grants for strive-ailab deepagent, relay, specpulse and dsh.
- **Pods: Talos static hosts, ailab #2219.** Applied from the approved head with saved plans, then merged:
  - router and relay resolve to .51 on cp1-3 and agent-node-1..3;
  - applied live (no reboot), and etcd stayed 3/3 in sync after each CP;
  - both tofu modules show no drift afterwards;
  - the relay worker node is excluded from the Talos entries (separate resource).
    - That only affects resolution on its own host. Its pods resolve through CoreDNS, which runs on cp2/cp3, so they
      also get .51 for router and relay, and are admitted by the pod-CIDR tier.
    - Its sandboxes keep their `hostAliases` to the in-cluster TLS proxy.
    - Its SNATed VM traffic (.52) stays excluded at the edge.
    - No relay-worker caller remains on the Cloudflare 125 s path.
- **Verified:**
  - Pods on agent-node-1 and cp1 resolve router and relay to .51 and get 200, while sso still goes through Cloudflare.
  - Production Strive deepagent resolves `router.chifor.me` to 192.168.0.51 and `/ready` returns 200.
  - A ~150 s non-streaming qwen call from deepagent by name: **HTTP 200 after 161 s** (resolved to 192.168.0.51; 30,000 completion tokens), where through Cloudflare it was 524 at 126 s.
  - Talos host DNS answers from its cache before its static hosts, so the change takes effect once the public record's
    300 s TTL expires.
    - The pod checks at 16:12Z, right after the CP applies (16:11-16:13Z), still saw Cloudflare.
    - The checks above ran at 16:17:52Z, past the TTL, and the deepagent long call ran after that.
- **External clients unchanged:** all 27 public hosts through Cloudflare match the pre-change baseline, after the edge
  change and again after Talos.
- External callers still hit the ~125 s limit on non-streaming calls through Cloudflare. That is the follow-up below.

**Validation: eval run 177869** (platform main, 15:57-16:17Z; LAN-direct runners plus platform #3482)
- **qwen:** 63/63 calls completed, **0 cancelled**. 4 calls ran past 125 s, the longest 246 s; run 177155 had 10
  cancelled at 125.0 s.
- **Judge:** 0 401s (`claude-sub-opus` through the router).
- **Smoke (full set):** **5 failed, 44 passed**; run 177155 had 25 failed. Fixture fixed in platform #3482. The
  remaining 5 are real model routing, not harness drift:
  - `create_app` goes to the forge path;
  - `get_connection` and `get_data_source` are served by the merged `show_*` reads (#696);
  - `move_step` used `update_step` twice;
  - `update_step` stopped after reading.
- **qwen lane:** routing 4/4. Autonomy goal_pass: 2 cases fail (grounded_workflow_summary, grounded_knowledge_answer);
  run 177155 had 4.
- **Full lane:** autonomy goal_pass 4 cases, and 1 workflow-authoring benchmark.
- **Baseline:** this is the first run whose scores mean something. The nightly gate stays soft. Set
  `nightly_scores.json` floors from this run and the next nightlies.

**Also delivered today**
- **Qwen sub-agent recipe on Pi 1.8.0, #2212:**
  - The 32k output cap exists only in the deprecated `@mariozechner` package.
  - `compaction.reserveTokens` is 77824.
  - The key command is checked at runtime and rendered the same way on bash 3.2-5.2.
- **Eval lanes through the router, platform #3472:** the direct summarizer path is fixed.
- **Record correction, #2214:** B7b.
- **QNAP model files:** kept (owner decision).

**Status: CLOSED.** Open follow-ups, none blocking:
- release `.45`/`.46` on 2027-01-07 (reservation);
- dev-worker-4's `include` UNSUPPORTED_PARAMETER rejections;
- the router journaling the upstream 400 body (needs design: router changes must be architected);
- deepagent streaming its LLM calls, for callers that still go through Cloudflare;
- the 5 smoke and the autonomy goal_pass results, as eval/product work;
- the `nightly_scores.json` re-baseline.

<!-- codex-review-status: finalized -->
