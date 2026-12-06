# Runbook — Relay environment `ailab-k8s-1` (cluster render + Flux)

## 1. Purpose and scope

`ailab-k8s-1` is Relay's first production Kubernetes environment: a four-worker-slot agent
environment (plus canary slot s00) in the ailab cluster, installed GitOps-style —
`relay-connector cluster render` writes deterministic manifests that Flux reconciles, rather
than an imperative `cluster install` (operator decision, 2026-12-04).
All object names derive from the installation identity, not the environment name:
`P = relay-<inst8>`, `C = P-control`, `S = P-s00…P-s04`, where `<inst8>` is the 8-hex-character
form of the installation ID (relay server/workers/clusters/routes.ts:82).
The rendered Kustomization lives under `kubernetes/apps/clusters/ai/`
(operator decision, 2026-12-04). This runbook covers this environment only.

## 2. Ownership

Three ownership sets. The Flux `Kustomization` (`kustomize.toolkit.fluxcd.io/v1`) for
`ailab-k8s-1` **must set `spec.prune: false`** (operator decision, 2026-12-04):

```yaml
spec:
  prune: false
```

Flux must never delete objects in this environment. The control namespace and every slot
namespace are in its rendered inventory (b); pruning a Namespace cascades into its children
even when those children are absent from Flux's inventory. That would delete the installation
key, enrollment Secret, install record, fence, Lease, and runtime Pods and Secrets in (a)/(c).
Keeping those children out of Git is necessary but does not prevent namespace deletion.
Intentional shrink uses `cluster verify --prune-slots` (section 7); teardown uses
`cluster uninstall` or the explicit manual deletion in section 6. Neither relies on Flux
pruning. Do not "fix" connector- or agent-owned objects into Git or delete them as drift.

### (a) Created directly by the connector

The connector creates `C = relay-<inst8>-control` before pairing approval; that Namespace is
also rendered in (b). Its connector-owned contents are never in Git/Flux:

- Secret `relay-<inst8>-installation-key` — the newly generated Ed25519 installation key.
- Secret `relay-<inst8>-enrollment` — one-use enrollment token; deleted after enrollment.
- ConfigMap `relay-<inst8>-install-record` — object UIDs, settings and approved-bundle baseline.

Also created directly, pre-approval only: ephemeral namespace `relay-<inst8>-np-probe` with
its NetworkPolicy probe children, deleted by UID and confirmed gone; never in Git/Flux.

Neither Secret is written to the render output directory or to connector local state; do not
export them to Git (relay connector/src/cluster/render.rs, relay skills/relay-cluster/SKILL.md:85-87).

### (b) Rendered by `relay-connector cluster render`, reconciled by Flux

The base bundle (41 objects with four slots, including the already-created control namespace),
written as deterministic per-object JSON plus `kustomization.yaml`, `README.md` and
`.relay-render-inventory.json`:

