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

Three ownership sets. **Flux must never prune (a) or (c); do not "fix" them into Git and do not
delete them as drift** (operator decision, 2026-12-04).

### (a) Created directly by the connector — never in Git/Flux

All in `C = relay-<inst8>-control`:

- Namespace `relay-<inst8>-control` — persisted before pairing approval.
- Secret `relay-<inst8>-installation-key` — the newly generated Ed25519 installation key.
- Secret `relay-<inst8>-enrollment` — one-use enrollment token; deleted after enrollment.
- ConfigMap `relay-<inst8>-install-record` — object UIDs, settings and approved-bundle baseline.
- Ephemeral, pre-approval only: namespace `relay-<inst8>-np-probe` with its NetworkPolicy probe
  children, deleted by UID and confirmed gone.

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
the agent cannot apply the installation's RBAC, policies or Deployments. Flux namespace
pruning would cascade into these runtime objects, which is why they must stay out of the
rendered inventory.

## 3. Placement

The RuntimeClass `relay-gvisor` is managed by OpenTofu
(`kubernetes/infra/agent-nodes/relay-workers.tf`), not Flux: handler `runsc`, nodeSelector
`ailab.io/relay-worker-pool=true` + `ailab.io/runtime-gvisor=true`, toleration
`dedicated=relay-worker:NoSchedule`, and 80m CPU / 24Mi memory overhead per Pod. Only
`relay-worker-1` matches it in this cluster (operator decision, 2026-12-04).

The class is passed once, as `--placement-runtime-class relay-gvisor`, at render time
(operator decision, 2026-12-04). The connector reads the RuntimeClass and resolves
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

## 4. Accepted risk: control Deployments under runc on relay-worker-1

Accepted by the operator on 2026-12-04. The control Deployments `P-agent` (infrastructure
agent) and `P-egress-proxy` carry no `runtimeClassName` (runc) but inherit the
RuntimeClass's scheduling (selector + toleration), so both land on relay-worker-1, the only
matching node (operator decision, 2026-12-04). They are pinned by the connector's
`validate.rs` object checks, not by the VAP, whose binding selects slot namespaces only
(operator decision, 2026-12-04).

Reasoning:

- A gVisor escape to host root on relay-worker-1 already reaches every slot Pod's mounted
  bootstrap Secrets, because all slot Pods (s00…s04) run on that node (operator decision,
  2026-12-04).
- The same escape additionally reaches the installation key Secret and the agent
  ServiceAccount's projected token, both scoped to this environment: the key is a
  control-namespace Secret and the agent's Kubernetes RBAC is limited to a `kube-system`
  read, fence/Lease/ConfigMap operations in `C`, and Pod/Secret get/create/delete in the
  slots.
- The VAP still shapes every slot Pod (operator decision, 2026-12-04), and the hub holds
  no Kubernetes credential — pairing and verification exchange only public definitions and
  observations, and the hub deployment disables ServiceAccount token automount.
- The alternative — letting the Deployments fall through to the untainted control-plane nodes
  — would put hub-facing runc containers next to etcd (operator decision, 2026-12-04).

The residual risk (hub impersonation via the installation key; section 5) is managed by
revocation (operator decision, 2026-12-04). A separate control pool is a deferred, later
input (operator decision, 2026-12-04).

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

  Treat a suspected key theft as compromise of this environment's health reporting: revoke
  (below) and reinstall.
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
  incarnation key only (`relay server/workers/installations/auth.ts:513-517`), which is
  established solely through the installation-signed registrations above
  (`relay server/workers/installations/README.md:155-160`). A stolen installation key
  alone cannot sign them, but the takeover above transfers that authority.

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
  `relay server/workers/installations/README.md:63-66`). The key cannot approve,
  reissue or revoke installations, resize slots, set egress destinations or manage agents.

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
  on-cluster teardown (suspend the Flux source, then delete the environment's
  namespaces), so do both.

Rotation. There is no in-place key-rotation endpoint. The only credential reissue the code
provides is the enrollment token: `POST /api/infrastructure/installations/:id/enrollment-token`
(`relay server/workers/installations/routes.ts:126-135`,
`relay server/workers/installations/management.ts:247-315`) replaces an unused
(lost or expired) one-use token while the installation is still `approved`
(`relay server/workers/installations/README.md:85`) — it does not rotate the key. The
code's path to a new key is revoke + fresh approval: "Revoke the old installation
(`reason: recovery`), reconcile external inventory, approve a new record, and enroll with a
new installation key" (`relay server/workers/installations/README.md:169-185`). For this
environment that means: revoke at the hub, delete the old `relay-<inst8>-*` objects, then run a
fresh `cluster render` — the connector generates a new key, which yields a new installation ID
and new object names
(`relay server/workers/clusters/pairing.ts:290-310`), a new pairing code for admin
approval, a new enrollment token from `collect`
(`relay server/workers/clusters/pairing.ts:873-884`), and a new Flux PR (new Kustomization
path) that must reconcile before `verify --apply`
(`relay skills/relay-cluster/SKILL.md:82-93`).

## 7. Day-2 commands

All commands use the same context and settings as the original render
(`relay-connector cluster render --url … --name ailab-k8s-1 --context … --slots 4
--output … --placement-runtime-class relay-gvisor`); the generated README carries the same
text (relay connector/src/cluster/render.rs).

- After each reconcile: `relay-connector cluster verify --apply --name ailab-k8s-1` — adopts
  the reconciled object UIDs, deletes the enrollment Secret and reports to the hub. If the
  enrollment token expired before reconciliation, rerun render with `--refresh-enrollment`
  first (relay connector/src/cluster/render.rs).
- Pause: rerun the same render command with `--paused`, commit and reconcile, then
  `relay-connector cluster pause --name ailab-k8s-1 --delete-only`; Flux suspension alone
  stops nothing (relay connector/src/cluster/render.rs).
- Resume: rerun render without `--paused`, commit and reconcile, then
  `relay-connector cluster verify --apply --name ailab-k8s-1`; this restores approved quotas
  and `paused=false`, removed agents do not restart, and imperative resume or `--hard` is
  refused on a GitOps environment (relay connector/src/cluster/render.rs).
- Shrink: suspend reconciliation, then `relay-connector cluster verify --name ailab-k8s-1
  --prune-slots`; rerender, commit the additions and deletions, reconcile, then verify, and
  commit `.relay-render-inventory.json` too (relay connector/src/cluster/render.rs).
- Check: repeat the same render command and settings with `--check` — no writes; it fetches
  the current approved revision from the authenticated M2 `/bundle` endpoint, rechecks every
  image signature and compares every byte and directory entry
  (relay connector/src/cluster/render.rs).
- `verify` and `render --check` compare object content and recorded UIDs, not field managers:
  Relay CI's GitOps smoke (`relay scripts/cluster-e2e-gitops.sh`) applies the rendered
  objects with a separate field manager (`relay-gitops-smoke`) and then runs `verify --apply`.
  Objects applied by `kustomize-controller` are accepted the same way.
