### A

1. **Important — A1; Codex 4 / Fable 5: checksum correction is still wrong.** The [checker](scripts/check-inline-hashes.py:212) prints the existing annotation as `expected`, the computed hash as `actual`, and truncates both to eight characters. A1 therefore cannot obtain the required new 12-character checksum from DRIFT output. **Fix:** compute the full checksum using the checker’s derivation, or change its output to expose the full computed value.

2. **Important — A4; Codex 3 / Fable 8: the soak settings are not wired.** The [node schema](kubernetes/infra/ai-lxc/variables.tf:123) has neither proposed field; the [resource](kubernetes/infra/ai-lxc/main.tf:28) hardcodes `start_on_boot = true` and never reads `started`. Adding fields only to node entries will not stop the containers. **Fix:** set both attributes on the resource, or extend the schema and wire both through `each.value`; require an in-place stop/onboot-change plan before applying.

3. **Important — B5; Codex 7 / Fable 9: cloud1 remains exposed to production traffic.** Disabling its qwen text deployment leaves the main gateway’s [direct image routes](kubernetes/apps/apps/ai/litellm.yaml:460) pointing at the same llama-swap instance. Images can arrive during testing and evict qwen; vLLM `Running: 0` does not establish that image traffic is drained. **Fix:** block new image admissions through every serving path, drain queued/running image requests, and restore those paths after testing.

4. **Important — V4/B6/B7(a); Codex 11: cancellation and durable evidence remain incomplete.** V4 establishes one cloud1 cancellation, but no validation covers the other backend paths or the new duration deadline. B6 also relies on cloud1’s volatile log buffer “until B7(a) exists,” although B7(a) does not establish retained per-position MTP evidence. **Fix:** verify running-request/KV release after timeout on each backend path and retain generation/MTP logs or explicitly validate equivalent metric coverage.

### B

1. **Important, dropped — A0/A1; Codex 5.** Given the recorded single-user cloud default, execution-time recheck, and explicit picker repair if it changed, an automatic migration is unnecessary. **Fix:** none beyond retaining those checks.

2. **Nit, dropped — Part B/B5; Codex 14.** The [reviewer repository list](ansible/roles/pr_reviewer/defaults/main.yml:31) excludes cloudlab. The revised repository-specific merge rules resolve the concern. **Fix:** none.

### C

1. **Important — A4 rollback: boot behaviour is not restored.** The new soak disables both `started` and `start_on_boot`, but rollback restores only `started`. The recovered containers would remain stopped after the next host reboot, including under the NFS autostart helper. **Fix:** restore both attributes to their recorded original values and verify running state plus `onboot`.

VERDICT: NOT CONVERGED