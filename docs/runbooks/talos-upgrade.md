# Talos / Kubernetes upgrade runbook

How the cluster went from Talos v1.11.2 / Kubernetes v1.31.4 to **Talos v1.14.2 / Kubernetes v1.33.13**
(2026-10-08/09), and then to **Kubernetes v1.35.9** (2026-10-09), written so the next upgrade is routine.
Plans and review trails: `plans/2026-10-08-talos-upgrade-program-plan.md` (Talos, k8s 1.31 -> 1.33) and
`plans/2026-10-09-k8s-1.35-and-barman-plugin-plan.md` (k8s 1.33 -> 1.35, Cilium 1.19, Kyverno 1.19,
CNPG 1.30, and the Barman plugin migration in [cnpg-barman-plugin.md](cnpg-barman-plugin.md)).
Where the cluster can go next, and what blocks it: issue #1197 ("Kubernetes 1.36/1.37 readiness").

## Rules that protect the cluster (never skip)

- **Every Talos upgrade goes through `scripts/talos-upgrade-node.sh <ip> <vX.Y.Z>`**, never a hand-typed
  image. talosctl's default `--image` drops the node's system extensions. Losing `iscsi-tools` breaks
  every Trident PV, and losing kata/gvisor breaks the env pool. The wrapper:
  - builds `factory.talos.dev/nocloud-installer/<the node's OWN live schematic>:<target>` and checks
    the factory manifest;
  - picks the `_out/talosctl-*.exe` whose `version --client` IS the running version;
  - allows only a patch step or the next minor;
  - for a control plane, requires every other CP to answer and etcd to be 3/3 healthy with the
    target NOT leading, and upgrades through a survivor endpoint.
- **A relay-worker node's OS upgrade stops its KubeVirt VMs.** There is no live migration, so every
  developer VM on `relay-worker-*` stops with the reboot, and its node-affine `local-path` workspace
  waits for the node. Upgrade it when no Relay worker or spike step runs there
  (`docs/runbooks/relay-worker-capacity.md`). A kubelet-only restart (step 6) leaves running VMs alone.
  The wrapper upgrades it with its own LIVE schematic (`talosctl get extensions`), which
  `talos-schematics.yaml` records as `relay_workers` (`8e8827b5…`, gvisor + qemu-guest-agent).