| Kind | Name pattern | Namespace |
|---|---|---|
| Namespace ×6 | `P-control`, `P-s00…P-s04` | cluster-scoped |
| ClusterRole + ClusterRoleBinding | `P-agent` | cluster-scoped |
| ValidatingAdmissionPolicy + Binding | `P-pod-contract` (binding selects this installation's slot namespaces) | cluster-scoped |
| Role + RoleBinding | `P-agent-control` | `C` |
| Role + RoleBinding ×5 | `P-agent-slot` | each `S` |
| ServiceAccount ×2 (token automount disabled) | `P-agent`, `P-egress-proxy` | `C` |
| NetworkPolicy ×5 | `P-slot-egress` | each `S` |
| NetworkPolicy ×2 | `P-egress-proxy-ingress`, `P-agent-egress` | `C` |
| ResourceQuota ×5 (one Pod per slot, CPU/memory/ephemeral-storage) | `P-s00…P-s04` | corresponding `S` |
| Deployment ×2 (one replica, `Recreate`) | `P-agent`, `P-egress-proxy` | `C` |
| Service (ClusterIP, TCP 30000…30004, 30099) | `P-egress-proxy` | `C` |
| ConfigMap | `P-egress-proxy`, `P-agent-config`; optional `P-hub-ca` when the definition supplies `hubCaPem` | `C` |

Plus the GitOps pause state: ConfigMap `P-pause`, always included by the render. The bundle
contains no Secrets and no LimitRanges. With `--pull-secret` the render adds pull-name
references to the ServiceAccounts, and the named registry Secret must be provisioned
independently in all six namespaces — the connector neither creates nor copies it.

### (c) Owned at runtime by the infrastructure agent — never in Flux's inventory

- Worker Pod `relay-<environmentUUID>-g<generation>` plus immutable Secret
  `relay-bootstrap-<environmentUUID>-g<generation>` (allocated s01…s04).
- Canary Pod `relay-canary-<checkUUID>` plus dummy Secret `relay-canary-<checkUUID>-bootstrap`
  (s00).
- Probe Pod `relay-probe-<operationUUID>` (s00 or a worker slot).
- ConfigMap `relay-installation-fence` in `C`.
- Lease `relay-infrastructure-agent` in `C`.

The agent's RBAC and its client allowlist scope it to exactly these objects plus a `GET` of the
`kube-system` namespace (relay packages/infrastructure-agent/control-client.ts:145-164), and
the agent cannot apply the installation's RBAC, policies or Deployments. These runtime
objects stay out of the rendered inventory; `spec.prune: false` also protects them from
Flux deleting their rendered parent namespaces.

## 3. Placement

Use **relay-connector v0.18.0 or later (renderer v3)**: `--placement-runtime-class` and the
local placement pin require it. An older connector either rejects the flag or renders without
placement. Before reconciling, the approval card and `relay-connector cluster verify` must
show `rendererVersion` 3 and the intended placement below (operator requirement, 2026-12-04).

The RuntimeClass `relay-gvisor` is managed by OpenTofu
(`kubernetes/infra/agent-nodes/relay-workers.tf`), not Flux: handler `runsc`, nodeSelector
`ailab.io/relay-worker-pool=true` + `ailab.io/runtime-gvisor=true`, toleration
`dedicated=relay-worker:NoSchedule`, and 80m CPU / 24Mi memory overhead per Pod. Only
`relay-worker-1` matches it in this cluster (operator decision, 2026-12-04).

Placement is passed once, at render time, together with an explicit control placement
(owner decision, 2026-12-04):

```
relay-connector cluster render ... \
  --placement-runtime-class relay-gvisor \
  --placement-control-node-selector ailab.io/agent-pool=true \
  --placement-control-node-selector ailab.io/relay-worker-pool=false \
  --placement-control-toleration dedicated=agent:NoSchedule
```

The worker placement (`--placement-runtime-class`) applies to agent, canary, probe and
gate-baseline Pods. The control placement applies to the two control Deployments
(infrastructure agent and egress proxy): the same trusted agent pool the researcher
installation's agent uses, under runc. The connector refuses a worker placement without a
control placement, so the control Deployments cannot silently land on relay-worker-1
(relay PR #817). The connector reads the RuntimeClass and resolves
handler, `scheduling.nodeSelector`, `scheduling.tolerations` and `overhead.podFixed` in Rust
only; the approved definition carries the resolved shape (operator decision, 2026-12-04).
The connector keeps a local pin (including absence): pin present ⇒ rendererVersion 3 and
`definition.placement` canonically equal; lost local state reads as absent and fails closed;
the pin is never seeded from the hub (operator decision, 2026-12-04). `verify` re-reads
the RuntimeClass (handler, scheduling, overhead) against the snapshot and fails on drift
(operator decision, 2026-12-04). Placement belongs to the installation: the cluster
admin sets it at render, it is reviewed in the Flux PR, recorded in the install record, and
pinned by admission — neither the hub, a template nor a launch may choose or change it, so a
change means a re-render and a reviewed diff (operator decision, 2026-12-04). The same
placement applies to worker, canary, probe, gate-baseline and installer NetworkPolicy probe
Pods; slot Pods are submitted with the resolved selector and tolerations, RuntimeClass
admission adds the overhead, and the VAP pins the post-mutation shape (operator decision,
2026-12-04).

## 4. Control and worker separation

Owner decision, 2026-12-04, superseding the earlier accepted co-placement on relay-worker-1:
the control Deployments `P-agent` (infrastructure agent) and `P-egress-proxy` run on the
trusted agent pool (`ailab.io/agent-pool=true`, `ailab.io/relay-worker-pool=false`,
toleration `dedicated=agent:NoSchedule`) under runc. relay-worker-1 runs only the gVisor
workloads: agent, canary, probe and gate-baseline Pods. The connector pins the control
placement and checks both Deployment templates against it (`validate.rs` object checks; the
VAP binding selects slot namespaces only).

What this protects:

- A gVisor escape to host root on relay-worker-1 reaches the slot Pods on that node and their
  mounted bootstrap Secrets, but no longer the installation key Secret or the agent
  ServiceAccount's token, which live with the control Deployments on the agent pool.
- So an escape on the worker node cannot take over the agent's control channel (section 5),
  and cannot use that path to obtain credentials for agents launched anywhere afterwards.
- It does not stop a persistent root compromise of relay-worker-1 from reading the bootstrap
  Secrets of new slot Pods that are scheduled on that node, so agents launched there after the
  compromise are still exposed. Treat a suspected escape as a compromise of the node: cordon
  and drain relay-worker-1, revoke the affected agents (or the installation), and rebuild the
  node before launching new agents on it.

What it does not protect:

- A compromise of the agent-pool node running `P-agent` still yields the installation key,
  with the consequences in section 5: control-channel takeover, false reports, denial of
  service, and credentials of agents launched while the attacker holds the channel.
- The response is the same either way: the legitimate agent halting with `stale_incarnation`
  is the signal; revoke at the hub (`reason: suspected-compromise`) and reinstall (section 6).

## Install procedure at v0.18.4

This procedure uses the decisions in sections 2–4. All `relay path:line` citations in this
section refer to tag **v0.18.4**, commit `c28349e758bea5fd65cf9f5354ad77ee6404f5e0`, not
Relay's working tree. Read a cited file with `git -C /workspace/c4/relay-relfix show
v0.18.4:<path>`. The commands below are for the operator; documenting them does not run
an installation. Run the Bash blocks in order, in the same shell unless stated otherwise.

### I1. Prerequisites and connector

Run on the **operator's workstation**, as the operator account with kubeconfig context
`admin@ai`. The connector has no Windows build and the workstation's kubectl is 1.30, so run
every command in this section from a Linux container on that workstation with a kubectl that
matches the server (1.35), the kubeconfig mounted read-only, and the connector state and output
directory on a persistent mount. Do not run this through the worker's read-only `platform` credential. Keep this
workstation's connector state for later operations. `status`, `verify` and `uninstall` load
the saved URL and context; they have no `--context` or `--url` option
(`relay connector/src/cluster/mod.rs:43-113`, `ops.rs:21-30`).

The hub already has v0.18.4 and `RELAY_CLUSTER_RELEASE_FILE`, supplied by
`kubernetes/components/relay-cluster-release`. Keep its Pi-only images, runtime binding,
`canary-pi-qwen` route, renderer `3`, minimum tool `0.18.4` and internal endpoint pins.
The hub reads these inputs when the owner claims the code
(`relay server/workers/clusters/pairing.ts:408-443,152-187`).

Verify before running:

| Requirement | Check and source at v0.18.4 |
|---|---|
| Workstation tools | Bash 4.4+ for these snippets, curl, jq, SHA-256 utility, kubectl 1.35 and the Flux CLI. The cluster preflight checks kubectl on PATH; Docker/k3d are only for `--create-local`, which this procedure does not use (`relay connector/src/cluster/preflight.rs:22-66`). The documented installer additionally requires tmux 3.2+ on Linux (`relay connector/install.sh:40-63`). |
| Cluster version and API access | Kubernetes **1.35**, not merely 1.35 or newer. The tool reads `kube-system`'s UID, Nodes and allocatable resources, `default/kubernetes` Service and its EndpointSlices (`relay connector/src/cluster/preflight.rs:118-232`). The account also needs create/apply/read/delete access to the objects in I4, including cluster RBAC and admission policies. |
| Worker scheduling | `relay-gvisor` exists with handler `runsc`, the two worker selectors, `dedicated=relay-worker:NoSchedule`, and overhead 80m CPU/24Mi. `relay-worker-1` is Ready and is the only matching node. The tool reads and validates the RuntimeClass; it does not provision runsc or node labels/taints (`relay connector/src/cluster/placement.rs:87-121,314-378`). |
| Control scheduling | Ready Linux/amd64 agent-pool nodes have `ailab.io/agent-pool=true`, `ailab.io/relay-worker-pool=false`, taint `dedicated=agent:NoSchedule`, and default runc. Check available capacity on those nodes and relay-worker-1; the preflight's allocatable total is cluster-wide, not free capacity on the selected pool (`relay connector/src/cluster/preflight.rs:137-157`, `placement.rs:44-48,97-103`). |
| NetworkPolicy and DNS | The CNI must enforce NetworkPolicy. A temporary client/server probe must connect before, and fail after, a deny policy; no bypass exists (`relay connector/src/cluster/preflight.rs:371-414`, `install.rs:330-349`). Renderer v3 also requires the IPv4 ClusterIP of `kube-system/kube-dns`, exposing TCP 53 (`relay connector/src/cluster/egress_gate.rs:22-53`). |
| Pulls and trust | Nodes can pull the four release images and the pinned agnhost preflight image. The workstation can anonymously read registry signature artifacts; the tool checks every release image against its compiled signing keys (`relay connector/src/cluster/mod.rs:38-39`, `install.rs:583-601`, `render.rs:78`). The four release images and their `.sig` tags read anonymously (operator, 2026-12-05), so no pull Secret is needed: `relay_pull=()`. |
| GitOps and backup | Flux is working and the new child Kustomization will use `prune: false`. **Backups exclude the installation by Namespace name, not by label:** Velero v1.18.1 checks `velero.io/exclude-from-backup` only on each item's own labels (`itemInclusionChecks`, `pkg/backup/item_backupper.go`), so a labelled Namespace drops only the Namespace object while its Secrets, ConfigMaps and Pods are still backed up. Both schedules of `kubernetes/apps/backup/velero/helmrelease.yaml` (daily `0 2 * * *`, weekly `0 3 * * 0`) exclude every environment by two patterns in `excludedNamespaces`, `relay-[0-f]…[0-f]-control` and `relay-[0-f]…[0-f]-s[0-9][0-9]` (eight `[0-f]`: inst8 is lowercase hex, and among namespace characters the range matches exactly 0-9 and a-f), beside `relay-budget-authority`. Velero v1.18 matches excluded namespaces as globs (gobwas/glob, `pkg/util/collections/includes_excludes.go`, `pkg/util/wildcard`) against the live namespaces at backup time, so the patterns cover an installation from its render on, before its id is known; `scripts/tests/test_velero_relay_environment_exclusion.py` checks they match no other declared Namespace, nor near misses such as `relay-research-control`. The Namespace labels stay as a marker. |

Read-only checks on the workstation:

```bash
kubectl --context admin@ai version --output=json
kubectl --context admin@ai get namespace kube-system
kubectl --context admin@ai get runtimeclass relay-gvisor --output=yaml
kubectl --context admin@ai get nodes \
  --selector='ailab.io/relay-worker-pool=true,ailab.io/runtime-gvisor=true' --output=wide
kubectl --context admin@ai get nodes \
  --selector='ailab.io/agent-pool=true,ailab.io/relay-worker-pool=false' --output=wide
kubectl --context admin@ai describe node relay-worker-1
kubectl --context admin@ai describe nodes \
  --selector='ailab.io/agent-pool=true,ailab.io/relay-worker-pool=false'
kubectl --context admin@ai get service kube-dns --namespace kube-system --output=yaml
```

Download from `https://relay.chifor.me/downloads/connector/v0.18.4/`: the assets are
`relay-connector-linux-amd64`, `relay-connector-linux-arm64`,
`relay-connector-darwin-amd64`, `relay-connector-darwin-arm64`, `SHA256SUMS`,
`manifest.json` and `install.sh`. They are also release assets at
`https://git.chifor.me/cchifor/relay/releases/tag/v0.18.4`. Relay documents the hub download
path and inspectable installer in `relay README.md:31`, `docs/connector-builds.md:3-19`
and `skills/relay-cluster/SKILL.md:10-20`. macOS minimum is 11.7.1.

Download and inspect the installer first. The blocks run under `set -euo pipefail`, so a failed check
ends the shell on purpose (fail closed). Start a nested shell (`bash`) in the container first, so a
failure returns to the outer prompt; then start a fresh nested shell and re-run from the block that sets
the variables you need (`relay_bin` and `relay_state` here and in I1's last block, `relay_release`,
`relay_root` and `relay_output` below, and the identity derivation in I3). All of them come from files,
so nothing is lost but the shell.

```bash
set -euo pipefail
relay_origin=https://relay.chifor.me
relay_version=v0.18.4
relay_downloads="$relay_origin/downloads/connector/$relay_version"
relay_download_dir=$(mktemp -d)
for relay_asset in install.sh manifest.json SHA256SUMS; do
  curl --fail --show-error --silent --location --proto '=https' --proto-redir '=https' \
    "$relay_downloads/$relay_asset" --output "$relay_download_dir/$relay_asset"
done
cat "$relay_download_dir/install.sh"
```

After inspecting it, verify and install. The `checksum`, unique checksum selection and
exact version comparison below are the checks in `relay connector/install.sh:53-59,78-91`.
The `sh ... --base-url ... --version ...` invocation is the documented skill command.
The extra jq comparison checks the release manifest's version, source, OS/architecture,
filename and hash (`relay scripts/package-connector.ts:36-78,104-118`). **The upstream
installer checks SHA256SUMS, but does not itself read the manifest.** SHA256SUMS, the manifest and the
binary come from one origin and none is signed, so the block also pins the Linux amd64 binary to the
signed release record's `connectorHashes` (reviewed here, in Git): that detects a tampered download host,
not only corruption. The container images are checked separately against compiled signing keys.

```bash
case "$(uname -s)" in Linux) relay_os=linux ;; Darwin) relay_os=darwin ;; *) exit 1 ;; esac
case "$(uname -m)" in
  x86_64|amd64) relay_arch=amd64 ;;
  aarch64|arm64) relay_arch=arm64 ;;
  *) exit 1 ;;
esac
if command -v sha256sum >/dev/null 2>&1; then
  checksum() { sha256sum "$1" | awk '{print $1}'; }
else
  checksum() { shasum -a 256 "$1" | awk '{print $1}'; }
fi
relay_artifact="relay-connector-$relay_os-$relay_arch"
relay_expected=$(awk -v name="$relay_artifact" \
  '$2 == name && NF == 2 { value=$1; count++ } END { if (count == 1) print value; else exit 1 }' \
  "$relay_download_dir/SHA256SUMS")
[ "${#relay_expected}" = 64 ]
case "$relay_expected" in *[!0-9a-f]*) exit 1 ;; esac
jq --exit-status --arg file "$relay_artifact" --arg os "$relay_os" --arg arch "$relay_arch" \
  --arg sha "$relay_expected" '
  .version == "v0.18.4" and
  .sourceCommit == "c28349e758bea5fd65cf9f5354ad77ee6404f5e0" and
  ([.artifacts[] | select(.filename == $file and .os == $os and .arch == $arch and .sha256 == $sha)] | length == 1)
  ' "$relay_download_dir/manifest.json"
relay_installer_sha=$(awk -v name=install.sh \
  '$2 == name && NF == 2 { value=$1; count++ } END { if (count == 1) print value; else exit 1 }' \
  "$relay_download_dir/SHA256SUMS")
[ "$(checksum "$relay_download_dir/install.sh")" = "$relay_installer_sha" ]
sh "$relay_download_dir/install.sh" --base-url "$relay_origin" --version "$relay_version"
relay_bin="$HOME/.local/bin/relay-connector"
[ "$(checksum "$relay_bin")" = "$relay_expected" ]
# Out-of-band pin: connectorHashes in deployment-images-169411.json, the record whose sha256
# (2c474f4c2364620775fa2650c21c0032363316dbbb594c9769f22a15bb0eddbd) the operator verified when signing.
[ "$relay_artifact" != relay-connector-linux-amd64 ] ||
  [ "$relay_expected" = ee34aad7a5b1bedc4537962d2b737bfc1ad629135ac048c1c89fde47c307d6e2 ]
[ "$("$relay_bin" --version)" = 'relay-connector 0.18.4' ]
"$relay_bin" cluster --help
"$relay_bin" cluster render --help
"$relay_bin" cluster verify --help
rm -rf -- "$relay_download_dir"
```

Set the operator's ailab checkout path and check the minimum explicitly:

```bash
read -r -p 'Absolute path to the ailab checkout on this workstation: ' relay_ailab
test -d "$relay_ailab/kubernetes/components/relay-cluster-release"
relay_release="$relay_ailab/kubernetes/components/relay-cluster-release/release.json"
jq --exit-status '.hubRelease == "0.18.4" and .rendererVersion == "3" and .minClusterTool == "0.18.4"' \
  "$relay_release"
relay_root="$relay_ailab/kubernetes/apps/relay-k8s-1"
relay_output="$relay_root/rendered"
relay_state_dir="${RELAY_CLUSTER_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/relay-connector/clusters}"
relay_state="$relay_state_dir/ailab-k8s-1.json"
```

Also compare `0.18.4` with `envelope.minClusterTool` in the pairing response/card.
v0.18.4 puts the minimum in the envelope and UI, but its Rust binding validators do not
compare that field to `TOOL_VERSION`; do not assume an automatic minimum-version gate
(`relay server/workers/clusters/pairing.ts:178-187`, `web/src/clusters/ApprovalCard.tsx:223`,
`connector/src/cluster/validate.rs:51-110,117-160`). State path rules are in
`relay connector/src/cluster/mod.rs:154-167`. Preserve this state and its placement pin;
the generic connector `--state` option is not the cluster state-directory setting.

### I2. Render and start pairing

The normal workstation path is the public `https://relay.chifor.me` with system trust.
The **cluster's** hub/router pins remain `10.96.0.40:443` and `10.96.0.41:443`, from the
release definition. They are not CLI arguments. `--hub-address` is a hidden, single
`IP:port` override for this workstation's connection to the hub; it does not set either
cluster endpoint. `--ca-file` replaces built-in roots for that connection; it does not
populate `definition.hubCaPem` (`relay connector/src/cluster/mod.rs:43-53`,
`hub.rs:48-70`, `server/workers/clusters/pairing.ts:152-162`).

```bash
relay_transport=()
```

The public path is the one to use: `relay.chifor.me` reaches the edge VIP from the workstation and
the release downloads answer 200 (operator, 2026-12-05). The internal alternative below is kept only
for a later operator-approved route.

Only if the workstation has an operator-approved route to the internal hub, use this
alternative before render. **Verify before running:** the route and internal-TLS ingress
must admit the workstation. The later control-proxy peer does not grant workstation access.
The file below is the public CA certificate from Git, not a Secret.

```bash
relay_hub_ca=$(mktemp)
jq --raw-output --exit-status '.hubCaPem' "$relay_release" > "$relay_hub_ca"
relay_transport=(--ca-file "$relay_hub_ca" --hub-address 10.96.0.40:443)
```

Use the chosen transport on every later tool call. Keep the CA file until those calls
finish. There is no `--hub-ca`, plural hub-pin option, `--flux`, worker-selector flag or
worker-toleration flag in v0.18.4. Workers inherit selectors and tolerations from
`relay-gvisor`; only the control selectors/toleration are explicit CLI inputs
(`relay connector/src/cluster/install.rs:49-100`, `placement.rs:314-378`).

The following function spells out the entire render command so retries use the same inputs.
`--url`, `--context`, `--slots`, `--placement-runtime-class`, control flags and
`--approval-minutes` are defined in `relay connector/src/cluster/install.rs:49-100`;
`--name` in `mod.rs:43-53`; `--output`, `--check`, `--paused` and `--refresh-enrollment`
in `render.rs:11-24`. `--yes` belongs to imperative apply and is unnecessary for render
(`relay connector/src/cluster/install.rs:478-514`).

```bash
relay_pull=()
relay_render() {
  "$relay_bin" cluster render \
    --url https://relay.chifor.me \
    --name ailab-k8s-1 \
    --context admin@ai \
    --slots 4 \
    --placement-runtime-class relay-gvisor \
    --placement-control-node-selector ailab.io/agent-pool=true \
    --placement-control-node-selector ailab.io/relay-worker-pool=false \
    --placement-control-toleration dedicated=agent:NoSchedule \
    --approval-minutes 15 \
    --output "$relay_output" \
    "${relay_transport[@]}" "${relay_pull[@]}" "$@"
}
relay_render
```

If private image pulls require a Secret, set `relay_pull=(--pull-secret EXISTING_NAME)`
**before** calling `relay_render`, replacing `EXISTING_NAME` with the agreed name. Provision
that name separately in all six namespaces before workloads start. Do not copy its data
into this checkout. The flag is in `relay connector/src/cluster/install.rs:79-81`; references
and five slot default ServiceAccounts are added by `settings.rs:46-88`. Signature fetching
still requires anonymous registry access (`relay skills/relay-cluster/SKILL.md:102-109`).

The tool creates the control Namespace and installation-key Secret directly, saves public
local state, runs and removes its temporary NetworkPolicy probe, then prints the pairing
code and fingerprint and waits. Only the control Namespace and key persist before approval
(`relay connector/src/cluster/install.rs:119-162,300-349,402-431`). This command does not
apply the base Deployments, slot Namespaces, RBAC or policies. After approval it validates
the bundle, writes the render, then directly creates the enrollment Secret
(`relay connector/src/cluster/install.rs:478-484,667-704`).

### I3. Owner review while the command waits

In a second workstation terminal, set `relay_bin` and `relay_state` as in I1, then identify
the pending control Namespace. Backups exclude it already: the schedules' `excludedNamespaces` patterns
match every `relay-<inst8>-control` and `-sNN` Namespace (I1), so its installation-key and enrollment
Secrets are never in scope and the run needs no timing around the backup schedules. A label alone would not
keep its Secrets out (see I1).
Never inspect the key Secret. The local state contains public identity and approval data
(`relay connector/src/cluster/mod.rs:131-151`); namespace labels are in `install.rs:119-133`.

```bash
relay_installation_id=$(jq --raw-output --exit-status '.installationId' "$relay_state")
relay_inst8=${relay_installation_id//-/}
relay_prefix="relay-${relay_inst8:0:8}"
relay_control="$relay_prefix-control"
relay_live_id=$(kubectl --context admin@ai get namespace "$relay_control" \
  --output=jsonpath='{.metadata.labels.relay\.chifor\.me/installation-id}')
[ "$relay_live_id" = "$relay_installation_id" ]
```

The check requires the Namespace label to equal `relay_installation_id`. The owner opens
**Connect host → Kubernetes environment** and enters the nine-character code as printed
(`XXXX-XXXX-X`). Compare **all four groups of four lower-case hex characters** with the
terminal fingerprint, then review the card. Deny a mismatch. Codes expire in 15 minutes
(`relay connector/src/cluster/install.rs:402-420`, `identity.rs:135-149`,
`server/workers/clusters/pairing.ts:53-56`, `web/src/clusters/KubernetesConnect.tsx:97-139`).

| Owner comparison | Expected value / evidence |
|---|---|
| Identity | `ailab-k8s-1`, existing context `admin@ai`, `kube-system` UID from preflight, and the same control Namespace. Card: `relay web/src/clusters/ApprovalCard.tsx:76-99,164-183`. |
| Placement | Worker `relay-gvisor`/`runsc`, both worker selectors and 80m/24Mi overhead; control runc, both agent-pool selectors and `dedicated=agent:NoSchedule`. Card: `relay web/src/clusters/ApprovalCard.tsx:105-126`. Also inspect `definition.placement.worker.tolerations` in the claim response for `dedicated=relay-worker:NoSchedule`; the card does not print worker tolerations. |
| Renderer and minimum | Claim response `definition.rendererVersion` and `envelope.rendererVersion` both `"3"`, minimum `0.18.4`. The card prints the minimum but has no renderer-version row. Use the browser Network response to `/api/clusters/pairing/claim` (or GET `/api/clusters/pairing/:requestId`), not an assumed UI field (`relay server/workers/clusters/routes.ts:367-381`, `pairing.ts:156-187`, `web/src/clusters/ApprovalCard.tsx:101-225`). |
| Slots/resources | Four agent slots plus s00. Seeded `researcher` revision 1: 1000m CPU, 2048Mi memory, 4096Mi scratch, cache 0. RuntimeClass overhead is additional; quota CPU limits need not equal requests (`relay server/workers/clusters/pairing.ts:80-151`, `packages/infrastructure-protocol/baselines.ts:43-58`, `packages/infrastructure-agent/cluster-bundle.ts:227-264`). |
| Endpoints/CA | Relay `relay.chifor.me:443` pinned to `10.96.0.40`; Router `router.chifor.me:443` pinned to `10.96.0.41`. Compare against ailab `release.json`; compare its public `hubCaPem` in the claim definition as well. Card: `relay web/src/clusters/ApprovalCard.tsx:134-150`; definition: `server/workers/clusters/pairing.ts:152-162`. |
| Images | In Details, compare all four **full** references with ailab `release.json` and published receipt `deployment-images-169411.json`, source `c28349e758bea5fd65cf9f5354ad77ee6404f5e0`. Runtime and canary must both be `registry.chifor.me/relay/worker-runtime-pi@sha256:a03bbc7580140954b23e711150f079b1cdfd10c7be39d9d764e444768dcde3ea`; agent/proxy must also match their full receipt references. Card: `relay web/src/clusters/ApprovalCard.tsx:185-193`. |
| Runtime/template | Claim `definition.runtimeDigest` must equal `770487eb57480e79cfcb174b3ae2467abb21bf4bc755bdfb58447fca4dedf16a` from the Pi release; template digest/revision must match the generated definition, with the release's Pi harness and `canary-pi-qwen` policy (`relay server/workers/clusters/pairing.ts:80-103,144-155`). These are public claim fields, not separate card rows. |
| Definition/bundle digests | Record full `inputDigest` and `outputDigest` from Details. Compare with the generated README after approval and the tool's `Bundle verified: outputDigest …`. They bind this installation's definition/objects; they are not the release image digest (`relay server/workers/clusters/pairing.ts:178-187,595-627`, `connector/src/cluster/install.rs:478-481`, `render.rs:73-82`). |

The owner approves in the browser. The API echoes fingerprint, challenge and both digests;
the server rejects a mismatch (`relay web/src/clusters/clusters-api.ts:274-293`,
`server/workers/clusters/pairing.ts:595-627`). Leave render waiting until it finishes.
The tool checks image signatures and placement before export (`relay connector/src/cluster/install.rs:543-601`).
Enrollment tokens last 15 minutes after collection; approval itself does not expire
(`relay server/workers/clusters/pairing.ts:56,191-197,875-883`).

### I4. Objects and ownership at this version

Here `P = relay-<inst8>`, `C = P-control`, `S = P-s00…P-s04`. All six Namespace names
derive from the key, not the environment name (`relay packages/infrastructure-protocol/cluster-pairing.ts:19-48`).
The following is the complete base-kind inventory. Sources in the last column are
`relay packages/infrastructure-agent/cluster-bundle.ts` at v0.18.4.

| Kind / count | Scope and names | Renderer lines |
|---|---|---|
| Namespace ×6 | Cluster; `C`, five `S`, installation and control/slot labels, restricted PSA v1.35 | 130-155 |
| ClusterRole + ClusterRoleBinding | Cluster; `P-agent`. v3 permits GET of `kube-system` **and s00** Namespaces | 158-182 |
| Role + RoleBinding ×6 | Namespaced; `P-agent-control` in `C`, `P-agent-slot` in each `S`. v3 also permits GET of the proxy Deployment | 183-250 |
| ValidatingAdmissionPolicy + ValidatingAdmissionPolicyBinding | Cluster; `P-pod-contract`, Deny binding selects this installation's slot Namespaces | 471-502 |
| ServiceAccount ×2 | `C`; `P-agent`, `P-egress-proxy`, automount off | 156-157,635-641 |
| ResourceQuota ×5 | Each `S`; same name as Namespace, one Pod, CPU/memory/ephemeral-storage limits including runtime overhead | 227-266 |
| NetworkPolicy ×7 | Each `S`: `P-slot-egress`; `C`: `P-egress-proxy-ingress`, `P-agent-egress` | 267-293,364-436 |
| Service ×1 | `C`; `P-egress-proxy`, ClusterIP, TCP 30000–30004 and 30099 | 349-363 |
| Deployment ×2 | `C`; `P-agent` and `P-egress-proxy`, one replica each, Recreate, explicit control placement | 504-543,665-734 |
| ConfigMap ×3 here | `C`; `P-egress-proxy`, `P-agent-config`, `P-hub-ca`. The CA map is conditional in Relay and present for this release | 342-348,437-469 |

There are **42 base objects here** (section 2's 41 without the optional CA map), then one
GitOps `P-pause` ConfigMap in `C`: **43 rendered objects**, before optional pull-secret
ServiceAccounts. `render` writes per-object JSON, a Kustomize root, README and
`.relay-render-inventory.json`; it does not write a Flux custom resource
(`relay connector/src/cluster/render.rs:34-95,104-120`, `settings.rs:80-95`).

Other created objects are not part of that base inventory:

| Creator / time | Kind, scope and ownership | Source at v0.18.4 |
|---|---|---|
| Connector, before approval | Cluster Namespace `C`; namespaced Secret `P-installation-key` in `C` | `relay connector/src/cluster/install.rs:119-162,300-328` |
| Connector, preflight | Temporary cluster Namespace `P-np-probe`, namespaced Pods and deny NetworkPolicy; delete by UID and wait for removal | `relay connector/src/cluster/preflight.rs:311-329,371-414,424-506` |
| Connector, after render | Namespaced Secret `P-enrollment` in `C`, passed via stdin; never rendered or saved in local state | `relay connector/src/cluster/install.rs:667-704`, `render.rs:27-31` |
| Connector, first `verify --apply` | Namespaced ConfigMap `P-install-record` in `C`, containing the UID record and approved baseline. **Render does not create this journal** | `relay connector/src/cluster/revisions.rs:453-464`, `install.rs:1289-1300` |
| Connector, v3 qualification | Temporary probe Pod and NetworkPolicy `P-sentinel-baseline` in s00, then qualification annotations on each slot Namespace; removes temporary objects. The Pod uses the fixed probe operation UUID ending `0053`, not the policy's name | `relay connector/src/cluster/egress_gate.rs:177-254`, `packages/infrastructure-agent/cluster-pods.ts:218-222` |
| Infrastructure agent, runtime | Slot Pods and bootstrap Secrets, including canary/probe Pods; control fence ConfigMap and leader Lease. Keep all out of Flux inventory, as in section 2(c) | `relay packages/infrastructure-agent/pod-renderer.ts:510-516`, `cluster-pods.ts:185-327`, `bootstrap.ts:294-323`, `fence.ts:122`, `leadership.ts:879-915` |

No Relay CRDs, Helm release, PVCs or LimitRanges are installed. The cluster-scoped objects
are the six Namespaces, ClusterRole/Binding and admission Policy/Binding listed above;
RuntimeClass is an existing prerequisite. The complete base is returned by
`relay packages/infrastructure-agent/cluster-bundle.ts:153-630`; connector additions are in
`connector/src/cluster/settings.rs:46-95`. Kubernetes controllers also create their ordinary
children (Deployment ReplicaSets/Pods, Service EndpointSlices, default ServiceAccounts);
those are not separate Relay render entries. The Flux Kustomization in I5 uses Flux's
already-installed CRD.

### I5. Review and reconcile through Flux

Keep `rendered/` byte-for-byte generated. Stage the **Flux Kustomization** at
`kubernetes/apps/relay-k8s-1/flux/relay-k8s-1.yaml`, like the other staged Relay trees
(`STAGED_LOCAL_PATHS` in `scripts/tests/test_manifest_paths.py`): nothing applies it until an
activation PR moves it into `kubernetes/apps/clusters/ai/`. This splits the change in two, so
the enrollment token is checked right before anything can start (below). Its Kustomize root is `kubernetes/apps/relay-k8s-1/`; the generated
subdirectory is `kubernetes/apps/relay-k8s-1/rendered/`. Do not place raw generated
resources beneath the cluster's automatically discovered Flux-object directory.

Create this wrapper at `kubernetes/apps/relay-k8s-1/kustomization.yaml`. The Namespace
patch implements the M1-prod Velero decision. Its selector requires an installation label
and namespace-role in `(control,slot)`, so it excludes the temporary probe namespace.
Return to the original terminal after render has finished; derive the identity there too.

```bash
relay_installation_id=$(jq --raw-output --exit-status '.installationId' "$relay_state")
relay_inst8=${relay_installation_id//-/}
relay_prefix="relay-${relay_inst8:0:8}"
relay_control="$relay_prefix-control"
cat > "$relay_root/kustomization.yaml" <<'YAML'
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
- rendered
patches:
- target:
    version: v1
    kind: Namespace
    labelSelector: 'relay.chifor.me/installation-id,relay.chifor.me/namespace-role in (control,slot)'
  patch: |-
    - op: add
      path: /metadata/labels/velero.io~1exclude-from-backup
      value: "true"
YAML
mkdir -p "$relay_root/flux"
cat > "$relay_root/flux/relay-k8s-1.yaml" <<'YAML'
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: relay-k8s-1
  namespace: flux-system
spec:
  interval: 10m
  retryInterval: 2m
  timeout: 10m
  sourceRef:
    kind: GitRepository
    name: flux-system
  path: ./kubernetes/apps/relay-k8s-1
  prune: false
  wait: true
YAML
relay_render --check
kubectl --context admin@ai kustomize "$relay_root"
```

Review the built output: six Namespace exclusions, 43 rendered objects, renderer v3,
correct images and placement, and no Secret data. Compare the generated README's digests
with the approval.

The same install PR carries three more edits:

- **Internal TLS:** add the control Namespace's egress proxy to the ingress of both `relay-hub-tls`
  and `relay-router-tls` in `kubernetes/apps/relay-internal-tls/network-policy.yaml` (namespace AND
  Pod in one peer: `kubernetes.io/metadata.name: $relay_control` plus the installation-id and
  `namespace-role: control` labels, Pod `app: relay-egress-proxy`, TCP 443), and extend the expected
  ingress in `scripts/tests/test_relay_internal_tls.py` accordingly. It must be live before activation:
  the proxy and agent cannot reach the hub or the Router without it, and with `wait: true` the first
  reconcile would otherwise time out.

- **Backups:** nothing to add. The schedules' patterns (I1) already match `$relay_control` and
  `$relay_prefix-s00` to `$relay_prefix-s04`, which keeps the installation key, enrollment, install record
  and bootstrap Secrets out of the off-site backups; the Namespace label alone does not.
- **Staged path:** add `"relay-k8s-1.yaml": ("kubernetes/apps/relay-k8s-1/flux",
  "./kubernetes/apps/relay-k8s-1")` to `STAGED_LOCAL_PATHS` in `scripts/tests/test_manifest_paths.py`
  with a dated comment. The path joins the expected set exactly when the activation PR moves the file
  into `clusters/ai`, so that PR needs no test edit and the broker inventory drift job stays green.

```bash
printf '%s\n' "$relay_control" "$relay_prefix"-s0{0..4}
```

**Install PR:** commit the generated directory **including its hidden inventory**, the wrapper, the
staged Flux file and those three edits through the normal ailab PR review. Merging it starts no
workload: no Flux object references the path yet. It only makes Velero exclude the six Namespaces
and lets the internal-TLS terminators admit the proxy. This is the
operator's install PR; do not commit connector state or a CA
temporary file. `--check` compares every generated byte and rejects extra files; the wrapper
must stay outside its output directory (`relay connector/src/cluster/render.rs:123-190`).

**Activation PR:** only `git mv kubernetes/apps/relay-k8s-1/flux/relay-k8s-1.yaml
kubernetes/apps/clusters/ai/relay-k8s-1.yaml`. **Immediately before merging it, check the enrollment
token's age.** The token lives 15 minutes from the render's approval (or from the last refresh). If
that has passed, run `relay_render --refresh-enrollment` now, then merge and reconcile at once. It only replaces the short-lived enrollment Secret (created directly,
never in Git), so the committed render is unchanged and needs no new review. It is refused after a
successful enrollment; an ordinary re-render or `--check` uses `/bundle` without rotating the token
(`relay connector/src/cluster/render.rs:22-24`, `install.rs:260-294`,
`server/workers/clusters/pairing.ts:875-883`).

```bash
flux reconcile kustomization flux-system --namespace flux-system --context admin@ai --with-source
flux reconcile kustomization relay-k8s-1 --namespace flux-system --context admin@ai --with-source
kubectl --context admin@ai get kustomization relay-k8s-1 --namespace flux-system
kubectl --context admin@ai get namespaces \
  --selector="relay.chifor.me/installation-id=$relay_installation_id" \
  --label-columns=relay.chifor.me/namespace-role,velero.io/exclude-from-backup
```

**If the workloads already started on an expired token** (the agent cannot enroll), run
`relay_render --refresh-enrollment` to replace the enrollment Secret, then restart only the infrastructure
agent's Deployment in the control Namespace so it reads the new Secret. **Verify before running:** that the
agent re-reads the enrollment Secret at start and that a restart is all it needs; if not, abort per I7 and
start over rather than editing objects by hand.

### I6. Finish pairing and launch one Pi agent

The internal-TLS peer merged with the install PR (I5), so it is live before activation. Confirm it
before expecting pairing/enrollment to complete. It must admit TCP
443 to both internal TLS terminators from `C` and Pod label `app=relay-egress-proxy`, in
the same peer (namespace AND Pod). Review against
`kubernetes/apps/relay-internal-tls/network-policy.yaml`. This peer is outside Relay's
bundle; the rendered proxy sends to the release's pins, while the infrastructure agent
uses the proxy's 30099 listener (`relay packages/infrastructure-agent/cluster-bundle.ts:312-317,391-433,534-539`).
Owner approval and file export can finish earlier; the **cluster connection and Ready**
cannot. Verify the prepared policy's actual name/revision before running; do not widen it
to all namespaces.

In the original terminal, derive the identity variables using I3's block if needed, then:

```bash
"$relay_bin" cluster status --name ailab-k8s-1 --json "${relay_transport[@]}"
kubectl --context admin@ai rollout status "deployment/$relay_prefix-egress-proxy" \
  --namespace "$relay_control" --timeout=300s
kubectl --context admin@ai rollout status "deployment/$relay_prefix-agent" \
  --namespace "$relay_control" --timeout=300s
"$relay_bin" cluster verify --name ailab-k8s-1 --apply "${relay_transport[@]}"
"$relay_bin" cluster status --name ailab-k8s-1 --json "${relay_transport[@]}"
"$relay_bin" cluster verify --name ailab-k8s-1 "${relay_transport[@]}"
```

`--json` and `--apply` are defined in `relay connector/src/cluster/mod.rs:67-89`.
`status` is a local/cluster view, not the hub's readiness result (`ops.rs:365-417`).
`verify --apply` first requires reconciled objects, adopts UIDs and saves the install record,
qualifies v3 egress, waits for enrollment and deletes the one-use enrollment Secret;
then verify reports to the hub. It does not apply GitOps workloads
(`relay connector/src/cluster/revisions.rs:453-464`, `install.rs:993-1045`, `mod.rs:220-228`).
The wrapper's Velero marker label on the Namespaces is not drift: `verify` diffs each recorded object
with `kubectl diff --server-side --force-conflicts` under the connector's own field manager
(`relay connector/src/cluster/ops.rs:104-130`), and server-side apply removes only fields that manager
owns; Flux's `kustomize-controller` owns the label. **Verify before running:** if the first plain
`verify` nevertheless reports a Namespace label drift, drop the marker patch from the wrapper (backups
are excluded by Namespace pattern either way) rather than accepting drift.
Plain verify makes no cluster writes, but sends the hub a report; require zero drift and
readiness `ready`, and investigate any pending qualification (`relay connector/src/cluster/ops.rs:217-249`).
Do not treat Deployment availability alone as enrollment or readiness.

The Connect host checklist must reach **Ready** after approval, collection, infrastructure
agent enrollment, object verification and the environment health check
(`relay web/src/clusters/clusters-api.ts:396-470`). Confirm all four worker slots are enabled.
Check live control Pods are on the trusted agent pool, and canary/probe/worker Pods use
`relay-gvisor` on relay-worker-1. Compare the saved public definition's renderer and placement
with I3; `status` does not display those fields, though verify checks the placement pin.

Then use **Fleet → Add agent**: choose `ailab-k8s-1`, its seeded **researcher** template
(Pi harness from this release), **count 1**, an owner-approved bus/channel and a name; review
and launch. The seed inherits the release's harness/image and has a 300-second lease and
eight-hour maximum lifetime (`relay server/workers/clusters/pairing.ts:61-103`). The build
request carries installation, template, count, channel and name prefix
(`relay web/src/clusters/BuildFlow.tsx:326-334,476-523,611-617`).

Acceptance is a real Pi model turn routed through **canary-pi-qwen**, a bus message from
that agent visible on the chosen bus, and a successful worker execution-lease renewal.
Record the agent/operation IDs and timestamps, Router route/model evidence and bus message
ID, without credentials. A supervisor `event: "renewed"` with a new lease ID establishes
renewal; the code checks its predecessor, worker/environment binding and expiry before
logging it (`relay packages/worker-runtime/supervisor/supervisor.ts:742-771`). The control
namespace's Kubernetes leader Lease is a different lease. **Verify before running:** choose
the owner-approved prompt/channel and the available Router/worker observation view. A green
install health check or a Running Pod alone does not establish these three acceptance facts.

For renewal evidence, take the worker Pod and slot Namespace from the launched agent's
details, then print only renewal events. The supervisor emits this JSON wrapper on stderr
(`relay packages/worker-runtime/supervisor/main.ts:64-65,230`); the container is named
`supervisor` (`relay packages/infrastructure-agent/pod-renderer.ts:572-575`). Repeat after
the first renewal if no event is present yet.

```bash
read -r -p 'Launched worker slot Namespace: ' relay_worker_ns
read -r -p 'Launched worker Pod name: ' relay_worker_pod
kubectl --context admin@ai logs "$relay_worker_pod" --namespace "$relay_worker_ns" \
  --container supervisor --since=10m |
  jq --raw-input 'fromjson? | .relay_worker_supervisor | select(.event == "renewed") | {event, leaseId, replayed}'
```

### I7. Abort or roll back

Use the identity derived in I3; compare the Namespace installation label before any delete.
Do not reset local state while keeping a live installation. There is no pending-delete CLI
or force-uninstall flag (`relay connector/src/cluster/mod.rs:56-113`).

**Before render:** nothing exists; remove only unused download/CA temporary files.
**While pending, or refused before a valid export:** interrupt the waiting render with
Ctrl-C. The owner denies the code in the card (or lets the pending request expire).
Then delete the pending install's control Namespace and any interrupted probe namespace:

```bash
kubectl --context admin@ai delete namespace "$relay_control" "$relay_prefix-np-probe" \
  --ignore-not-found --wait=true --timeout=300s
rm -f -- "$relay_state"
```

This deletes the key with its Namespace. Before approval there is no install record, so
`uninstall` cannot perform this cleanup (`relay skills/relay-cluster/SKILL.md:42,61`,
`connector/src/cluster/ops.rs:702-704`). A failed preflight may precede any pairing request.
If the owner already approved, use the next branch; do not leave that approval live.

**After approval/export, before an install record exists:** render has not created a
journal. Check with `kubectl --context admin@ai get configmap "$relay_prefix-install-record"
--namespace "$relay_control" --ignore-not-found --output=name`. A failed `verify --apply`
may already have saved it; if so, use the uninstall branch below. If all desired objects
exist but no record exists, first run I6's `verify --apply` to establish it, then
use uninstall below. If reconciliation/adoption cannot complete, revoke through the admin
API in section 6, stop Flux, then explicitly delete the reviewed render and control Namespace.
For a planned abort, this browser-console command uses the owner's existing Relay session;
enter the public installation UUID from I3, never a token (`relay web/src/api.ts:8-15`,
`server/workers/installations/routes.ts:139-144`):

```javascript
const relayAbortId = prompt("Installation UUID from the operator's install output/state");
if (!/^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(relayAbortId ?? "")) throw Error("Invalid UUID");
const relayAbortOperation = crypto.randomUUID(); // Keep for a retry of this same request.
const relayAbortResponse = await fetch(`/api/infrastructure/installations/${relayAbortId}/revoke`, {
  method: "POST",
  headers: { "content-type": "application/json" },
  body: JSON.stringify({ operationId: relayAbortOperation, reason: "decommissioned" })
});
if (!relayAbortResponse.ok) throw Error(`Revoke failed: HTTP ${relayAbortResponse.status}`);
```

If the Flux child exists, suspend it in Git (or remove its source reference) and confirm the
parent will not re-enable it; an imperative suspend alone can be reverted by the parent.
The commands skip suspension when no child exists. Keep the local render for explicit deletion.

```bash
relay_flux_child=$(kubectl --context admin@ai get kustomization relay-k8s-1 \
  --namespace flux-system --ignore-not-found --output=name)
if test -n "$relay_flux_child"; then
  flux suspend kustomization relay-k8s-1 --namespace flux-system --context admin@ai
  kubectl --context admin@ai get kustomization relay-k8s-1 --namespace flux-system \
    --output=jsonpath='{.spec.suspend}{"\n"}'
fi
if test -f "$relay_root/kustomization.yaml"; then
  kubectl --context admin@ai delete --kustomize "$relay_root" --ignore-not-found --wait=true --timeout=300s
elif test -f "$relay_output/kustomization.yaml"; then
  kubectl --context admin@ai delete --kustomize "$relay_output" --ignore-not-found --wait=true --timeout=300s
fi
kubectl --context admin@ai delete namespace "$relay_control" "$relay_prefix-np-probe" \
  --ignore-not-found --wait=true --timeout=300s
rm -f -- "$relay_state"
```

If approval was followed by validation/export failure, there may be no render directory;
the conditional then skips bundle deletion and removes only the directly created namespaces.

**After an install record exists:** for planned decommission, stop reconciliation as above,
stop/remove the test agent, remove externally owned pull Secrets after workloads stop, then
run the exact uninstall command while its key still exists:

```bash
"$relay_bin" cluster uninstall --name ailab-k8s-1 "${relay_transport[@]}"
kubectl --context admin@ai get namespaces,clusterroles,clusterrolebindings,validatingadmissionpolicies,validatingadmissionpolicybindings \
  --selector="relay.chifor.me/installation-id=$relay_installation_id"
```

Uninstall refuses changed UIDs and unrecorded namespaced objects; it has no `--force`.
It attempts hub revocation, then deletes recorded objects by UID, control Namespace last,
waits for removal and removes local state. A hub failure prints that an admin must revoke;
**cluster deletion still proceeds**, so separately confirm hub revocation. Unrecorded
cluster-scoped survivors are listed, not deleted
(`relay connector/src/cluster/ops.rs:702-833`; command flags: `mod.rs:43-53,109-113`).
Do not silently remove foreign objects to make it pass. For suspected compromise, use
section 6's revoke-first/manual teardown instead. Remove the Flux child and render from Git
after teardown, and remove this installation's internal-TLS peer through its owning PR;
`prune: false` is never the deletion mechanism. A fresh attempt needs a new key, pairing
approval and reviewed output path. Delete the public CA temporary file after the last tool
call (`rm -f -- "${relay_hub_ca:-}"`).

Procedure summary: verify the exact tool, render with worker/control placement, compare and
approve the pairing card, merge the install PR (render, wrapper, staged Flux file,
internal-TLS peer), check or refresh the enrollment token, merge
the activation PR and reconcile, adopt/verify, then prove one Pi launch with a model turn, bus
message and renewal.

v0.18.4 cannot set worker selectors/tolerations independently of RuntimeClass, emit a Flux
Kustomization or Velero labels, automatically enforce `minClusterTool`, or uninstall a fresh
render before a record exists. Placement changes also require reinstall: repeating render
with a changed control placement or RuntimeClass snapshot is refused
(`relay connector/src/cluster/placement.rs:401-427`); section 3's reviewed re-render alone
does not provide an in-place placement migration.

Open operator questions — verify before running: public hub path or a reachable internal
path and CA; whether private image pulls need a Secret name/controller; backup exclusion
during the pre-Flux control-Namespace window; the prepared internal-TLS peer's revision;
and the acceptance prompt, bus/channel and Router/lease evidence view.

## 5. What a stolen installation key can do at the hub

The installation key is the stable Ed25519 keypair the connector generates at install/render;
only the public key reaches the hub, stored bound to the cluster UID, control namespace and
recovery generation (relay server/workers/installations/README.md:12,21-25). The installation
ID is derived from the key (relay server/workers/clusters/pairing.ts:290-310).

Calls the key signs directly (tool-signed requests, verified by
`relay server/workers/clusters/routes.ts:115` — no other credentials, signedAt within
±120 s, nonce fresh for 10 minutes; the key is matched against the installation named in the
URL, `relay server/workers/clusters/routes.ts:178-199`):

- `POST /infrastructure/v1/installation-requests/:requestId/collect`
  (`relay server/workers/clusters/routes.ts:227-241`): while the request is
  `pending`/`claimed` it only returns polling state; once `approved` it returns the approved
  bundle (definition, digests, objects) and issues — and on every approved collect, rotates —
  the one-use enrollment token (15-minute TTL)
  (`relay server/workers/clusters/pairing.ts:793,873-884`). A stolen key can therefore
  read the approved bundle and break a legitimate pending enrollment.
- `POST /infrastructure/v1/clusters/:installationId/record`
  (`relay server/workers/clusters/routes.ts:243-259`): records the tool's verification
  data (object UIDs, settings, approved-bundle baseline — the hub-side counterpart of the
  on-cluster install record). Handled by `recordToolRecord`
  (`relay server/workers/clusters/readiness.ts:759`), for this installation only. It cannot
  approve a definition or change the approved bundle: definitions are approved by an
  administrator in the console. It does decide what the hub believes about the cluster, so a
  stolen key can:
  - report drift, which latches readiness `degraded` (`tool-drift`, `readiness.ts:804`) and
    disables slots (`readiness.ts:813`): denial of service;
  - report a changed digest, which sets readiness `needs-check` (`readiness.ts:820`);
  - report no drift for the current definition, which marks it applied
    (`readiness.ts:860`): false assurance that the cluster matches the approved bundle.

  Treat a suspected key theft as compromise of this environment's reporting and control
  channel, including credentials of new worker launches described below: revoke and reinstall.
- `POST /infrastructure/v1/clusters/:installationId/bundle`
  (`relay server/workers/clusters/routes.ts:261-277`): returns the current approved
  bundle — the M2 endpoint `render --check` fetches, with signatures rechecked
  (`relay skills/relay-cluster/SKILL.md:95-99`).
- `POST /infrastructure/v1/clusters/:installationId/revoke`
  (`relay server/workers/clusters/routes.ts:279-294`): the tool-side uninstall call (body
  `{version: 1, reason: "uninstall"}`). The hub's `revokeClusterFromTool`
  (`relay server/workers/clusters/lifecycle.ts:563`) runs, in one transaction under the
  tenant's environments lock: marks the installation revoked and clears its enrollment
  token, retires its incarnations, revokes every unrevoked worker grant of the installation
  through the normal grant-revocation path (receipt, bus keys, authority-loss stop and
  credential revocation of the current environment, audit), revokes any remaining worker bus
  keys, cancels start jobs, marks the installation's cluster environments revoked, writes an
  audit entry; afterwards the Router keys of those agents are revoked by the sweeper. So a
  stolen installation key can also uninstall (revoke) this environment at the hub: a denial
  of service, not an escalation.
- (The request-creation endpoint `POST /infrastructure/v1/installation-requests`
  (`relay server/workers/clusters/routes.ts:214-224`) is not key-signed; it only rejects
  other credentials.)

Calls the key co-authenticates on the agent's control channel. Agent registrations are
dual-signed: the installation key signs the payload and a fresh in-process incarnation key
signs it as well (`relay server/workers/installations/auth.ts:141-175`):

- `POST /infrastructure/v1/enrollment` (`relay server/workers/installations/routes.ts:71`):
  additionally requires the live one-use token
  (`relay server/workers/installations/auth.ts:268-269`); once the token is consumed, any
  other process is refused (`409 enrollment_consumed`,
  `relay server/workers/installations/auth.ts:298-302`).
- `POST /infrastructure/v1/incarnations` (`relay server/workers/installations/routes.ts:75`):
  leadership takeover; requires state `ready`
  (`relay server/workers/installations/auth.ts:340-346`). With a stolen installation key
  (plus a freshly generated in-process key, which anyone can generate) an attacker can
  register a new incarnation, advance the epoch, and retire the current incarnation
  (`relay server/workers/installations/auth.ts:347-366`). After that, the attacker's
  incarnation can sign all subsequent agent calls, and the legitimate agent becomes
  `stale_incarnation`.
- The ongoing agent calls — fence receipt `POST /infrastructure/v1/enrollment/fence`
  (`relay server/workers/installations/routes.ts:79`), identity
  `GET /infrastructure/v1/identity` (`relay server/workers/installations/routes.ts:82`),
  and health `pending`/`receipts`/`preflight`
  (`relay server/workers/clusters/routes.ts:299-332`) — are verified against the current
  incarnation key only (`relay server/workers/installations/auth.ts:519-524`), which is
  established solely through the installation-signed registrations above
  (`relay server/workers/installations/README.md:155-160`). A stolen installation key
  alone cannot sign them, but the takeover above transfers that authority.

After takeover, health `pending` returns check challenges, slots, expiries and bundle digests
(`relay server/workers/clusters/readiness.ts:380-411`), while the incarnation-signed
`POST /infrastructure/v1/offers/poll` delivers lifecycle instructions (including create/start),
typed launch intent, grant ID/revision/digest references and, for new launches, an initial
execution lease (`relay server/workers/operations/service.ts:559-617`,
`relay packages/infrastructure-agent/hub-operations.ts:18-24`,
`relay packages/infrastructure-protocol/operations.ts:24-98`,
`relay packages/infrastructure-protocol/kubernetes-intent.ts:68-98`).
Approved egress destinations are readable through the installation-key-signed `/bundle`
definition; they are not fields of health `pending` or launch intent
(`relay server/workers/clusters/egress.ts:230-268`,
`relay packages/infrastructure-agent/cluster-definition.ts:64`).
The infrastructure agent generates a one-use bootstrap token locally, registers only its hash,
and writes the token plus supervisor binding/lease into an immutable Secret; the hub does not
send connector, bus or Router credentials as that Secret's contents
(`relay packages/infrastructure-agent/bootstrap.ts:139-157,210-231,294-323`).
An attacker holding the incarnation can register and redeem bootstraps for new authorized
launches it receives, choose the connector credential whose hash the hub registers, and receive
the grant-scoped bus key and Router material when configured — obtaining credentials of agents
launched while it holds the channel and allowing it to run as those workers elsewhere
(`relay server/workers/bootstrap/service.ts:124-208,388-402`,
`relay server/workers/bootstrap/redeem.ts:24-30,66-154`,
`relay server/environments/enrollment.ts:290-310`).
It can withhold work and falsify receipts, but cannot independently approve new work/grants,
change the approved placement or egress definition, or acquire Kubernetes access through this
channel; hijacked launches remain subject to the hub's live grant, lease and revocation checks
(`relay packages/infrastructure-agent/hub-operations.ts:73-84`,
`relay server/workers/clusters/start-jobs.ts:272-278,493-506`,
`relay server/workers/bootstrap/redemption-authority.ts:93-143`).

What the key cannot do:

- No Kubernetes access. The hub holds no Kubernetes credential — pairing and verification
  exchange only public definitions and observations, and the hub deployment disables
  ServiceAccount token automount. The key authenticates to Relay, not Kubernetes; the agent's
  own Kubernetes traffic uses the projected ServiceAccount token under a strict allowlist
  (relay packages/infrastructure-agent/control-client.ts:145-164).
- No other installation. Tool calls verify against the public key of the installation named
  in the URL (`relay server/workers/clusters/routes.ts:251,269,287`); registration
  payloads must match the row's tenant, installation, cluster UID and control namespace
  (`relay server/workers/installations/auth.ts:141-153`); the enrollment token encodes
  tenant plus installation (`relay server/workers/installations/auth.ts:254-263`); one
  live installation per placement (`relay server/workers/installations/README.md:12`); and
  a revoked key cannot pair again (`relay server/workers/clusters/pairing.ts:271-310`).
- No tenant admin actions. Every `/api/…` console route requires a browser session (viewer,
  operator or admin) (`relay server/workers/clusters/routes.ts:363-395`,
  `relay server/workers/installations/routes.ts:96-145`), and the machine/agent routes
  treat any `Authorization` header or cookie as a 401
  (`relay server/workers/clusters/routes.ts:118-121`,
  `relay server/workers/installations/routes.ts:66-70`,
  `relay server/workers/installations/README.md:63-66`). The key cannot approve or
  reissue installations, call the admin `/api/infrastructure/installations/:id/revoke`,
  resize slots, set egress destinations or use console agent-management actions. It **can
  revoke its own installation** through the tool uninstall endpoint above (denial of service),
  and a takeover can obtain credentials for new authorized worker launches as described above;
  neither grants authority over other installations.

## 6. Revoke and rotate

The owner revokes at the hub as an admin: `POST /api/infrastructure/installations/:id/revoke`
(`relay server/workers/installations/routes.ts:139-144`) → `revokeInstallation`
(`relay server/workers/installations/management.ts:333-415`). The body is
`RevokeInstallation {operationId, reason}` with `reason` one of `decommissioned`,
`suspected-compromise`, `recovery` or `other`
(`relay server/workers/installations/README.md:86`); admin membership is rechecked at
commit (`relay server/workers/installations/README.md:75`). The operation is idempotent
per (actor, operationId) (`relay server/workers/installations/management.ts:84-137`), and
revoking an already-revoked installation is a 409
(`relay server/workers/installations/management.ts:364-368`). There is no console
wording: the installations code ships no UI
(`relay server/workers/installations/README.md:191-194`); this is an admin API call.

What happens to running agents:

- The installation row is taken `FOR UPDATE`, so revocation waits for and then invalidates any
  in-flight authentication; state becomes `revoked` and the enrollment token hash/expiry are
  cleared (`relay server/workers/installations/management.ts:327-376`).
- Every incarnation is retired
  (`relay server/workers/installations/management.ts:377-380`), and every worker bus key
  minted under this installation is revoked
  (`relay server/workers/installations/management.ts:381-385`).
- All further agent authentication — enrollment, takeover, and every incarnation-signed
  control-channel call — fails 401 `installation_unauthenticated`
  (`relay server/workers/installations/auth.ts:305,337,527`).
- Tool-side `record` and `bundle` return 409 `installation_revoked`
  (`relay server/workers/clusters/routes.ts:252-256,270-274`); an open pairing request
  for that key is marked expired and the key can never pair again
  (`relay server/workers/clusters/pairing.ts:271-310`).
- What happens to running worker Pods after an administrator revoke
  (`POST /api/infrastructure/installations/:id/revoke` with reason `suspected-compromise`):
  agent authentication is blocked, so the infrastructure agent can no longer renew
  execution leases; each agent's Router key is revoked by the hub's sweeper
  (`relay server/workers/clusters/router-keys.ts:349-363`, authority withdrawn when the
  installation is revoked); each agent's container guard stops its harness when the
  lease expires (lease 300 s). The Pods themselves stay until the operator runs the
  explicit on-cluster teardown below; hub revocation and teardown are both required.

Rotation. There is no in-place key-rotation endpoint. The only credential reissue the code
provides is the enrollment token: `POST /api/infrastructure/installations/:id/enrollment-token`
(`relay server/workers/installations/routes.ts:126-135`,
`relay server/workers/installations/management.ts:247-315`) replaces an unused
(lost or expired) one-use token while the installation is still `approved`
(`relay server/workers/installations/README.md:85`) — it does not rotate the key. The
code's path to a new key is revoke + fresh approval: "Revoke the old installation
(`reason: recovery`), reconcile external inventory, approve a new record, and enroll with a
new installation key" (`relay server/workers/installations/README.md:169-185`). For suspected
compromise in this environment, follow this order:

1. Revoke at the hub through the admin API above with `reason: suspected-compromise`.
2. Remove the environment's Kustomization path/reference from Git, or suspend its Flux
   Kustomization, and confirm reconciliation has stopped so Flux cannot recreate old objects.
   Keep the old rendered directory available locally for teardown. With `spec.prune: false`,
   removing it from Git does not delete the live objects.
3. Explicitly delete the environment with kubectl, which does not depend on the hub:
   `kubectl --context <context> delete -k <old path> --ignore-not-found`, then
   `kubectl --context <context> delete namespace relay-<inst8>-control --ignore-not-found`.
   The second command also covers the connector-created control namespace if the rendered set
   is incomplete or already partly removed. Do not rely on `relay-connector cluster
   uninstall` here: the installation is already revoked at the hub (step 1), tool-signed
   calls then answer 409 `installation_revoked`, and whether uninstall completes in that
   state on a GitOps environment is not established. Keep `cluster uninstall` for a planned
   decommission, run while the installation is still valid (it revokes at the hub and deletes
   the recorded objects by UID, `relay connector/src/cluster/ops.rs:704-750`).
4. Confirm the old **cluster-scoped** ClusterRole and ClusterRoleBinding
   `relay-<inst8>-agent`, ValidatingAdmissionPolicy and ValidatingAdmissionPolicyBinding
   `relay-<inst8>-pod-contract`, control namespace, and all old slot namespaces (including s00
   and any retired slots) are gone; remove any survivors explicitly. Namespaced deletion does
   not remove cluster-scoped RBAC/admission objects. Runtime objects in (c) do not all carry
   the `relay-<inst8>-` prefix; deleting their namespaces removes them, including their Secrets,
   fence and Lease.
5. Run a fresh `cluster render` to a **new output/Kustomization path**. The connector generates
   a new key and installation ID (`relay server/workers/clusters/pairing.ts:290-310`), with
   fresh admin pairing approval and enrollment token
   (`relay server/workers/clusters/pairing.ts:873-884`). Review the new Flux PR, retain
   `spec.prune: false`, and check renderer v3 and placement before reconciling; then run
   `verify --apply` (`relay skills/relay-cluster/SKILL.md:82-93`).

## 7. Day-2 commands

Use **relay-connector v0.18.0 or later (renderer v3)** for every command below; older connectors
may reject `--placement-runtime-class` or render without placement. Before reconciling, confirm
`rendererVersion` 3 and the intended placement in `cluster verify` and the approval card
(section 3). Keep the same context and settings as the original render
(`relay-connector cluster render --url … --name ailab-k8s-1 --context … --slots 4
--output … --placement-runtime-class relay-gvisor`), except use the newly approved `--slots N`
when resizing. The generated README supplies the general workflow
(relay connector/src/cluster/render.rs); for this environment, `spec.prune: false` means
"commit the additions and deletions, reconcile" updates Git and applies desired objects but
does not delete retired live objects. The operator must remove those explicitly as below.

- After each reconcile: `relay-connector cluster verify --apply --name ailab-k8s-1` — adopts
  the reconciled object UIDs, deletes the enrollment Secret and reports to the hub. If the
  enrollment token expired before reconciliation, rerun render with `--refresh-enrollment`
  first (relay connector/src/cluster/render.rs).
- Pause: rerun the same render command with `--paused`, commit and reconcile, then
  `relay-connector cluster pause --name ailab-k8s-1 --delete-only`; Flux suspension alone
  stops nothing (relay connector/src/cluster/render.rs).
- Resume: rerun render without `--paused`, commit and reconcile, then
  `relay-connector cluster verify --apply --name ailab-k8s-1`; this restores approved quotas
  and `paused=false` by updating rendered objects, with no Flux deletion. Complete any pending
  shrink's explicit removal first; removed agents do not restart, and imperative resume or
  `--hard` is refused on a GitOps environment (relay connector/src/cluster/render.rs).
- Shrink: first an admin requests `POST /api/clusters/:installationId/resize` with the new
  slot count `N` and approves the resulting definition revision
  (`relay server/workers/clusters/routes.ts:422-432`,
  `relay server/workers/clusters/definitions.ts:179-210,252-285`). If the result is `draining`,
  finish draining the retired slots and obtain the approved revision before proceeding.
  Suspend Flux reconciliation, then run `relay-connector cluster verify --name ailab-k8s-1
  --prune-slots`: the renderer refuses to rerender while retired namespaces still exist
  (relay connector/src/cluster/revisions.rs). This command deletes only recorded Namespace
  UIDs absent from the newly approved bundle, cascading into their remaining namespaced
  contents (slot RBAC, NetworkPolicy, ResourceQuota, accepted system objects and runtime Secrets).
  It refuses any Pod or PVC and any other object not accepted by its ownership inventory,
  confirms zero creation quotas for PVCs and discovered resources except Events, rechecks
  emptiness, then deletes and waits for the namespace to disappear; a changed UID or
  unconfirmed fence leaves that namespace intact
  (relay connector/src/cluster/revisions.rs). It does not delete cluster-scoped objects or the
  still-approved control/slot namespaces. Then rerender with **`--slots N`**, commit additions
  and deletions **and `.relay-render-inventory.json`**, resume reconciliation on that Git
  revision, and run `verify --apply`. The explicit command already removed the retired slots;
  Flux with `spec.prune: false` only applies the remaining desired set
  (relay connector/src/cluster/render.rs, relay connector/src/cluster/revisions.rs).
- Check: repeat the same render command and settings with `--check` — no writes; it fetches
  the current approved revision from the authenticated M2 `/bundle` endpoint, rechecks every
  image signature and compares every byte and directory entry
  (relay connector/src/cluster/render.rs).
- `verify` and `render --check` compare object content and recorded UIDs, not field managers:
  Relay CI's GitOps smoke (`relay scripts/cluster-e2e-gitops.sh`) applies the rendered
  objects with a separate field manager (`relay-gitops-smoke`) and then runs `verify --apply`.
  Objects applied by `kustomize-controller` are accepted the same way.
