# ai-lxc retirement evidence (2026-12-08)

Rollback inputs for ADR 0044, the retirement of `qwen3.8-27b-ailab` and the `kubernetes/infra/ai-lxc` module. Plan:
`plans/2026-12-07-qwen-cloud-only-plan.md`, steps A4/A5. Collected 2026-12-08 ~07:30Z, read-only, before the destroy.
There are no secrets in these files; they were grepped for password, api_key, token and secret, and none matched.

- `ai-llm-2.txt` and `ai-llm-3.txt` hold, for CT 5002 on ai-node2 and CT 5003 on ai-node3:
  - `pct config` (cores, memory, the `/dev/dri` and `/dev/kfd` passthrough, `mp0` = `/mnt/pve/qnap-nfs/models`, `mp1` =
    the 160 GiB `local-lvm` volume, net0 and its MAC);
  - the installed units (`llama-swap-qwen38`, `amdgpu-metrics`, `llamacpp-metrics`, node_exporter);
  - `/etc/llama-swap-qwen38/config.yaml`, the exact `llama-server` flags;
  - the model listings. `/models-local` was EMPTY on both: no unique data was on the volumes the destroy removes.
- `model-fingerprints.txt` records the size, mtime and the sha256 of the first and of the last 64 MiB of
  `Qwen3.8-27B-UD-Q4_K_XL.gguf` and `mmproj-F16.gguf` under the QNAP `/models/qwen3.8-27b/`. Those copies are kept
  through 2027-01-07.
  - **Deviation from the plan, on purpose:** a full sha256 would stream about 17 GB from the QNAP that also holds the
    Talos control-plane disks (ADR 0043), which is a latency risk for etcd. The partial fingerprint detects a replaced
    or truncated file during the rollback window.
- The module's `terraform.tfstate` (serial 7: `proxmox_virtual_environment_container.ai_llm["ai-llm-2"]`,
  `["ai-llm-3"]` and `proxmox_virtual_environment_download_file.debian_tmpl`) is copied OUTSIDE git, to the main
  checkout's gitignored `kubernetes/infra/_out/retired/ai-lxc-terraform.tfstate-20261208`. No secret-like fields were
  in it, but state files stay out of git by convention.

**Rebuild order** (ADR 0044, "Rollback"):
1. `tofu apply` the module from git history.
2. `provision.sh` with the base settings, then again with `INSTANCE=qwen38`. `INSTANCE=qwen38` alone skips the base
   packages and the `llama` user on a fresh CT.
3. Restore the router accounts, the LiteLLM, dsh and Open WebUI entries, and the router's 8082 egress and discovery.
4. Run the router-ab gate.

**The destroy (2026-12-08 ~07:45Z).**
- Run from the main checkout, after `tofu init -upgrade` (bpg/proxmox 0.125.1). A saved `plan -destroy` showed exactly
  3 resources: `ai_llm["ai-llm-2"]`, `ai_llm["ai-llm-3"]` and `debian_tmpl`. That plan was applied: 3 destroyed, and
  `tofu state list` is now empty.
- Checked on the hosts:
  - ai-node2 runs no containers.
  - ai-node3 runs only the registry CT 5005.
  - `pvesm list local-lvm` shows no `vm-500[23]` volume.
  - registry-lxc's own template (`registry-debian-13-…`) is still present.
- MemAvailable (Prometheus): ai-node2 was 26.9 GiB at 06:15Z and 25.3 GiB at 07:45Z; ai-node3 was 30.8 and then
  33.7 GiB. The model was lazy and not resident, so the destroy freed only the LXC baselines and the two 160 GiB
  volumes. Normal workload movement explains node2's drop.
- No ai-node was rebooted, drained or reconfigured.
