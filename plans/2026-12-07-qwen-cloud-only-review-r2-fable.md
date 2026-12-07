# Fable review, round 2: qwen-cloud-only plan (on `d491c5980`)

The dispositions are in the plan's "Review record". The verdict was NOT CONVERGED, on omissions only. Both pushbacks
were dropped.

## A. Accepted round-1 findings not actually resolved

1. **important — B6(1)/V15.**
   - **Problem:**
     - `maxDurationMs: 900000` contradicts owner decision D1 (`docs/runbooks/llm-router.md:3125-3130`, `:3520`:
       no wall-clock cap on `qwen3.8-27b`).
     - V15 is overstated: a streaming runaway already ends at the adapter's 16 MiB / 200,000-event limits (about 70k
       tokens, roughly 12 min).
     - A whole-request cap must cover queue wait plus the longest completion.
   - **Fix:** correct V15. Then drop B6(1), or make it an explicit owner decision superseding D1, sized and with retry
     behaviour measured.
2. **important — A4.**
   - **Problem:**
     - `ai_llm_nodes` is `map(object({node_name, vm_id, ip, hostname}))` (`variables.tf:123-129`).
     - `start_on_boot = true` is hard-coded (`main.tf:28`), and there is no `started` argument.
     - A node entry cannot carry those settings.
   - **Fix:** a reviewed module change wired into the resource, and a plan that shows an in-place update (not a
     replace). Confirm that bpg stops a container through `started`.
3. **important — the A2/A4 rollbacks.**
   - **Problem:** after A3 removes the 8082 egress and the Services, re-adding the accounts or restarting the CTs
     cannot restore service.
   - **Fix:** one ordered soak rollback (CTs → revert PR 2 → accounts → revert PR 1 → seed), or keep the egress until
     A6.

## B. Pushbacks

1. **Codex 5 — dropped.** The live default is cloud, there is one user, A0 re-checks it, and the worst case is one
   picker click.
2. **Codex 14 — dropped.** cloudlab is outside the reviewer bots' scope, and the plan cites the precedents.

## C. New defects introduced by the revision

1. **important — A5 "Preserve first".** The in-CT files (the llama-swap config, the units) and `pct config` cannot be
   collected once A4 has stopped the CTs. **Fix:** move that collection before the A4 stop, or use `pct mount`.
2. **important — the route-change gate placement.**
   - **Problem:** `llm-router.md:3827` requires the router-ab gate before and after any router config change touching
     a route or an account. The plan ran it in A1, which makes no router change, and not in A2, B5 step 1 or B6(1).
   - **Fix:** move it to A2, and add it to each Part B router `PUT`.

VERDICT: NOT CONVERGED
