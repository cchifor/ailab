# Fable review, round 1: qwen-cloud-only plan (reviewed the working tree from `3a75e1c1e`)

The reviewer's findings, verbatim in substance and ordered by importance. The dispositions are in the plan's
"Review record".

1. **important — B6/V10/V4.**
   - **Problem:**
     - V10's "not recurring" verdict cannot see V4. The degeneracy inspector sees only streamed text, while V4
       streamed nothing.
     - MTP acceptance frozen at `1.000,0,0,0` is a repetition signature, so V4 may be the same degeneration, hidden.
     - The idle timer bounds only silent runaways. The routes have no `maxDurationMs` (`llm-router.md:555-560`), so a
       runaway that streams reasoning is bounded only by the window.
     - "Never enable vLLM keep-alives" is a fragile cross-repo constraint.
   - **Fix:**
     - raise the root cause to P1 and capture one runaway's tokens;
     - reopen V10;
     - make the router idle timer count data events only, as Codex's timer does (`llm-router.md:562-567`);
     - add a per-route output or duration cap;
     - state whether the router aborts upstream on TIMEOUT, and whether the eval retries.
2. **important — B7(b)/V3.**
   - **Problem:**
     - The zero-code hypothesis was not tested: a 400 in under 1.5 s with nothing logged fits
       `prompt + max_tokens > max_model_len`.
     - Free-text upstream errors cannot be redacted reliably.
   - **Fix:**
     - correlate the inputs and replay one by day;
     - classify into a closed enum plus numbers, and never journal the message;
     - say whether the journal stores prompt bodies.
3. **important — B2.**
   - **Problem:**
     - opencode clamps output to 32,000, which is below the 43,965 turn.
     - context 262144 with output 65536 risks the 262k boundary.
     - "2 agents per backend" is not client-enforceable.
     - Fixed hours drift.
     - A skill in `~/.claude/skills` breaks IaC.
   - **Fix:**
     - read the `max_tokens` actually sent;
     - leave a margin (about 245k, or the 49,152 reserve);
     - probe availability;
     - keep the skill in the repo with an installer;
     - consider porting `local-agent` instead;
     - two runs is weak acceptance.
4. **important — A2.**
   - **Problem:** `dev-workers-diag` is a live key (`openbao-dev-workers.md:150-155`). `litellm_diag_models` names
     both models.
   - **Fix:** make the SOPS edit and the seed-Job re-run explicit, with a read-back. The "never applied" note
     predates the key.
5. **important — A2.**
   - **Problem:** `af-gen-litellm` does not regenerate `litellm-local.yaml:201`'s checksum (`justfile:249-258`;
     `check-inline-hashes.py:8-13`).
   - **Fix:** say so, and use the DRIFT output. Also rewrite the "local-only" comments and docstrings
     (`check-vkey-models.py:22,67`, `gen-litellm-consumers.py:63,236`, `check-litellm-mirrored-routes.py:25`).
6. **important — the A0-A2 order.**
   - **Problem:**
     - Removing the router accounts before the consumers contradicts "consumers → router".
     - dsh reconciles providers only at pod boot.
     - Discovery `servers` would re-propose `.45/.46`.
     - Removing the 8082 egress first would cut live accounts.
   - **Fix:** consumers, then the router, then discovery and egress. Check dsh and Open WebUI defaults in A0.
7. **important — A0.**
   - **Problem:** LAN client `.86` is unidentified. It bypasses the router.
   - **Fix:** identify and repoint it, and verify through the llama-swap logs during a soak.
8. **important — A4.**
   - **Problem:**
     - Rollback needs more than "nothing unique".
     - State and tfvars exist only in the main checkout.
     - The two-step tofu sequence is redundant.
   - **Fix:**
     - stop both CTs with onboot off for about a week;
     - checksum the QNAP GGUF and mmproj, and archive the llama-swap config;
     - run from the main checkout with one reviewed `tofu destroy`.
9. **important — B5.**
   - **Problem:**
     - The batched-token budget does not size the KV pool.
     - 2048 may be derived from the spec-decode settings, so the flag may not bind.
     - Decode tested without a concurrent prefill misses the trade-off.
     - A daytime restart drops requests.
   - **Fix:**
     - confirm the effective value in the boot log;
     - withdraw cloud1 from the route;
     - gate on peak GPU memory, ITL during a 100k prefill, and MTP acceptance;
     - run 15 min at 4096 first.
10. **important — Verification/B4.**
    - **Problem:** the "<1 % after B1-B4" target is not derivable. The cancels look like total deadlines, because the
      router sends keepalives every 15 s (`llm-router.md:572`).
    - **Fix:** finish the platform investigation, and set per-cause targets.
11. **important — B1.**
    - **Problem:** after Part A the mis-pick hazard is gone.
    - **Fix:**
      - re-rank it P1/P2;
      - filter the listing by the key's allowed routes;
      - test the clients that decode `/v1/models` (Codex `tasks/codex.yml:207`, dsh, Open WebUI).
12. **nit — B3.**
    - **Problem:** Codex already compacts at 90 % (`defaults/main.yml:194-196`, `dev-workers.md:474-476`). 196,608 is
      reasonable.
    - **Fix:**
      - rewrite the rationale;
      - fix "cloud2 and cloud3" (`defaults/main.yml:184,194`, `codex.yml:374,399`, `local-model-agent-skill.md:16`);
      - test with a temporary low limit first.
13. **nit — A3/A5 inventory.**
    - The justfile has no ai-lxc recipes.
    - The router discovery entries are at `router.yaml:282-283`, egress at `:439`, the comment at `:255`.
    - The thin-pool rule joins on `device`.
    - Turn off ai-node2's fstrim.
    - Missed references:
      - `bench/`, `inventory/hosts.yml`;
      - the gatus and ci-runners-node comments;
      - `gen-reporting-dashboard.py:561`;
      - the registry-lxc comments;
      - ADR 0015 and 0039;
      - the `llm-router`, `registry-cache`, `openbao-estate-credentials` and `relay-worker-kubevirt-feasibility`
        runbooks;
      - three test fixtures.
    - `.44` was reassigned, not freed. The host-level leftovers are unmentioned.
14. **nit — B7(a)/B8.**
    - The `cloud-llama-swap` job and the `cloud-.+` night mute exist.
    - cloud3 preloads, so only cloud1 needs the swap gate. Prefer proving that the passthrough does not trigger a
      load.
    - B8 should be docs-only.

**Missing:**
- the owner's OK for the cloud1 restart and the A4 timing;
- the freed RAM and the QNAP `/models` data;
- a notice to Open WebUI and dsh users;
- a rollback for the SOPS and vkey changes.
