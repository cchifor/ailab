# ADR 0044: Retire the on-prem LLM appliance (`qwen3.8-27b-ailab`, the ai-lxc LXCs)

**Status:** ACCEPTED (2026-12-07), owner-directed: *"Decommission the ailab qwen, we will keep only the cloud ones."*
The owner then skipped the planned 7-day soak. The LXCs are destroyed on 2026-12-08 with `tofu destroy` of
`kubernetes/infra/ai-lxc`, and this ADR lands after that. Plan and review trail:
`plans/2026-12-07-qwen-cloud-only-plan.md` (Part A).

**Status note, 2026-12-27:** the owner ended the address part of the rollback window early. `.45` and `.46`
went to the dev-worker VMs `dev-worker-7` / `dev-worker-8`, renamed `dev-worker-5` / `dev-worker-6` on 2026-12-28 (`docs/network-plan.md`), so a rebuild under
"Rollback" below needs two other addresses, and step 4's router accounts would point at them. The model
files on the QNAP are not part of this note.

**Supersedes:** the serving parts of ADR 0008 (the llama.cpp/Vulkan LXC per node, `kubernetes/infra/ai-lxc/`, the
models on NFS). ADR 0008's measurements stay as the historical record.

**Related:** ADR 0015 (the 256K qwen3.6 tuning, historical), ADR 0039 (dsh takes its models from llm-router), ADR 0041
(the precedent for a verified, stepwise retirement).

## Context

`qwen3.8-27b-ailab` was llama.cpp/Vulkan on the Strix Halo iGPU (gfx1151), served by `llama-swap-qwen38.service` on
`:8082` in two privileged LXCs:
- ctid 5002 `ai-llm-2`, `192.168.0.45`, on ai-node2;
- ctid 5003 `ai-llm-3`, `192.168.0.46`, on ai-node3.

The same model, `qwen3.8-27b`, runs on the cloudlab hosts (`192.168.0.26/.27/.28`, vLLM and llama-swap).