- **An upgrade that moves gVisor bumps the RuntimeClass pin in the same change** (`extensions.talos.dev/gvisor` in the `gvisor` class, `kubernetes/apps/infrastructure/agentforge-runtimeclasses/`; ailab#2700).
  - The pin lifts itself: the moment talos-agent-node-3 reports the pinned build, every Pending `gvisor`
    Pod (the Workbricks Sandboxes queued during the hold among them) schedules at once. So that node's
    upgrade keeps it cordoned until its own gates pass.
  - The relay hold (`relay-gvisor-unpatched-hold`) is lifted only by a reviewed PR, once relay-worker-1
    reports Talos v1.15.0 AND the live node label `extensions.talos.dev/gvisor=20261207.1`, and its gates
    1-6 have passed and were read again on a second path (Headlamp). Gate 7, the runsc smoke, runs after the
    lift (section "relay-worker-1: v1.14.2 to v1.15.0 (gVisor fix)" below).
  - The `relay_worker_talos_version` default is necessary but not sufficient: `test_gvisor_holds.py`
    keeps the hold while it is below v1.15.0 (or undeclared), but a default is declared intent, not node
    state. The lift PR cites the live `extensions.talos.dev/gvisor` label on relay-worker-1.
- **Adjacent minors only**, for Talos and for Kubernetes (`talosctl upgrade-k8s`, one minor per run,
  exactly one `-n <cp>`). Check the support matrix first: Talos 1.14 supports Kubernetes 1.33+.
- **One control plane at a time.** Between CPs: etcd 3/3 (`talosctl etcd status`) and every CNPG
  cluster at `readyInstances == instances`.
- **If the target CP leads etcd**, forfeit first: `talosctl -n <cp> etcd forfeit-leadership`.
- **Never `--force`**, and never restart a survivor while a CP is absent.
- **Take an etcd snapshot** (`talosctl -n <survivor> etcd snapshot _out/etcd-snapshots/<name>.db`)
  before each phase. The last CP of a minor that moves etcd (1.14 -> etcd 3.7) is one-way, so its
  snapshot is the RPO.

## Per-node cycle (what worked)

1. `kubectl cordon <node>`. CNPG 1.24+ **switches a primary off a cordoned node by itself** (event
   `SwitchingOver`) within ~2 s.
2. **Wait until every CNPG cluster is full BEFORE draining.** On 2026-10-09, draining a CP while its
   demoted ex-primary was still rejoining left `strive-pg-11` with an unreadable PGDATA
   (`pg_controldata` exit 1). The fix was `kubectl cnpg destroy strive-pg 11` and a re-clone.
3. **2-instance CNPG clusters with only preferred anti-affinity** (`trueswarm-admin-pg`) can have
   BOTH instances on one CP. CNPG then cannot switch over and the primary PDB blocks the drain:
   delete the replica pod so it reschedules elsewhere, then CNPG switches over.
4. `kubectl drain --ignore-daemonsets --delete-emptydir-data --timeout=10m`. Add `--force` only if
   the owner accepts losing the controller-less airlock sandbox pods in `strive-sandboxes-ailab`.
   They are emptyDir-only and airlock marks them failed rather than recreating them. Talos's own
   drain evicts them anyway.
5. Run the wrapper. A `talosctl upgrade` exit 1 with `grpc: the client connection is closing` was
   **client-side** (cp3, 1.12->1.13): the node still upgraded. Check `talosctl version` /
   `get machinestatus` before any retry.
6. Gates: version, extensions plus the schematic (`get extensions`), Ready, then an **explicit
   `kubectl uncordon`** (Talos <= 1.12 never uncordons a kubectl-cordoned node), etcd 3/3, CNPG full.

Workers have no CNPG instances and can go in parallel. CPs never can.

## Kubernetes minor hop (what worked, 1.33 -> 1.34 -> 1.35)

No drains and no reboots. The control plane and the kubelets are split so that every kubelet can be
gated on application health (`talosctl upgrade-k8s` alone patches all kubelets in one go, with no pause).

1. **Check the matrix first.** Every component must support the target minor:
   - Talos;
   - Cilium (1.18 stops at 1.33; 1.19 covers 1.32-1.35);
   - CNPG (1.27 stops at 1.33);
   - Kyverno;
   - KEDA;
   - QNAP CSI (the chart's `kubeVersion` is `<= 1.35`).

   Upgrade the addons first. Then run `pluto detect-helm` / `detect-api-resources` /
   `detect-files --target-versions k8s=v<target>` against the cluster and all three repos. The
   `apiserver_requested_deprecated_apis` metric only covers the time since the last apiserver restart.
2. **Use a kubectl within one minor of every apiserver** for the whole hop (1.34 for 1.33 -> 1.35).
   Take an etcd snapshot.
3. **Dry-run:** `_out/talosctl-1142.exe -n 192.168.0.41 upgrade-k8s --to <v> --upgrade-kubelet=false --dry-run`.
   Read the manifest diff; for 1.34 and 1.35 it was only CoreDNS gaining an os/arch nodeAffinity.
4. **Control plane:** the same command without `--dry-run`. It rolls apiserver, controller-manager and
   scheduler one CP at a time, then the bootstrap manifests, in about 5-6 min.
   - The VIP `.40` refuses for about 40 s while the VIP holder's apiserver restarts.
   - Every apiserver is at the target before any kubelet changes, so the kubelet is never newer than
     the apiserver.
5. **Trident re-reconciles after every apiserver minor.** The QNAP Trident operator recreates
   trident-controller and all 7 trident-node pods (~3 min after the apiserver roll, in both hops).
   - During startup it logs transient `portal value cannot be empty` / `secret trident-csi not found`
     errors. They are benign.
   - Wait for `TridentOrchestrator` `Installed` **and** 5 quiet minutes in each trident-node log before
     starting the kubelet roll. The roll's pre-gate stops on any trident error in the last 5 min, and
     it did stop once in the 1.35 hop until the window passed.
6. **Kubelets, one node at a time:** agent-node-1/2/3, relay-worker-1, then cp1, cp2, cp3. Each restart
   takes 7-19 s to Ready.
   - **Pre-gate:**
     - all CNPG clusters writable;
     - replicas streaming with lag at most 1 MiB, slots active;
     - node Ready;
     - no trident-node errors in the last 5 min.
   - **Patch:**
     `_out/talosctl-1142.exe -n <ip> -e 192.168.0.41 patch mc --mode=no-reboot --dry-run -p '{"machine":{"kubelet":{"image":"ghcr.io/siderolabs/kubelet:v<target>"}}}'`.
     The dry-run diff must change exactly the kubelet image line; then run it without `--dry-run`.
     - Use a **strategic-merge** patch. Talos refuses JSON6902 patches on multi-document configs, which
       all CPs have.
     - When reading the live config, select the MachineConfig with id `v1alpha1`. The CPs also expose a
       `persistent` one.
   - **Post-gate:**
     - kubeletVersion is the target and the node is Ready;
     - no pod on the node restarted or stuck;
     - no checkpoint or state errors in the kubelet log, ignoring the benign memory-manager
       "state checkpoint" and device-manager "checkpoint is not found" startup lines;
     - the CNPG checks pass again.
   - When cp3 hosted all 5 CNPG primaries, its kubelet restart dipped `readyInstances` for ~15 s while
     readiness re-probed. There were no restarts and writes stayed OK.
   - This in-place restart without a drain was a deliberate choice: the kubelet checkpoint state is
     unused here (no CPU, memory or topology manager policy, no device plugins, no DRA claims). Re-check
     that on all 7 nodes before relying on it.
7. **Post-hop gates:**
   - nodes and the 9 CP static pods at the target;
   - etcd 3/3, and per-CP `/readyz` on each CP's own IP (the VIP masks a dead CP);
   - CNPG health;
   - Flux Ready;
   - the Kyverno allow/deny smoke plus the `trident-attacher-timeout` mutation smoke;
   - `cilium-dbg status` on 7/7;
   - a QNAP PVC smoke (write on cp1, delete the pod, read back on cp2, then confirm the PV and the
     TridentVolume are gone);
   - a kata smoke on agent-node-3 (the kata_gvisor schematic's only node since the env node was retired,
     ADR 0037).

   Then bump tofu `kubernetes_version` (see below).

**Partial failure.** Never retry blindly after a client disconnect.
1. **Stop** further changes at the first:
   - CP component failure;
   - unhealthy etcd member;
   - CNPG write, streaming or slot failure;
   - storage error;
   - 10 min without progress.
2. **Cancel.** Interrupt the `talosctl` client: it drives every step. Record the last component it
   completed, from its output.
3. **Inventory:**
   - static pod images;
   - kubelet versions;
   - `talosctl get machinestatus`.
4. **Resume only when all of these hold:**
   - etcd 3/3;
   - every CP ready on its own IP;
   - all CNPG clusters writable and streaming;
   - storage clean;
   - valid skew.

   Then re-run the **same** `--to`, which skips the components already done, or continue the kubelet
   roll.
5. **Escalate** if the cluster isn't healthy within 30 min.

Talos etcd recovery (`talosctl bootstrap --recover-from=<snapshot>`) is an unrehearsed last resort that
needs a separate owner decision. It restores control-plane metadata only.

## Things that bit us (and the fix)

- **Gitea is a single replica.** Every CP drain moves it, so PR CI checkouts during a drain fail
  with 502. Re-run CI after the drain (an empty commit, or `POST .../actions/runs/<run>/jobs/<job>/rerun`
  for a job whose final status was lost).
- **A platform owner ack is a merge.** The reviewer bots merge an approved, green PR as soon as the
  `approve-pin` lands. Ack only when no node operation is in flight. Hop 1 auto-merged during a cordon
  and stranded a CNPG replica.
- **Flux `GitRepository` with `ref.commit` does a FULL clone.** On the 287 MB QNAP-CSI repo that
  crash-looped source-controller (liveness kill, exit 137) and stalled every Flux source for ~45 min
  (#1170, fixed by #1172). Pin by tag.
- **CP capacity:** the three CPs must hold one CP's drain, so each is 10 vCPU / 32 GiB (#1169).
- **Talos 1.14** adds an etcd listener on **:2383**, a TLS 1.3 minimum, and etcd 3.7. The etcd
  ingress rule (`machine-config/controlplane.yaml.tftpl`) covers 2379-2380 **and 2383**. A
  strategic-merge patch of `NetworkRuleConfig.portSelector.ports` REPLACES the list, so always
  patch both ranges together.
- **env pool kata:** the `kata_debug` verbatim 3.20 `configuration.toml` does not match the newer kata
  extension. `kata_debug` defaults to false. Re-enable only with a config copied from the current
  extension.
- **CNPG operator hops roll every instance, and the in-place-restart clusters cost minutes.** Switchover
  clusters pause writes for seconds. `primaryUpdateMethod: restart` clusters behave differently:
  - Affected clusters: infra-pg (Gitea, Authelia, ...) and trueswarm-admin-pg.
  - Each operator hop costs them **~3.5 min**: CNPG's smart-shutdown timeout (~3 min, new connections
    refused, existing sessions finish), then ~30 s down.
  - Gitea answers 401/500 during it.
  - Measured at every hop on 2026-10-09.
- **CNPG 1.29.1 runs its metrics exporter as `cnpg_metrics_exporter`** (`pg_monitor`), not the superuser
  (CVE-2026-44477).
  - The 1.29.1 hop created the role on 4 of 5 clusters. strive-pg had none: collection errors, and its
    metrics and alerts went blind.
  - The upstream-documented recovery, on the primary: `CREATE ROLE cnpg_metrics_exporter LOGIN NOSUPERUSER
    INHERIT; GRANT pg_monitor TO cnpg_metrics_exporter;`.
  - After every CNPG hop, gate on `cnpg_collector_last_collection_error == 0` for every instance.
  - Custom queries must be readable by `pg_monitor`. infra-pg's Gitea credential views already were.
- **The Flux `platform` GitRepository pulls the GitHub mirror** (`ssh://git@github.com/cchifor/platform`,
  10 min interval), which lags the Gitea merge. After a platform merge, re-annotate
  `reconcile.fluxcd.io/requestedAt` on the GitRepository until its artifact revision moves, and only then
  nudge the Kustomization (`platform-cnpg-operator`, ...). One hop sat on the pre-merge revision for ~5 min.
- **Toggling a label on a platform PR re-triggers `Preview Environment / preview`** and cancels the run in
  flight, which then shows as a failure. Re-run it with `POST .../actions/runs/<run>/jobs/<job>/rerun`,
  which goes to the back of the queue; it cost ~25 min once. To hold a pipelined PR, set
  `no-automerge` **before** its CI starts, not mid-run.
- **CI capacity sets the pace of PR-driven hops.** On 2026-10-09 the `self-hosted-hv` pool sat at 19/19
  busy on 80+ min jobs for hours, and one CNPG hop waited ~80 min for a single queued E2E job. Hops that
  need no CI (`upgrade-k8s`, the kubelet roll, Cilium) can run between PR hops when every component
  supports the target.
- **talosctl clients must follow the Talos minor everywhere**, not just on the workstation. cri-log-relay
  (retired with the test-env pool, ADR 0037) drove 1.14 nodes with talosctl 1.11.6 until its Renovate
  bound was moved (#1182). Any in-cluster talosctl image moves in the same change as a Talos upgrade,
  and so does the `alpine/k8s` kubectl Jobs' window (1.34 for the 1.33 -> 1.35 program).

## Tofu after an upgrade (never apply blindly)

- `talos_version` / `kubernetes_version` = what runs. Bump `talos_version` in **both** modules (infra,
  agent-nodes) in the same change as a Talos upgrade (the relay-worker pool has its own version, next
  bullet), and `kubernetes_version` right after each `upgrade-k8s` hop. `machine.install.image` (the
  reinstall/reset image) is derived from `talos_version` plus each node's schematic (`image.tf` for the
  CPs, `talos-schematics.yaml` for kata/gvisor), so a lagging variable would make a reset install an
  older Talos. A node whose extensions change needs its schematic
  updated in `talos-schematics.yaml` (or `agent-nodes/talos.tf` `install_schematics`) in the same change. `talos_config_contract` stays `v1.11.2` (the
  value in state; it feeds `talos_machine_secrets` and the rendered config). Moving it is its own
  reviewed migration.
- **One exception: the relay-worker pool has its own version**, `relay_worker_talos_version`
  (`agent-nodes/variables.tf`). `relay-workers.tf` builds that pool's `machine.install.image` and its staged
  image name from it, and every other agent-nodes resource keeps `talos_version`.
  - It may run ahead of `talos_version`. It was added to do so: gVisor's fix for the escape chain Xint
    published on 2026-12-08 ships only with Talos v1.15.0 (gVisor 20261207.1), and no v1.14.x gvisor
    extension carries it. So relay-worker-1 moves to v1.15.0 alone (`scripts/talos-upgrade-node.sh`,
    v1.14.2 -> v1.14.9 -> v1.15.0, section "relay-worker-1: v1.14.2 to v1.15.0 (gVisor fix)" below),
    while the CPs and agent-node-1..3 stay on v1.14.2.
  - Like `talos_version`, it records what runs: v1.14.2 today, so an agent-nodes plan with it is a no-op.
    **Bump it only after that node's upgrade has passed its gates**, in the same PR that records the
    upgrade, never ahead of the upgrade. For the v1.15.0 move that PR is the lift PR, after gates 1-6
    (gate 7 runs after the lift; section "relay-worker-1" below). Then apply it with the same plan and
    rendered-config gates as below. Every agent-nodes apply carries it, whatever the apply was run for. Talos applies
    `.machine.install` without a reboot (it is read only at install and upgrade).
  - **They re-converge in the cluster-wide 1.15 move.** There `talos_version` reaches the relay pool's
    version, and from then on the two are bumped together, by the rule above.
- VM disks ignore `disk[0].import_from` (create-only), so a version bump is not a disk diff.
- Before any apply: the plan must show 0 destroy / 0 replace, and the rendered machine config must be
  diffed against live (`talosctl get machineconfig`, the `v1alpha1` document) for **every** node.
- **No node uses `apply_mode = "staged"` since env-node-1 was retired (ADR 0037).** This bullet and the
  next one are kept for the day one does: a staged node takes a tofu apply into its `persistent` config only.
  The active `v1alpha1` keeps the old values until that node's next reboot. That is expected, so don't
  re-apply because of it.
- **But a later no-reboot `talosctl patch` on that node discards the staged change.** It rebuilds
  both config copies from the active one. That happened on 2026-10-09: the kubelet roll's patch at
  17:46Z dropped env-node-1's staged `install.image` from #1184. So after any `talosctl patch` on a
  staged node, re-run its tofu apply. Two conditions:
  - **First land the patched value in the tofu inputs.** The apply stages the *tofu-rendered* config. A
    patch that tofu doesn't know about is missing from the re-staged `persistent` config, and the next
    reboot silently reverts it. Here, the kubelet image came from `kubernetes_version` v1.35.9 (#1196),
    applied in the same run that re-staged the installer.
  - **Diff rendered vs live first.** The only delta against the active `v1alpha1` should be the change
    you mean to stage (plus anything still waiting for a reboot). Then check the `persistent` copy after
    the apply.

## Addons in the same program

- Cilium (hand-installed Helm, values in `kubernetes/infra/bootstrap/cilium-values.yaml`; live 1.19.8,
  Helm rev 5). First run the pre-flight check: `helm template ... --set preflight.enabled=true --set
  agent=false --set operator.enabled=false` with `k8sServiceHost/Port` (KubePrism), wait for 7/7 plus
  "All CCNPs and CNPs valid!", then delete it. One minor per hop: `helm --kube-context admin@ai upgrade cilium cilium/cilium --version <v> -f <values> --set upgradeCompatibility=1.16` (the INITIALLY installed version, not the previous minor; see the header of cilium-values.yaml),
  then the agent/operator rollout, `cilium-dbg status` on every agent, and a DNS + service smoke.
- Kyverno / CNPG: platform PRs (`deploy/components/{kyverno,cnpg-operator}/helmrelease.yaml`), one
  minor per hop, chart-to-app mapping checked with `helm show chart`. Every CNPG hop rolls every
  instance (switchovers). Live: Kyverno v1.19.1 (chart 3.9.1) and CNPG 1.30.1 (chart 0.29.1).
  - **Kyverno hop gates:** an Enforce allow/deny smoke, plus a server-side dry-run of `trident-controller`
    asserting that the `trident-attacher-timeout` mutation still sets `--timeout=600s`.
  - ClusterPolicy/ClusterCleanupPolicy are deprecated in 1.19 and removed in 1.20. Migrate them to CEL
    types before Kyverno 1.20.
- plugin-barman-cloud (CNPG-I Barman Cloud, 0.8.1 / v0.15.1) runs next to the operator in `cnpg-system`
  (platform `deploy/components/cnpg-operator/plugin-barman-cloud.yaml`). See
  [cnpg-barman-plugin.md](cnpg-barman-plugin.md).
- QNAP CSI: the `qnap-csi` GitRepository tag plus `reconcileStrategy: Revision` (the chart version
  string does not change between tags).

## relay-worker-1: v1.14.2 to v1.15.0 (gVisor fix)

Planned, not yet run. relay-worker-1 (192.168.0.52, vmid 4304, on ai-node3) runs Talos v1.14.2 with gVisor
20260831.0. The fix for the escape chain Xint published on 2026-12-08 is gVisor 20261207.1, which the Talos
factory ships only with v1.15.0; its v1.14.9 catalog still has 20260831.0. So the node moves alone, through
`scripts/talos-upgrade-node.sh`, in two hops: v1.14.2 -> v1.14.9 -> v1.15.0. The CPs and agent-node-1..3 stay
on v1.14.2.
- Each hop is a Talos API call that the owner approves, run on a host the owner picks.
- `kubernetes_version` v1.35.9 is in Talos 1.15's support matrix (Kubernetes 1.33-1.38).

**Clients.** The wrapper globs `talosctl-*.exe` in `TALOS_OUT` and runs the client whose `version --client`
is the node's running version: `talosctl-1142.exe` for hop 1, a v1.14.9 client for hop 2.
- Name the new clients `talosctl-1149.exe` and `talosctl-1150.exe`. The v1.15.0 one reads the node after
  hop 2, and a rollback from v1.15.0 runs with it.
- On a Linux host they are the `talosctl-linux-amd64` builds under the same `.exe` names: the glob matches
  only that suffix.
- Re-hash each client against its release's `sha256sum.txt` on the host that runs it.

**Pre-hop gates, before each hop:**
- `kubectl --context admin@ai cordon relay-worker-1` before hop 1. The node stays cordoned until gate 7,
  after the lift (below), so before hop 2 it still reads `SchedulingDisabled`.
- No pod with `runtimeClassName: relay-gvisor` on the node, and no Relay e2e window open: the Lease
  `relay-e2e-window` in namespace `relay` ([relay-e2e-window.md](relay-e2e-window.md)) is absent or past
  its deadline.
- The Relay operator is told over the bus 10 minutes ahead.
- Keep clear of `node-fstrim-relay-worker-1`, which starts at 03:42Z and ends by 03:54Z.
- **Hop 1 goes to v1.14.9.** The wrapper also accepts v1.14.2 -> v1.15.0 in one step (it allows the next
  minor). Do not do that.
- Before hop 1 only: a Proxmox snapshot of vmid 4304 is optional, and the owner's choice. It takes thin
  space in ai-node3's `local-lvm`, on the NVMe that cp3 still needs writable to start. cp3's etcd disk is
  on the QNAP since 2026-11-20, but its cloud-init drive stays on `local-lvm` (ADR 0043).

**Per-hop gates, after each hop, in order.** The node stays cordoned through them, after hop 1 and after
hop 2, until gate 7, after the lift (below). Gates 1-6 need no Pod on the node; only the runsc smoke
(gate 7) runs one. Nothing uncordons the node between the hops.
- **Gate 7 runs once, after hop 2 and after the lift PR.** Nothing runs on gVisor 20260831.0, so after
  hop 1 the gates are 1-6 and 8 (and the hold refuses every `relay-gvisor` Pod then anyway).
- After hop 2, gates 1-6 are also read again on a second path, Headlamp: it runs in the cluster and may
  read Nodes and Pods (`kubernetes/apps/apps/headlamp/rbac.yaml`). It asks the same API server, so it
  confirms the reading and not the server; the node's own answer is gate 1. Re-read there what the Kubernetes API
  shows of them, the node's OS image (Talos v1.15.0), its `extensions.talos.dev/gvisor` label,
  `Ready,SchedulingDisabled`, and the Cilium agent Pod on the node. The lift PR carries both reads.
1. `talosctl -n 192.168.0.52 version`: the server tag is the hop's target.
2. `talosctl -n 192.168.0.52 get extensions`: one schematic, still `8e8827b5…` (a schematic ID does not
   carry the Talos version), with gvisor and qemu-guest-agent. gvisor reads **20261207.1 only after
   hop 2** (and qemu-guest-agent 11.1.4); after hop 1 it is still 20260831.0. The node label agrees:
   `kubectl --context admin@ai get node relay-worker-1 -L extensions.talos.dev/gvisor` (the lift PR cites
   this read, with its time).
3. `kubectl --context admin@ai get node relay-worker-1` reads `Ready,SchedulingDisabled`.
4. `cilium-dbg status` on the node's Cilium agent (a DaemonSet Pod, which tolerates the cordon).
5. `/dev/kvm` is present with `kvm_amd` and `vhost_net` loaded (`talosctl read /proc/modules`), and
   `user.max_user_namespaces` is 11255 (`talosctl read /proc/sys/user/max_user_namespaces`).
   `machine-config/relay-worker.yaml.tftpl` sets both.
6. The gvisor CRI part is in effect: `talosctl -n 192.168.0.52 ls /etc/cri/conf.d` lists the extension's
   `10-gvisor.part`, and the merged config (`talosctl -n 192.168.0.52 read /etc/cri/conf.d/cri.toml`)
   still defines the `runsc` runtime, the `relay-gvisor` handler. After hop 2,
   `talosctl -n 192.168.0.52 logs cri` shows no warning about an ignored configuration key (containerd
   config v4, below).
7. A runsc smoke, below: after hop 2 only, after the lift PR.
8. cp3 runs on the same host: watch its etcd WAL fsync (`etcdHighFsyncDurations`) while the node pulls
   its first images after the hop (v1.15.0 syncs every unpacked layer, below).

**The lift PR, after hop 2's gates 1-6 and before gate 7.** A reviewed PR deletes
`relay-gvisor-hold.yaml` and its `kustomization.yaml` entry (ailab#2700) once all of these hold:
- relay-worker-1 reports Talos v1.15.0 (gate 1);
- the live node label reads `extensions.talos.dev/gvisor=20261207.1` (gate 2's `kubectl ... -L` read);
- gates 1-6 have passed and were read again on a second path (Headlamp, above).

The PR cites the label read with its time, and sets `relay_worker_talos_version = "v1.15.0"`
(`agent-nodes/variables.tf`; `test_gvisor_holds.py` keeps the hold while that default is below v1.15.0 or
the variable is undeclared). The default is necessary but not sufficient: it is declared intent, not node
state, so the reviewer checks the cited live label. After the merge, Flux prunes the policy:
`kubectl --context admin@ai get validatingadmissionpolicy relay-gvisor-unpatched-hold` reads NotFound
before gate 7 starts. No other path runs a `relay-gvisor` Pod while the hold is live: the hold's
kube-system/flux-system exemption is blast-radius protection for Cilium and Flux, never the gate 7 path.

**The runsc smoke (gate 7), after the lift:**
- **Preferred, when a Relay session is available: Relay's re-qualification**: an environment Run check
  created after the lift, the guard acceptance, and one real turn
  ([relay-kubernetes-environment.md](relay-kubernetes-environment.md)). Relay's `relay-canary-*` and
  `relay-probe-*` Pods carry only the RuntimeClass's tolerations (admission pins their shape), so they
  cannot land on a cordoned node: the uncordon is the step just before it.
- **Otherwise: a plain test Pod.** It also tolerates the cordon's `node.kubernetes.io/unschedulable`
  taint, so the node stays cordoned while it runs:

  ```yaml
  apiVersion: v1
  kind: Pod
  metadata:
    name: runsc-smoke
    namespace: default
  spec:
    runtimeClassName: relay-gvisor
    restartPolicy: Never
    nodeSelector:
      kubernetes.io/hostname: relay-worker-1
    tolerations:
      - {key: dedicated, operator: Equal, value: relay-worker, effect: NoSchedule}
      - {key: node.kubernetes.io/unschedulable, operator: Exists, effect: NoSchedule}
    containers:
      - name: smoke
        image: registry.chifor.me/library/python:3.12-alpine
        command: ["sh", "-c", "uname -a; dmesg | head -n 5"]
  ```

  - The image is already in registry.chifor.me (the trueswarm bootstrap Jobs pull it), and its busybox
    has `uname` and `dmesg`.
  - Pass: the Pod goes `Running` -> `Succeeded`
    (`kubectl --context admin@ai -n default wait --for=jsonpath='{.status.phase}'=Succeeded pod/runsc-smoke --timeout=180s`).
    Its log shows the gVisor dmesg banner, `Starting gVisor...`, and gVisor's own kernel release,
    `4.4.0`, not the host's 7.3.10.
  - A Pod stuck in `ContainerCreating` with a sandbox error is a runsc failure: stop, and follow the gate 7
    failure path below.
  - Delete it afterwards: `kubectl --context admin@ai -n default delete pod runsc-smoke`.

**A gate 7 failure: the hold comes back BEFORE the rollback.** The cordon alone protects nothing here:
- the hold is CREATE-only, so a `relay-gvisor` Pod admitted while it was lifted stays admitted;
- a Pod bound to the node restarts after the rollback's reboot, on whatever gVisor the node then runs;
- a Pod that tolerates `node.kubernetes.io/unschedulable` (the plain smoke Pod above does) still lands on a
  cordoned node.

So, in this order:
1. **Cordon relay-worker-1 again at once, and STAY on v1.15.0.** It runs the fixed gVisor 20261207.1, so it
   is safe cordoned: there is no reason to roll back early.
2. **Restore the hold first.** Merge the revert of the lift PR through the bots. That revert PR also sets
   `relay_worker_talos_version` to v1.14.9, what the node runs after step 4: the drop lands in the revert
   itself, not in a later PR (a plain revert would give v1.14.2, which the node no longer runs), and no
   tofu apply runs between that merge and the rollback. Once Flux applies it, confirm that the policy and
   its binding exist
   (`kubectl --context admin@ai get validatingadmissionpolicy,validatingadmissionpolicybinding relay-gvisor-unpatched-hold`
   lists both), and that a server-side dry-run create of the `runsc-smoke` Pod above, in `default`, is
   DENIED with the ailab#2700 message (`kubectl --context admin@ai create --dry-run=server -f runsc-smoke.yaml`).
3. **Then delete every Pod with `runtimeClassName: relay-gvisor`, in ALL namespaces, Pending included.**
   With the hold back, their controllers can no longer recreate them. List them with
   `kubectl --context admin@ai get pods -A -o jsonpath='{range .items[?(@.spec.runtimeClassName=="relay-gvisor")]}{.metadata.namespace}{" "}{.metadata.name}{" "}{.status.phase}{"\n"}{end}'`,
   delete each, and re-read until the list is empty.
4. **Only then roll back:** `talosctl -n 192.168.0.52 rollback` (below), to v1.14.9 and its unpatched gVisor
   20260831.0, now held. Before any later uncordon, run step 3's read again: no `relay-gvisor` Pod exists.

The `gvisor` pin needs no change: it names only the fixed build.

**The uncordon comes after the lift**, and only then: `kubectl --context admin@ai uncordon relay-worker-1`.
With the plain Pod it follows gate 7's pass; with Relay's re-qualification it is the step just before it.

**Stop, and roll back, on any of:**
- Cilium not Ready on kernel 7.3 (v1.15.0 ships Linux 7.3.10; v1.14.9 keeps 6.18.70);
- runsc or KVM failing;
- etcd fsync alerts.

Before the lift the hold is still in place, so the rollback can follow at once. After the lift, any rollback
from v1.15.0 takes the gate 7 failure path above: the hold back, every `relay-gvisor` Pod gone, then the
rollback.

**Rollback is a raw `talosctl -n 192.168.0.52 rollback`**, with the client of the version the node runs,
because the wrapper refuses downgrades. Talos reboots into the other A/B slot, the version before the
last upgrade. **After hop 2 that is v1.14.9**, still the unpatched gVisor 20260831.0, NOT v1.14.2. The
reboot stops the node's KubeVirt VMs again (the rules at the top).

**Never set `machine.features.trustdCheckExtKeyUsage` until every CP runs 1.15.** With it, a worker accepts
only trustd certificates that carry the trustd-specific extended key usage, and it fails to refresh its
Talos API certificate while trustd runs an older Talos. The rendered config keeps contract v1.11.2, so
nothing sets it by default. Leave `SecurityProfileConfig` `selinuxCategories` unset too: with it, the CRI
passes SELinux labels to every runtime, and gVisor pods fail to start (Talos 1.15 release notes).

**Two more v1.15.0 changes to expect (release notes):**
- containerd config `version = 4` (was 3): extension parts such as `10-gvisor.part` are read as version 4,
  and a key that moved in v4 is ignored with only a warning in the `cri` log, hence gate 6.
- containerd `syncfs`es every unpacked image layer before committing it, which flushes all of `EPHEMERAL`'s
  dirty data: pulls after hop 2 are slower and add I/O on the NVMe cp3 shares, hence gate 8.

**The upgrade is recorded in two PRs.** The lift PR (above, after gates 1-6) carries
`relay_worker_talos_version = "v1.15.0"` (`agent-nodes/variables.tf`). The image's sha256 values and the
tofu plan and apply below belong to the lift PR too: they are recorded on it after its merge, once the
image is staged from a sound host. After gate 7 passes, one follow-up PR moves the docs pins, and nothing
else: the `talos-schematics.yaml` comment, [relay-worker-capacity.md](relay-worker-capacity.md),
`docs/relay-workers/runtime-pins.json`, `docs/relay-workers/ailab-binding.example.json`, and the
`CLAUDE.md` talosctl line and inventory row.

**Staging the v1.15.0 relay-workers image is NOT a lift precondition.** The lift PR bumps the variable in
code only. The bump also moves `local.relay_worker_image`, the file that a new relay worker or a re-create
of vmid 4304 imports, to
`talos-v1.15.0-relay-workers-8e8827b5b91420728f8415f3dc200fbf23b425ec07bf27cdc92a676367ee9edf.raw`.
Staging that file and the tofu apply happen later, from a host with sound memory (tofu applies are barred
from this workstation). **Do not reset or reinstall relay-worker-1 until that apply has run.**
- Stage it in ai-node3's `local:import` (`/var/lib/vz/import/`) by the image-staging procedure in
  [relay-worker-capacity.md](relay-worker-capacity.md), with the v1.15.0 source
  `https://factory.talos.dev/image/8e8827b5b91420728f8415f3dc200fbf23b425ec07bf27cdc92a676367ee9edf/v1.15.0/nocloud-amd64.raw.xz`:
  download to a unique temporary name on ai-node3, check the download's sha256 against the factory
  artifact, decompress, then rename atomically onto the destination. Never overwrite an existing
  destination without comparing digests. Record both sha256 values on the lift PR (a comment: staging
  follows its merge).
- Not from this workstation, whose RAM is suspected of flipping bit 44: from a host with sound memory,
  or by IaC applied from one. The download, the digest check and the decompression run on ai-node3 itself.
- **A re-create waits for the staged file.** `ignore_changes` on `disk[0].import_from` hides the new name
  from the plan, so no plan shows that the file is missing. Do not re-create vmid 4304 or add a relay
  worker until the file is staged and its sha256 checked on ai-node3.

The tofu apply of the lift PR waits for a host with sound memory: the plan, the rendered-vs-live diff for
every node, then the apply ("Tofu after an upgrade" above). Its plan shows one in-place change, to
`talos_machine_configuration_apply.relay_worker["relay-worker-1"]` (the installer image), plus one output
change: `relay_worker_vms.staged_image` moves to the v1.15.0 file name. Anything more is a stop.

**talos-agent-node-3 needs the same move before any ADR 0050 Sandbox.** The `gvisor` RuntimeClass places
those Sandboxes on `ailab.io/runtime-gvisor` agent nodes, and talos-agent-node-3, the `kata_gvisor`
schematic's only node, runs the same unpatched gvisor 20260831.0. Its move is a plan of its own:
- its kata-containers changes major already at v1.14.9 (factory catalog: 3.32.0 at v1.14.2, 4.3.1 at
  v1.14.9, 4.4.0 at v1.15.0);
- `talos_version`, which builds its installer image, is shared with agent-node-1/2;
- the `gvisor` RuntimeClass pin lifts itself when the node reports the fixed build: every Pending `gvisor`
  Pod, the Workbricks Sandboxes queued during the hold among them, schedules at once. So the node stays
  cordoned from before its upgrade until its own gates pass (those Pods carry only `dedicated=agent`).