**The RCA (2026-12-07).** The failures the owner saw ("starts a task, outputs nothing for a long time, ends in an
error or a timeout") came from one session on 2026-12-05, 09:19-12:01Z. Two opencode qwen subagents ran on the ailab
backend. There were four attempts over about 2.5 h, and none wrote a file.
- **Throughput:** `.45` measured **107 tok/s prefill and 8.2 tok/s decode** per stream. The cloud route at the same
  time completed 42 of 42 requests, p50 4.9 s.
- **Listing:** `/v1/models` showed only the `-ailab` alias and hid the cloud alias, so clients picked the slow one.
- **Silence:** the `.45` account had no `forwardReasoning`, so a client got zero bytes for up to 820 s while qwen
  thought.
- **Client limits** (output cap below the thinking budget, a 65,536-token slot) turned the slowness into empty turns.

**Usage:** LiteLLM sent no traffic to either LXC since 2026-11-01. It only polled `/v1/models`. Since 11-01 `.45` got
76 POSTs and `.46` got 2, all from the router's nodes or from this workstation's own tests. The LiteLLM main
gateway's only fallback was `qwen3.8-27b-vllm-cloud -> qwen3.8-27b-ailab`, and it was never exercised.

## Decision

Retire the on-prem LLM appliance entirely; keep only the cloud qwen.
1. Consumers first (PR #2196): LiteLLM, Open WebUI, dsh and the LiteLLM virtual keys stop naming `-ailab`.
2. The router's two account objects were removed with one `PUT /admin/v1/config`, after the router-ab gate.
3. The `llm-qwen38` Services and the `ai-llm` monitoring were removed (PR #2198).
4. The two LXCs were stopped, their in-container state preserved, then destroyed with `tofu destroy` of
   `kubernetes/infra/ai-lxc` from the main checkout (2026-12-08).
5. This change removes the module, `scripts/lxc-exec.py` (the LXC provisioner), `scripts/fetch-models.sh` and
   `scripts/bench-llm.py`, and the docs that described the
   appliance as live. `bench/README.md` and `bench/results/` stay as history.
   The router's port-8082 discovery and egress entries go in a separate change, merged in a quiet window because
   editing `ROUTER_PLUGIN_CONFIG` restarts the router; they have no effect once the accounts are gone.
6. `pve_lxc_fstrim_enabled` is `false` on ai-node2 (no containers left). ai-node3 keeps it: the registry CT 5005
   shares that sweep.

No ai-node was rebooted, drained or reconfigured. Host-level leftovers stay as they are: the iGPU kernel parameters
and the models NFS path.

## Consequences

- **No qwen while the cloud hosts are powered off** (about 20:00-06:00Z). Requests for `qwen3.8-27b` get
  `CAPACITY_UNAVAILABLE` at night. The owner accepted this explicitly.
- **The LiteLLM main gateway has no fallback** for qwen. Open WebUI and dsh users get no qwen at night.
- **`litellm-local` keeps only its diagnostic cloud route.** Whether to retire `litellm-local` is a separate decision.
- **No qwen text model is listed by the router's `/v1/models`**: the cloud alias is a configured route and only
  appears at `/v1/routes`. This is by design (llm-router `modules/routing/index.ts`), not a regression.
- **Freed capacity, not yet reallocated:** on each of ai-node2 and ai-node3, a lazy 22.5 GiB GTT load, a 160 GiB
  `local-lvm` volume and the LXC baseline. Reallocating it needs its own decision.
- **The amdgpu page-table wedge risk is gone** (the `AILlmGpuPageTableExhausted` class of failure).
- **`.45` and `.46` were released and reserved in `docs/network-plan.md` until 2027-01-07**, to return to the pool
  then. The owner ended that reservation early on 2026-12-27, and they went to `dev-worker-7` / `dev-worker-8`, renamed `dev-worker-5` / `dev-worker-6` on 2026-12-28 (status
  note above).
- **Platform evals** can use Claude Opus as their LLM judge: on 2026-12-07 the eval router key `key_1cb2bb744e27`
  (strive-platform-eval) gained the route `claude-sub-opus` (edited in place, token and expiry unchanged). See
  `docs/runbooks/llm-router.md`.

## Rollback

There is no in-place rollback after the destroy. The appliance is rebuilt from git history:
1. Check out the last commit that still holds `kubernetes/infra/ai-lxc/` and `scripts/lxc-exec.py` (the parent of the
   removal commit; `git log --diff-filter=D -- kubernetes/infra/ai-lxc`, or `9cf0d4686` on main).
2. `tofu apply` the module from that checkout, with a `terraform.tfvars` from `terraform.tfvars.example` (the root@pam
   password comes from `.env`, see `docs/runbooks/openbao-estate-credentials.md`).
3. Provision **base first, then the instance**: run `provision.sh` once for the base (packages, the `llama` user,
   `llama-server.service`), then **`systemctl disable --now llama-server`**, then run it with `INSTANCE=qwen38`.
   - `INSTANCE=qwen38` alone skips the base packages and the service user on a fresh CT.
   - The base run enables and starts a resident `llama-server.service` with its defaults (:8080, ctx 32768,
     parallel 4). The retired layout had it DISABLED (`ai-llm-2.txt`, `ai-llm-3.txt` in the evidence). Left running,
     it would hold a second ~22 GiB mapping beside the lazy instance: the page-table wedge this ADR retires.
   - Compare the result with the evidence files before re-adding consumers. The rebuild time is unverified.
4. Re-add the router accounts for `http://192.168.0.45:8082` and `http://192.168.0.46:8082` (`PUT /admin/v1/config`
   with `If-Match`), re-add the router port-8082 egress and discovery entries, then restore the LiteLLM, dsh and
   Open WebUI entries from git history, and run the router-ab gate.

Inputs that make this possible:
- The model files stay on the QNAP at `/models/qwen3.8-27b/` **through 2027-01-07**; the owner then decides.
- The in-CT configuration (`/etc/llama-swap-qwen38/config.yaml`, the units and timers `provision.sh` installed,
  `pct config 5002/5003`) and the GGUF/mmproj fingerprints are kept under
  `docs/runbooks/evidence/ai-lxc-retirement-2026-12/`.
- The module's `terraform.tfstate` copy is kept OUTSIDE git, in the main checkout:
  `kubernetes/infra/_out/retired/ai-lxc-terraform.tfstate-20261208` (gitignored `_out/`).
