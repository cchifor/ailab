# LLM Router — router.chifor.me

Current deployments use Gitea CI and reviewed GitOps changes; no llm-router
kubeconfig is required or issued. The source is merged in Gitea, mirrored to
GitHub, then reconciled by Flux. The initial manual deployment notes below are
historical. See the provider-naming release section for the current release and CI acceptance.

## Topology and authentication

Cloudflare proxied CNAME → existing locally managed `ailab` tunnel → `llm-router.llm-router.svc.cluster.local:80` → Node :8787.

The router owns mandatory bearer authentication on `/admin/v1/*` and `/v1/*`. The public SPA displays its sign-in screen; only `/health`, `/ready` and static assets are anonymous. This hostname is intentionally Access-free so standard OpenAI-compatible clients can authenticate with their API token, consistent with AILab's own-auth API convention. It is NOT a public inference relay. Trusted extension installation remains disabled. Only the offline mock account is enabled at initial deployment; no existing provider credentials or subscriptions were copied.

The administrator token is independently generated (48 random bytes) and stored in Kubernetes Secret `llm-router/llm-router-auth`, key `admin-token`. It is not in this repository, logs or the release archive. An authorized operator can retrieve it locally with:

```sh
kubectl -n llm-router get secret llm-router-auth -o jsonpath='{.data.admin-token}' | base64 -d
```

Enter it at the SPA; do not put it in a URL. It is privileged for both management and inference. Back up this Secret securely or rotate it deliberately; there is not yet an ESO/SOPS owner for it.

## Deployment

Manifests: `kubernetes/apps/apps/llm-router/` (wired into the apps Kustomization).

- One replica, `Recreate`; non-root UID/GID 1000, restricted Pod Security, dropped capabilities, no service-account token, read-only root filesystem, `/tmp` emptyDir.
- The application OCI image is pinned by digest in `router.yaml`; its CI receipt records the unchanged Node 26.10.0 base digest used for this release.
- [Deploy 13](relay-router-main-a13ea05-20261218.md) (2026-12-18, `a13ea05`) follows [deploy 12](relay-router-main-6b77f83-20261218.md) (`6b77f83`, #2457). Smart pool defaults and Codex family aliases are opt-in. [Clear any saved defaults before reverting](relay-router-main-a13ea05-20261218.md#rollback).
- The router requests 100m CPU and has a 4 CPU limit. See the [Claude run cap](#claude-run-cap-release-2026-10-13) for the memory request and limit, including session tmpfs. The pod may schedule on the existing `dedicated=agent` worker pool.
- `llm-router-data`: 5Gi RWO `qnap-iscsi`, mounted at `/data`, SQLite `/data/router.sqlite`. **Never move WAL onto NFS.**
- `router-releases`: 2Gi RWX `nfs-csi`, retained for legacy release archives and rollback only. It is no longer mounted into the live router. The CI-built OCI image carries application code and frozen production dependencies; there is no dependency install at startup.
- NetworkPolicy admits :8787 only from the `llm-router-edge` pods (cloudflared reaches the router through them). Egress permits cluster DNS, public HTTPS (RFC1918 excluded), seat hosts in the namespace on :8791, and the mgmt LAN `192.168.0.0/24` on the model-server ports only (8080, 8081, 18020, 11434, 1234, 8000; 8082 was dropped with the retired ailab llama-swap LXCs, 2026-12-08, ADR 0044).

### Legacy staged-release procedure

For the current Gitea CI image flow, see the Relay Assistant API image release below. The earlier PVC-based release procedure remains available for recovery: a staged release is a new directory on `router-releases`, never a change to a mounted one.

1. **Build** `dist` from the merged `cchifor/llm-router` main after **deleting `dist/` first**. The web build does not empty it, and old bundles pile up.
2. **Package** it: tar a directory named `router-0.1.0-<date>-<name>` containing `dist/`, `package.json`, `pnpm-lock.yaml` and `scripts/` (step 8 runs `scripts/validate-live.mjs` from the release; a release without it needs the script copied into the pod's `/tmp`).
3. **Stage** it:
   - Start the staging pod: `kubectl --context admin@ai apply -f kubernetes/apps/apps/llm-router/staging/router-stage.yaml`. It is not in the Flux kustomization.
   - Its `fsGroupChangePolicy: OnRootMismatch` keeps start-up to seconds. Without it the kubelet re-applied group ownership to every file on the NFS volume, which took up to 22 min.
   - Copy the tarball in, extract it under `/releases`, and run `npx -y pnpm@10.32.1 install --prod --frozen-lockfile --ignore-scripts --store-dir /releases/.pnpm-store`.
4. **Smoke-test against a copy of the live database.**
   - Back it up first with `VACUUM INTO /releases/.backups/<date>-pre-<name>/router.sqlite`, copying `router.secrets.key` and `plugins.yml` alongside.
   - Start the release on a spare port against a copy of that backup, with the production `ROUTER_PLUGIN_CONFIG`.
   - Check health, plugins, limits and anything new.
5. **Prune:** copy `staging/prune-releases.sh` into the pod and run it with the new release's name and the current live one (which becomes the rollback). It is a dry run until `--apply`. It keeps those two releases and the newest five backups, deletes other release directories, and prunes the pnpm store.
6. **Delete** the staging pod, **before** rolling. It mounts the RWO volumes, and the Deployment is `strategy: Recreate`: if the staging pod is still up, the new router pod waits on a Multi-Attach error while the old one is already gone. That caused a 7-minute outage on 2026-09-27. The pod has required affinity to the pod labelled `app: llm-router`, so it is scheduled onto the router's node. Affinity applies only at scheduling: if the router moves afterwards, the staging pod stays where it is. With no router pod running (for example a restore), the staging pod stays Pending; replace the affinity with a `nodeSelector` for that node by hand.
7. **Roll** it: a PR here bumping `subPath` (and the source-commit comment beside it) in `router.yaml`. After merge, annotate `gitrepository/flux-system` and `kustomization/apps` with `reconcile.fluxcd.io/requestedAt`, then `kubectl rollout status`.
   - **Before merging**, take a baseline on the release that is still live: `kubectl --context admin@ai -n llm-router exec deploy/llm-router -- sh -c 'cd /app && node scripts/validate-live.mjs --baseline'` (see step 8). If the live release predates the script, copy it in with `kubectl cp` first.
   - Record the result so step 8 can be compared against it.
8. **Validate end to end on the live pod** (from `router-0.1.0-20260929-subs` on): `kubectl --context admin@ai -n llm-router exec deploy/llm-router -- sh -c 'cd /app && node scripts/validate-live.mjs'`.
   - It sends real requests through the router's own API as the administrator: Codex text, streaming, a tool call (never executed), images to a vision model and refused for a non-vision one, Claude streaming, and (from `router-0.1.0-20260929-images` on) one 512x512 image from `qwen-image-2.1-fast-cloud`, checked to be a PNG of that size served by the `qwen-image` account. The step-7 `--baseline` run never includes it (it reports the check as skipped: the older release has no images API). On the first roll that adds it, configure the `qwen-image` account and its routes (admin API) before this step; until then run step 8 with `--skip-images "image routes not configured yet"`.
   - Each check names the account and model that actually answered, taken from the request's trajectory.
   - At most 9 small requests and 3 minutes. It restores the one setting it changes (`visionModels` on `codex-2`).
   - Exit code 0 means all checks passed. Compare the output with the baseline from step 7.
   - **If the run is interrupted** (the exec is killed, or the pod restarts) before it prints its summary, the temporary `visionModels` setting may still be in place. Check `codex-2`'s `visionModels` in `GET /admin/v1/config`. If it differs from before the run, put it back with `update_account` in the chat, or revert that config change from the history (`config_history`, then `revert_config`).
   - **Never run it on the staging pod:** Codex logins must be used by one router only.
   - **cloud1 is off at night** (Qwen-Image is day-only, ADR 0033; on cloud1's llama-swap since 2026-11-07, on cloud2 before). The whole `pve` cluster powers off nightly, cloud1 included (cloudlab `scripts/cluster-power.sh`, README "Day/night"); the keep-warm watchdog only matters while it is up. An unreachable image server FAILS the image check: a firewall, route or deployment fault looks the same. When the server is off on purpose, say so: `--skip-images "cloud1 powered off (night)"` reports the check as skipped, with that reason. On cloud1 the image check loads the image model, which swaps out cloud1's resident qwen: the image unloads after 600 s idle, and only then can qwen load again (the keep-warm watchdog, or the next qwen request).

### Why a staged release rather than a new OCI image?

The current deployment identity could not read the registry push credential (OpenBao 403), and its own Gitea package upload was denied. Neither permission was bypassed. The initial deployment uses a digest-pinned public Node image plus the already-built release on read-only storage. A multi-stage Dockerfile is supplied in the application source for migration to a dedicated immutable image once an authorized build identity is available.

The exact deployed release, including production `node_modules`, was exported as `/workspace/llm-router-runtime-0.1.0.tar.gz` in the deployment session. Preserve that artifact and the source archive outside the session workspace. Restoring a fresh cluster requires restoring/staging the versioned release directory and the authentication Secret **before** applying the Deployment; Git alone does not contain the runtime payload. Never modify a mounted release directory in place: stage a new version, verify it, then change the `subPath` and roll the singleton.

## Cloudflare and GitOps ownership

- Tunnel ingress belongs to `kubernetes/apps/apps/edge/cloudflared.yaml`, not Terraform's remote-tunnel configuration. The `chifor.me/config-revision` annotation is bumped so both connectors roll after the route changes.
- DNS is a proxied CNAME `router.chifor.me` → `f93d9a6a-5172-43d3-8bef-13460ea7607b.cfargotunnel.com`, created with the existing scoped DNS token. No other DNS records were changed.
- `kubernetes/infra/cloudflare/variables.tf` includes `router`; `router-import.tf` adopts record `c54e2ae4bd38fa150c2f5928967478ae` into the operator's existing local state. Do not apply a new empty Terraform state against the whole estate.
- AILab `main` is protected. The deployment agent cannot push/merge main. Merge the deployment PR through the existing review gate; Flux then adopts the application resources and rolls the tunnel. Do not suspend shared reconciliation or patch the live tunnel to evade that gate.
- Before the PR merges, the application can be healthy internally while the public hostname returns the tunnel's catch-all 404. DNS creation alone does not expose the origin.

## Upgrades: edge hold and drain

The router is a single replica on an RWO volume (`Recreate`), so every rollout has a gap with no router pod. The
`llm-router-edge` Caddy proxy hides that gap from clients. Manifests: `kubernetes/apps/apps/llm-router/edge.yaml`.
Design: llm-router `docs/design/live-status-and-upgrades.md`, section 5a.

**Status: the edge is on the tunnel.** The `router.chifor.me` rule in `edge/cloudflared.yaml` points at
`llm-router-edge`, so all public traffic passes through the hold. If the router looks unreachable, check the edge
pods first (`kubectl --context admin@ai -n llm-router get deploy,pdb,svc llm-router-edge`).

**The path:** cloudflared (namespace `edge`) -> `llm-router-edge:80` (Caddy, 2 replicas, port 8080) ->
`llm-router:80` (container port 8787).

**What is held, and for how long:** Caddy retries dial failures and "no healthy upstream" every 250 ms, for 85 s,
or for 10 s on `/v1/images/*`. The 85 s cover the longest measured gap: 76–79 s on 2026-10-10/11, when the old
shutdown waited its full 60 s grace on open streams. The first rollout behind the edge still replaces such a pod.
With the router's drain the gap is about 50 s at most: 20 s drain, up to 12 s cleanup, up to 5 s for the journal's flush and the runtime's close, about 13 s to ready (35 s measured on 2026-10-12, with streams still running at the deadline). 85 s
also leaves room under Cloudflare's roughly 100 s time-to-first-byte for a held stream, which gets its first byte
(`: ok`) as soon as the router selects an account (the router already gives images a 90 s execution budget, and a longer hold would
let Cloudflare time out first). Active health checks poll the router's `/ready` every 3 s, with a 3 s timeout; two failures in a row mark it down, so a draining router (503 at once) is marked down within about 6 s, a hung one within about 9 s, and a recovered one is marked up within 3 s. (Until the follow-ups release of 2026-10-12, `/ready` waited behind the router's SQLite worker, and a heavy admin query such as the week usage took 2.7 s on 2026-10-11; with a 2 s timeout every Status page load marked the router down for about 2 s, which is why the timeout is 3 s. Since that release `/ready` asks the worker whether it is alive and moving (opened, not failed, no call waiting past 10 s) without a round trip, so admin queries no longer delay it; a hung worker turns it 503 after 10 s, so the edge marks the router down about 16 s after the first call the worker holds. The check cannot tell a hang from a long query, so an admin query that itself runs 10 s or more also turns `/ready` 503 until it ends; the edge then holds new requests (up to 85 s) while requests in flight continue. The slowest measured is 5.2 s (the Status page's usage under load); before that release any query over 3 s did this. The bound is `stallMs` in llm-router's `SqliteStore.responsive()`: raising it trades slower hang detection for longer admin queries. The interval is not shorter than the timeout, so probes never pile up; a single slow probe never marks the router down, as that takes two in a row.) A request that was never sent
(dial failure) is safe to hold and retry. After the router has accepted a request, Caddy may replay a GET within
`lb_try_duration`, but never a POST (its default retry match is GET-only), so a held POST was never sent.
Caddy's own readiness is a TCP probe, so it does not flap with the router.

**The router's drain:** on SIGTERM the router stops taking new work and drains in-flight requests for
`ROUTER_DRAIN_MS`. Streams still open when it ends are cut and recorded as `cancelled` with reason `SHUTDOWN`;
the router writes those journal entries before it exits (for at most 3 s; then `runtime closed in … ms`, `drained in … ms`).
Work found unfinished at the next start is marked "Interrupted by restart". A watchdog exits the process at
`ROUTER_DRAIN_MS` + 17 s (37 s), which must stay below `terminationGracePeriodSeconds` (60); the router refuses a
drain above 40000 ms (a 57 s watchdog).

**What clients see:**
- A request that arrives during the gap waits (up to the hold above) and is then served by the new pod. If the gap is
  longer than the hold (a router that takes more than 85 s to become ready, for example after a volume moves node),
  the request gets a 502 when the hold ends; Codex's request retries then wait again behind the edge.
- A stream cut by the drain makes Codex print `Reconnecting… n/5` and continue.
- A POST the router accepted and then lost to a reset (accepted-then-reset) reaches the client as a 502, because a
  sent POST is never replayed; Codex's request retries cover it. A GET in the same situation may be replayed by Caddy
  within `lb_try_duration`.
- A long non-streaming request held near the limit can still hit Cloudflare's edge timeout (about 100-125 s).
  That is the same as before the hold.

**How to check after a rollout:** read the router journal for the rollout window. There must be no `abandoned`
entries; only `cancelled` / `SHUTDOWN` for streams the drain cut.

**To restart the router** (for example to verify a drain), send its process SIGTERM inside the container:

```sh
# 1. PID 1 must be the router itself: this prints `node dist/apps/router/main.js`.
kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- sh -c 'tr "\0" " " < /proc/1/cmdline; echo'
# 2. Watch the drain, then signal it.
kubectl --context admin@ai -n llm-router logs -f deploy/llm-router -c router &
kubectl --context admin@ai -n llm-router exec deploy/llm-router -c router -- sh -c 'kill -TERM 1'
```

- **If PID 1 is anything else** (a shell or an init wrapper in a future image), signal the node process's own PID
  instead. Find it with its own exec, `kubectl ... exec deploy/llm-router -c router -- pgrep -f 'dist/apps/router/main[.]js'`;
  the `[.]` keeps the pattern from matching a wrapping `sh -c` command line. Then run
  `kubectl ... exec ... -- kill -TERM <pid>`. A wrapper that does not forward SIGTERM gives no drain and leaves the
  container running, and nothing reports it. The log must show `SIGTERM, draining`. Checked 2026-10-12: PID 1 is node,
  the image has `sh`, `kill` and `pgrep`, and that lookup prints `1`.
- **What happens:** the router drains exactly as on any SIGTERM. Its watchdog bounds that at `ROUTER_DRAIN_MS` + 17 s.
  Then it exits, and the kubelet restarts the container in the same pod (`restartPolicy: Always`, after a back-off of
  about 10 s), with the same volume.
- **What traffic sees:** the router closes its listener at SIGTERM, so new connections to the pod are refused from the
  start, and the edge holds them (dial failures are retried for up to 85 s), as in a rollout.
  - The pod stays in the Service until its readiness probe fails (`/ready`, 5 s × 3, so within about 15 s), while a
    rollout removes it soon after SIGTERM. The endpoints therefore change later, but clients are held all the same.
  - The edge's own health check marks the router down within about 6 s.
  - Once the new process is ready, the probe passes and the endpoint returns.
- **Probe events:** the liveness probe (`/health`, 10 s × 3) can fail during a long drain and log "will be restarted".
  The kubelet's kill is then a second SIGTERM, which the drain ignores (`SIGTERM while draining: ignored`). Its SIGKILL
  comes only after the 60 s grace, after the watchdog.
- **What to check:** the pod's RESTARTS count goes up by one, and `kubectl logs --previous` shows the drained process.
  The backgrounded `logs -f` ends when the drained container exits: run it again to follow the new process.
  The Deployment does not change, so Flux has nothing to undo, and no second router can start.
- **Not `kubectl rollout restart`:** it adds a `restartedAt` annotation to the pod template. Flux removes the
  annotation at its next apply of `apps`, which restarts the router a second time. This was seen on 2026-10-12 at 07:42
  and 08:51, about 10 minutes after each deliberate restart.
- **Not `kubectl delete pod`:** the ReplicaSet starts a replacement at once, outside the `Recreate` strategy. On the
  same node, that would run two routers on one SQLite volume while the old one drains.
- **Not scaling to 0 and back:** if Flux re-applies `replicas: 1` while the old pod still drains, the same second
  router starts.
- This procedure had not been exercised yet when it was written (2026-10-12).

**An edge rollout** lets open streams finish (Caddy `grace_period 90s`, `preStop` sleep 5, `terminationGracePeriodSeconds: 100`);
new connections go to the other replica (`maxUnavailable: 0`, PDB `minAvailable: 1`). If you change the Caddyfile
in ConfigMap `llm-router-edge-caddy`, bump the `chifor.me/caddyfile-revision` pod annotation in the same change, or the
pods keep the old config.

**Rollback:** in `kubernetes/apps/apps/edge/cloudflared.yaml`, change the `router.chifor.me` rule's `service:` back to
`http://llm-router.llm-router.svc.cluster.local:80` and change the pod-template annotation
`chifor.me/config-revision` (currently `"2026-10-11-llm-router-edge"`) to a new value, so both connectors roll.
The router NetworkPolicy no longer admits cloudflared on 8787, so in the same change add this rule back to the
`llm-router` NetworkPolicy's `ingress:` list in `kubernetes/apps/apps/llm-router/router.yaml`:

```yaml
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: edge
          podSelector:
            matchLabels:
              app.kubernetes.io/name: cloudflared
      ports:
        - protocol: TCP
          port: 8787
```

## Verification and operations

```sh
kubectl -n llm-router rollout status deploy/llm-router
kubectl -n llm-router get pods,pvc
kubectl -n llm-router logs deploy/llm-router --tail=30
curl -fsS https://router.chifor.me/health
curl -fsS https://router.chifor.me/ready
# Must return 401 without credentials:
curl -s -o /dev/null -w '%{http_code}\n' https://router.chifor.me/admin/v1/config
```

Pre-exposure checks passed inside the running pod: `/health`, `/ready` and SPA return 200; unauthenticated config/models return 401; authenticated Responses works with the offline `demo` model. Backend tests: 103; browser tests: 13; compiled production smoke and dependency audit passed before staging.

For backup, use SQLite's online backup API or stop the singleton and copy a consistent database together with any WAL; do not copy only a live `.sqlite` file. Retain the release archive and authentication Secret separately. The data PVC's storage class uses Retain, but neither that nor this manifest proves an offsite restore drill. Single-authority availability and live subscription integration remain explicit limitations of the first implementation.


### One-shot network preflight for the admin bridge (done, removed)

AILab#901 ran `router-network-preflight-20260927` in production under the router's own
NetworkPolicy. It completed on 2026-09-28 at 00:24Z with
`{"cluster_dns":true,"registry_dns":true,"registry_https":true,"pnpm_archive_integrity":true,"result":"passed"}`.
That was the recorded release-gate evidence #900 asked for. The Job, its kustomization entry and the
extra `llm-router-preflight` value in the NetworkPolicy selector were removed on 2026-09-29, once the
result was recorded here. For another run, re-add it from #901 under a new versioned Job name.


## Relay Assistant API image release (2026-10-02)

Gitea CI in `cchifor/relay` now publishes the runtime through the existing
organization registry identity. The input archive contains merged router source
`0013627e5c6511b21066ea8dea803ab4fde9f96a` (PR #65), a clean build and frozen
production dependencies. CI verifies archive SHA-256
`de1067351cc7bf5af27226de45fcc27b3e816700d0d07e6078f7fd530771bd49`, the source
marker, the offline production smoke, and the backup helper on the exact runtime
image. The runtime stays on the current Node 26.10.0 digest; this rollout does
not change its Node version. Image digests and source provenance are attached to
[Relay v0.2.0](https://git.chifor.me/cchifor/relay/releases/tag/v0.2.0) in the
`deployment-images-<run>.json` CI receipt.

The reviewed Flux Deployment runs the published image directly, with no code PVC
mount or package installation. `router-releases` and its previous
`router-0.1.0-20261002-clear` directory remain available for rollback. Persistent
SQLite, the existing authentication Secret, provider credentials and network
policy retain their current locations and ownership.

The Recreate strategy stops the old process before the `backup-before-relay`
init container runs. It uses SQLite VACUUM INTO to create
`/data/backups/pre-relay-api-20261002/router.sqlite`, copies `router.secrets.key`
and any `plugins.yml`, checks SQLite integrity and SHA-256, and atomically
publishes a COMPLETE marker. Retries verify the completed generation; corruption
fails startup. It does not contact providers or need a Kubernetes API token.
The backup remains on the data PVC and is local rollback material, not proof of
an offsite backup. Preserve the external authentication Secret separately.

This release preserves `/clear` and adds eligible model/route capabilities and
bounded authenticated PNG edits at `/v1/images/edits`. There is no router schema
or credential change. After normal protected-main review and Flux rollout,
verify public readiness, the new SPA assets and authenticated capability
discovery with Relay's existing scoped key (`x-agent-id: relay-assistant`), then
roll Relay. A failed init backup keeps the new router stopped: inspect storage
and restore only through the established recovery procedure. Application rollback
uses the previous Node image and code subPath via a reviewed PR; never rewrite
a live directory or run a second control plane against the same database.

Published by [Gitea CI run 57525](https://git.chifor.me/cchifor/relay/actions/runs/57525):
`registry.chifor.me/llm-router/router@sha256:12697b84cc68e097b7dc11e570ad8a192cd1220881fb324e2a5b8e468c3aa30e`.

The registry permits anonymous OCI pulls (`ansible/roles/registry_zot` read
policy). The exact router digest was exported with regctl using empty registry
and Docker credential configurations, verifying the manifest, config and all
layers; no imagePullSecret is required.

The dated `backup-before-relay` init container is removed after public acceptance.
The completed recovery generation remains on the data PVC, while future
restarts no longer depend on its retention or integrity. The cleanup causes
one more Recreate rollout; verify readiness again. Retain the recovery
generation until a newer consistent backup is validated, then prune deliberately
during maintenance.

### Router image `router-0.1.0-20261003-ui` (2026-10-03)

Web UI fixes only: scrollbars without arrow buttons (llm-router #69); History closes
on a press outside it, and a long page no longer slides the app up (#75). Source:
llm-router `release/router-20261003-ui` at `867272e581aa5d6357a7abadf6220ede922918ae`,
which is the live `0013627` plus those PRs' commits only: the later unreleased `main`
work (#66-#68, #70-#72, #76-#78) is not in it. The runtime archive
`router-0.1.0-20261003-ui.tar.gz` (SHA-256
`f6d748ec2c11f79ba8b0316f196622a0f3789ec75eb8cb9aa2b4f84723166010`, the same layout as
`router-0.1.0-20261002-relay`) is a v0.2.0 release asset; `releases.json` on the relay
branch `router-image-20261003-ui` names it (router entry only). Published by
[Gitea CI run 58874](https://git.chifor.me/cchifor/relay/actions/runs/58874):
`registry.chifor.me/llm-router/router@sha256:083ef7c7f931358b53e404b68b49c14a16d33eb6ecbcd55dd7e0968512cdb74b`
(receipt `deployment-images-58874.json`). Before the roll: a verified backup in
`/data/backups/pre-ui-20261003` (VACUUM INTO, integrity ok, key and plugins.yml) and a
`validate-live --baseline` (4/4). Rollback: the previous digest
`registry.chifor.me/llm-router/router@sha256:12697b84cc68e097b7dc11e570ad8a192cd1220881fb324e2a5b8e468c3aa30e`
(run 57525) with source-commit `0013627e5c6511b21066ea8dea803ab4fde9f96a`.


### Shared subscription routing release (2026-10-07)

Release `router-0.1.0-20261007-shared-routing` uses source
`0057394cf9d606c9648e885fa2f895d0f4362bd4` from
[llm-router #83](https://git.chifor.me/cchifor/llm-router/pulls/83).
It is based on the preceding production release and removes the caller ownership
restriction from subscription routing, setup, catalogs, administration and UI.
The same implementation is merged to main in
[llm-router #84](https://git.chifor.me/cchifor/llm-router/pulls/84).
Namespace, access-kind and route-scoped key authorization still apply. Claude's
existing single-turn/no-tools adapter capabilities are unchanged.

The runtime archive is `router-0.1.0-20261007-shared-routing.tar.gz`, SHA-256
`016202a5d9b6efb8cc1d61f41bf5be4139324889dc50bbf1928263f0d73d1108`, attached to
[Relay v0.2.0](https://git.chifor.me/cchifor/relay/releases/tag/v0.2.0).
The image publisher verifies the source marker and archive checksum, then runs
the compiled production smoke, backup tests and isolated migration test under
the same Node 26.10.0 base digest and restricted container settings.
[CI run 70582](https://git.chifor.me/cchifor/relay/actions/runs/70582) passed and
published image
`registry.chifor.me/llm-router/router@sha256:40478a235364dbf930c4b3d8d2e3d8defeaf271fb7eacedf813c3a6d7addc353`.
[The immutable receipt](https://git.chifor.me/cchifor/relay/releases/download/v0.2.0/deployment-images-70582.json)
records source and packaging commit `d4a2844e5684228c53dbfdb5789c2fdbc072d78f`.
Application validation: hotfix 941/941 tests; main 1,232 passed and one skipped;
typecheck, compiled production smoke and browser coverage passed. The known
architecture exception is unchanged (#79).

After the old singleton stops, `backup-before-shared-routing` runs the packaged
backup helper with `ROUTER_BACKUP_LABEL=pre-shared-routing-20261007`.
It creates and verifies `/data/backups/pre-shared-routing-20261007`, including
SQLite, the encryption key and any plugin composition file. A second init
container runs `deploy/check-router-upgrade.mjs` against a temporary copy of that
backup. It boots only storage and configuration: no provider plugins, saved
extensions, network listeners or token refresh. It checks that only obsolete
account owner fields and token bindings are removed, the configuration revision
advances once, routes and encrypted credentials are preserved, and a second
startup is idempotent. Either init failure prevents application startup. The
application then applies the same migration to its normal database.

Deployment and acceptance use CI/GitOps:

1. The image publishing workflow produces an immutable digest and receipt.
2. A reviewed AILab PR pins it; CI and the protected merge gate run normally.
   Gitea mirrors main to GitHub and Flux reconciles the change.
3. `.gitea/workflows/router-acceptance.yaml` runs on main changes to the router
   manifests (or workflow dispatch). `scripts/check-router-rollout.py` reads the
   existing LAN Prometheus API, rejects scrape samples older than 90 seconds,
   and requires exactly one Ready router on the expected image, successful init
   checks while configured, and successful completion of the configured canary.
   It also checks public health/readiness and the unauthenticated 401. CI has no
   Kubernetes credential and no router administrator token.
4. The temporary GitOps Job `router-shared-routing-20261007` runs the packaged
   `validate-shared-routes.mjs` against the live service. It waits for the exact
   release's web document and readiness before testing. The existing
   `llm-router-auth` Secret is referenced only inside the cluster. The Job has no
   service-account token, persistent volumes or external egress. A temporary
   NetworkPolicy admits only its connection to the router and DNS.

The canary creates a temporary key scoped to the `claude` and `codex` routes,
checks visibility, requests streaming Chat Completions and nonstreaming
Responses, and verifies the serving provider in each trajectory. It fails if a
fallback masks a broken route and revokes its temporary key in cleanup. It runs
once, with no Job retries and a 420-second deadline; no TTL is set because Flux
would recreate the Job and repeat the calls. The script has its own 240-second
request deadline and 15-second cleanup timeout. Its success/failure is recorded
in Prometheus and sanitized request/cleanup receipts in Loki under
`{namespace="llm-router", container="canary"}`. Read Prometheus at
`http://192.168.2.41:30090` and Loki in Grafana (`docs/runbooks/log-store.md`,
"Read the logs").
A process killed without cleanup can leave a key active for at most one day;
revoke its `shared-route-canary-` name prefix through the admin UI if needed.

The backup helper never overwrites a completed generation. Pod recreation with
the same backup label rechecks its COMPLETE marker, SQLite integrity and file
hashes, and reuses it; the migration check uses a fresh temporary copy. The
original pre-upgrade recovery set remains intact. A corrupt backup prevents
startup. Remove the dated init containers after acceptance so later Pod starts
do not depend on that generation's retention.

Production rollout evidence on 2026-10-07: pod `llm-router-6c644f6fbd-hk2lg`
was Ready on the pinned image; both init containers completed. Loki recorded
`Router SQLite backup and associated files verified: pre-shared-routing-20261007`
and the successful isolated migration/idempotence check. Public web asset names
matched the release, `/health` and `/ready` returned 200, and unauthenticated
admin config returned 401. Live acceptance also passed in GitOps Job
`router-shared-routing-20261007` (pod `router-shared-routing-20261007-mvh7k`),
with the CI observer at [run 70799](https://git.chifor.me/cchifor/ailab/actions/runs/70799).
The temporary client key was revoked. Each response's trajectory confirmed the
expected serving provider:

| Route | Protocol | Serving account | Trajectory |
| --- | --- | --- | --- |
| claude | streaming Chat Completions | claude-3 | dd2d8e53-4f24-4f40-8676-df45844aab36 |
| claude | Responses | claude-4 | d5f1246f-f124-4259-be18-294c6321ee5c |
| codex | streaming Chat Completions | codex | 01257e95-8577-4083-8ca9-bf91d3e6fd6b |
| codex | Responses | codex-2 | dee8e508-365f-4633-8142-c31d9aef30a2 |

The acceptance Job, its temporary network rules and dated init containers are
removed after this result. The verified backup remains on the data PVC. The
reusable CI workflow remains, and verifies the new Ready Pod has the expected
image and the current init-container composition; the old pre-cleanup Pod cannot
satisfy that check.

Rollback requires the matched pre-upgrade state as well as the old image, since
the old release enforces the removed fields. Through the existing GitOps review
and recovery procedure, stop the singleton, retain a consistent post-upgrade
snapshot, and restore the verified pre-upgrade SQLite/key/plugins set while no
router process is running (remove stale WAL/SHM sidecars only after shutdown).
Restore image
`registry.chifor.me/llm-router/router@sha256:083ef7c7f931358b53e404b68b49c14a16d33eb6ecbcd55dd7e0968512cdb74b`,
source annotation `867272e581aa5d6357a7abadf6220ede922918ae`, release annotation
`router-0.1.0-20261003-ui`, and remove both new init containers before restarting.
This restores application state to the backup timestamp; check any credentials
that rotated after that timestamp and reauthenticate if necessary.

For a future release, add a new uniquely named canary Job and remove it through
a CI-reviewed cleanup after recording its result. Retain the verified recovery
generation until a newer consistent backup has been validated. The existing data PVC, authentication Secret and network
policy remain in place.


## Plugin-settings release (2026-10-07)

`router-0.1.0-20261007-plugin-settings` deploys merged llm-router main
`6ebe437da928efcb50b6bbcfbb187802fb3fa00b` ([PR #85](https://git.chifor.me/cchifor/llm-router/pulls/85)).
Plugin rows expand into schema-backed settings; Claude has a live Print/SDK-resume
selector. Print remains the default. SDK-resume requires Claude CLI 2.1.281 or
2.1.283; existing accounts must explicitly enable tools. Deployment-owned settings
remain locked. No provider account, credential or transport selection is changed
by this rollout. This release includes the agent and web refactors already merged
on main after the previous focused release; it does not add a SQLite schema migration.

[Source CI 71407](https://git.chifor.me/cchifor/llm-router/actions/runs/71407) passed
unit/integration, browser, production build and real pinned Claude CLI loopback
checks. [Image CI 71420](https://git.chifor.me/cchifor/relay/actions/runs/71420) verified
the frozen production archive, production smoke, the read-only settings canary
against an offline router, backup integrity and isolated migration fixtures under
the exact image's non-root/read-only container constraints.

- Image: `registry.chifor.me/llm-router/router@sha256:0c1f9af1d3e0ee8bccc34a87ddd204d6500864c124e13844cd8346a81a127d44`.
- Runtime: unchanged Node 26.10.0 digest `sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0`.
- Archive SHA-256: `6f904242d1e22c0ccfe80a3c91fdf4b856e012fea63222be4c8f86713d3f74fe`.
- [Immutable image receipt](https://git.chifor.me/cchifor/relay/releases/download/v0.2.0/deployment-images-71420.json).

After the old singleton stops, `backup-before-plugin-settings` captures SQLite,
`router.secrets.key` and `plugins.yml` in `/data/backups/pre-plugin-settings-20261007`.
The next init container checks an isolated copy twice, asserting preserved router
configuration and encrypted credentials. Neither check starts provider plugins.
A failure prevents the new process from starting. The external admin Secret is
retained separately; the local backup is not an offsite recovery guarantee.

The one-shot `router-plugin-settings-20261007` Job waits for this exact release's
SPA and readiness, then verifies all installed plugins' configuration views,
ETags, no-store responses, authentication refusal, both Claude transport choices,
active Print, restart modes, router-owned settings and deployment locks. It makes
only GET requests and logs no credentials or configuration bodies. Its token
stays in the existing in-cluster Secret reference. The temporary NetworkPolicies
allow only DNS and router traffic, with no Kubernetes API access or data mount.

The existing **Router rollout acceptance** CI workflow observes the pinned image,
successful init checks and canary Job through fresh monitoring samples, plus
public readiness and unauthenticated management refusal. It needs no kubeconfig.
After acceptance, remove the dated init containers, canary and temporary ingress
through a reviewed cleanup PR; preserve the completed backup. Verify the cleanup
rollout again. Record both CI results here.

Rollback uses a reviewed GitOps change to previous image
`registry.chifor.me/llm-router/router@sha256:40478a235364dbf930c4b3d8d2e3d8defeaf271fb7eacedf813c3a6d7addc353`
and its source/release annotations. Before rolling back after any settings edits,
review the saved `plugins.yml` against the previous version; restore the captured
composition if necessary, retaining the newer copy for recovery. Stop the singleton
before restoring persistent files and retain subsequent data deliberately.


Production acceptance passed in [CI 71438](https://git.chifor.me/cchifor/ailab/actions/runs/71438)
after [deployment PR #1128](https://git.chifor.me/cchifor/ailab/pulls/1128), merge
`245285233b98b97060be199c717a21cc8d44e2ca`. The new pod
`llm-router-54d8d687dc-fh58k` was Ready on the expected image; both init checks
completed. Loki recorded the verified `pre-plugin-settings-20261007` backup,
preserved accounts/routes/encrypted credentials and idempotent restart. The
one-shot Job passed all 41 plugin settings views at 2026-10-07 13:56:35 UTC,
with active Print, required authentication and deployment locks. Public readiness
and management refusal passed too. No production inference or settings writes
were used by this canary; SDK tools were tested with the real pinned CLIs against
loopback fixtures in source CI.

The dated init containers, completed canary Job and temporary network allowance
are removed after that acceptance. The immutable image, persistent backup and
reusable CI observer remain. The resulting Recreate rollout must pass the same
Ready/image/public checks with no init containers or canary expected.


## Provider-naming release (2026-10-07)

`router-0.1.0-20261007-provider-names` deploys merged llm-router source
`0974a7a00160ba1961fe4722af5c758f88610ea8` ([PR #86](https://git.chifor.me/cchifor/llm-router/pulls/86)).
Provider rows now identify API-key and subscription access. The external Claude
connector appears as `provider-claude-bridge`, described as connecting to an
external Claude Code service that manages the login and runs requests. Claude's
conversation choices appear as **Single-turn** and **Multi-turn**.

This is a presentation change: stable plugin IDs, provider kinds, saved transport
values, routes, credentials and the SQLite schema remain unchanged. The deployment
preserves the selected transport. There is no data migration or one-shot init/Job;
the existing verified backup remains available. The usual single-replica Recreate
rollout briefly interrupts service while replacing the pod.

[PR CI 71588](https://git.chifor.me/cchifor/llm-router/actions/runs/71588) passed
before merge. A clean merged-source build, frozen production dependency install,
production smoke and offline authenticated settings acceptance also passed locally.
[Image CI 71933](https://git.chifor.me/cchifor/relay/actions/runs/71933) validates the
exact image with all six provider display names, the bridge description, both
conversation labels and all 41 plugin settings views before publishing it. These
image checks use offline fixtures, without production configuration writes or
provider inference.

- Source: `0974a7a00160ba1961fe4722af5c758f88610ea8`.
- Archive SHA-256: `c5d26c6bd310b45b2b5cdef8e52fc957c132ef89d63d6a123c0d490424cf8acc`.
- Image: `registry.chifor.me/llm-router/router@sha256:598cd7e1b634bc652024aa7041e2ea7584df88caf6cb2e15fae0f044375d44ef`.
- Runtime: unchanged Node 26.10.0 digest `sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0`.
- [Immutable image receipt](https://git.chifor.me/cchifor/relay/releases/download/v0.2.0/deployment-images-71933.json).

The **Router rollout acceptance** CI workflow checks one Ready router on this
exact image, no init containers, public health/readiness and unauthenticated
management refusal. Public SPA and bundle hashes are compared to the packaged
release. No kubeconfig is used. The deployment PR records the resulting CI run
and acceptance receipt.

Rollback is an image/annotation revert through a reviewed GitOps PR to
`registry.chifor.me/llm-router/router@sha256:0c1f9af1d3e0ee8bccc34a87ddd204d6500864c124e13844cd8346a81a127d44`
(source `6ebe437da928efcb50b6bbcfbb187802fb3fa00b`, release
`router-0.1.0-20261007-plugin-settings`). Saved settings remain compatible with
that release; no database or composition restore is needed for this naming change.


## Codex-native routes release (2026-10-09)

`router-0.1.0-20261009-codex-native` deploys merged llm-router main
`d7c798db2f1e3c4785a69cf9b9970d72c8fce5f3`
([PR #87](https://git.chifor.me/cchifor/llm-router/pulls/87)). It lets the **Codex CLI** use the
router. Today it is the ailab dev workers (`dev-workers.md` § "Codex through the router").

**Why.** The CLI speaks the subscription backend's own Responses protocol: tools as
`additional_tools` input items, encrypted reasoning items, `include`, `prompt_cache_key`,
`reasoning.context`, `text.verbosity`. The router's Responses subset refuses it
(`400 UNSUPPORTED_PARAMETER: include`, measured 2026-10-09), and codex 0.160 has no Chat Completions
mode any more (`wire_api = "chat" is no longer supported`).

**What.** The api-openai setting `codexNative.routes` (in `ROUTER_PLUGIN_CONFIG`, `router.yaml`)
lists routes that serve `POST /v1/responses` as a pass-through:

- **Request:** the client's body goes to the route's Codex account as sent. The router sets the
  deployment's model, `store: false` and `stream: true`, forwards an allowlist of the CLI's
  session and client headers, and uses the account's own credentials.
- **Response:** every upstream SSE event comes back as it came, the backend's own failure events
  included. The router reads only the terminal event, for usage, the finish and the error code.
- **Engine features apply unchanged:** routing, admission, timeouts, cooldowns, plan limits,
  usage and the journal (`request.received` carries `native: codex-responses`).
- **Unlisted routes:** nothing changes for them.
- **Model names:** a route-scoped key that names a model (the CLI's `gpt-6-astra`) is served by
  the first of its listed routes whose every target serves exactly that model. A route of the
  requested name always wins over that mapping.
- **Body size:** bodies over 2 MiB, up to 32 MiB (the CLI resends the whole conversation each
  turn, images included; 16 MiB until 2026-12-19, `ROUTER_CODEX_NATIVE_MAX_BODY_MIB` in
  `router.yaml`), are admitted before they are read, and only for keys that may use a listed route.
  The 128 MiB body budget (`ROUTER_CODEX_NATIVE_BODY_BUDGET_MIB`) bounds the declared bytes in flight: the large-body
  pool is 115.2 MiB and one key may hold at most 57.6 MiB, so three 32 MiB bodies fit router-wide and one per key. A
  second full-size body from the same key gets 429 with Retry-After 5 (a chunked upload reserves the full cap). Parsing
  and re-serializing add memory beyond the declared bytes (about 0.8 GiB RSS at a saturated budget); see the comment in
  `router.yaml` before raising the budget.

**The routes and the account.** Six routes, one per model `codex-5` offers: `dw-gpt-6-astra`,
`dw-gpt-6-sol`, `dw-gpt-6-luna`, `dw-gpt-5.6-sol`, `dw-gpt-5.6-terra` and `dw-gpt-5.6-luna`. Each has:

- one target, `codex-5/<model>`;
- `maxAttempts: 1`, no fallback (encrypted reasoning only decrypts on the account that produced
  it);
- `timeoutMs` 300 s and `idleTimeoutMs` 600 s, and no `maxDurationMs`.

**What bounds a long Codex turn.** In the router, `timeoutMs` is only the wait **before any
output** (the first upstream byte), not a whole-request deadline. `idleTimeoutMs` bounds the
**silence between upstream bytes** once output has begun. With no `maxDurationMs`, nothing caps
the whole request, so a turn that keeps streaming runs as long as it streams.

On a stalled upstream the **CLI's own stream idle timeout (300 s) fires first**: the router's
`: keepalive` comments do not reset it. This was measured on 2026-10-09 with codex 0.154.0 and
0.160.0 through a local router whose fake backend sent `response.created` and then stalled, with
`stream_idle_timeout_ms` at 30 s. Both CLIs ended with `idle timeout waiting for SSE` after
32-33 s while the router kept sending keepalives every 15 s. The CLI's idle timer counts SSE
events, not bytes. The route's 600 s `idleTimeoutMs` therefore matters only for clients that do
not time out themselves.

The Cloudflare edge does not cut these streams. Its ~100 s limits are on the origin's first byte
and on silence between bytes. The router sends the SSE headers and `: ok` as soon as the attempt
is selected, then a `: keepalive` comment after every 15 s without a byte (README, "Streams start
at once"). The api-openai `imageProxy` 90 s deadline (requests carrying `cf-ray`) is applied only
by the image endpoints. Inference on `/v1/responses` passes no caller deadline (llm-router
`packages/plugins/api-openai/index.ts`: `proxied` is computed in `images()` only).

**State and order.**

- **Done before this rollout:** the six routes, created through `PUT /admin/v1/config`
  (revision 314), and the four workers' keys (`dev-worker-N codex (ailab dev worker, <ip>)`,
  expiring 2027-10-09, limited to the six routes).
- **Cutover, after this rollout's acceptance:**
  - account `codex-5` comes out of the shared `codex` route, back to the four accounts it had
    on 2026-10-07;
  - its `concurrency` goes from 1 to 6, so it serves only the dev workers.
- **Then, in the dev-worker PR:** the keys are seeded into OpenBao (`devworker-seeds.sops.yaml`)
  and the workers are switched.

Check the live state with `GET /admin/v1/config`: account `codex-5` and the `codex` route.

**Image.** Built from the merged source in the pinned Node 26.10.0 runtime image: frozen install,
build, production install, production smoke. Published by relay
`release/router-codex-native-image`.

- Archive `router-0.1.0-20261009-codex-native.tar.gz`, SHA-256
  `6cc278b18f80c31312f52d92bfbfcc1d62ebe89958051e6c6cf1a4914756bf50` (relay v0.2.0 asset).
- Image: `registry.chifor.me/llm-router/router@sha256:9f9661c8458479d9ed3b2915bd0be7bef73e6fa706f783d9410bad0fe8c0b49b`.
- [Image CI 75225](https://git.chifor.me/cchifor/relay/actions/runs/75225) (production smoke, plugin settings, backup and upgrade checks under the non-root/read-only constraints); [receipt](https://git.chifor.me/cchifor/relay/releases/download/v0.2.0/deployment-images-75225.json).
- Before release, the same build ran the real Codex CLI (0.153.4 and 0.160.0) on dev-worker-1 against the real subscription backend, through a local router on that host's own login (an access token only, never refreshed): a shell tool call, an `apply_patch` edit and multi-turn reasoning all completed.

There is no schema or data change, and no init container or canary. The usual single-replica
Recreate rollout briefly interrupts service. The **Router rollout acceptance** workflow checks the
pod and the public endpoints. End to end: a real `codex exec` on each dev worker
(`scripts/validate-codex-fleet.sh`). Locally, before merge: the real CLI through the router to a
fake backend replaying a captured stream.

**Rollback** is an image/annotation revert through a reviewed GitOps PR to
`registry.chifor.me/llm-router/router@sha256:598cd7e1b634bc652024aa7041e2ea7584df88caf6cb2e15fae0f044375d44ef`
(source `0974a7a00160ba1961fe4722af5c758f88610ea8`, release
`router-0.1.0-20261007-provider-names`). That release's settings schema is not strict, so it ignores
the `codexNative` key, but drop the key in the same PR anyway. The order:

1. **First** turn the dev workers back to their own logins: `dev_worker_codex_router_enabled:
   false`, converge, then `codex app-server daemon restart` per user.
2. Then revert the image.
3. Then delete the six `dw-*` routes, or at least keep the workers off the router until a native
   release is back. The previous release serves those routes with the Responses subset and
   answers the CLI with `400 UNSUPPORTED_PARAMETER: include`, so never re-enable
   `dev_worker_codex_router_enabled` against it.
4. Put `codex-5` back into the `codex` route if its capacity is wanted there.

## Per-key routing release: model mode (2026-10-09)

`router-0.1.0-20261009-model-mode` deploys merged llm-router main
`473c9e0f3bbf92659326a0122e1cb872665083b3`
([PR #89](https://git.chifor.me/cchifor/llm-router/pulls/89)). It is PR A of the design
`docs/design/per-key-routing.md` in llm-router. It lets each API key be routed on its own, with
routes that serve whatever model the agent names.

**What it adds.** **Model mode**: a request names the model it wants in `model`, and a route is
selected for it, either by the `X-Router-Route` header or by the key's new **`defaultRoute`**.

- **Any-model routes.** A route target may say `model: "*"`. It then serves the requested model on
  any account whose catalog lists it.
- **`models`** on a route is an allowlist. It bounds the route and its fallbacks.
- **`native: ["codex-responses"]`** on a route makes `POST /v1/responses` a Codex pass-through.
  - It replaces the `codexNative.routes` list in `router.yaml`, which still applies to routes
    without the field.
  - A config rule refuses native routes that would reach non-Codex accounts
    (`422 INVALID_NATIVE_ROUTE`).
- **New responses.**
  - `x-router-route` names the route that served.
  - `400 MODEL_NOT_SUPPORTED` comes before any upstream call, for a model the route chain does not
    serve.
  - `400 MODEL_REQUIRED` when an any-model route is named in `model`.
  - `404 ROUTE_NOT_FOUND`.
- **Route mode is unchanged.** Every request that names a route or a model by name behaves as
  before, including the dev workers' current keys and the six `dw-gpt-*` routes.

**State and order** (the per-key cutover for the dev workers, design §7). None of this is done by
this rollout.

1. After acceptance, through `PUT /admin/v1/config`, add:
   - route `sub-codex-5`: one target `codex-5` with model `*`, `native: ["codex-responses"]`, the
     same timeouts as the `dw-gpt-*` routes, `maxAttempts: 1`, and `models` set to the six models
     the `dw-gpt-*` routes serve. This keeps the per-key model set explicit. Done 2026-10-09:
     revision 655 for the route, revision 676 for `models`;
   - pointers `dw-1` … `dw-4` → `sub-codex-5`.
2. Issue four keys: `{routes: [dw-N], defaultRoute: dw-N, expiresInDays: 365}`.
3. Re-seed `dev-worker-N.json` in `devworker-seeds.sops.yaml`. The workers read the key live, so
   their Codex config does not change.
   - The workers' Codex sends the **model name**, not a route: the role pins
     `model = "gpt-6-astra"` (`dev_worker_codex_model`), and the CLI puts it in `model`.
   - With the new key, `gpt-6-astra` is not one of the key's routes and the CLI sends no header, so
     the request takes the key's `defaultRoute` `dw-N` in model mode.
   - Never set the pin to a route name: a route name in `model` is route mode, and a route outside
     `[dw-N]` would be refused with 403.
4. Verify that each worker's request resolved through its pointer:
   - in the journal, the trajectory has `model: gpt-6-astra` and `route: dw-N`;
   - its `routing.evaluated` route is `sub-codex-5`, served by `codex-5`;
   - the response carries `x-router-route: sub-codex-5`;
   - then run `scripts/validate-codex-fleet.sh dev_workers`.
5. Keep the old keys until after a soak, then revoke them.
   - Keep the six `dw-gpt-*` routes, and their `codexNative.routes` entries in `router.yaml`, for
     as long as a rollback to an image older than this release is possible. The rollback below
     needs them.

After that, repointing a worker is one change to its pointer (`dw-N`), for example to a pool. Pools
should wait for conversation placement (PR C).

**Image.** Built from the merged source in the pinned Node 26.10.0 runtime image: frozen install,
build, production install, production smoke. Published by relay `release/router-model-mode-image`.

- Archive `router-0.1.0-20261009-model-mode.tar.gz`, SHA-256
  `4912d861143192a23bcbf37a5ce14c57d4aa5b659c7b6801e9171fc1913ee00a` (a relay v0.2.0 asset).
- Image: `registry.chifor.me/llm-router/router@sha256:3a106b220aa2cbb6911f90edff698b93fec5628534a4ac4c7f57b8b081df8dd7`.
- [Image CI 76282](https://git.chifor.me/cchifor/relay/actions/runs/76282);
  [receipt](https://git.chifor.me/cchifor/relay/releases/download/v0.2.0/deployment-images-76282.json).
- Before merge: 1324 tests passed. The only failures were the known environmental ones (the image
  store's free-space guard, `claude-sdk` timing). Each of the eight tasks was reviewed, plus a final
  whole-branch review.

There is no schema change: new route and key fields are optional, and trajectories keep their
columns. The usual single-replica Recreate rollout briefly interrupts service. The **Router rollout
acceptance** workflow checks the pod and the public endpoints.

> **Superseded on 2026-10-11.** The old-keys rollback below no longer exists. The four pre-per-key dev-worker keys are
> revoked and the six `dw-gpt-*` routes are deleted (see "Claude tools and route cleanup (2026-10-11)"). To roll back
> the dev workers, repoint `dw-1` … `dw-4` to `fallback-codex` (see "Codex fallback route (2026-10-11)"). Every image
> since `router-0.1.0-20261010-placement` serves that route. It replaced `sub-codex-5` (`codex-5:*`), removed on
> 2026-10-11.
>
> **An image rollback older than `router-0.1.0-20261010-placement`, such as this section's own Rollback below, cannot
> serve `fallback-codex`.** The route needs conversation placement, so `dw-N` would get 503. Before such a rollback:
> 1. create a `priority` route with one Codex account, model `*`, `native: ["codex-responses"]` and the six-model
>    `models` allowlist (the old `sub-codex-5` shape: one account, so it does not depend on placement);
> 2. repoint `dw-1` … `dw-4` to it;
> 3. only then revert the image.

**Rollback.**
- **Before the cutover above:** an image/annotation revert through a reviewed GitOps PR to
  `registry.chifor.me/llm-router/router@sha256:9f9661c8458479d9ed3b2915bd0be7bef73e6fa706f783d9410bad0fe8c0b49b`
  (source `d7c798db2f1e3c4785a69cf9b9970d72c8fce5f3`, release `router-0.1.0-20261009-codex-native`).
- **After the cutover**, the older image ignores `defaultRoute` and the per-route `native`, and
  serves `*` targets to no one, so the new keys stop working. Its next config write also drops
  `models` and `native`.
  - **Precondition:** the older image passes the Codex protocol through only on routes listed in
    the manifest's `codexNative.routes`. The workers must therefore go back to routes in that
    list, the six `dw-gpt-*` routes, which must still exist.
  - **The Codex model pin never changes in either direction.** It stays `model = "gpt-6-astra"`
    (`dev_worker_codex_model`), and the CLI always sends that model name.
    - **What changes is the key.** A key limited to the `dw-gpt-*` routes, with no `defaultRoute`,
      is served by the **legacy Codex-native exact-model mapping** (#87, kept in every release since).
    - The mapping takes the first of the key's native routes whose every enabled target serves
      exactly the requested model: `gpt-6-astra` becomes `dw-gpt-6-astra`.
    - The router then journals that route name as the trajectory's `model`. That is why old-key
      traffic shows `model: dw-gpt-6-astra` even though the CLI sent `gpt-6-astra`.
  - **Before the old keys are revoked** (during the soak):
    1. Re-seed the old key values into `dev-worker-N.json` and let the provision Job write them.
    2. Check with `scripts/validate-codex-fleet.sh dev_workers` that each worker answers through a
       `dw-gpt-*` route. In the journal: `route` absent and `model: dw-gpt-6-astra`, from the
       mapping above.
    3. Then revert the image.
    4. Then remove `sub-codex-5` and the `dw-N` pointers.
  - **After the old keys are revoked:**
    1. Issue four replacement route-mode keys first, in the old shape:
       `{routes: [the six dw-gpt-* routes], expiresInDays: 365}`, with no `defaultRoute`.
    2. Seed and verify them as above.
    3. Then revert the image.
    4. Then remove `sub-codex-5` and the `dw-N` pointers.
    5. Then revoke the per-key `dw-N` keys.

## Per-key routing release: quota-aware routing and conversation placement (2026-10-10)

`router-0.1.0-20261010-placement` deploys merged llm-router main
`076dff0cc0e487c81fd6266d4ed75824fc3e00a6`. It contains PR B
([#92](https://git.chifor.me/cchifor/llm-router/pulls/92)) and PR C
([#93](https://git.chifor.me/cchifor/llm-router/pulls/93)) of the design `docs/design/per-key-routing.md` in
llm-router.

**PR B: routing follows each subscription's real limits.**
- The plan-limit readings the router already records become routing input on **every** route. They come from Codex
  reply headers, the Claude provider and the usage check (Status → "Check now", `/usage`).
- A full window rules its account out until the window resets.
- **Credits exception:** a full window whose reading shows usable credits keeps the account eligible. The `usage`
  strategy ranks it last. A `priority` route keeps sending to it while it is the first target.
- Claude per-family weekly windows bound only that family's model id. This includes `seven_day_overage_included`,
  which therefore never rules a whole account out.
- A reading counts only for the signed-in seat that recorded it.
  - Readings saved by an older image carry no seat stamp, so they **do not route** until the account's next reply or
    check.
  - The rollout therefore changes nothing at first; each account joins as it is next used or checked.
- Expected at rollout, from the 2026-10-10 readings:
  - `codex` and `codex-4` are at 100 % with no credits until 10-14 / 10-15. They leave the `codex`, `gpt-6-luna` and
    `default` rotations after their next reading, where today the upstream refuses them.
  - `codex-5`, the dev workers' `sub-codex-5`, is at 100 % **on credits**. It keeps serving, as today.

**PR C: conversation placement**, opt-in per route (`placement: "conversation"`, `placementIdleHours`).
- It keeps each Codex conversation (`thread-id`, else `prompt_cache_key`) on one subscription of a pool, so its prompt
  cache stays warm.
- If the bound account is busy, the turn is served elsewhere for that turn only. If it is gone, the conversation
  moves.
- On a `usage` route, an account spending credits while a sibling has quota counts as gone.
- Responses carry `x-router-placement: new|bound|inherited|spilled|moved`. The journal and
  `GET/DELETE /admin/v1/bindings` hold only a hash of the conversation id.
- **No route has `placement` at rollout**, so nothing changes until one opts in. Routes without it behave as before,
  including the `x-router-*` disclosure headers.

**Schema.** SQLite `user_version` 7 adds a `placements` table (`CREATE … IF NOT EXISTS`). The older image never reads
`user_version`: it only runs its own idempotent migrations and then sets the version to 6. So it starts on a v7 volume,
writes 6, and leaves `placements` untouched. Re-upgrading sets 7 again, with the rows intact.

Verified on 2026-10-10 by running the two workers in turn on one database file:
1. the new worker (`076dff0`): v7, one placement written;
2. the old worker (`473c9e0`): it starts, and the version is 6 with the table kept;
3. the new worker again: v7, the placement loads.

**The dev-worker pool is held.** The design's first pool was `pool-codex` over `codex-2`/`codex-3`/`codex-4`. It is
not created, for these reasons:
- Each of those accounts has concurrency 1 and serves the shared `codex`, `gpt-6-luna` and `default` routes. A pool
  would take those slots from other agents.
- On 2026-10-10, `codex-4` was exhausted until 10-15.
- `codex-5` now has concurrency 16, enough for the four workers.

Create a pool only from subscriptions dedicated to the dev workers. Then repoint ONE `dw-N` and watch it:
- `x-router-placement` mostly `bound`;
- `usage.cachedInputTokens` staying high across turns;
- the spill rate.

Only then move the others.

**Image.** Built from the merged source in the pinned Node 26.10.0 runtime image: frozen install, build, production
install, production smoke. Published by relay `release/router-placement-image`.
- Archive `router-0.1.0-20261010-placement.tar.gz`, SHA-256
  `e52b52e6b2d14ce240285f919081e644343d9d1cd3caa44f977fa08141b31c34` (a relay v0.2.0 asset).
- Image: `registry.chifor.me/llm-router/router@sha256:39517806cf64c29efb4d5b526720491dbed78d2ed684787d0be53bb49cabfce1`.
- [Image CI 77889](https://git.chifor.me/cchifor/relay/actions/runs/77889);
  [receipt](https://git.chifor.me/cchifor/relay/releases/download/v0.2.0/deployment-images-77889.json).
- Before merge: 1455 tests passed. The only failures were the known environmental ones (the image store's free-space
  guard, `claude-sdk` timing). Each task was reviewed, and each PR had a final whole-branch review with one fix wave.
- The usual single-replica Recreate rollout briefly interrupts service. **Router rollout acceptance** checks the pod
  and the public endpoints.

**Rollback.** Revert the image and annotations through a reviewed GitOps PR, to
`registry.chifor.me/llm-router/router@sha256:3a106b220aa2cbb6911f90edff698b93fec5628534a4ac4c7f57b8b081df8dd7`
(source `473c9e0f3bbf92659326a0122e1cb872665083b3`, release `router-0.1.0-20261009-model-mode`).
- The per-key keys, `sub-codex-5` and the `dw-N` pointers keep working: PR A's features are in both images.
- The older image ignores quota readings for routing, as before this release.
- Its next config write drops `placement` and `placementIdleHours` from routes. Remove those first if a pool exists,
  so that nothing depends on placement after the revert.

## Smart pools release (2026-10-10)

`router-0.1.0-20261010-smart-pools` deploys merged llm-router main `8786a3dcb2a44403a0730569abeb811b729cc563`
([#95](https://git.chifor.me/cchifor/llm-router/pulls/95)). The design is `docs/design/smart-pools.md` in llm-router.

**What it adds.** **Smart pools**: routes that spread their clients over every subscription that can serve them.
- **The `smart-pools` plugin** keeps one managed route per enabled pool (`managedBy: smart-pools`) in step with the
  accounts. The pools themselves are runtime plugin settings, editable in:
  - the settings editor;
  - `PATCH /admin/v1/plugins/smart-pools/config`;
  - the chat tools `list_pools`, `configure_pool` and `remove_pool`.
- **The `smart` strategy** chooses an account like this:
  - quota that would be lost at the next reset goes first;
  - accounts spending credits go last;
  - near-limit accounts (`reservePercent`) are held back;
  - busy accounts are discounted by load;
  - near-ties rotate.
- **`GET /admin/v1/pools`** shows each member's tier, score, load and reset.
- **The model-refresh fix:** the Codex model refresh no longer rewrites `*` targets or pools' routes. That bug had
  turned `sub-codex-5`'s `*` into `gpt-6-astra`.

**At start** the plugin writes one revision as `plugin:smart-pools` (`pools.synced`):
- `pool-codex` gets every Codex account, `*` targets limited to the six `dw` models, Codex-native and conversation
  placement.
- `pool-claude` gets every Claude account on `sonnet`.
- `pool-mixed` (Codex `gpt-6-astra` + Claude `sonnet`) ships **disabled**.

Nothing else changes, and nothing uses the pools until a pointer or key is moved to one.

**After acceptance** (each step through the admin API):
1. **Restore `sub-codex-5`'s target to `codex-5:*`.** It is the rollback route for the per-key keys.
2. **Repoint `dw-1` … `dw-4` from the stopgap `dw-pool` to `pool-codex`.**
   - Validate with `scripts/validate-codex-host.sh` on each worker.
   - In the journal, check `route: dw-N`, routing `pool-codex` with strategy `smart`, and `x-router-placement` mostly
     `bound`.
3. **Delete `dw-pool`**, the hand-built 2026-10-10 stopgap: `usage` and placement over codex-3, codex-2 and codex-5.
4. **`pool-mixed`.**
   - Run `scripts/smoke-pool.mjs` from an llm-router checkout, with `ROUTER_BASE_URL=https://router.chifor.me`,
     `ROUTER_ADMIN_TOKEN` read from `llm-router-auth`, and `SMOKE_POOL=pool-mixed`.
   - It smokes through a temporary `pool-mixed-smoke` route and key, and removes both even when interrupted.
   - Enable the pool only if it passes.

**Cutover done (2026-10-10, about 22:25 UTC):**
- **Release.** The image rolled out at 22:20. The start sync wrote one revision, 1259 (`pools.synced`, added
  `pool-codex` and `pool-claude`).
- **Revision 1260:** `sub-codex-5` restored to `codex-5:*`.
- **Revision 1261:** `dw-1` … `dw-4` repointed to `pool-codex`. All four workers pass `validate-codex-host.sh`. The
  journal shows `route: pool-codex`, strategy `smart`, codex-3 selected, and placement `new` then `bound`.
- **Revision 1262:** `dw-pool` deleted.
- **The `pool-mixed` smoke FAILED, so the pool stays off.** All 24 tool-carrying requests went to codex-3. Every Claude
  account is `tools_unsupported`, because the router's Claude provider runs `transport: print` (single-turn text, no
  tools).
- **What Claude clients get today, independently of pools.** A request that carries tools, on the existing `claude`
  route or on `pool-claude`, gets **400 `UNSUPPORTED_CAPABILITY`** ("No target of route … can serve this request:
  tools_unsupported"), with no fallback. Plain chat is served as before. Neither route can serve tool calls until the
  transport changes.
- **To enable Claude tools:** set the `provider-claude` plugin setting `transport` to `sdk-resume`. Use the router's
  plugin settings editor, or `GET`/`PATCH /admin/v1/plugins/provider-claude/config` (the `transport` value).
  - **From c0ba2db (deploy 11), editor saves of `provider-claude` are safe again for rollback to `16a1f62` (deploy 9)**
    on epoch 0 while `sessionStorage`, `thinking`, `contextManagement` and `promptCache` are off and `clientHints` is
    not `keep`. The editor omits each switch while off and saves it when on. **Before starting deploy 9**, check
    [the saved entry](relay-router-main-c0ba2db-20261218.md#rollback). Remove any of those four keys, even if false,
    and change `clientHints: keep` back to `drop`. Otherwise deploy 9 refuses the entry and every Claude seat answers
    429 even with the pod Ready.
  - **Deploy 10 (`a3234ec`) reads every save from c0ba2db.** Its own editor still writes `sessionStorage: false`
    on an unchanged save with storage off. On deploy 10 use [`claude_settings`](relay-router-main-a3234ec-20261217.md#the-settings-command)
    if deploy 9 is still the way back.
  - This is a global change for every Claude client. It is the owner's decision, recorded as pending on 2026-10-11.
  - After the change, re-run the smoke (`SMOKE_POOL=pool-mixed`) before setting `pool-mixed` to `enabled: true`.
- **Smoke cleanup.** The smoke creates a temporary pool `pool-mixed-smoke` (with its managed route of the same name) and
  a temporary key limited to that route. It removed both: "temporary key revoked" and "temporary pool pool-mixed-smoke
  removed".

**Rollback.** Revert the image through a reviewed GitOps PR to
`registry.chifor.me/llm-router/router@sha256:39517806cf64c29efb4d5b526720491dbed78d2ed684787d0be53bb49cabfce1`
(`router-0.1.0-20261010-placement`, source `076dff0`). **First**:
1. repoint anything that uses a pool. For the dev workers: `dw-1` … `dw-4` → `fallback-codex` (see "Codex fallback
   route (2026-10-11)"); the old image serves that route. Do not use `dw-pool`: it was deleted in revision 1262;
2. then turn every pool off (`configure_pool … enabled: false`, or `remove_pool`), so their routes go.

> **Changed on 2026-10-11.** Step 1 used to name `sub-codex-5` (`codex-5:*`, restored in revision 1260). That route
> was removed on 2026-10-11 and replaced by `fallback-codex`.

If you skip this, the old image:
- answers pool requests with 503 `STRATEGY_UNAVAILABLE`;
- drops the pool settings (its loader does not know the plugin);
- strips the pool routes' `managedBy` mark at its first **internal** write. Its own trusted writes (the Codex model
  refresh about 20 s after start, token renewals) save the whole configuration through the old schema, which drops the
  unknown field, and they skip the strategy check.
- refuses **administrator and chat-tool** writes until then: dropping the mark counts as changing a route whose
  strategy (`smart`) the old image does not know, so `STRATEGY_UNAVAILABLE`. After that internal write, writes that
  change a pool route itself (removing an account in it, for example) stay refused for the whole rollback.

So when the procedure was skipped, the pool routes reach the roll-forward unmarked. Rolling forward then adopts them
(strategy `smart`, every target `<pool>:<account>`) instead of reporting a collision, but restores the shipped pool
settings: re-apply any custom ones. With the procedure followed, there is nothing to adopt; the pools are re-created.

**The old image still carries the Codex model-refresh bug.** After a rollback, its refresh again rewrites `*` targets
on router-owned Codex logins to a fixed model, within about 40 minutes. That includes `fallback-codex`'s five
targets. The bug turned `sub-codex-5`'s `*` into `gpt-6-astra`, the model the workers pin. After rolling forward
again, re-pin `fallback-codex`'s targets to `*`.

**Image.**
- Archive `router-0.1.0-20261010-smart-pools.tar.gz`, SHA-256
  `b3a392a3ad4d4121c5be2dfa00e60fe022086a7338372fe5a20720425e5132a6` (relay v0.2.0 asset); relay branch
  `release/router-smart-pools-image`.
- Image: `registry.chifor.me/llm-router/router@sha256:6ff09174b0a57f9983fcd566bfb47ca61217d862d8c3cba43fbb73631ca816b6`.
- [Image CI 79636](https://git.chifor.me/cchifor/relay/actions/runs/79636);
  [receipt](https://git.chifor.me/cchifor/relay/releases/download/v0.2.0/deployment-images-79636.json).
- **Before merge:**
  - 1588 tests passed and 0 failed; typecheck and build passed; `check:architecture` reported only its known finding
    (llm-router issue #79, `packages/modules/inference/index.ts`).
  - Nine tasks were each reviewed, then a whole-branch review with one fix wave.
  - The reviewers proved a production-like first start writes only the two pool routes, and that a rollback cycle
    heals.

## Claude tools and route cleanup (2026-10-11)

**Claude multi-turn with tools.** On the owner's go:
- The `provider-claude` plugin setting `transport` is now `sdk-resume` ("Multi-turn"). Claude Code 2.1.281 is on the
  validated SDK list.
- `capabilities.tools` is `true` on all five Claude accounts (config revision 1273).
- Claude accounts now serve tool calls on the `claude` route, `pool-claude` and `pool-mixed`.

**`pool-mixed` passed the live smoke and is enabled** (revision 1278).
- Codex and Claude each served streaming and non-streaming tool calls.
- The smoke ran with `pool-mixed`'s `spread` temporarily at 1. At the default 0.2, Claude's fresher quota outscores
  Codex, so a sequential smoke never reaches Codex. `spread` was restored to 0.2 before the pool was enabled.

**Unused routes removed** (revision 1280; the evidence is 7 days of `GET /admin/v1/stats?hours=168`, plus every
reference from pointers, fallbacks and active keys):
- `claude-5-test`: a test route. 1 request, on 10-07; nothing references it.
- The six `dw-gpt-*` routes: legacy Codex-native routes for the pre-per-key dev-worker keys. `dw-gpt-6-astra` was last
  used on 10-09 18:00, just before the per-key cutover; the other five were never used.
- Their four keys (`key_aa2543746716`, `key_43132b508eaa`, `key_65e07ec0f75a`, `key_b06fc4e10a3c`) were revoked first.
  They could reach only those routes.

The rollback described in "Per-key routing release: model mode" (going back to the old keys and the `dw-gpt-*` routes)
**no longer exists**. The supported rollback is `dw-N → fallback-codex`, which every image since
`router-0.1.0-20261010-placement` serves (see "Codex fallback route (2026-10-11)").

**Kept, though lightly used:**
- `claude` (6 requests in 7 days; the router agent's binding uses it);
- `qwen-image-2.1-cloud` and `qwen-image-2.1-fast-cloud`, which the TrueSwarm key scopes;
- `default`, the router's default pointer;
- `sub-codex-5`, then the `dw-N` rollback target. It was removed later that day (revision 1299) and replaced by
  `fallback-codex`.

**Leftover, now gone:** `router.yaml`'s `api-openai.codexNative.routes` listed the six deleted `dw-gpt-*` names (a
harmless membership check). It was dropped with the next digest bump, in "Activity source release (2026-10-11)"
below, so the router restarted only once.

## Activity source release (2026-10-11)

`router-0.1.0-20261011-activity-source` deploys merged llm-router main `cf6e0a23d23d12902ebbc3a2fe9677d3f24bafbe`
([#96](https://git.chifor.me/cchifor/llm-router/pulls/96)).

**What it adds.** The Activity page shows who made each request:
- the **Source** column carries the API key's name (e.g. `dev-worker-3 codex per-key`, with `(revoked)` or `(expired)`
  when that applies), resolved within the row's namespace;
- **Route** is the route the caller entered (`dw-3`);
- **Model** is the model asked for (`gpt-6-astra`);
- **Source** and **Route** filters run on the server (`GET /admin/v1/trajectories?principal=…&route=…`);
- the detail header reads `gpt-6-astra · from dev-worker-3 codex per-key via dw-3 → pool-codex`.

The responses only gain `source: {id, name, kind}`; no key hash or prefix is exposed. There is no schema change: the
filters use the existing `principal_id` column and the stats' `COALESCE($.route, model)` grouping.

**Also in this rollout:** `router.yaml` drops `api-openai.codexNative.routes`, the six `dw-gpt-*` names deleted on
2026-10-11. Codex-native pass-through is a per-route `native` setting (`fallback-codex`, `pool-codex`).

**Image.**
- Archive `router-0.1.0-20261011-activity-source.tar.gz`, SHA-256
  `b312f7fdfe7a47aac8beb72f695a5a43eaba5955af1a3e3fed96dba742aff8f1`; relay branch
  `release/router-activity-source-image`, [run 80376](https://git.chifor.me/cchifor/relay/actions/runs/80376).
- Image `registry.chifor.me/llm-router/router@sha256:33b4298abd96062003cf8cd30fac023eccc4ae82032d3c7b49fc91a62db37e2e`.
- Before merge, 1600 tests passed and 0 failed; typecheck and build passed; `check:architecture` reported only its
  known finding (#79).

**Rollback.** Revert, in `router.yaml`, the image digest and both pod-template annotations together, so the rolled-back
pod advertises the right release:
- `image: registry.chifor.me/llm-router/router@sha256:6ff09174b0a57f9983fcd566bfb47ca61217d862d8c3cba43fbb73631ca816b6`
- `chifor.me/source-commit: 8786a3dcb2a44403a0730569abeb811b729cc563`
- `chifor.me/release: router-0.1.0-20261010-smart-pools`

Nothing else is needed: the pools are unchanged, and the dropped `codexNative` list named only deleted routes, so it
need not come back.

## Codex fallback route (2026-10-11)

**Why.** The dev workers' pointers `dw-1` … `dw-4` target `pool-codex`, a smart pool that depends on the `smart-pools`
plugin. `fallback-codex` is where to repoint them if that plugin is turned off or misbehaves, or if the image is rolled
back to one older than `router-0.1.0-20261010-smart-pools`.
- It needs no plugin. The `usage` strategy, `*` targets and conversation placement are served by every image since
  `router-0.1.0-20261010-placement` (the PR B+C release, image `39517806`).
- Unlike the old `sub-codex-5`, it follows quota across all five Codex accounts instead of spending codex-5's credits.
  - All five targets stay eligible. `access: ["subscription"]` is the account class (subscription, not API or
    local), not credit state.
  - On a `usage` route, an account serving on credits (a full window with usable credits) ranks last. It is used only
    when no other target has included quota left (`packages/modules/placement` QUOTA_RANKED).
  - So codex-5, on credits until 10-14, is the last resort, not excluded.

**Revision 1298** added route `fallback-codex`:
- strategy `usage`, `access: ["subscription"]`, `maxAttempts: 2`;
- five any-model targets, `fallback-codex:<account>` for `codex`, `codex-2`, `codex-3`, `codex-4` and `codex-5`, each
  with model `*`;
- `native: ["codex-responses"]` and `placement: "conversation"`;
- `models`: the same six-model allowlist as `pool-codex`;
- `timeoutMs` 300000, `idleTimeoutMs` 600000.

**Smoke test.** Through a temporary key bound to the route (`defaultRoute: fallback-codex`), revoked afterwards:
- chat completions were served by `codex`;
- a native `/v1/responses` stream was served by `codex-2` and completed.

**Revision 1299** deleted route `sub-codex-5`, the previous rollback target. It was a `priority` route over `codex-5:*`
only, and `codex-5` is on credits until 10-14. No key or pointer referenced it.

**To use it,** repoint `dw-1` … `dw-4` → `fallback-codex` (`PUT /admin/v1/config`, or the chat's `/point dw-N`).
Nothing changes on the workers. Before an image rollback to `39517806`, do this first: see "Smart pools release
(2026-10-10)", **Rollback**.

**Caveat.** The pre-smart-pools image (`39517806`) still carries the Codex model-refresh bug. Within about 40 minutes it
rewrites `*` targets on router-owned Codex logins to a fixed model, `fallback-codex`'s five included. After rolling
forward again, re-pin `fallback-codex`'s targets to `*`. The same caveat applied to `sub-codex-5`.

## Live status and upgrades release (2026-10-11)

`router-0.1.0-20261011-live-status` deploys merged llm-router main `1a7bb7e85d4053daef8771df18fc10d047c791e6`
([#97](https://git.chifor.me/cchifor/llm-router/pulls/97)). Design: llm-router
`docs/design/live-status-and-upgrades.md`.

**What it adds.**
- **Status, time window:** the stats cards take a window of 30 min, 1 h, 3 h, 6 h, 12 h or 24 h
  (`GET /admin/v1/stats?window=…`, 24 buckets aligned to the clock). The week usage card stays on 7 days.
- **Status, live serving:** each route shows the account serving it right now in bold green with "N running", then
  "served N s ago", from `GET /admin/v1/live`. The page polls it every 5 s while it is visible.
- **Running** is an accent pill that pulses, in the Activity list and the request detail.
- **Cancellation reasons:** a cancelled request is labelled **Superseded** (the same conversation sent its next request
  right after, e.g. a Codex multi-agent follow-up), **Interrupted by restart**, or **Cancelled** (the client left).
  `explain_request` returns the reason.
- **Activity layout:** a divider between the list and the detail can be dragged (or moved with the arrow keys,
  double-click resets it). The list scrolls sideways on its own.
- **Drain on SIGTERM:** `/ready` turns 503 and the listener closes, so the edge holds new requests. In-flight requests
  finish for `ROUTER_DRAIN_MS`; every response sent meanwhile says `Connection: close`, so the edge opens a fresh
  connection (to the next pod) for its next request. At the deadline the engine shuts down: streams still open are cut
  with no terminal event and journaled as `cancelled` with cause `SHUTDOWN` (Codex reconnects through the edge), and a
  request still arriving is refused with a reset. A stream already sending its own final event ends normally. Streams
  send a keepalive every 5 s. A watchdog exits the process at `ROUTER_DRAIN_MS` + 15 s.

**Configuration.** `router.yaml` sets `ROUTER_DRAIN_MS: "20000"`, the default, written out so it is visible next to the
grace period. There is no `preStop` delay, on purpose: the router closes its listener at SIGTERM while Kubernetes is
still removing its endpoint, so for a moment the edge's connections to it are refused. With one replica (`Recreate`)
there is no other pod to send them to either way, and Caddy retries a refused connection (a dial failure) every 250 ms
within its hold, so such a request waits for the next pod instead of failing. The router's watchdog exits at `ROUTER_DRAIN_MS` + 15 s (35 s), which must stay below
`terminationGracePeriodSeconds` (60). The router refuses to start with a value above 40000.

**First start.** The schema step that runs at every start creates index `trajectory_started` on
`trajectories(started_at)` once. On 2026-10-11 the journal held 41,195 rows (335 MB). The same build over a synthetic
journal of that size (41,195 rows, 361 MB) took 204 ms on a local disk. On the volume the build is bound by reading
the journal: 405 MB on 2026-10-12, read from the page cache in 0.06 s, but a rollout detaches and re-attaches the
volume, so the first start reads it cold, about 2-4 s at an iSCSI rate of 100-200 MB/s. `user_version` stays 7.

**The first rollout still uses the old shutdown.** Kubernetes stops the old pod, which has no drain: it waits up to
60 s on open streams and is then killed, as in earlier releases (a gap of about 76–79 s), and the new pod's first start
adds the index build (a few seconds cold, above): about 80–83 s, close to the edge's 85 s hold. The edge holds new
requests meanwhile, but the streams the old pod held are lost: expect those rows as **Interrupted by restart** after the
new pod starts. If the gap does pass the hold, a request held for the full 85 s gets a 502 from the edge; Codex retries
it (request retries, with backoff) and the retry reaches the new pod, so a turn shows a retry, not a failure. Later
rollouts drain, so their gap is about 45 s at most. To verify the drain itself, restart the router once the new pod is up (see "To restart the router" above; the
`rollout restart` used on 2026-10-12 caused a second restart when Flux next applied). Expect the following:
- the pod log shows `SIGTERM, draining`, then `drained in … ms` (or `… request(s) still running: ending them (SHUTDOWN)`);
- the journal for that window has no new **Interrupted by restart** rows, only `cancelled` / `SHUTDOWN` for streams
  that outlived the 20 s;
- the dev workers' turns continue; a cut stream shows as Codex's `Reconnecting… n/5` and recovers.

**Known residual (llm-router ruling R11).** When the drain starts, Node's `server.close()` closes idle kept-alive
connections once, and it counts a response as idle as soon as the response has ended, even while a slow reader still
has its tail queued in the router. A response that ends at that instant can lose its tail; the client sees a cut stream
or a short body and retries. Behind the edge this needs a reader that is applying backpressure at that exact moment.

**Image.**
- Archive `router-0.1.0-20261011-live-status.tar.gz`, SHA-256 `e6115e21a5aaae30ef78f0b665149d2536b7d236ef2d7741016ccd81ca4b77d6`; relay branch
  `release/router-live-status-image`, [run 82431](https://git.chifor.me/cchifor/relay/actions/runs/82431).
- Image `registry.chifor.me/llm-router/router@sha256:10c0828a04a12ae64205184aea0c74892f5d62a0c00513eb5c574962fe22117a`.
- Before merge: 1721 tests passed, 0 failed, on Linux CI (Node 24), and on the production Node 26 image; typecheck,
  build, the production smoke and the browser tests passed. Both reviewer bots approved it once ailab #1276 let them
  read `trajectory-recorder/index.ts`, which git had marked binary for two raw NULs (now escapes).

**Rollback.** In `router.yaml`, revert the image digest and both pod-template annotations together:
- `image: registry.chifor.me/llm-router/router@sha256:33b4298abd96062003cf8cd30fac023eccc4ae82032d3c7b49fc91a62db37e2e`
- `chifor.me/source-commit: cf6e0a23d23d12902ebbc3a2fe9677d3f24bafbe`
- `chifor.me/release: router-0.1.0-20261011-activity-source`

`ROUTER_DRAIN_MS` can stay: older images ignore it. The new index stays too; older images do not use it, and it costs
one more index update per journal write. A rollback is itself a rollout of the NEW image's pod, so it drains.

## Follow-ups release (2026-10-12)

`router-0.1.0-20261012-followups` deploys merged llm-router main `9163faa9c5390a0dd1c31b7e52c8950ffa1e82d6`
([#98](https://git.chifor.me/cchifor/llm-router/pulls/98)). It fixes what the live-status release surfaced.

**What it changes.**
- **The drain writes the journal before it exits.** On the 2026-10-12 verification restart, 2 of the 3 streams the
  deadline cut were found `abandoned`: their SHUTDOWN was still queued in the recorder when the runtime closed. The drain
  now flushes the journal first (for at most 3 s; a flush that does not finish is logged) and logs
  `runtime closed in N ms`.
- **Watchdog:** `ROUTER_DRAIN_MS` + 17 s (was + 15 s): the 12 s cleanup, then 5 s for the journal's flush and the
  runtime's close. At the 40 s maximum that is 57 s, inside the 60 s grace.
- **`/ready` no longer waits behind admin queries.** It asks the storage worker whether it is alive and moving (opened,
  not failed, no call stuck past 10 s), without a round trip. An admin query that runs 10 s or more still turns it 503
  until it ends (above: before, any query over 3 s did). The edge's health checks (3 s / 3 s / 2 failures) stay as they
  are.
- **Codex conversations stuck on an overloaded backend recover.**
  - An overload (`server_is_overloaded`, `server_error`) that arrives before any output now fails over to another
    account, as does a stream the backend ends before any output. The router holds back the stream's opening
    `response.created`/`in_progress` until real output, so it can.
  - After 3 overloads in a row, a conversation's upstream `prompt_cache_key` gets a suffix (`-rk1`, …). The backend
    routes by that key, so the conversation lands on another backend, at the cost of its prompt cache once. It is
    journaled as `conversation.rekeyed`.
  - This is the case dev-worker-2 hit on 2026-10-12: one conversation failed about 83% of the time, on every account.
- **Activity:** cancellations of older rows classify as Superseded again; the principal comes from the backfilled column.
- **Status page:** route rows no longer repeat "Healthy" and "· N running". A subscription that is not healthy shows its
  reason in red.

**How to check after the rollout.** The old pod (the live-status image) already drains, so expect a gap of about 35 s,
with requests held by the edge. Its drain does not flush the journal yet, so streams it cuts at the deadline may still be
found `abandoned`, as on 2026-10-12. To verify the fix, restart the router once the new pod is up (see "To restart the router" above); that drain runs
the new code:
- its log ends with `runtime closed in … ms`, then `drained in … ms`;
- the journal has no `abandoned` rows for the restart: streams the deadline cut are `cancelled` / `SHUTDOWN` (Activity:
  "Interrupted by restart").

**Image.**
- Archive `router-0.1.0-20261012-followups.tar.gz`, SHA-256
  `a40176589b3e625702fff9b06a8117f714181552b538c925757900ce54f2fdec`; relay branch
  `release/router-followups-image`, [run 82520](https://git.chifor.me/cchifor/relay/actions/runs/82520).
- Image `registry.chifor.me/llm-router/router@sha256:562f48f323a94be8dbe3d983cf2838892bf954dd30de503f8f10cefad9e01f16`.
- Before merge: 1743 tests passed, 0 failed, on Linux CI
  ([run 82515](https://git.chifor.me/cchifor/llm-router/actions/runs/82515)); typecheck, build, the production smoke and
  the browser tests passed there. The archive's production smoke passed again in the pinned Node 26 image. Both reviewer
  bots approved.

**Rollback.** In `router.yaml`, revert the image digest and both pod-template annotations together:
- `image: registry.chifor.me/llm-router/router@sha256:10c0828a04a12ae64205184aea0c74892f5d62a0c00513eb5c574962fe22117a`
- `chifor.me/source-commit: 1a7bb7e85d4053daef8771df18fc10d047c791e6`
- `chifor.me/release: router-0.1.0-20261011-live-status`

Nothing else changes: no schema change, no new setting. The journal's `conversation.rekeyed` events stay, and the
live-status image's Activity skips event types it does not know. The re-key lives in the router's memory only and
changes just the copy of the body sent upstream, so after a rollback every conversation sends its own key again (and its
overload count starts over).

## Codex overload retries release (2026-10-12)

`router-0.1.0-20261012-codex-retries` deploys merged llm-router main `4f1fb4f6a79fe3df2a42712448309dc8568d1613`
([#99](https://git.chifor.me/cchifor/llm-router/pulls/99)).

**Why.** After the follow-ups release, Codex turns on the dev workers still ended with "Selected model is at
capacity. Please try a different model." That is the Codex CLI's text for an error code of `server_is_overloaded`, and
it ends the turn without a retry. Between 08:41 and 09:32 UTC about 23 requests ended this way (about 4% of all
requests). It happened on all four dev workers, and on the reviewer bots' model-mode keys, whose journal rows have no
`route` (reviewer-codex, model `codex`). It happened in two ways:
- **Before output (about 6):** every attempt met the overload. The router failed over to another account, but the
  backend routes by the conversation's `prompt_cache_key`, so the second account met the same overload. The router's
  final `response.failed` then carried the upstream code.
- **After output (about 17):** the backend's own `response.failed` arrived after output had started and went out
  unchanged.

Because each turn ended after at most 2 overloaded attempts, the conversation never reached the 3 in a row that re-key
it.

**What it changes.**
- An overload reaches the Codex CLI as `server_error`, the code it retries, before or after output. The upstream code
  goes beside it as `upstream_code`, and the rest of the event is unchanged.
- Measured with the Codex CLI 0.162.1 against a local mock: `server_is_overloaded` ends the turn at once, while
  `server_error` is retried (5 reconnects by default, 8 on the dev workers).
- Each retry fails over again, and the 3rd overloaded attempt in a row re-keys the conversation onto another backend
  (`conversation.rekeyed`).
- Every other upstream code still goes out as before. The CLI acts on some of them, e.g. `context_length_exceeded`.
- **Counting overloads:** a client now sees `server_error`, so count overloads from the journal's `upstreamCode` (or
  the event's `upstream_code`), never from the code the client saw. No alert keyed on the client-facing code when this
  shipped (checked 2026-10-12).

**How to check after the rollout.** In the journal, failures with `upstreamCode: server_is_overloaded` should now be
followed by a retry of the same conversation within seconds. After 3 overloaded attempts in a row there should be a
`conversation.rekeyed` event. On a dev worker, an overload shows as `Reconnecting... n/8`, not as "Selected model is at
capacity".

**Image.**
- Archive `router-0.1.0-20261012-codex-retries.tar.gz`, SHA-256
  `39673ce276e8ad9fd7a34d870f27252f944589aa7b745375b8cf7c691e3d8c34`; relay branch `release/router-codex-retries-image`,
  [run 82585](https://git.chifor.me/cchifor/relay/actions/runs/82585).
- Image `registry.chifor.me/llm-router/router@sha256:ce27f28df7900daf807892684939a204041611e9843e3e65c8e23ce5f7c3555e`.
- Before merge: 1745 tests passed, 0 failed, on Linux CI ([run 82571](https://git.chifor.me/cchifor/llm-router/actions/runs/82571)). Both reviewer
  bots approved.

**Rollback.** In `router.yaml`, revert the image digest and both pod-template annotations together:
- `image: registry.chifor.me/llm-router/router@sha256:562f48f323a94be8dbe3d983cf2838892bf954dd30de503f8f10cefad9e01f16`
- `chifor.me/source-commit: 9163faa9c5390a0dd1c31b7e52c8950ffa1e82d6`
- `chifor.me/release: router-0.1.0-20261012-followups`

Nothing else changes: no schema change, no new setting.

## Activity directory table release (2026-10-12)

`router-0.1.0-20261012-activity-table` deploys merged llm-router main `0b0b2514eab20a2257782444ec058508dc16c241`
([#100](https://git.chifor.me/cchifor/llm-router/pulls/100)). It is a web console change only: no server, API, schema
or setting change.

**What it changes.** The Activity page uses the directory table of the TrueSwarm admin's Agents page (trueswarm-admin
`RecordTable` / `DirectoryToolbar` / `TableFooter`, ported to React as `apps/web/table/`):
- **Toolbar:** a search box (request id, model, account; the endpoint's `search`) and a **+ Filter** menu with removable
  chips. Its fields are Result, Source, Route, Served by and Model (`status`, `principal`, `route`, `accountId`, `model`
  on `/admin/v1/trajectories`). Then a Comfortable/Compact toggle and a Columns menu.
- **Rows and headers:** headers sort the loaded rows. Each row shows the source name with the request id under it,
  Result (status pill), Route, Model, Served by, Latency and Time.
- **Loading:** the newest 100 requests. Load more, or scrolling to the end, adds 100 at a time up to the endpoint's 500.
  One query refreshes every loaded row each 10 s.
- **Detail:** it opens only when a row is clicked (× closes it). At 900 px or narrower the open request replaces the
  list.
- **Browser storage:** density and hidden columns are kept per browser (`router.activity.density`,
  `router.activity.hidden`).

**How to check after the rollout.** Open router.chifor.me → Activity:
- The table and its **+ Filter** menu should render.
- Filtering by Source should send `principal=` (visible in the browser's network tab).
- Clicking a row should open the request beside the list.

**Image.**
- Archive `router-0.1.0-20261012-activity-table.tar.gz`, SHA-256
  `1c8a4ed293c58004817cf51ab64d819ddbe57757963e2529be2cab26b62ad8f8`; relay branch
  `release/router-activity-table-image`, [run 82819](https://git.chifor.me/cchifor/relay/actions/runs/82819).
- Image `registry.chifor.me/llm-router/router@sha256:2127e3943e48d5262c41058f314446c1801ff33530f1217dfe353763c12c387b`.
- The run's receipt `deployment-images-82819.json` (relay release v0.2.0) ties the two together:
  `images.router.pinned` is the image above, built from `source 0b0b2514…`, archive `sha256 1c8a4ed2…`,
  `packagingCommit 1088e062…`.
- Before merge: 1768 tests passed, 0 failed, and Playwright passed 22 plus the drag test, on Linux CI
  ([run 82814](https://git.chifor.me/cchifor/llm-router/actions/runs/82814)). Both reviewer bots approved. One red
  run during the review was a CI host fault, not this change: [ci-runners.md, Troubleshooting, `dpkg was
  interrupted`](ci-runners.md#troubleshooting).

**Rollout (2026-10-12, ailab [#1286](https://git.chifor.me/cchifor/ailab/pulls/1286), `96185e0b`).**
- **Drain:** the Deployment changed at 12:31:16 UTC. The old pod drained in 20.2 s, ending 4 long streams as
  `cancelled` / `shutdown`, and its runtime closed in 85 ms.
- **New pod:** ready at 12:31:47, 31 s after SIGTERM. No `abandoned` rows.
- **Checks:** [router acceptance](https://git.chifor.me/cchifor/ailab/actions/runs/82859) passed on the new pod. A
  headless browser on the live Activity page showed the new table with no page errors. A Source filter sent
  `principal=`, a row opened its detail, and the check session signed out.
- **Endpoint baseline** (`GET /admin/v1/trajectories`, admin token), measured 2026-10-12 12:37 UTC:

  | Query | Samples | Min | Median | Max | Size |
  |---|---|---|---|---|---|
  | `limit=100` | 5 | 8 ms | 9 ms | 16 ms | 68.5 KB |
  | `limit=500` | 5 | 25 ms | 29 ms | 33 ms | 348.6 KB |

  - **Path:** `kubectl port-forward svc/llm-router` from the workstation on the mgmt LAN. That skips the edge and
    Cloudflare, so a reading through router.chifor.me adds their latency on top.
  - **Store at the time:** `GET /admin/v1/status` reported `storage.bytes` 268,271,509 (the SQLite store, journal
    included) and `evicted` 5,700. Compare a later reading with that size in mind.
  - **What the console asks for**, as of image `2127e394`: in llm-router `apps/web/pages/Activity.tsx`,
    `refetchInterval: 10_000`, `PAGE = 100` and `MOST = 500`. An open Activity tab asks for 100 rows every 10 s,
    as the previous image did. It asks for up to 500 only after Load more or scrolling to the end.

**Rollback.** In `router.yaml`, revert the image digest and both pod-template annotations together:
- `image: registry.chifor.me/llm-router/router@sha256:ce27f28df7900daf807892684939a204041611e9843e3e65c8e23ce5f7c3555e`
- `chifor.me/source-commit: 4f1fb4f6a79fe3df2a42712448309dc8568d1613`
- `chifor.me/release: router-0.1.0-20261012-codex-retries`

Nothing else changes: no schema change, no new setting.

## Warm spills release and `codex` concurrency (2026-10-12)

`router-0.1.0-20261012-sticky-spills` deploys merged llm-router main `ccfbd1dbe1310ce11b2d9b659ddf6a3d72aba597`
([#101](https://git.chifor.me/cchifor/llm-router/pulls/101)). Earlier the same day, a live config change raised the
concurrency of account `codex` from 1 to 4.

**Why.** The dev workers' Codex conversations live on `pool-codex` with `placement: "conversation"`. The subscription
backend caches prompts per account, so a turn on an account that has not seen the conversation is sent uncached.

Measured 08:10-12:56 UTC on 3,909 dev-worker requests (median input 118k tokens):
- 10 % of turns spilled.
- 27 of 39 conversations touched several accounts, with 339 account changes.
- A turn on an account new to the conversation had a median 33 % of its input cached; one on the same account had 99 %.
- Account changes were 8 % of turns but 25 % of all uncached input.

There were two causes:
- **`codex` concurrency 1.** Every second request in flight on a conversation bound to `codex` spilled. That was 317 of
  the 412 spills in those 5 hours.
- **Scattered spills.** Each spill went to whichever account the strategy picked.

**What changes.**
- **Live config revision 1400 (13:09 UTC), at the owner's request:** `codex` concurrency 1 → 4, like codex-2/3/4.
  - In the first 8 minutes (159 requests) spills fell from 9.9 % to 2.5 %. Conversations bound to `codex` spilled once.
  - Rollback: set it back to 1 (a full `PUT /admin/v1/config` with `If-Match`; change only that field).
- **The image:** a spilled turn goes to the conversation's spill account, while that account answered one of its
  spills within 15 minutes and can take the turn.
  - Passed over: an account serving on credits while another candidate has included quota. In that case, or with no
    warm spill account, the strategy places the spill as before.
  - The spill account is noted when an account answers (first content), never by an attempt that failed first. Each
    answered spill renews the 15 minutes.
  - The record is the router's memory only; a restart forgets it. The binding is unchanged.
- **README fix:** the router's README no longer claims that encrypted reasoning only decrypts on the account that produced
  it. That was measured portable between Pro subscriptions. The Pro ↔ Pro Lite check is still open: codex-3 and
  codex-4 are Pro Lite.

**How to check after the rollout.**
- **Wait first.** The spill record lives in memory and the rollout is Recreate, so the new pod starts with none. Each
  conversation's first spill after a restart is placed by the strategy, so measure from about 15 minutes after the
  rollout, over at least 30 minutes of dev-worker traffic.
- **Query.** Port-forward `svc/llm-router` and page `GET /admin/v1/trajectories?limit=500&before=<oldest startedAt>`
  over the window. Keep rows whose `source.name` starts with `dev-worker`, then group by `principalId` +
  `conversation` in `startedAt` order. Per request:
  - `placement`;
  - whether `accountId` differs from the conversation's previous request (an account change);
  - whether that account served the conversation in the previous 15 minutes (a warm change) or not (a cold change);
  - `usage.cachedInputTokens / usage.inputTokens`.
  For a spilled request, `GET /admin/v1/trajectories/:id` shows `routing.evaluated` with `placement.warmSpill` when
  the warm spill account was used.
- **Pass:**
  - account changes under 3 % of turns;
  - cold changes under 1 % of turns;
  - same-account turns at a median of at least 95 % cached;
  - every spill of a conversation that spilled in the previous 15 minutes either names `warmSpill`, or its
    `routing.evaluated` decisions show that account not eligible (busy, offline, credits beside quota).
- **Measured** (dev workers, `pool-codex`; the same query in three windows). Percentages are of the window's turns:

  | Window (UTC) | Requests | Spilled | Account changes | Cold changes | Uncached input from changes |
  |---|---|---|---|---|---|
  | 08:10-13:09, `codex` concurrency 1, old image | 4,129 | 412 (10.0 %) | 351 (8.5 %) | 74 (1.8 %) | 25 % |
  | 13:09-14:06, concurrency 4 (rev 1400), old image | 794 | 20 (2.5 %) | 37 (4.7 %) | 3 (0.4 %) | 23 % |
  | 14:21-14:58, concurrency 4, warm-spills image | 562 | 0 | 0 | 0 | n/a (no changes) |

  - **Window 2:** it starts at a config change, not a restart. The old image keeps no spill record, so there was nothing
    to wait for.
  - **Window 3:** it starts 15 minutes after the 14:06 rollout, per "Wait first". In that window every request stayed
    on its conversation's account, at a median of 99 % cached.
  - **Counting:** an account change is any request on a different account from the conversation's previous request.
    - Window 2 (20 spills, 37 changes): 18 home → spill, 18 spill → home, 1 spill → another spill account; 1 spill
      followed a spill on the same account, which is no change.
    - Window 1 (412 spills, 351 changes): 130 home → spill, 124 spill → home, 93 spill → another spill account and 4
      moves. 188 spills followed a spill on the same account (runs while `codex`, at concurrency 1, stayed busy) and
      are no change. The 412th spill was its conversation's first request in the window, with no previous request to
      compare.
    - The 93 spill-to-spill changes on another account are the scattering warm spills prevent.
  - **Which threshold matters:** the old image at concurrency 4 already met the cold-change bar (0.4 %). The account-change
    bar (3 %) is the one that told the windows apart.
  - **The concurrency raise removed the hops.** With no spill since the rollout, the warm-spill path itself is **not
    yet exercised in production**, and the `warmSpill` criterion is unverified. The engine tests cover it.
  - **To exercise it on purpose:** lower one account's concurrency for about 30 minutes (live config) and rerun the
    query. That costs the dev workers cache while it lasts, so it is an owner decision. Otherwise check it the next
    time spills appear, for example when a subscription reaches its limit.
- **Pro and Pro Lite.** codex-3 and codex-4 are Pro Lite; codex, codex-2 and codex-5 are Pro. Encrypted reasoning was
  measured portable between Pro subscriptions only (llm-router `docs/design/per-key-routing.md` §2.2).
  - An account becomes a spill account only once it answers (first content), so one that refuses foreign reasoning
    with an error never becomes one.
  - A silent loss would not fail the request: the answer succeeds, but without the earlier reasoning. Sticky spills
    would then repeat it for that conversation for as long as its spills stay on that account.
  - **Interim signal:** dropped reasoning items should make the prompt smaller than the previous turn. So compare
    `usage.inputTokens` of a turn after a plan-crossing account change with the previous turn's, against same-plan
    changes. Only changes where both turns completed count: a failed, cancelled or open turn has no comparable usage.
    On 2026-10-12 (08:10-14:58) that was 268 of the 388 account changes; the other 120 had a turn that did not
    complete. The median next/previous ratio was:
    - Pro → Pro Lite: 1.018 (n = 43);
    - Pro Lite → Pro: 1.000 (n = 42);
    - same plan: 1.007 (n = 183);
    - no change: 1.005.
    That is no systematic drop. It is weak evidence only: the backend may count input it then ignores, and a local
    compaction also shrinks the prompt.
  - Until the Pro ↔ Pro Lite check is done, that is the open risk. If the check fails, prefer spills within the home
    account's plan type, or split the pool by plan type.

**Image.**
- Archive `router-0.1.0-20261012-sticky-spills.tar.gz`, SHA-256
  `e7cabb9f43567680e1d5fa62782e1405114215444642249c633e95ac120f2b48`; relay branch `release/router-sticky-spills-image`,
  [run 83008](https://git.chifor.me/cchifor/relay/actions/runs/83008).
- Image `registry.chifor.me/llm-router/router@sha256:f8ddc9ce9353f6e3a5f7bcc75b8ff16d2cfa29cf0a5e801358b57d9dbc4bec54`.
  The receipt `deployment-images-83008.json` (relay release v0.2.0) pins it from `source ccfbd1db…`, archive
  `sha256 e7cabb9f…` and `packagingCommit c12bc466…`.
- Before merge: 1775 tests passed, 0 failed, and Playwright passed, on Linux CI
  ([run 82979](https://git.chifor.me/cchifor/llm-router/actions/runs/82979)). Both reviewer bots approved.

**Rollback.** In `router.yaml`, revert the image digest and both pod-template annotations together:
- `image: registry.chifor.me/llm-router/router@sha256:2127e3943e48d5262c41058f314446c1801ff33530f1217dfe353763c12c387b`
- `chifor.me/source-commit: 0b0b2514eab20a2257782444ec058508dc16c241`
- `chifor.me/release: router-0.1.0-20261012-activity-table`

Nothing else changes: no schema change, no new setting. The `codex` concurrency is separate config and stays.

## Reviewer routes (2026-10-13)

### Moving a reviewer between pools (2026-12-25)

Each reviewer names a **logical route** in `X-Router-Route`, and the router decides which pool that means.
Moving a reviewer to a subscription pool, an API pool or any other pool is a router change only: no reviewer
config change, no converge, no restart.

| Reviewer | Logical route (pointer) | Points to (2026-12-26) | Keys limited to |
|---|---|---|---|
| reviewer-codex (reviewer-2) | `reviewer-codex` | `pool-codex` (the Codex subscription seats; was `pool-codex-api` 2026-12-25..26) | `key_aaf98a32f70f` (packaged), `key_4fdbe2b833fe` (legacy): `pool-codex-api`, `reviewer-codex`, `pool-codex` |
| reviewer-claude (reviewer-1) | `reviewer-claude` | `pool-claude` | `key_c19cc30b15eb` (packaged), `key_f856495c9b0c` (legacy): `pool-claude`, `reviewer-claude` |

**2026-12-26: both reviewers on subscriptions (owner order).** `pool-codex-api`'s API accounts ran out of credit at
19:44:29Z (`OUT_OF_BALANCE`, then 429 `CAPACITY_UNAVAILABLE` on every retry), so reviewer-codex stopped reviewing.
The fix was two key updates and then one config write, done by 20:59Z:
- first, the two keys got `pool-codex` added next to their routes, defaults unchanged. With the keys done
  before the pointer moved, a 403 park was impossible;
- then one `PUT /admin/v1/config` (`If-Match: 3080`, to revision 3081) changed only `reviewer-codex`'s `target`;
- before that write, both models previewed eligible on all four seats.

Its next requests (21:00:38Z, 21:01:02Z) completed on codex-2 and codex-3.

Roll back only once `pool-codex-api`'s accounts have credit again and both models preview eligible on it. Before
that, a rollback puts reviewer-codex back on 429 `CAPACITY_UNAVAILABLE`. The keys still list `pool-codex-api`, so
no key changes: one `PUT /admin/v1/config` with `If-Match` set to the current revision, changing only
`reviewer-codex`'s `target` back to `pool-codex-api`.

The pointers were created at config revision 3054 (from 3053; one `PUT /admin/v1/config` that added only the
two policies), and the four keys were then given their pointer next to the pool route they already had, with
each default route unchanged. Verified with the administrator token through each pointer: `gpt-6.3-astra` and
`gpt-6-luna` served by `openai` on `pool-codex-api`, `fable` and `opus` by `claude-4` on `pool-claude`.

The reviewer sends the pointer in the header and a real model in the body. That is model mode: the pointer is
followed first, then the model is matched against the pool. (A pointer called by name in `model` is route
mode, which an any-model pool answers with `MODEL_REQUIRED`; the reviewers never do that.)

**To move a reviewer** (`reviewer-codex` to `<pool>` as the example):

1. **Check that the target serves both models, per model.** `GET /admin/v1/pools` shows eligibility for the
   pool's default model only, so preview each model the reviewer sends:
   `POST /admin/v1/preview` with `X-Router-Route: <pool>` and `{"model":"gpt-6.3-astra","messages":[...]}`,
   then the same with `gpt-6-luna` (`fable` and `opus` for claude). Each must list at least one eligible
   member. Also check that no member has the model in `disabledModels` with a `disabledModelFallback`: that
   member would serve the fallback model without saying so.
   - `reviewer-claude` can only point to a Claude subscription pool: `fable` and `opus` are Claude Code
     aliases, and the Anthropic API accounts list full IDs.
2. **Repoint:** the Assistant's `point_route` (`reviewer-codex` to `<pool>`), or a full `PUT /admin/v1/config`
   with `If-Match` that changes only the pointer's `target`. Read the revision back. The key grants do not
   change: a key needs the pointer, not the pool behind it. The router checks a key's `routes` against the
   name the request selects, before it follows the pointer (llm-router `selectRoute`; its test
   `tests/model-routes-http.test.ts` serves a key limited to a pointer through a route the key does not
   list, and refuses the same key when it names that route). The dev-worker keys have always run this way:
   each lists its `dw-N` pointer and not `pool-codex`. No reviewer key has yet been served through its
   pointer by a pool it does not list (on 2026-12-25 each still lists its pool), so the first repoint is
   also the first live check of this for a reviewer: watch step 3.
3. **Verify:** the next review's trajectory (`GET /admin/v1/trajectories?principal=key:<id>`) shows route
   `reviewer-codex`, status `complete` and an account of the new pool. The response header `x-router-route`
   names the pool that served. A 403 `ROUTE_NOT_ALLOWED` here means the grant check did not behave as
   step 2 says: repoint back at once, then clear the park (below).
4. **Rollback:** repoint to the previous pool (the write's undo revision).

**Spend:** pointing at an API pool starts metered spend with the next review. A subscription pool is included
but has quota windows.

**Until reviewer 0.3.6:** reviewer 0.3.5 parks a model for 6 h when the route does not serve it (400
`MODEL_NOT_SUPPORTED`) and parks both tiers for 6 h on a route refusal (403 `ROUTE_NOT_ALLOWED`, 404
`ROUTE_NOT_FOUND`). It keeps either park after the router is fixed. Step 1 is what prevents the first. If
one happened, clear it on the host with the admin API (`seat_unpark`, seat `router`) after repointing.

**Rollback of the logical routes themselves** (the seat names a pool again). A key can only name a route
it lists, and the keys list the pools of 2026-12-25 (the table above), not whatever the pointer targets
later. So:

1. Read the pointer's current target (`GET /admin/v1/config`, the policy's `target`): that is the pool
   serving the persona now.
2. Check that both of the persona's keys list that pool (`GET /admin/v1/keys`). If not, add it to each
   key first (`PATCH /admin/v1/keys/:id` with the whole `routes` list; read each back). Without the grant
   the seat gets 403 `ROUTE_NOT_ALLOWED` and both tiers park for 6 h.
3. Set the seat's `route` to that pool in `ansible/host_vars/reviewer-1.yml` / `reviewer-2.yml` and
   converge both hosts (dev-workers.md, "Upgrading the packaged reviewer", steps 2 to 7).

Using an older pool name instead moves the persona back to that pool, with its quota and its billing. The
pointers can stay, unused.

### Codex reviewer on the OpenAI API pool (2026-12-24)

**2026-12-24 (owner request):** reviewer-2's seat `r` moves from `pool-codex` to `pool-codex-api`. Every Codex
subscription account in `pool-codex` (`codex` to `codex-4`) is `quota_exhausted` until 12-26/27, and from about
06:07 UTC every review request was deferred with `CAPACITY_UNAVAILABLE`.
- **The pool** (smart-pools setting, created at router config revision 3050): `pool-codex-api`, providers `openai`,
  access `api`, include `openai` and `openai-3` (`codex-api-3`, `codex-api-2`), `models: { openai: "*" }`, allow
  `gpt-6.3-astra`, `gpt-6-luna`, `gpt-6-sol`, `gpt-6.1-sol` and `gpt-6.1-terra`, default `gpt-6.3-astra`, placement
  `conversation`, `maxAttempts: 3`. It is billed per token from metered API credit. The seat's models stay
  `gpt-6.3-astra` and `gpt-6-luna`.
- **`openai-2` (`codex-api-1`) is not in the pool** (include narrowed at config revision 3051, 08:15 UTC). It refused
  every `gpt-6.3-astra` request with upstream 400 `unsupported_value` (trajectories `b6eb51fa`, `6fb17d82`,
  `ef4104b9`), which the router classes as non-retryable, so the pool did not fail over and each such request
  failed. It served `gpt-6-luna`. This is the same gap as its 2026-11-19 exclusion for `gpt-6-astra` (below). To
  re-admit it, set include back to `["openai-2","openai-3","openai"]` once it streams `gpt-6.3-astra`.
- **The keys:** `key_aaf98a32f70f` (packaged reviewer) and `key_4fdbe2b833fe` (legacy reviewbot) carry
  `{"routes":["pool-codex-api","pool-codex"],"defaultRoute":"pool-codex-api"}`. Both routes stay listed until the
  first verified review on the pool.
- **Order:** the seat names its route in `X-Router-Route`, so a key that does not list that route refuses every
  request with 403 `ROUTE_NOT_ALLOWED`. The reviewer reads that as an unserveable model and parks both tiers for 6 h.
  The key's default route plays no part. On 2026-12-24 the keys lost `pool-codex` before the seat moved (07:41 UTC),
  and reviewer-2 parked both tiers to 13:41 UTC (a restart clears the parks). So grant the new route on the keys
  first, then converge the seat (`route` in `ansible/host_vars/reviewer-2.yml`, both hosts, dev-workers.md), then
  verify: the key's trajectories show route `pool-codex-api`, status `complete` and an `openai*` account. Only then
  drop `pool-codex` from the keys.
- **Rollback:** while the keys still list `pool-codex`, set the seat's `route` back to `pool-codex` and converge.
  If `pool-codex` was already dropped, re-add it to both keys first (keys before the seat), then converge.

### Codex reviewer on the subscription pool (2026-12-18 rollout)

Reviewer-2's only seat, `r`, sends `X-Router-Route: pool-codex` on streamed
`POST /v1/chat/completions` requests. The bot chooses the model and the smart pool chooses
among `codex`, `codex-2` and `codex-3`. At router config 2990 (2026-12-18) the pool's `allow` list and all
three accounts' `allowedModels` list both IDs; step 0 below re-checks before any converge. This replaces the
`codex-reviewer` pointer to `codex-reviewer-failover` and drops its last API account, `openai-2`.

| Tier in reviewbot | Latest model sent in the request body | When used |
|---|---|---|
| `astra` | `gpt-6.3-astra` | First choice whenever available |
| `luna` | `gpt-6-luna` | Fallback on the same pool |

A non-busy 429 parks just the requested tier. The same review can try Luna within its remaining
time budget. If both tiers are parked, work waits in the queue. Astra takes priority again when
its park expires. A busy 429 gets retries in place first. A provider-wide overload
(`UpstreamBusy`) defers the job without switching tiers.

Until llm-router deploys latest-family aliases, keep the concrete IDs in the seat's `models` map
in `ansible/host_vars/reviewer-2.yml`. Check the pool allowlist and each account before changing
an ID. Once the pool serves both aliases, use `{astra: astra, luna: luna}` or remove the map.
Keep the tier names in the ladder, pins and Forge profile. The seat's `route` is `pool-codex-api` since 2026-12-24
(above).

**Operator rollout.** The daily converge takes main, so arrange steps 0 and 1 before merge (the PR carries
`no-automerge` until the operator merges it).

0. Read back from `GET /admin/v1/config` and the smart-pools settings that `pool-codex`'s `allow` list and the
   `allowedModels` of `codex`, `codex-2` and `codex-3` contain both `gpt-6.3-astra` and `gpt-6-luna`, and that no
   account lists either in `disabledModels`. Why: on 2026-12-13 every review failed `400 MODEL_NOT_SUPPORTED` until
   the route listed the new model, and that refusal is an ordinary failure: it neither parks the tier nor falls back
   to Luna.
1. As router administrator, `PATCH /admin/v1/keys/key_4fdbe2b833fe` with
   `{"routes":["codex-reviewer","pool-codex"],"defaultRoute":"codex-reviewer"}`.
   Read back both grants and the old default. The old bot still uses that default.
2. Follow the [Forge policy change checks](bounded-pr-reviews.md#changing-a-model-profile)
   on both hosts. From `ansible/` run `ansible-playbook reviewers.yml -t reviewbot` for both.
3. On reviewer-2 find the first new `reviewed …` line in `journalctl -u reviewbot` for a review
   that ran the model. Exclude skips and carried verdicts. Match the time to a completed
   request in `GET /admin/v1/trajectories?principal=key:key_4fdbe2b833fe`.
   Verify `pool-codex`, the subscription account and the actual model. The bot's primary
   metric says `astra` even when Luna served a review.
4. Only after that verification, PATCH the same key with
   `{"routes":["pool-codex"],"defaultRoute":"pool-codex"}`. Read it back. The operator can
   then retire `codex-reviewer` and `codex-reviewer-failover` (router plan v2 target 29).

**Rollback.** Before the second PATCH, revert the reviewer change and converge both hosts
after the same Forge checks. After the second PATCH, first restore any removed routes
(target before pointer), then restore the two grants and old default from step 1 before
reverting and converging.

### Earlier Codex routing (superseded)

> **reviewer-codex moved to the OpenAI API accounts on 2026-11-19** (owner request). Config revision 2499 repointed
> the pointer `codex-reviewer` from `pool-codex` to `pool-codex-api`. The key (`key_4fdbe2b833fe`) and the seat did
> not change: the seat still sends `gpt-6-astra` and reaches the pointer as the key's default route.
> - **`openai-2` (`codex-api-1`) is excluded from `pool-codex-api`** (smart-pools setting `exclude: ["openai-2"]`,
>   config revision 2501). It refused `gpt-6-astra` every time, streamed or not (5/5 400 `unsupported_value`). The
>   router counts that as non-retryable, so the pool did not fail over and the review attempt failed. It still lists
>   the model in `allowedModels` and serves `gpt-6-luna`. A target disabled by hand in a managed pool comes back:
>   the plugin rewrote it at the next revision (2500), so use `exclude`.
>   - **Known router gap (no follow-up issue filed yet):** an upstream 400 that only one account returns for a model
>     it claims to serve is classed as non-retryable. A pool therefore does not fail over past it: every request
>     placed on that account fails, and `allowedModels` still lists the model, so routing cannot see the problem.
>     Any managed pool can hit this at the next model rollout. Before pointing a client at a pool, probe each member
>     through its own single-account route.
>   - **Re-admit it** once that OpenAI organisation can use `gpt-6-astra` and this probe (administrator token from
>     `llm-router/llm-router-auth`) streams `PONG` instead of an `error` chunk:
>     ```sh
>     curl -sN https://router.chifor.me/v1/chat/completions -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' -H 'X-Router-Route: codex-api-1' -d '{"model":"gpt-6-astra","stream":true,"messages":[{"role":"user","content":"Reply with exactly: PONG"}]}'
>     ```
>     Then drop it from `exclude` (`configure_pool`, or `PATCH /admin/v1/plugins/smart-pools/config` with the full
>     `values` and `If-Match`).
> - **Verified:** 4/4 streamed `gpt-6-astra` requests with the reviewer key were served via `pool-codex-api` by `openai` and `openai-3`.
>   Real reviews followed within a minute: 4 complete, 8 to 60 s. From 06:09 UTC that day `pool-codex` had deferred
>   every reviewer request, so the persona had been stalled.
> - **Cost:** reviews are now billed per token on the API accounts, not drawn from subscription windows.
> - **Rollback:** repoint `codex-reviewer` back to `pool-codex` (full `PUT /admin/v1/config` with `If-Match`, or the
>   chat's `/point`).

### Claude reviewer on the smart pool

> **reviewer-claude left `claude-reviewer` on 2026-10-26.** It now sends `X-Router-Route: pool-claude` with the
> tier's model in `model` (`fable`, then `opus`; owner: never `sonnet` or lower for reviews). See dev-workers.md
> § "Router seats". What that makes load-bearing here:
> - **`pool-claude` must keep `models: { claude: "*" }`** in the smart-pools settings. With a fixed model the pool's
>   targets serve only that model (`modelPolicy`), so `fable` / `opus` requests find no target and every review is
>   refused. That fails safe (a review is never served on the pool's fixed model), but it stops the persona.
> - **No account may substitute `fable` or `opus`** with a smaller model (`substitute()` serves an account's
>   replacement for a model it turned off). Check `GET /admin/v1/config` before turning a Claude model off.
> - **The outage that prompted it.** `pool-claude` went from `sonnet` to `*` between config revisions 1765
>   (2026-10-23, the fallback served claude-4 on `sonnet`) and 1778, out of band. A `*` target serves the model a
>   request names, and a request naming the route `claude-reviewer` names none, so the fallback had nothing to
>   serve (`model_unspecified`). It went unnoticed until claude-5 reached its weekly wall (2026-10-26 04:56Z,
>   resets 10-28 10:00Z); from then on every review was refused in 3 ms with attempts 0.
> - **`claude-reviewer` is RETIRED (config revision 1780, 2026-10-26, owner's go).** Nothing referenced it (no route
>   fallback, pointer or key), its last request was 07:26Z that day, and its fallback could not work while
>   `pool-claude` is `*`, so it was no rollback at all. Removed with one full `PUT /admin/v1/config` (`If-Match: 1779`)
>   that changed nothing else (verified by diffing every route and account before and after). The rest of this
>   section is its record.
> - **To restore it** (never a partial update - `PUT /admin/v1/config` replaces the WHOLE config):
>   1. `GET /admin/v1/config/revisions/1779` and take only its `claude-reviewer` entry from `policies`.
>      **Do not restore it verbatim**: its `fallbackAliases: ["pool-claude"]` is the fallback that cannot serve while
>      `pool-claude` is `*` (`model_unspecified`) - the outage this section records. Set `fallbackAliases: []`
>      (claude-5 only: the route then refuses while claude-5 is at its wall, which reviewbot parks losslessly), or
>      add explicit targets on other Claude accounts with a concrete model (e.g. `claude-3:opus`) instead.
>   2. `GET /admin/v1/config` for the CURRENT config and note its `revision` (N).
>   3. Append that entry to the current `policies` (change nothing else) and `PUT /admin/v1/config` with the
>      whole document and `If-Match: N`. A 409 means someone wrote in between: start again from step 2.
>   4. `GET /admin/v1/config` again: revision N+1, `claude-reviewer` present, every other route and account
>      identical to step 2.

### Original routes and rollback (2026-10-13, historical)

**Why.** At the owner's request, the PR reviewer bots get routes of their own: `codex-reviewer` on the Codex smart
pool, and `claude-reviewer` on claude-5, falling back to the Claude smart pool when claude-5 fails.

**Revision 1477** added two routes:
- `codex-reviewer`: a pointer to `pool-codex`, like `dw-1` … `dw-4`.
- `claude-reviewer`: one target, `claude-reviewer:claude-5`.
  - Strategy `priority`, affinity `none`, `access: ["subscription"]`, `maxAttempts: 3`,
    `fallbackAliases: ["pool-claude"]`.
  - It has no timeouts of its own, like the direct `fable` route reviewer-claude uses now.

**Revision 1479** changed that target's model from `fable` to `opus`, and it stays there.
- **Opus 5.5.** `opus` is the router's Claude Code alias for `claude-opus-5-5` (2.1.281, `latest_per_family`; `fable`
  is `claude-fable-5-1`). The owner ruled on 2026-10-13 that the Gitea reviewer need not use `fable`:
  - claude-5 serves the reviewer on Opus 5.5;
  - the route falls back only when claude-5 cannot take the request.
- **Why not `fable`:** claude-5 refuses it until 2026-11-01 00:00 UTC (429 `RATE_LIMITED`; the reply named no
  window). With `fable`, every request failed over to the pool.
  - **Where the date comes from:** the router's reading of that refusal. `GET /admin/v1/usage` showed claude-5 at
    `limits.status: "limited"`, `source: "reply"`, `limitedUntil: 1793491200000`.
  - That is the `resetsAt` Claude Code reported with its rejection (`mapClaudeLimits` in `provider-claude`). No
    dashboard or support reply confirms it.
- **The account itself serves.** A `haiku` probe a minute later read 5-hour 0 % and weekly 27 %
  (`POST /admin/v1/usage/refresh`; the probe always asks for `haiku`).
- Revision 1478, between the two, was the router's own cooldown write after that 429.

**How the fallback behaves.** Verified 15:07-15:10 UTC with administrator requests:
- **claude-5 not eligible** (busy at its concurrency, cooling down, or offline): the same attempt goes to
  `pool-claude`. At concurrency 1, of two simultaneous requests, claude-5 served one on `opus` and `pool-claude`
  (claude-3) the other. Revision 1480 raised it to 4 (below).
  - reviewer-claude sends one request at a time: 200 requests from 2026-10-12 07:19 to 2026-10-13 14:57 UTC, at most 1
    in flight.
  - So "busy" means another router client (`pool-claude`, `pool-mixed`, the `claude` route) holds claude-5's slot. In
    the 24 hours before these routes, claude-5 served no router request.
- **A retryable failure on claude-5:** the next attempt goes to `pool-claude`. With the 429 on `fable`, claude-5
  failed in 0.9 s and cooled down for 60 s, and claude-3 answered.
- **The model changes on fallback.** `pool-claude` answers on its pool model, `sonnet`, so a review that falls back is a
  `sonnet` review.
- **Telling which target served a review:**
  - **Response header:** `x-router-route: claude-reviewer` means claude-5 served it; `pool-claude` means the
    fallback did.
  - **Journal:** `GET /admin/v1/trajectories?route=claude-reviewer` gives each request's `accountId`. Its detail
    (`/admin/v1/trajectories/:id`) has `attempt.started` events with the `deploymentId` and `model` of each attempt.
- **Quota readings are ignored.** A `priority` route ignores them: while claude-5 is limited, every request after its
  60 s cooldown tries it first. Each such try costs about 1 s and one of the 3 attempts.
- **If claude-5 becomes limited on `opus` too:** stop that waste with a full `PUT` and `If-Match`.
  - Set the target's model to one that claude-5 still serves.
  - Or set its `enabled` to `false`. A disabled target is not eligible (`disabled`), so each request goes straight to
    `pool-claude` in its first attempt.
  - Re-enable it once claude-5 serves again.

**Revision 1480: Claude concurrency 1 → 4.** At the owner's request, like the Codex accounts, all five Claude accounts
(`claude`, `claude-2` … `claude-5`) now have `concurrency: 4`.
- **Verified:** two simultaneous `claude-reviewer` requests were both served by claude-5 (until then the second went
  to `pool-claude`).
- **The pod still runs at most 2 Claude requests at once.** `provider-claude` caps the Claude Code processes per pod
  (`MAX_RUNNING = 2`, hard-coded: each run is a full runtime in a pod limited to 1280Mi).
  - A third request waits for a free run for up to 60 s.
  - It then fails with 429 `CLAUDE_BUSY` (retryable), and the route's next attempt goes elsewhere.
  - So the concurrency raise stops an account from looking busy, but more Claude work at once needs an llm-router change
    (a configurable cap) and a higher memory limit. That followed the same day: see "Claude run cap release
    (2026-10-13)" below.
- **Rollback:** set the five back to 1, in one full `PUT` with `If-Match` that changes only those fields.

**How the bots call them.** Wired on 2026-10-13 (`ansible/host_vars/reviewer-{1,2}.yml`; dev-workers.md § "Router
seats").
- **`claude-reviewer`: route mode**, `model: "claude-reviewer"`.
  - reviewer-claude's key (`key_f856495c9b0c`) may use every route, so it did not change.
  - Its router seat carries `model: claude-reviewer`, so every ladder tier (`fable`, `opus`, `sonnet`) asks for the
    route.
- **`codex-reviewer`: model mode only.**
  - `pool-codex`'s targets are `*`, so `model: "codex-reviewer"` gets 400 `MODEL_REQUIRED`.
  - The request names a model of `pool-codex`'s allowlist (`gpt-6-astra`) and selects the route with
    `X-Router-Route: codex-reviewer`, or through a key whose `defaultRoute` it is.
  - The reviewbot sends no header, and the old key (`key_d7adf31fb93e`) may use only `codex`, with no default route.
    Keys could not be edited then (`PATCH /admin/v1/keys/:id` came on 2026-11-01).
  - So reviewer-codex has a new key, `key_4fdbe2b833fe`: `{routes: ["codex-reviewer"], defaultRoute: "codex-reviewer"}`,
    365 days, escrowed as `reviewbot_codex_router_key`.
  - Its seat has no `models` map and sends the tier name, `gpt-6-astra`.
  - Verified with that key before the switch: `gpt-6-astra` gave 200 via `pool-codex`; `codex` gave 400
    `MODEL_NOT_SUPPORTED`. So the key and the seat change must deploy together, which one `reviewers.yml` run does.
  - The old key stays valid until the new route has run for a while: rolling back is then a seat change.

**Check** without spending quota: `POST /admin/v1/preview` as the administrator.
- `{"model": "claude-reviewer", …}` selects `claude-reviewer:claude-5`.
- `{"model": "gpt-6-astra", …}` with `X-Router-Route: codex-reviewer` selects a `pool-codex` target.

**Rollback.** Move every client off the routes first, then delete them. A key whose only route is deleted serves
nothing.
1. **reviewer-claude:** drop `model` from its router seat, so the ladder's own names go back to the router. Its key may
   use every route, so it does not change.
2. **reviewer-codex,** if it was switched:
   - **While the old key still exists** (`key_d7adf31fb93e`, `codex` only): restore it as `reviewbot_codex_router_key`
     (revert that SOPS change), restore the seat's `models: { gpt-6-astra: codex }`, and deploy both in one run.
   - **Once it has been revoked:** a revoked key cannot come back, so first issue a replacement in the old shape:
     `{routes: ["codex"]}`, with no `defaultRoute`. Seed it into the seat and restore the mapping to `codex`. Check that
     reviews are served (journal rows of that key with `model: codex`).
   - Then revoke the `codex-reviewer` key.
3. Delete both routes in one `PUT /admin/v1/config` with `If-Match`. No other route, pointer or fallback references
   them.

## Claude run cap release (2026-10-13)

`router-0.1.0-20261013-claude-run-cap` deploys merged llm-router main `6ef7eee235f7e5ea5d0c118249659ed99a63434b`
([#102](https://git.chifor.me/cchifor/llm-router/pulls/102)), on the owner's request ("raise the pod MAX_RUNNING cap
too").

**What changes.**
- **The cap is a setting.** `provider-claude` capped the pod at 2 Claude Code runs at once (`MAX_RUNNING`,
  hard-coded). It is now the plugin setting `maxRunning`, "Parallel runs", 1-32.
  - Edit it under Settings → Plugins → provider-claude-subscription, or with
    `PATCH /admin/v1/plugins/provider-claude/config`.
  - A change applies at once: a raise starts waiting requests, a cut lets running ones finish.
  - The code default stays 2, so the image alone changes nothing.
- **The slots.** The FIFO wait, the 60 s timeout before 429 `CLAUDE_BUSY` (Retry-After 5 s) and the once-only release
  are unchanged. A wait that times out no longer leaves its abort listener on the request signal.
- **The pod (`router.yaml`).**
  - Memory limit 1280Mi → 3584Mi, memory request 384Mi → 2560Mi, CPU limit 2 → 4.
  - Measured on the live pod: the router process ~310 MiB, one Claude Code run (2.1.281, `sdk-resume`) ~210 MiB.
  - Worst case at 8 runs: 310 + 512 (Assistant image jobs) + 8 × 210 ≈ 2.5 GiB, about 70 % of the limit.
  - **The old 1280Mi was already too small.** At the old cap of 2, the worst case (310 + 512 + 2 × 210 ≈ 1.2 GiB)
    filled about 97 % of it. Never go back below 2Gi, whatever the cap.
  - The request was 2560Mi, the 8-run worst case, reserved on the node. Deploy 12 raised it to 2816Mi
    before the session volumes (see below).
    - One replica with `Recreate` does not stop other pods from overcommitting the node; a request does.
  - The agent nodes have 16 GiB at about 20 % used.

**After the rollout** (live setting): `maxRunning` 2 → 8.
- The value lives in `/data/plugins.yml` (admin API), not in `router.yaml`, and reverting the manifest does not reset
  it.
- Raise it only once the pod with the required memory request and limit is running.
- Before ever lowering the limit, lower the setting first.
- **Memory limits the run count.** The setting accepts 1-32. Keep `maxRunning` at 8 or below with these resources.
  An OOM kill drops every request in flight on the single `Recreate` replica.
  - **From [deploy 12](relay-router-main-6b77f83-20261218.md#pod-resources)**, `maxRunning` caps requests and manual
    checks. One automatic Claude seat check (#308) can run alongside them. At eight runs before the session volumes,
    deploy 12 sized for 2712 MiB with a 2816Mi request and a 4096Mi limit (about 66 % at the worst case).
  - **With #2437**, both memory-backed `emptyDir` volumes count against pod memory. Allow 192Mi at `/dev/shm`
    and 32Mi at `/run/llm-router-replay`, or 224 MiB in total. The rule is `sizing = 822 + (N + 1) × 210 + 224` MiB
    for N = `maxRunning` (the +1 is that check). Keep `request ≥ sizing` and `limit ≥ sizing / 0.7`.
    At N = 8 the sizing is 2936 MiB and 2936 / 0.7 ≈ 4194 MiB. The **3072Mi request and 4352Mi limit**
    (operator decision, 2026-12-18) put the worst case at about 67.5 % of the limit.
    At 100 % the limit holds about 14 runs ((4352 − 822 − 210 − 224) / 210). The 0.7 rule allows at most N = 8.
    Before raising `maxRunning`, check peak RSS, tmpfs and WAL usage, resize both volumes (24 MiB and 4 MiB per run)
    and raise the request and the limit by the same rule using the new tmpfs total.

**Rolled out 2026-10-13.** ailab PR #1311 merged as `2237b6dd`.
- **Rollout:** Flux applied it at 16:35 UTC.
  - The old pod drained in 18.4 s (`runtime closed in 62 ms`). The new pod `llm-router-886d985ff-wxpsv` (talos-agent-node-2,
    limits 4 CPU / 3584Mi, request 2560Mi) was ready about 25 s after the old one stopped being ready.
  - In the journal, 16:24:30-16:37: 142 requests, 140 complete, none `abandoned` and none `SHUTDOWN`. The one failure
    (16:32) and the one cancel (16:24) came before the rollout.
  - Router rollout acceptance passed:
    [run 85092](https://git.chifor.me/cchifor/ailab/actions/runs/85092).
- **Setting (about 16:39):** `PATCH /admin/v1/plugins/provider-claude/config` set
  `{"transport": "sdk-resume", "maxRunning": 8}` with `If-Match`. Active at once (`pending: false`); `/data/plugins.yml`
  now holds the same.
- **Verified at 4 (16:40).** Four simultaneous `claude-reviewer` requests ran four Claude Code processes at once, where
  the old cap allowed two.
  - About 210 MiB RSS each, as measured before.
  - Pod memory peaked at about 1.2 GiB of 3584Mi (cgroup `memory.current`).
  - All four were served by the router account `claude-5` (a Claude subscription; concurrency 4 since revision 1480),
    on `opus`, in 9-12 s.
- **Verified at the full cap of 8 (16:43).** Eight simultaneous `claude-reviewer` requests ran eight Claude Code
  processes at once.
  - Four were served by `claude-5` (its concurrency of 4) and four by the fallback `pool-claude`, all with 200, in
    9.5-14.8 s.
  - The pod cgroup's `memory.peak` was **1719 MiB, 48 % of 3584Mi**: anon about 1070 MiB plus 563 MiB file cache. The
    Claude processes' summed RSS was about 1.75 GiB (about 218 MiB each) and the router's about 260 MiB.
  - The cgroup counts the pages the processes share (the Claude Code binary) once, which is why it is lower than the
    summed RSS.
- **Reading these numbers against the sizing rule.** `822 + N × 210` MiB is a deliberately conservative upper bound,
  so the samples do not argue for a lower limit.
  - It counts the Assistant's 512 MiB of image-job headroom (no image job ran during these tests) and adds RSS without
    the sharing above.
  - At 8 runs that bound is ~2.5 GiB, about 70 % of 3584Mi. The 8-run sample plus 512 MiB of image jobs is about
    2.2 GiB, 62 %.

**Image.**
- Archive `router-0.1.0-20261013-claude-run-cap.tar.gz`, SHA-256
  `ae35f96c3a205d3ce4ce90086ae9941b710179481cf089a3af5f826d8cdcfd26`.
  - Built in the pinned Node 26.10.0 image on dev-worker-1, and the production smoke passed.
  - Relay v0.2.0 asset 214.
- Relay branch `release/router-claude-run-cap-image` (`e7f75394`),
  [run 85014](https://git.chifor.me/cchifor/relay/actions/runs/85014); receipt `deployment-images-85014.json`.
- Image `registry.chifor.me/llm-router/router@sha256:6cbb671d1e2f773cb8407d58ec99b4cb55741eb1f2c351518bcac88137b8ac91`.
- Before merge: CI on Linux passed after one rerun.
  - The first run failed on an unhandled rejection from `subscription-login/emails.ts`: a log call after a test
    runtime closed, while `tests/smoke-pool.test.ts` ran. That is a teardown race this change does not touch; all 1784
    tests had passed.
  - Both reviewer bots approved.

**Rollback.**
1. **First remove the setting.** `PATCH /admin/v1/plugins/provider-claude/config` with
   `{"values": {"transport": "sdk-resume"}}` (no `maxRunning`), with `If-Match` set to the view's etag.
   - The cap returns to the default 2, the old image's hard-coded cap.
   - The save stores exactly the submitted values in `/data/plugins.yml` (`provider-claude` held only
     `{"transport":"sdk-resume"}` before this release), so the file no longer carries `maxRunning`. The old image's
     schema is `.strict()`, so it would refuse the extra key.
2. **Then revert `router.yaml`:** only the image digest and both pod-template annotations, together.
   - `image: registry.chifor.me/llm-router/router@sha256:f8ddc9ce9353f6e3a5f7bcc75b8ff16d2cfa29cf0a5e801358b57d9dbc4bec54`
   - `chifor.me/source-commit: ccfbd1dbe1310ce11b2d9b659ddf6a3d72aba597`
   - `chifor.me/release: router-0.1.0-20261012-sticky-spills`
   - **Keep the resources block.** It does not depend on the image, and the old 1280Mi was undersized even at 2 runs
     (above).

## Activity search release (2026-10-13)

`router-0.1.0-20261013-activity-search` deploys merged llm-router main `2baf22df220a7ce0811e98aeee55b87593528e3d`
([#103](https://git.chifor.me/cchifor/llm-router/pulls/103)), on the owner's request: the PR reviewer bots did not show
on the Activity page.

**Why they did not show.** The page lists the newest 100 requests, and "Load more" stops at 500.
- On 2026-10-13, 100 requests covered only 2.4 minutes, 79 of them from dev-worker-1. The bots make about 20 requests an
  hour each.
- The Source and Route filters offered only the loaded rows' values, so the bots were not in the filters either.
- The search matched only the request id, model, account and agent.

**What changes.**
- **Filters.** Source also offers every active API key, and Route every configured route (`GET /admin/v1/keys`, the
  configuration; the same cache entries as the API keys and settings pages). If those calls are refused, the options
  are the loaded rows' values, as before.
- **Search.** `GET /admin/v1/trajectories?search=` also matches the entered route (model mode), the principal id and the
  source's name.
  - A key's name matches only rows of the key's own namespace, as the displayed source does, so a search never reveals
    a name the row would not show.
  - The matching (namespace, principal) pairs reach SQLite as one JSON parameter, so every matching key counts.
  - **Cost:** the route term reads each row's JSON. A search that matches nothing scans the whole journal: ~0.48 s on
    41k rows (2026-10-13), once per 10 s refresh while a search is active. That is about what the `route` filter
    already cost.
- For the reviewers, use Source to select the reviewer keys. Route alone also includes other pool clients.

**Image.**
- Archive `router-0.1.0-20261013-activity-search.tar.gz`, SHA-256
  `71e8c095cbbacd03fc20dc0951af5611997dde46458c25bceb075cc1fa59480f`.
  - Built in the pinned Node 26.10.0 image on dev-worker-1, and the production smoke passed.
  - Relay v0.2.0 asset 216.
- Relay branch `release/router-activity-search-image` (`1788f0c6`),
  [run 85184](https://git.chifor.me/cchifor/relay/actions/runs/85184); receipt `deployment-images-85184.json`.
- Image `registry.chifor.me/llm-router/router@sha256:62d4885cd0954687ed128bf9e0ac76c0366356991f0cf1f8467839ca6b33ddef`.
- Before merge: CI on Linux passed, and both reviewer bots approved (after the 500-key cap was removed).

**Rollback.** Revert the image digest and both pod-template annotations together, and keep the resources:
- `image: registry.chifor.me/llm-router/router@sha256:6cbb671d1e2f773cb8407d58ec99b4cb55741eb1f2c351518bcac88137b8ac91`
- `chifor.me/source-commit: 6ef7eee235f7e5ea5d0c118249659ed99a63434b`
- `chifor.me/release: router-0.1.0-20261013-claude-run-cap`

Nothing else is needed: there is no schema change and no new setting, and `maxRunning` stays (that image has it).

**Rolled out 2026-10-13.** ailab PR #1313 merged as `aea2b77c`.
- **Rollout:** Flux applied it at 17:38 UTC.
  - The old pod used its whole drain budget (`drained in 20151 ms`, `runtime closed in 98 ms`). The new pod
    `llm-router-7c87f55f78-wdtmw` (resources unchanged, 0 restarts) was ready about 20 s after the old one stopped.
  - In the journal, 17:33-17:39:30: 207 requests, none `abandoned`.
  - **Six long streams were cut by the restart** (`cancelled`, cause `shutdown`): five from dev-worker-1 and one from
    `covenant-demo-luna`. Checked in the journal afterwards:
    - **dev-worker-1:** all five conversations went on after the restart, with 1 to 23 later turns each, all
      completed except one failed and the turns then in flight. The Codex CLI retried and continued.
    - **`covenant-demo-luna`:** it is no Codex client, and its requests carry no conversation id, so whether that one
      request was retried cannot be shown. It may have been lost. The same key sent 14 more requests afterwards, all
      completed.
  - The other cancels in the window were `superseded`, the normal Codex follow-up pattern.
  - Router rollout acceptance passed: [run 85227](https://git.chifor.me/cchifor/ailab/actions/runs/85227).
- **Setting:** `maxRunning` 8 is still active after the restart, read from `/data/plugins.yml`.
- **Verified on the live router:**
  - `?search=codex-reviewer` returns reviewer-codex's requests (29 rows). They matched on the entered route
    `codex-reviewer` (the `route` field), which the search did not cover before. Their model, `gpt-6-astra`, does not
    contain the text. The key's name, `reviewer-codex codex-reviewer route`, also contains it, so the name match would
    find them as well.
  - `?search=claude-reviewer` returns reviewer-claude's (27).
  - `?search=reviewer` returns both bots' keys, including reviewer-codex's old one.
  - `REVIEWER-CODEX` matches the name regardless of case.
  - Each search took 0.09-0.6 s.
  - The page served at router.chifor.me carries the new search placeholder.

## Activity multi-value filters release (2026-10-13)

`router-0.1.0-20261013-activity-multi-filters-r2` deploys merged llm-router main `684ccfe27fbb3aded796066136a564050a98d5b1`
([#104](https://git.chifor.me/cchifor/llm-router/pulls/104) and its follow-up
[#105](https://git.chifor.me/cchifor/llm-router/pulls/105)), on the owner's request. Two changes:
- a filter can take more than one value, so both reviewer bots show at once;
- the table's filters survive a reload and a sign-out.

**What changes.**
- **Several values per filter.** Every + Filter field (Result, Source, Route, Served by, Model) is a checklist.
  - A click ticks or unticks a value, and the menu stays open for more.
  - Values of one field are alternatives; different fields all apply.
  - The chip names the first two values and then `+N`; its title lists all of them.
  - For the reviewers, tick `reviewer-codex …` and `reviewer-claude …` under Source.
- **Remembered.** The search, sort, filters, density and hidden columns are kept in the browser's localStorage
  (`router.activity.query`, `.hidden`, `.density`).
  - A reload, or signing out and in, finds the table as it was left. Sign-out does not clear storage.
  - It is per browser, not per user: another admin on the same browser profile sees the same filters.
  - A remembered Source on a key revoked since keeps its name (`… (revoked)`) and can be unticked.
- **API (additive).** `GET /admin/v1/trajectories` accepts a repeated `status`, `model`, `accountId`, `agentId`,
  `principal` or `route` (`?principal=key:a&principal=key:b`), any of the values matching.
  - At most 50 values per filter, each at most 512 characters.
  - `status` counts the distinct statuses after splitting its comma lists, up to 50 (#105). More than that gets 400
    `INVALID_QUERY` rather than a silently shortened list. The live image before this one kept the first 6.
  - Any other parameter stays single; a repeat gets 400 `INVALID_QUERY`.
  - Single-value calls behave as before.
  - The namespace stays one exact `namespace=?` in the store and never takes a list.
- **Reusable.** The table code is generic (`apps/web/table/`: `toggleFilter`, `useTableState`), so the next page that
  uses the table gets both features. The trueswarm-admin directory table gets the same change in its own PR.

**Image.**
- Archive `router-0.1.0-20261013-activity-multi-filters-r2.tar.gz`, SHA-256
  `23af164cbe50aebea6e5a79754db48b94e3ecfbfe47422e7b562b0d65e53d22b`.
  - Built in the pinned Node 26.10.0 image on dev-worker-1, and the production smoke passed.
  - Relay v0.2.0 asset 220.
- Relay branch `release/router-activity-multi-filters-r2-image` (`f54a6cdd`),
  [run 85357](https://git.chifor.me/cchifor/relay/actions/runs/85357); receipt `deployment-images-85357.json`.
- Image `registry.chifor.me/llm-router/router@sha256:c3460ff20f0cedafe802438dd5ef1542e7faad839aafcc9fa1834a27da106b4e`
  (tag `parity-f54a6cdddd27-85357`; the digest was checked in the registry).
- An earlier image of #104 alone is not deployed. That was `router-0.1.0-20261013-activity-multi-filters`, asset 218,
  run 85343, `sha256:f21a42a1…`. reviewer-codex held it on this PR until the #105 status cap was in.
- **Before merge:**
  - CI on Linux passed for both PRs, browser suite included.
  - Both reviewer bots approved #104 and #105.
  - reviewer-codex's namespace finding on #104 was answered with evidence and hardened (`f79ac17`).
  - reviewer-claude's status-cap nit became #105.

**Rollback.** Revert the image digest and both pod-template annotations together, and keep the resources:
- `image: registry.chifor.me/llm-router/router@sha256:62d4885cd0954687ed128bf9e0ac76c0366356991f0cf1f8467839ca6b33ddef`
- `chifor.me/source-commit: 2baf22df220a7ce0811e98aeee55b87593528e3d`
- `chifor.me/release: router-0.1.0-20261013-activity-search`

Nothing else is needed: there is no schema change and no new setting. The old page reads a remembered multi-value
query as nothing (it never read `router.activity.query`), and a repeated filter parameter is refused again (400).

**Rolled out 2026-10-13.** ailab PR #1315 merged as `8c7b7763` at 18:51 UTC.
- **Flux:** the GitHub mirror had the commit at once. A `requestedAt` nudge on `gitrepository/flux-system`, then on
  `kustomization/apps` once `infrastructure` had applied, rolled it out at 18:52.
- **Drain:** the old pod used its whole drain budget (`drained in 20199 ms`, `runtime closed in 129 ms`).
  - **Two requests were cut** (`cancelled`, cause `shutdown`).
    - **dev-worker-1:** a Codex stream. Its conversation went on afterwards, with 5 later turns (4 complete, 1 running
      when checked).
    - **reviewer-claude:** a `claude-reviewer` request. It carries no conversation id, so a retry cannot be shown in the
      journal; that key's next request was running when checked.
  - In the journal, 18:50-18:55: 120 requests, of which 2 `shutdown`, 1 `superseded`, and none `abandoned` (none in the
    last 500 either).
- **New pod:** `llm-router-6b949b9f67-d2htb`, running the r2 digest with resources unchanged. It started at 18:52:05 and was
  ready at 18:52:24.
- **Acceptance:** router rollout acceptance passed, [run 85386](https://git.chifor.me/cchifor/ailab/actions/runs/85386).
- **Verified on the live router** (admin API through a port-forward):
  - **Several sources at once:** the three active reviewer keys in one request (`?principal=…` ×3) return rows from all
    three (200 rows at `limit=200`, 0.03 s).
  - **Several routes at once:** `?route=codex-reviewer&route=claude-reviewer` returns 115 rows, 50 and 65 (0.42 s).
  - **Refused with 400:** 51 principals, 51 statuses in one comma list, and a repeated `namespace`.
  - **Unchanged:** a single `?principal=` behaves as before (200).
  - **The page:** router.chifor.me serves the new bundle (`index-Dh9PoQfc.js`, which carries the checklist and stored-query
    code).

## Activity date/time and duration, usage cards, removable network servers release (2026-10-14)

`router-0.1.0-20261014-activity-datetime` deploys merged llm-router main `599ad79698420551747f78eb046b401190acf9ca`
([#106](https://git.chifor.me/cchifor/llm-router/pulls/106)), on the owner's request. Four UI fixes:

**What changes.**
- **Activity: Date / time** replaces **Time**.
  - The time is on top and the day under it: Today, Yesterday, or "Sun, Oct 11", with the year when it is not this
    year's. The full timestamp shows on hover.
  - With the time alone, rows of different days looked out of order once sorted. Sorting still orders the loaded rows
    by the full timestamp.
- **Activity: Duration** replaces **Latency**.
  - It always was `endedAt - startedAt`: the whole request, queueing, retries and the full stream included. Only the
    name changes.
  - A running request shows its time so far (`42s…`), ticking every second, and sorts by it.
  - The detail pane reads `took 18.4s · first token after 2.3s`, and its timeline has a "First token after …" line,
    from the journal's `stream.first_content` event. The list endpoint strips events, so the table does not show it.
  - Both columns keep their ids (`latency`, `time`), so a sort or hidden column a browser saved still applies.
- **Status: usage cards** lay out like provider cards.
  - The name has its own full-width line, the account line sits under it, and the running pill is on the right.
  - The 7-day footer is one figure per row: Requests, Tokens in, Tokens out, Errors.
- **Status: network servers can be removed.**
  - Found and Restricted rows are scan records, not configuration or accounts, so Settings > Servers never listed them
    and every scan added them back.
  - Each row that is not declared has a Remove button with an inline confirmation. "Removed from scans (N)" lists the
    removed addresses, each with Restore.
  - A removed address loses its record at once, and sweeps no longer connect to it, until it is restored.
  - A declared server (the `discovery-network` plugin's `servers` setting) is removed in the settings instead; its row
    links there. Declaring a removed address takes it off the list at the next start.
- **API (additive).** `POST /admin/v1/discover/network/ignored {server, restore?}`, administrators only, audited as
  `discovery.server_ignored` / `discovery.server_restored`. `GET /admin/v1/discover/network` gains `ignored`.
  - The list lives in the plugin's KV store (`discovery-network/ignored`), at most 256 addresses.

**Image.**
- Archive `router-0.1.0-20261014-activity-datetime.tar.gz`, SHA-256
  `d63299c8c9cf43175c829ca8c2f931cda07d89f6529b8ac339e966026c4ea069`.
  - Built in the pinned Node 26.10.0 image on dev-worker-1, and the production smoke passed.
  - Relay v0.2.0 asset 235.
- Relay branch `release/router-activity-datetime-image` (`a1a73e1c`),
  [run 85871](https://git.chifor.me/cchifor/relay/actions/runs/85871); receipt `deployment-images-85871.json`.
- Image `registry.chifor.me/llm-router/router@sha256:e86536b0436414bbe8f8c4c4e2ec4fce70569cb519247ee3a0203a28f8e39750`
  (tag `parity-a1a73e1c5862-85871`; the digest was checked in the registry).
- **Before merge:**
  - CI on Linux passed, browser suite included.
  - Both reviewer bots approved #106 after three rounds.
    - reviewer-claude: a removed-then-declared address could not be restored (409), and a scan could start before the
      saved list loaded. Both were fixed (`673f229`).
    - reviewer-codex: a running row's duration only moved when something else re-rendered the page. It now ticks on a
      shared 1 s clock (`e06d5cd`).
  - reviewer-codex's review of the last head was quarantined after 5 `server_is_overloaded` failures (Codex
    `gpt-6-astra` at capacity, about 20 % of Codex requests at the time). It was requeued on reviewer-2 with
    `reviewbot.py /etc/reviewbot/config.json --requeue cchifor/llm-router 106`, and then approved.

**Rollback.** Revert the image digest and both pod-template annotations together, and keep the resources:
- `image: registry.chifor.me/llm-router/router@sha256:c3460ff20f0cedafe802438dd5ef1542e7faad839aafcc9fa1834a27da106b4e`
- `chifor.me/source-commit: 684ccfe27fbb3aded796066136a564050a98d5b1`
- `chifor.me/release: router-0.1.0-20261013-activity-multi-filters-r2`

Nothing else is needed: there is no schema change and no new setting. The old image ignores the `ignored` KV key, so
removed network servers come back at the next scan. The old page shows the old Time and Latency columns again, with the
same stored sort.

**Rolling forward again after a rollback** hides the servers removed before the rollback once more: the old image
leaves the `discovery-network/ignored` KV key in place. To bring them back, Restore each one after rolling forward, on
the new image (the old one has no Restore control): Status > Network servers > Removed from scans, or
`POST /admin/v1/discover/network/ignored {"server": ..., "restore": true}`.

**Rolled out 2026-10-14.** ailab [#1320](https://git.chifor.me/cchifor/ailab/pulls/1320) merged as `73ca3262` at
08:44 UTC.
- **Flux:** the GitHub mirror had the commit at 08:44:20. As in every router release, a manual `requestedAt` nudge on
  `gitrepository/flux-system`, then on `kustomization/apps` once `infrastructure` had applied (08:44:30), rolled it out
  at once. Without the nudges, `apps` waits for its next interval.
- **Drain:** the old pod used its whole drain budget (`drained in 20169 ms`, `runtime closed in 120 ms`).
  - **Six requests were cut** (`cancelled`, cause `shutdown`): five Codex streams from dev-worker-1 (2), dev-worker-3 (2)
    and dev-worker-4 (1), and one `gpt-6-luna` chat request from the `covenant-demo-luna` key. Every one of those keys
    sent more requests afterwards, and each dev-worker conversation went on with later turns.
  - In the journal: none of the newest 500 requests is `abandoned` (`GET /admin/v1/trajectories?limit=500`, counting
    `status: abandoned`, at 08:49 UTC).
  - The edge held the gap: a `/health` call through router.chifor.me during the restart answered 200 after 40 s.
- **New pod:** `llm-router-67f76d8bd7-qz49c`, running the new digest with resources unchanged. It started at 08:44:53
  and was ready by 08:45:16.
- **Acceptance:** router rollout acceptance passed, [run 85909](https://git.chifor.me/cchifor/ailab/actions/runs/85909)
  (finished 08:45:28, after the new pod was ready).
- **Verified on the live router** (admin API through a port-forward):
  - router.chifor.me serves the new bundle (`index-ryUUYTDx.js`, which carries "Date / time", "Removed from scans" and
    "first token after").
  - `GET /admin/v1/discover/network` returns `ignored: []`, with the two Restricted servers (192.168.0.88:8080,
    192.168.0.189:8080) still listed, ready to be removed.
  - A request's detail carries `stream.first_content` (e.g. took 17.7 s, first content after 16.5 s).
- **Not this release:** Codex was at capacity all morning.
  - In the 37 minutes before the restart, 127 of 478 requests through the router failed upstream (27 %:
    `server_is_overloaded` 115, `server_error` 11, other 1). reviewer-codex's review of llm-router #106 was quarantined
    after 5 such failures and had to be requeued.
  - In equal 4.7-minute windows around the restart (journal pages from
    `GET /admin/v1/trajectories?limit=500&before=...`): before, 63 requests, 10 failed (16 % of those finished); after,
    76 requests, 10 failed (15 % of the 67 finished), all upstream overloads but one.
  - The 6 `deferred` requests at 08:48 (`CAPACITY_UNAVAILABLE`) were the whole Codex pool busy: `codex` and `codex-2`
    at their concurrency, `codex-3` and `codex-4` out of primary-window quota, `codex-5` cooling down after an overload.
    The same happened at 06:12 and 06:52, before the release.

## Overload handling, metrics and alerts (2026-10-14)

**The incident.** From 06:00 UTC OpenAI's "Degraded performance in Codex and ChatGPT Work" refused
20-30 % of the router's Codex requests for over three hours (journal 05:58-08:46: 487 of 2,277
requests failed, 419 of them `server_is_overloaded`, 51 `server_error`; the 24 h baseline was 0-3 %
per hour, even at 2,575 requests/hour). The edge and the router added no errors of their own.
Turn-level impact was small (278 failure chains, 270 recovered on the Codex CLI's retries, 8 turns
lost), the cost was latency and quota. The analysis also found four router-side gaps, each closed
below. The owner's instruction was to leave the weekly-cap question (codex-3/codex-4 at 100 %, the
Pro accounts burning toward it) alone.

**Live configuration (admin API, `PUT /admin/v1/config` with `If-Match`):**
- **Revision 1541** (09:51 UTC) is the intended state:
  - `gpt-6-luna` gained `codex-5` as a fifth deployment (`codex-5-gpt-6-luna`, round-robin,
    `maxAttempts 2` unchanged). With codex-3 and codex-4 capped and `codex` often at its concurrency
    limit, the route had been one account for the covenant demo and `strive-platform-production`.
    `codex-5` got `visionModels: [gpt-6-luna]` like the other Codex accounts (image input is
    refused on an account whose `visionModels` lacks the model).
  - New route **`qwen3.8-27b`**: one deployment on `lan-192.168.0.28-18020` (cloud2 vLLM, which
    serves exactly that model name), `access: [local]`, `priority`, `maxAttempts 1`, `compat lenient`.
    Until then nobody could reach the model through the router: the platform's catalog routes its
    `local` group (including `openai:qwen3.8-27b`) here, and the covenant demo key sent it 11 times
    in the window for `ROUTE_NOT_ALLOWED`. Smoke: `POST /v1/chat/completions` 200 on both routes.
  - **The covenant app's key was re-issued** (a key's routes could not be changed then). The
    app is a workbricks (platform) app, so the key follows the `workbricks-app-<app>` naming:
    `key_b62258d8a42c` (`workbricks-app-covenant`, routes `[gpt-6-luna, qwen3.8-27b]`, expires
    2027-01-12), created 11:58 UTC with `POST /admin/v1/keys` and revealed once with
    `POST /admin/v1/keys/reveal/<revealId>` (the reveal expires 10 minutes after creation; the token
    cannot be shown again). `GET /v1/models` with it lists both routes; a qwen request through it
    answered 200. An interim key created at 11:10 under the wrong name
    (`covenant-demo-luna-qwen-20261014-1110`, `key_0fbd06bbff5c`) was never handed out and was revoked
    at 11:58.
  - **Still open (owner: chifor, target 2026-10-21):** the token is held only in the owner's
    workstation ops checkout (`work/home/ailab`, gitignored `kubernetes/infra/_out/`,
    `llm-router-key-workbricks-app-covenant.txt`); the app's deployment is not in this estate (the
    key is in no cluster Secret; `strive-platform-production`, routes `all`, is the one in
    `strive-ailab/llm-router`). Put the token into the app's configuration, delete the local file,
    then `DELETE /admin/v1/keys/key_3f7b1a2160da` (the old luna-only key
    `covenant-demo-luna-20260928-1738`, left active so the app keeps working until then). If the
    checkout is lost before the handoff, re-issue (one `POST` + one reveal) rather than search for a
    copy. **2026-10-23:** by then only platform CI used `key_3f7b1a2160da`, so it was replaced and
    revoked (see "Platform eval key (2026-10-23)").
- **Revision 1540 was a mistake, live for two minutes** (09:49-09:51): `gpt-6-luna` as a *pointer*
  to `pool-codex` (and `default` repointed to the pool, which the config store requires). A pointer
  serves route mode only: a chat client that sends the alias as `model` gets 400 `MODEL_REQUIRED`.
  Only the administrator's own smoke request hit it (journal checked). Do not repeat it for a
  model-mode route; the pointer form is for the Codex CLI's native routes (`dw-N`).
- Rollback to the previous luna route: `GET /admin/v1/config/revisions/1539`, then
  `POST /admin/v1/config/revert` (or the Assistant's `revert_config`).

**llm-router #107** (merged main `ae0f061623720ac164a45ea6631da2ee3b1b46c1`, release `router-0.1.0-20261014-overload-metrics`, archive sha256
`cd7584a111e3d4ece345f1765c48ca6c32a8d792f1b64292b2bdfa3760d941d2`, relay asset 237 on v0.2.0, relay run 86088, image
`sha256:43a6fc179dbfda924be213794755f2e1a46de7ad83f63bacbe589f8f41c243df`, rolled out by the ailab PR `feat/llm-router-metrics-alerts` of 2026-10-14):
1. **The translated path fails over on an early overload.** `runSse` (chat completions and
   Responses translated to the subscription API) had classified every `response.failed`/`error`
   as `upstream`, 502, not retryable, so model-mode routes (`gpt-6-luna`, `codex-reviewer`) never
   failed over while the native path (#98) did: 48 of the 487 failures, 11 of the 15 reviewer
   overloads and all 32 luna overloads. Now an overload (`server_is_overloaded`, `server_error`)
   before anything was yielded is `unavailable`, 503, retryable, with the upstream code, and so is
   a stream that ends before any output without a terminal event. In the journal: a model-mode
   request now shows `attempt.failed {code: unavailable, retryable: true}` then `retry.scheduled`.
2. **The re-key stays off while the provider is overloaded for everyone.** 53 conversations were
   re-keyed in the window and 52 of those attempts failed too; a new key costs the prompt cache
   (98 % cached on the same key, about 50 % after a new placement). The engine keeps the last
   5 minutes of attempt outcomes per provider and, at the decision, re-keys only when other
   requests' overload share is under 0.2 (or under 10 samples); otherwise the count resets and the
   journal says `conversation.rekey_skipped {afterOverloads, overloadShare, samples}`.
3. **A `metrics` plugin.** `GET /admin/v1/metrics` (administrator token) and, with
   `ROUTER_METRICS_PORT=9464` (router.yaml), unauthenticated `GET /metrics` on 9464. Counters from
   the journal (`llm_router_requests_total`, `llm_router_attempts_total`, `llm_router_tokens_total`),
   gauges from the usage plugin's readings (`llm_router_account_limit_used_percent`,
   `..._resets_at_seconds`, `..._status`, `llm_router_account_credits_balance`) and
   `llm_router_inflight_requests`. Scraped by `apps/llm-router/podmonitor.yaml` (job `llm-router`,
   30 s); the NetworkPolicy admits the kube-prometheus-stack Prometheus pods on 9464 and the Service
   deliberately does not carry the port.

**Alerts** (`infrastructure/monitoring/llm-router-rules.yaml`, unit tests beside it): `LlmRouterMetricsAbsent`
(no target 15 m), `LlmRouterScrapeDown` (10 m), `LlmRouterFailureRatioHigh` (a route over 10 % failed for
15 m with at least 10 requests per 15 m), `LlmRouterAccountNearLimit` (weekly/primary window at 90 % for
30 m), `LlmRouterAccountLimited` (10 m), `LlmRouterProviderExhausted` (every account of a provider
limited, critical). Thresholds come from the incident's and the healthy day's numbers (file header).
The two per-account rules are `info` for Claude and Codex and `warning` for every other provider
(llm-router-rules.yaml): `pool-claude` routes around one spent Claude account by itself, so the Claude
warning is the pool's, `LlmRouterClaudePoolHeadroomLow` (fewer than two Claude accounts below 90 % of
their weekly window for 30 m). Since 2026-12-15, `info` alerts do not reach ntfy at all (Alertmanager
routes `severity=info` to null, kube-prometheus-stack.yaml): they are dashboard and Alertmanager context.
The `warning`s go to the operators' topic `ailab-alerts-low`, not the owner's phone;
`LlmRouterProviderExhausted` (critical) pages it.

**Reviewer bot (ailab #1322).** A backend overload the router reports is `UpstreamBusy` on
reviewer-1/2: no park, no tier descent, no ordinary or deadline attempt; its own counter
(`jobs.busy_attempts`, 2/4/8/16/32/60-minute waits, `pr_reviewer_max_busy_retries` 10). See
dev-workers.md § reviewers. Before this, reviewer-2 walked `platform#2275` to attempt 4 of 5 in half
an hour of the incident.

**Deliberately not done:** `pool-codex` `maxAttempts` stays at 2. 146 of the window's 168 two-attempt
failures had an untried eligible account, but second attempts failed 62 % of the time during the
incident, so a third attempt mostly adds load and quota burn. Revisit once the failover rescue rate
(journal: `retry.scheduled` followed by `request.complete`) is back near 75 %.

**How to check after the rollout.**
- `GET /admin/v1/metrics` answers text with `llm_router_requests_total`; after a minute Prometheus has
  `up{job="llm-router"} == 1` (port-forward `svc/kube-prometheus-stack-prometheus 9090` and query).
- A model-mode overload before output now journals `retry.scheduled` (filter Activity by
  the reviewer-codex key under Source and look at a failed row's events).
- `conversation.rekey_skipped` appears only while the provider-wide share is high.
- Rollback: the previous digest and annotations (`e86536b0…` / `599ad796…` /
  `router-0.1.0-20261014-activity-datetime`) AND drop `ROUTER_METRICS_PORT` with the `metrics`
  containerPort in the same revert: the old image opens no listener there, and a pod that still declares
  the port keeps a PodMonitor target that refuses connections, so `LlmRouterScrapeDown` fires (warning)
  for as long as the old image runs. If the port must stay for some reason, silence that alert for the
  duration instead. The PodMonitor and the rules can stay either way.

## Assistant full control release: account read-back and the rest of the admin API (2026-10-14)

`router-0.1.0-20261014-agent-control` deploys merged llm-router main `ac0d33db47f354dcf374d9d79b92624293872c83`
([#108](https://git.chifor.me/cchifor/llm-router/pulls/108), [#109](https://git.chifor.me/cchifor/llm-router/pulls/109)
and the wording follow-up [#110](https://git.chifor.me/cchifor/llm-router/pulls/110)), on the owner's "implement and deploy all the
aboves". The Assistant (the router's own agent) could set an account's concurrency but never read it, and had no tool
for a good part of the admin API. Chat and tools only: no schema change, no new setting, no new endpoint.

**What changes.**
- **Account read-back (#108).** `inspect_account` shows every setting `update_account` and `configure_models` take
  (concurrency among them), what is happening now (requests in flight against the concurrency, health, a running
  cooldown, the plan limits the usage plugin has read) and the routes using the account, pointers included
  (`front → default · gpt-a`). `list_routes` carries `concurrency` and `inFlight` per account; `router_status` gains an
  "In flight / limit" column. `update_account` takes `tools` (refused where the provider plugin cannot run them, e.g.
  Claude in single-turn mode), `vision` and `clearCooldown: true`. The model's configuration summary names each
  account's concurrency. Secret values never appear, only references.
- **The rest of the admin API (#109).** Eleven tools, each registered by the plugin that owns the domain:
  - `plugin_settings` / `configure_plugin` (api-admin): a plugin's fields with value, default and description; whether a
    change applies at once or after a restart; a proposal per changed field, If-Match on the settings revision, Undo as
    a compensating `configure_plugin`. Refused for deployment-set settings and for `smart-pools` (its own tools).
    This is how the chat now changes provider-claude's parallel runs or upstream-health's interval.
  - `audit_log` (api-admin): newest first, by action prefix or actor, up to 200.
  - `list_bindings` / `release_binding` (api-admin): agent bindings and conversation placements with the key the admin
    API takes; releasing is a proposal with no undo, audited `placement.deleted` / `binding.deleted` with `via: chat`.
  - `list_secrets` / `check_secret` / `remove_secret` (secret-store): references, labels, when stored and last used, the
    accounts using each; deleting is an explicit approval with no undo and is refused while an account references the key.
  - `refresh_models` (provider-registry): adds the models the provider lists now, removes nothing, names what it no
    longer lists.
  - `route_stats` (trajectory-recorder): requests, errors and p95 per route and tokens per account over 30m to 24h.
  - `ignore_network_server` (discovery-network): remove or restore a scanned server, with an undo each way.
- **Approval gate (the same for every change tool, the new ones included).** A change tool never changes anything
  itself: it returns a proposal, shown as a card with a diff, and the change happens only when an administrator presses
  Apply (`packages/plugins/agent-core`, README "Changes are proposals"; operators and viewers see the card but cannot
  apply). A session an administrator has set to "apply automatically" applies ordinary proposals without the click;
  proposals marked `explicit` are never applied that way and always wait for the click. Of the new tools,
  `remove_secret` is `explicit` (irreversible: the value cannot be recovered); `configure_plugin`, `refresh_models` and
  `ignore_network_server` are ordinary, undoable proposals. `release_binding` is an ordinary proposal as well, and its
  card says "Undo: none" because nothing is lost that an undo would bring back: a released conversation placement is
  re-created on the conversation's next turn (possibly on another subscription, at the cost of its prompt cache), and
  a released agent binding is re-created by route affinity on the agent's next request. It touches no account, no
  configuration and no stored data, so in an "apply automatically" session it runs without the click. The audit entries (`secret.deleted`, `placement.deleted`, `plugin.settings_changed`, ...) are
  written by the apply, after the human decision, never instead of it. The model-backed Assistant cannot change its own
  approval mode (that is a UI setting, `PUT /admin/v1/chat/settings`, administrators only).
- **Kept out of the chat on purpose:** plugin install and the chat's approval mode (the UI), join tokens for
  self-registering servers and a subscription's label (the console, so the assistant can never invent one).
  `reject_registration` and `revoke_registration` already existed.

**Image.**
- Archive `router-0.1.0-20261014-agent-control.tar.gz`, SHA-256 `fe66fd6a7f695c567a0ce40ca6496d0d0ac4f7bfbe4dcdf399a7c0ec9a011d1b`.
  - Built in the pinned Node 26.10.0 image on dev-worker-1, and the production smoke passed.
  - Relay v0.2.0 asset 252.
- Relay branch `release/router-0.1.0-20261014-agent-control-image` (`92e4222a`),
  [run 87097](https://git.chifor.me/cchifor/relay/actions/runs/87097); receipt `deployment-images-87097.json`.
- Image `registry.chifor.me/llm-router/router@sha256:3e0f67b5937ace37a8339710d4f6347eefa031214f4b2c096d3bc79380ac2928` (tag `parity-92e4222a13fe-87097`; the digest was checked in the registry).
- **Before merge:** CI on Linux passed on all three PRs; both reviewer bots approved each.
  - #108: reviewer-codex's finding (pointer routes missing from an account's route list) was fixed in
    [`cdaca9d`](https://git.chifor.me/cchifor/llm-router/commit/cdaca9d71a087ab1f280509ca712ebe25f5745b6); reviewer-claude's
    two nits were answered on the PR (the `support()` default mirrors the agent-route rule) and fixed in
    [`c892c83`](https://git.chifor.me/cchifor/llm-router/commit/c892c839ee103cfb831f100fb536187f07507a1e) (in #109).
  - #109, two rounds: [`8ee2670`](https://git.chifor.me/cchifor/llm-router/commit/8ee2670b6c760b71603e925c13f154dea9c4f303)
    (route_stats totals the selected route, refresh_models reports what fit the 100-model catalog, audit_log says when a
    filtered search stopped at the 500 most recent entries, a test pins that remove_secret is refused at approval time
    once an account took the key) and [`8e7a011`](https://git.chifor.me/cchifor/llm-router/commit/8e7a01105443509ac16429f9f79591a059e49494)
    (`Store.listBindings(limit?)`, the limit applied in the SQLite query). The findings and the answers are on the PR.
  - #110: the `list_bindings` description (agent bindings by key, placements most recently used first).
  - Locally: `tsc --noEmit` clean, `vitest run` 1857 passed, `check:architecture` only the known #79 line.

**How to check after the rollout.**
- In the Assistant: "inspect codex-2" answers a Setting/Value table whose Concurrency row reads `N in flight of 12`;
  "show the upstream-health settings" lists intervalSeconds 30; "what is in the audit journal" lists recent entries.
- `router_status` (or `/status` in the guide) shows the "In flight / limit" column.
- With the model-backed Assistant (not the guide), ask "what can you do?": the answer names the new tools, because the
  system prompt's "what you can do" line lists them. The prompt itself is not exposed over HTTP; this question is the
  way to see it from outside.

**Rollback.** Revert the image digest and both pod-template annotations together, and keep the resources:
- `image: registry.chifor.me/llm-router/router@sha256:43a6fc179dbfda924be213794755f2e1a46de7ad83f63bacbe589f8f41c243df`
- `chifor.me/source-commit: ae0f061623720ac164a45ea6631da2ee3b1b46c1`
- `chifor.me/release: router-0.1.0-20261014-overload-metrics`

Nothing else is needed: no schema change, no new setting, no new endpoint. A conversation in which the model called one
of the new tools keeps its transcript; the old image simply no longer offers them.

## Overload attribution release: time to first content, provider overload share, an evidence-based re-key gate (2026-10-15)

`router-0.1.0-20261015-overload-attribution` deploys merged llm-router main `48c4a7f09b4c037950d1f80dee259d25a4e3c6a6`
([#111](https://git.chifor.me/cchifor/llm-router/pulls/111)), with two new alert rules beside the six of 2026-10-14, on the
owner's "implement and deploy 2 and 3" of the analysis below.

**The second window.** From 06:00 to past 09:35 UTC on 2026-10-15 the Codex backend queued every request for a steady
31 s before its first content and shed a quarter of the streams after they had started (journal 2026-10-14 17:45 to
2026-10-15 09:35: 0 overloads in about 2,550 requests until 06:00, then 92 in 451). It hit every Codex account and
every dev-worker conversation; a conversation that failed over to a cache-cold sibling was shed there at the same
rate. The CLI's own retry (the `server_error` rewrite of 2026-10-12) recovered 37 of 39 failure chains; the two that
did not were client cancels. The cost was latency and quota, not lost turns. The owner's pasted analysis had read it
as the `dw-3` conversation's binding sending it back to one overloaded account, and asked for a retry after the first
content; that retry is not buildable (the client already holds the response id and output of the first attempt, and
the sibling sheds at the same rate), and the binding was not the cause. What was missing was attribution: the route
rule fired for `dw-3` at 27 % and read as a route problem, and the earliest sign of the window, the time to first
content, had no series at all. The 10 re-keys of the window (`conversation.rekeyed`) rescued nothing, as the 53 of
2026-10-14 had not: the provider-wide gate of 2026-10-14 (`REKEY_BROAD_SHARE` 0.2) did not trip because the other
requests' overload share sat at 16-18 %.

**What changes.**
- **`llm_router_first_content_seconds{account,provider}`** (llm-router #111): a cumulative histogram (buckets 0.5 s to
  300 s, `_sum`, `_count`) of the time from an attempt's start to its first content (text, tool call, image or native
  output), from the journal's `stream.first_content`, by the account that produced it. The event now carries
  `attemptElapsedMs` beside `elapsedMs` (since the request started): the histogram reads the attempt's own time, so a
  failover's earlier attempt is not charged to the account that then served (reviewer-claude's finding on #111). The
  healthy day sits at 1-5 s whatever the context size (dev-worker turns of 100-180k input tokens at 2.7-3.7 s); the
  queue sat at 22-32 s on every account.
- **The re-key's provider-wide gate needs evidence that the provider serves others** (llm-router #111,
  `REKEY_WINDOW_MS` 15 min, `REKEY_BROAD_SHARE` 0.1, `REKEY_BROAD_OVERLOADS` 2). The streak itself is unchanged: three
  overloads in a row, before or after output, re-key a conversation, because the mechanism's own incident (2026-10-12,
  one conversation failing 83 % while others on the same accounts were fine) was mostly mid-stream (17 of that
  morning's 23 overloads came after output). What failed on 2026-10-15 was the gate of 2026-10-14, and not at its 0.2
  threshold: replayed from the journal, at the ten re-key decisions the other requests of the previous 5 minutes
  numbered 0 to 9 (the conversation was most of the provider's traffic), so the gate's 10-sample floor was never
  reached and every decision re-keyed by default. Now too few samples keep the key instead of re-keying blind
  (`conversation.rekey_skipped` with `samples` under 10), the window is 15 minutes (the alert's), the share 0.1 (the
  alert's threshold; the healthy baseline is 0-3 %), and one stray overload among the samples does not pass for the
  provider. Replayed, that holds all ten decisions of 2026-10-15 (7 for lack of evidence, 3 by a 22-27 % share) and
  keeps the designed case: a conversation failing while ten or more others are served re-keys. The first version of
  #111 had instead dropped mid-stream overloads from the streak; reviewer-claude pointed out that this gives up
  re-keying for exactly the conversation the mechanism exists for, and that the gate was the lever that failed; the
  replay then showed which part of the gate. Agreed and changed, twice.
- **Two alert rules** (`infrastructure/monitoring/llm-router-rules.yaml`, unit tests beside it):
  - `LlmRouterProviderOverloadShareHigh`: attempts that ended on an upstream overload as a share of all attempts on
    the provider, over 15 minutes, above 10 % for 15 minutes, on at least 10 attempts in the window. Per provider,
    from the existing `llm_router_attempts_total`: the route rule says a route fails, this one says whose fault it is.
    Its description says what not to do (release bindings, re-key, repoint routes, raise concurrency).
  - `LlmRouterFirstContentSlow`: the provider's median time from an attempt's start to its first content over 15
    minutes above 20 s for 10 minutes, on at least 10 attempts with content. Fires about an hour before the share rule
    did on this window's shape. The quantile reads the new histogram, so the rule is silent until this image is live,
    and silent again (never wrong) if the image is rolled back.
- Nothing else: no schema change, no new setting, no new endpoint, no live-config change. `pool-codex` keeps
  `maxAttempts 2`; the binding of the analysed conversation was not released.

**Image.**
- Archive `router-0.1.0-20261015-overload-attribution.tar.gz`, SHA-256 `8bca1cb13f7c984702e1cf1ec87053e8e1da3ffc2dd621e9ed7c2b22fa966e01`.
  - Built in the pinned Node 26.10.0 image on dev-worker-1, and the production smoke passed.
  - Relay v0.2.0 asset 280.
- Relay branch `release/router-0.1.0-20261015-overload-attribution-image` (`cc95c46a6d20`),
  [run 87633](https://git.chifor.me/cchifor/relay/actions/runs/87633); receipt `deployment-images-87633.json`.
- Image `registry.chifor.me/llm-router/router@sha256:1e185f187fc143c011408e3c8c6377a8fd4f8f34fbacbeac1df9529255da6aff` (tag `parity-cc95c46a6d20-87633`; the digest was checked in the registry).
- **Before merge:** CI on Linux passed; both reviewer bots approved. reviewer-claude's round-1 findings (the histogram charged a failover's earlier queue to the serving account; mid-stream overloads dropped from the streak) were fixed in [`6a5dd26`](https://git.chifor.me/cchifor/llm-router/commit/6a5dd264a26b6e80a50298d6b33920b7e8f49857), its round-2 findings (one stray overload tripping a 0.1 gate; a stale description) in [`6041c57`](https://git.chifor.me/cchifor/llm-router/commit/6041c577892f); the answers and the replay numbers are on the PR.
  Locally: `tsc --noEmit` clean, `vitest run` green, `check:architecture` only the known #79 line;
  `promtool check rules` 8 rules and `promtool test rules` green on the new fixtures (a fifth of a provider's attempts
  overloaded fires at 20 %, timeouts and a quiet provider do not, the healthy 3 % stays quiet; a 31 s queue fires at a
  38 s interpolated median, 2.5 s and a quiet provider do not).

**How to check after the rollout.**
- `GET /admin/v1/metrics` (or `:9464/metrics`) lists `llm_router_first_content_seconds_bucket{...,le="+Inf"}` after
  the first served request; in Prometheus,
  `histogram_quantile(0.5, sum by (provider, le) (rate(llm_router_first_content_seconds_bucket[15m])))` reads a few
  seconds per provider on a healthy day.
- Both new rules show in Prometheus (Alerts page, group `llm-router`, 8 rules) as inactive.
- In the journal, `stream.first_content` events carry `attemptElapsedMs`; during a provider-wide window
  `conversation.rekey_skipped` rows show an `overloadShare` of 0.1 or more, or `samples` under 10 when the
  conversation is most of the provider's traffic.

**Rollback.** Revert the image digest and both pod-template annotations together, and keep the rules:
- `image: registry.chifor.me/llm-router/router@sha256:3e0f67b5937ace37a8339710d4f6347eefa031214f4b2c096d3bc79380ac2928`
- `chifor.me/source-commit: ac0d33db47f354dcf374d9d79b92624293872c83`
- `chifor.me/release: router-0.1.0-20261014-agent-control`

With the old image `LlmRouterFirstContentSlow` reads an absent series and stays silent; `LlmRouterProviderOverloadShareHigh`
keeps working on the counter the old image already exports.

## Native Codex model catalog release (2026-10-17)

`router-0.1.0-20261017-native-catalog` deploys merged llm-router main
`2bea41bf238ccb3f2610a8346281b2efbb3bf6ce` ([#113](https://git.chifor.me/cchifor/llm-router/pulls/113)) for issue #112.
The native Codex pass-through now answers `GET /v1/models?client_version=...` with the complete Codex catalog when
the selected header/default route is native. It selects the first ready accessible Codex deployment on the effective
route, filters entries to that route's models, preserves provider metadata and order, and performs bounded per-account
and client-version caching with upstream and client ETag revalidation. Ordinary OpenAI model requests remain
unchanged; catalog failures return a safe 5xx so Codex keeps its bundled fallback. The shipped Codex pool also includes
`gpt-6.1-sol`.

**Image.**
- Archive `router-0.1.0-20261017-native-catalog.tar.gz`, SHA-256
  `d7eaf822aa52f3bf5c77d6cbd83c24b1f8092a2509f35a191201f973d22426dc`, Relay v0.2.0 asset 321.
- Relay branch `codex/relay-images` (`ec91bb8`), [run 90344](https://git.chifor.me/cchifor/relay/actions/runs/90344),
  receipt `deployment-images-90344.json`.
- Image `registry.chifor.me/llm-router/router@sha256:94fbba9602e99187e08ca168b5d77ad731bf63d1e0a08330209d5bfae4626092`
  (tag `parity-ec91bb80482d-90344`; digest checked by CI).
- Production smoke, focused native catalog tests, typecheck and build passed. The full Node 24 suite had 1,866
  passing tests; three existing Claude process-group tests remain environment failures. The architecture check still
  reports the known `packages/modules/inference/index.ts` side-effect line.

**Rollback.** Revert the image digest and both pod-template annotations together to the overload-attribution release:
- `image: registry.chifor.me/llm-router/router@sha256:1e185f187fc143c011408e3c8c6377a8fd4f8f34fbacbeac1df9529255da6aff`
- `chifor.me/source-commit: 48c4a7f09b4c037950d1f80dee259d25a4e3c6a6`
- `chifor.me/release: router-0.1.0-20261015-overload-attribution`

### Native catalog review follow-up (r2)

The first image passed the deployment checks, then the implementation review found three correctness limits: the
client-version cache needed bounded LRU eviction, an `ANY_MODEL` route needed to honor the selected account's
`allowedModels`, and provider body-read failures needed a safe mapped error. These are fixed in llm-router commit
`100a3f570d519ed4eb12bee58001a989229129f4` ([PR #113](https://git.chifor.me/cchifor/llm-router/pulls/113)). The API-owned
12-second deadline is now the only native catalog timeout. The focused Node 24 suite has 155 passing tests, including
an expired-cache refresh failure assertion.

**Image.**
- Archive `router-0.1.0-20261017-native-catalog-r2.tar.gz`, SHA-256
  `8637ce1887503d3a72f22c483b40d685a2073f7cb2662e79051eeb80fb8f94e7`, Relay v0.2.0 asset 323.
- Relay branch `codex/relay-images` (`d072c15d9ce29ffe66af9cf808f1a8e1d302a917`), [run 90362](https://git.chifor.me/cchifor/relay/actions/runs/90362),
  receipt `deployment-images-90362.json`.
- Image `registry.chifor.me/llm-router/router@sha256:2beb3aeda431e625c583d18c08f9d08501b0ee486a11291b5bb2b7bcee93aae6`
  (tag `parity-d072c15d9ce2-90362`; digest checked by CI).
- The production smoke, Node 24 typecheck, build, and focused native catalog tests passed. The architecture check
  retains the known pre-existing `packages/modules/inference/index.ts` side-effect finding.

**Rollback.** Revert the image digest and both pod-template annotations together to the first native catalog image:
- `image: registry.chifor.me/llm-router/router@sha256:94fbba9602e99187e08ca168b5d77ad731bf63d1e0a08330209d5bfae4626092`
- `chifor.me/source-commit: 2bea41bf238ccb3f2610a8346281b2efbb3bf6ce`
- `chifor.me/release: router-0.1.0-20261017-native-catalog`

### Native catalog refresh-cap follow-up (r3)

The r2 review then identified an unbounded in-flight refresh map and a disabled-model gap for accounts whose
`allowedModels` list is empty. llm-router commit `f00576fe112a58a342cfbfc050bd822117acbfa8` ([PR #113](https://git.chifor.me/cchifor/llm-router/pulls/113)) caps concurrent native catalog refreshes at 16, filters disabled models in both entitlement modes, and adds a mid-stream body-read failure test. The focused HTTP suite has 39 passing tests and the repository CI verification passed.

**Image.**
- Archive `router-0.1.0-20261017-native-catalog-r3.tar.gz`, SHA-256
  `1bb980c3b8aef6dab211a48a49386d5eaee0c58f87306a4ab4a4369bc49a4ccd`, Relay v0.2.0 asset 326.
- Relay branch `codex/relay-images` (`82da4c81a4740d1b51267ef6723c60bce73f56b9`), [run 90380](https://git.chifor.me/cchifor/relay/actions/runs/90380),
  receipt `deployment-images-90380.json`.
- Image `registry.chifor.me/llm-router/router@sha256:59a94f2836b69b357e33cc54bd7e6f1f844d01d5f39018a170358c3fd5d000c6`
  (tag `parity-82da4c81a474-90380`; digest checked by CI).
- Production smoke, Node 24 typecheck, build, focused tests, and architecture checks followed the repository CI
  verification; the architecture check retains the known pre-existing inference side-effect finding.

**Rollback.** Revert the image digest and both pod-template annotations together to r2:
- `image: registry.chifor.me/llm-router/router@sha256:2beb3aeda431e625c583d18c08f9d08501b0ee486a11291b5bb2b7bcee93aae6`
- `chifor.me/source-commit: 100a3f570d519ed4eb12bee58001a989229129f4`
- `chifor.me/release: router-0.1.0-20261017-native-catalog-r2`

## dsh key (2026-10-19)

dsh (`dsh.chifor.me`) takes every model from the router since 2026-10-19 (ailab ADR 0039;
`docs/runbooks/dsh.md`, "Models: llm-router"). No live configuration changed: one key was added.

- `key_353539972cec`, `dsh all routes (ailab dsh.chifor.me, ns dsh)`, `routes: all`, created with
  `POST /admin/v1/keys` under the admin bearer (`{"routes":"all","expiresInDays":365}`; expires
  2027-10-19). The token is escrowed ONLY as `LLM_ROUTER_API_KEY` in OpenBao `af/dsh/credentials`.
- dsh sends Codex models with `X-Router-Route: pool-codex` (model mode on the smart pool) on
  `/v1/responses`. It sends Claude (`opus`, `sonnet`, `haiku`, `fable`) and the local Qwen models by
  name on `/v1/chat/completions`. Through `/v1/responses` both of those answer `response.failed`.
- The journal shows its requests under that key's name. Revoke with
  `DELETE /admin/v1/keys/key_353539972cec`, after re-issuing per the dsh runbook if dsh should keep
  working.

## pi-web key (2026-12-11)

pi-web (`pi.chifor.me`, ailab ADR 0046, `docs/runbooks/pi-web.md`) takes its router models with one key. No live
configuration changed.

- `key_3dfcf9522542`, `pi-web all routes (ailab pi.chifor.me, ns pi-web)`, `routes: all`, created with
  `POST /admin/v1/keys` + reveal; expires 2027-12-11. The token is escrowed ONLY in
  `kubernetes/apps/apps/pi-web/router-key.sops.yaml`.
- Codex goes on `/v1/responses` with `X-Router-Route: pool-codex` (`gpt-6-astra`, `gpt-6-sol`, `gpt-6-luna`,
  `gpt-5.6-luna`); Claude and `qwen3.8-27b` go by name on `/v1/chat/completions`.
- Measured with this key through Pi 1.9: off the pool, `/v1/responses` refuses Pi's `prompt_cache_key` and `include`
  (400 `UNSUPPORTED_PARAMETER`), and the pay-per-use `openai` account answered Pi's chat completions for
  `gpt-6.1-sol`/`-terra` and `gpt-5.6-sol`/`-terra` with an upstream 400 whose body the router does not pass on.
- Revoke with `DELETE /admin/v1/keys/key_3dfcf9522542`, after re-issuing per the pi-web runbook.

## Management principals: `ROUTER_KEYS_FILE` (2026-12-18)

The router's inference keys (`POST /admin/v1/keys`) all have role `client` and get 403 on `/admin/*`, including the
MCP endpoint `/admin/mcp`. A management credential other than the administrator token is a principal in the
`ROUTER_KEYS_FILE` JSON array, which the router reads ONCE at startup (llm-router `apps/router/main.ts`;
`validateKeys` in `packages/kernel/http.ts`: token ≥ 24 characters and unique, principal id `^[a-zA-Z0-9._:-]{1,128}$`,
a valid namespace, role admin/operator/viewer/client, access a non-empty subset of local/api/subscription). **A
malformed or unreadable file stops the router from starting.**

> **Status: active.** `router.yaml` mounts the Secret read-only at `/run/llm-router-keys` (router container only;
> `defaultMode` 0440, fsGroup 1000, not optional) and sets `ROUTER_KEYS_FILE=/run/llm-router-keys/keys.json`
> (ailab #2471; the delivery and the reader policy came in #2467).

- **What exists.** Owner decision 2026-12-18: `dev-worker-3-mcp`, role `operator`, namespace `default` (every live route,
  account, pool and key is in `default`), access all three kinds, no route list, for dev-worker-3's route audit over
  MCP. Over MCP an operator gets the read tools (routes, pools, accounts, stats, requests) and the spend tools
  (`test_route`: one real request through a route, which it may approve itself). The MCP server does not register
  the configuration tools for it at all, so configuration changes go to an administrator, not through this
  credential (llm-router `packages/plugins/mcp/index.ts`, `defaultAgentPolicy`). Administrator-only reads stay closed
  to it: API keys and their usage, bindings, secrets, model probes, the audit log and the configuration history.
- **What else the bearer does.** It is also a valid `/v1` inference bearer on every route in `default`: `test_route`
  runs as the caller, so a route list would break the paid tests the operator role was chosen for. The journal names
  it `dev-worker-3-mcp`. dev-worker-3 keeps its ordinary client key for its own inference.
- **Custody.** The token was generated inside `openbao-0` (`sys/tools/random`, 32 bytes as 64 hex digits), never on a
  disk or in a transcript. Canonical copy: OpenBao `af/llm-router/management-keys`, field `dev_worker_3_mcp`, which ESO
  (`llm-router-management-keys`, reader policy `af-app-router-sessions`) templates into Secret
  `llm-router-management-keys`, key `keys.json`, mounted read-only into the router container.
  dev-worker-3's copy:
  `af/dev-workers/dev-worker-3`, field `llm_router_mcp_token`, used only through `cred exec` (the daily
  `openbao-devworker-provision` Job seed-patches, so an unseeded field survives). That document's other readers
  and writers, the same as for every credential in it, can see this field too. **Not escrowed** in the estate seed:
  it is revocable and re-mintable.
- **Rotate.** In this order, so dev-worker-3 never holds a token the router does not: (1) write a new value to the
  CANONICAL field only (generate inside `openbao-0`, as above); (2) `force-sync` the ExternalSecret and run the check
  below on the new Secret; (3) restart the router (10-minute notice to the dev-workers, outside Relay windows): the old
  token stops working; (4) copy the canonical value into dev-worker-3's field (CAS-bound patch, inside `openbao-0`) and
  compare the two hash prefixes. dev-worker-3's MCP access is down only between (3) and (4).
- **Roll back (reversible).** Revert ailab #2471 (one router restart, with the usual notice) and check that the
  bearer now gets 401 on `/admin/mcp`. STOP there: the Secret, the OpenBao copies and the reader policy stay, so a
  re-apply of #2471 (after the check below) brings the principal back without re-provisioning.
- **Revoke (permanent).** First the rollback above. Then remove the ExternalSecret and delete both OpenBao copies
  (`kv metadata delete` the canonical document; `kv patch` cannot drop a field, so rewrite dev-worker-3's document
  without it, CAS-bound). Last, narrow the `af-app-router-sessions` policy back (the drift guard: the two-path form
  becomes BASELINE and the one-path form DESIRED; re-run the Job). To drop only one principal while keeping the file,
  remove it from the template, run the check below, and restart.
- **The router starts only with this Secret.** The volume is not optional: if the Secret is missing (a rebuilt
  namespace, an OpenBao rebuild with no `management-keys` document), the router pod waits in `ContainerCreating`.
  Recovery: mint a new value with the custody steps above, `force-sync` the ExternalSecret, run the check below, then
  start the router; or, to start the router at once, revert #2471 and re-apply it later. The mount has no `subPath`, so
  an ExternalSecret refresh updates the file under a running router that read it at start-up: the file can be ahead of
  the router, and a new value takes effect at the next restart, planned or not (eviction, drain). So run the check
  below as soon as a change to the canonical value has synced, not only before a planned restart.
- **First sync.** The ExternalSecret stays unready (403 from OpenBao) until the `openbao-router-sessions-provision` Job
  has re-run with the two-path policy: delete the completed Job, reconcile Kustomization `openbao`, wait for the Job,
  then `force-sync` the ExternalSecret. `llm-router-sessions` has `wait: false`, so nothing else waits on it.
- **Before any restart that changes the file**, check the rendered Secret in a one-off pod with the router image and the
  router container's security context (uid/gid 1000, fsGroup 1000): it must read the file and pass the image's own
  `validateKeys`. A restart with a bad file is an outage until the change is reverted.

## Platform eval key (2026-10-23)

The owner asked on 2026-10-22/23 for ONE generic key for every platform App eval, replacing
`covenant-demo-luna-20260928-1738`, with OpenBao as its home. No router config revision changed: one
key was added and one revoked. Outside the router, a vault field and a CI secret were written.

- **`key_1cb2bb744e27` `strive-platform-eval`**, routes `[gpt-6-luna, qwen3.8-27b]`, expires
  2027-01-20. dev-worker-1 requested it through the agent-skill access-request flow, and the
  administrator approved it on 2026-10-22. Do not run evals on `strive-platform-production`: that key
  shares production's quota and rate limits.
  - **2026-12-07: route `claude-sub-opus` added**, so the platform evals can use Claude Opus through the router as their
    LLM judge (the old judge key was returning 401). The key's routes are now `[gpt-6-luna, qwen3.8-27b,
    claude-sub-opus]`. It was edited **in place via the router Assistant**: the token, its expiry and both homes below
    are unchanged, so nothing is rotated. The subscription route rejects `tool_choice`, so the judge sends its tools
    **without** it.
- **Two homes, one value. Rotate both:**
  - OpenBao `af/dev-workers/common`, field `llm_router_eval_key`, SEEDED from `common.json` in
    `devworker-seeds.sops.yaml` (seed-wins, `openbao-dev-workers.md`). Every dev worker reaches it
    with `cred exec common llm_router_eval_key LLM_ROUTER_API_KEY -- <cmd>`.
  - `cchifor/platform` Actions secret `LLM_ROUTER_API_KEY`, set at 2026-10-23 07:07:42Z
    (`PUT /repos/cchifor/platform/actions/secrets/LLM_ROUTER_API_KEY`, HTTP 204). The call used a
    `chifor` token minted for that one call and deleted right after (its next use answered 401).
    The value went from the vault to the request without being printed. Eight workflows read the
    secret: `eval-smoke`, `eval-nightly`, `eval-autonomy`, `eval-routing`, `eval-promotion-gate`,
    `agentic-ui`, `load-nightly` and `preview-env`. All of them set
    `LLM_ROUTER_BASE_URL=https://router.chifor.me/v1`. The org secret `OPENAI_API_KEY` dates from
    2026-07-09, before the router existed, so it is not a router key and was left alone.
- **Validation:** `eval-smoke` was dispatched on platform `main` (run 103421, 07:08Z). Its
  `model smoke (critical set)` job made 31 router calls as `key_1cb2bb744e27` and got no 401. The
  tests ended 12 passed and 2 failed, both failures a 503 `server_is_overloaded` from the upstream:
  the known flake, which failed this job 17 times on each of 10-21 and 10-22 with the old key. After
  the swap, the old key had no requests.
- **Revoked** `key_3f7b1a2160da` with `DELETE /admin/v1/keys/key_3f7b1a2160da` at 07:15:28Z. At that
  point no job of the eight workflows was queued or running, so no job still held the old value.
- **The replaced key, `key_3f7b1a2160da` `covenant-demo-luna-20260928-1738`** (routes
  `[gpt-6-luna]`), had a single consumer: platform CI.
  - The journal holds it from 2026-10-19 21:16Z (its oldest kept row) to 2026-10-23 06:16Z, 5,631
    requests in all. 5,630 of them started while a job of one of those eight workflows was running,
    counting re-run attempts (the Gitea DB's `action_task` joined on `job_id`). The remaining one was
    a cancelled request at a job boundary.
  - No cluster Secret, OpenBao document (57 under `af/`) or SOPS file held its value. This was
    checked by the key prefix the router lists, without reading any value out.
  - Its 33 `qwen3.8-27b` requests, from the nightly's qwen lane, were `ROUTE_NOT_ALLOWED`. The new
    key allows that route.
  - The covenant app's own key, `workbricks-app-covenant` (`key_b62258d8a42c`, 2026-10-14), is not
    affected. It had no requests in the same window.
- **Rotation:**
  1. Issue a new key, by access request or `POST /admin/v1/keys` plus the one-time reveal.
  2. Put it into the seed. **`common.json` is ONE encrypted string holding a JSON object of every
     shared field.** `sops set` on `["stringData"]["common.json"]` replaces that whole string, so
     piping in only the new key would wipe `proxmox_ssh_key` and the rest of the shared fields. The
     seed wins, so the provision Job would then push that loss into the vault. Read, modify and write
     back the whole object, with the new value arriving on stdin (never argv, never the terminal):

     ```sh
     export SOPS_AGE_KEY_FILE=<main checkout>/kubernetes/infra/_out/age.agekey
     F=kubernetes/apps/infrastructure/security/openbao/devworker-seeds.sops.yaml
     <command that prints only the new key> | python3 -c '
     import json, subprocess, sys
     f, path = sys.argv[1], "[\"stringData\"][\"common.json\"]"
     obj = json.loads(subprocess.run(["sops", "-d", "--extract", path, f],
                                     capture_output=True, text=True, check=True).stdout)
     before = set(obj)
     obj["llm_router_eval_key"] = sys.stdin.read().strip()
     assert set(obj) == before | {"llm_router_eval_key"}
     subprocess.run(["sops", "set", "--value-stdin", f, path], check=True, text=True,
                    input=json.dumps(json.dumps(obj, separators=(", ", ": "))))' "$F"
     sops -d --extract '["stringData"]["common.json"]' "$F" \
       | python3 -c 'import json,sys; print(sorted(json.load(sys.stdin)))'   # field NAMES only
     ```

     The outer `json.dumps` is there because `sops set` takes a JSON-encoded value, and this value
     is a string. `git diff` must show only the `common.json` ciphertext and the sops MAC/timestamp.
     Merge, and force the provision Job if needed (`openbao-dev-workers.md` *Rotation*). Write the
     live field with `bao kv patch` at the same time.
  3. PUT the platform secret.
  4. Check in the journal (`GET /admin/v1/trajectories?principal=key:<id>`) that CI moved to the new
     key, then revoke the old one.
- `gpt-6-luna` refuses `response_format: json_object` unless a USER message contains the word
  "JSON" (cchifor/llm-router#116). Anyone smoke-testing the key in JSON mode will hit this.

## Keycloak-ready authentication release, deployed in local mode (2026-10-26)

`router-0.1.0-20261026-auth` deploys merged llm-router main `2d50a7061ea64bbfebfb99b9e74d4055bc076445`
([#117](https://git.chifor.me/cchifor/llm-router/pulls/117)), on dev-worker-4's request in
[llm-router#118](https://git.chifor.me/cchifor/llm-router/issues/118). It adds the code for Keycloak OIDC browser
sign-in (authorization code + PKCE, identities keyed `issuer|sub`) backed by a separate PostgreSQL auth store, an
account menu, and a first-paint appearance script (`/appearance-bootstrap.js`, allowed by the router's
`script-src 'self'`).

**Nothing about sign-in changes in this deployment.** `ROUTER_AUTH_MODE` and `ROUTER_AUTH_DATABASE_URL` are unset,
so the router stays in local mode: the admin token signs in and becomes an HttpOnly `lr_session` cookie, sessions
stay in SQLite (KV `auth.sessions`, so existing browser sessions remain valid), and bearer API keys are untouched.
`GET /auth/config` answers `{"oidc":false,"local":true}`, so the SPA keeps showing the token form. The release adds
`GET /auth/config` and `GET /auth/me`. `POST /auth/logout` without a valid session now answers 401 (it used to
answer 200). There is no SQLite schema change, no new setting and no live-config change.

**Enabling Keycloak needs its own reviewed change**, which this release does not make:
- A realm. ADR 0038 gives each application its own realm on `id.chifor.me` and no client in `relay`. The router's
  `.env.example` names `realms/relay`; do not follow that. The edge publishes only an allowlist
  (`^/realms/relay(/|$)`, `^/resources/` in `edge/cloudflared.yaml`), so a new realm also needs its own allow line.
- A confidential `llm-router` client with the exact redirect `https://router.chifor.me/auth/callback`, and its secret
  in a Secret (`ROUTER_OIDC_SECRET`).
- A PostgreSQL database and role for the auth store (the infra-pg pattern of ADR 0016), as `ROUTER_AUTH_DATABASE_URL`
  in a Secret, plus egress to it in the router's NetworkPolicy. The router runs the migrations at start.
- At least one administrator, as `ROUTER_AUTH_ADMIN_SUBJECT=<issuer>|<sub>`. In OIDC mode the router refuses to start
  without one unless a break-glass token is set.
- `ROUTER_AUTH_MODE=oidc`, `ROUTER_OIDC_ISSUER`, `ROUTER_OIDC_CLIENT`, `ROUTER_AUTH_PUBLIC_URL=https://router.chifor.me`
  and `ROUTER_AUTH_CLIENT_ADDRESS_HEADER=cf-connecting-ip`. That header is trustworthy here for the reasons given at
  `ROUTER_PLUGIN_CONFIG` in `router.yaml`.
- After the switch, the token form disappears. Local sign-in then works only with the break-glass token, and only
  from loopback. Bearer API keys keep working. When PostgreSQL is down, browser sessions fail closed and API keys
  keep serving.

**Image.**
- Archive `router-0.1.0-20261026-auth.tar.gz`, SHA-256
  `12228f11e962a0eb212c60bb6068c8340e46a8c0fc97e204aaf0b2c558ea3a37`, Relay v0.2.0 asset 393 (with its `.sha256`, 394).
  - It was built in a volume-free pod (emptyDir only) in the Relay runtime image, Node 26.10.0
    (`node@sha256:a723b54c…`).
  - Steps: `pnpm install --frozen-lockfile`, a clean `pnpm build`, then `pnpm install --prod --frozen-lockfile
    --ignore-scripts` in the release directory. No pnpm store is inside the archive.
  - `scripts/smoke-production.mjs` passed.
  - A local-mode check also passed 18/18. It started `dist/apps/router/main.js` with `ROUTER_ADMIN_TOKEN` set and
    checked `/health`, `/ready`, the SPA and bootstrap script, `/auth/config`, `/auth/state`, the unauthenticated 401s,
    a token sign-in to a cookie, `/auth/me`, cookie and bearer admin calls, a bearer Responses call, and sign-out.
- Relay branch `release/router-0.1.0-20261026-auth-image` (`77ab8ad14110`), router entry of `releases.json` only.
  It was built by [run 109405](https://git.chifor.me/cchifor/relay/actions/runs/109405), receipt
  `deployment-images-109405.json` (asset 395).
- Image `registry.chifor.me/llm-router/router@sha256:5e3b7677a66b7e406057194c353254879a2a98a3c69f0e96d557116557c14271`
  (tag `parity-77ab8ad14110-109405`).
  - Pulled anonymously, verifying the index, the amd64 manifest and every blob (450 MiB).
- llm-router CI was green for both the merge commit (run 109224) and the PR head (run 109220).

**Before the roll.**
- A verified backup was taken in the live pod: `/data/backups/pre-auth-20261026`. It holds a `VACUUM INTO` copy of
  `router.sqlite` (integrity ok) plus `router.secrets.key` and `plugins.yml`, with SHA-256s in `COMPLETE`. It was made
  with Relay's `backup-router.mjs` under that label.
- `validate-live` on the live release gave 6/9. The three failures are `codex text`, `codex stream` and
  `codex tool call`: each answered 400 `MODEL_REQUIRED` in about 4 ms, because the live config no longer serves the
  bare model `codex` that the script sends. That is not caused by this release. The Codex vision check (account
  `codex`, `gpt-6-luna`), the non-vision refusal, Claude streaming, image generation and the Assistant image checks
  passed.

**After the roll** (ailab #1437, merge `c5ffddfe6d2c`, new pod ready at about 17:56 UTC on 2026-10-26):
- The pod runs the pinned digest. `/app/SOURCE_COMMIT` reads `2d50a706…`, and PID 1 is `node dist/apps/router/main.js`.
  The startup log has no errors.
- `validate-live` matched the baseline exactly: 6/9, with the same three `MODEL_REQUIRED` failures. The Codex vision
  call, Claude streaming, image generation and the Assistant image checks all served.
- The public checks on `router.chifor.me` passed 17/17:
  - `/health` and `/ready` answer 200. The SPA and `/appearance-bootstrap.js` load.
  - `/auth/config` answers `{"oidc":false,"local":true}`.
  - Without credentials, `/admin/v1/config`, `/v1/models` and `/auth/me` answer 401. A wrong token also gets 401.
  - With the bearer token, `/admin/v1/config`, `/v1/models` and `/v1/routes` answer 200.
  - A token sign-in returns a Secure, HttpOnly `lr_session` cookie. `/auth/me` answers 200 with it. After a logout
    the session is gone.
- Real API-key traffic completed on the new pod (Responses `gpt-6-astra` on `codex-2`). The main-only Router rollout
  acceptance run on the merge commit passed.
- llm-router follow-ups: #119 corrects `deploy/README.md` (it described the PVC flow as current), and #120 records
  codex's two minor local-mode findings.

**Rollback.** Revert the image digest and both pod-template annotations together to the body-limits release:
- `image: registry.chifor.me/llm-router/router@sha256:fdbd5738d19bb10dcd4c3aa11b02d4efd6493db7b59289dc3814018806d3bc0f`
- `chifor.me/source-commit: 2aa139d7439a380c1bdced3c1f53ea10cb7f5236`
- `chifor.me/release: router-0.1.0-20261017-body-limits-r3`

In local mode this release writes nothing the previous one cannot read, so a rollback needs no data step.

## Keycloak sign-in: prerequisites (2026-10-26, llm-router#121)

The owner decided on 2026-10-26 to switch the console to Keycloak sign-in. The plan, the owner's
decisions and the codex review are in `plans/2026-10-26-llm-router-keycloak-activation-plan.md`.
This first step provisions the pieces and changes **no router behaviour**: the Deployment does not
reference any of them yet.

| Piece | Where |
|---|---|
| Realm `llm-router`, confidential client `llm-router` (PKCE S256, redirect exactly `https://router.chifor.me/auth/callback`) | `apps/keycloak/realm-llm-router.json` (ConfigMap `keycloak-realms`), runbook `keycloak.md` "Adding a realm" |
| Edge | `edge/cloudflared.yaml`: `^/realms/llm-router(/|$)` on `id.chifor.me` |
| Auth store | role `router_auth` (`databases/infra-pg.yaml`, password `databases/infra-pg-router-auth.sops.yaml`); DB from the one-shot `databases/router-auth-db-bootstrap.sql`; the router owns the schema and applies it at start |
| Router secrets | `apps/llm-router/llm-router-oidc.sops.yaml`, Secret `llm-router-oidc`: `oidc-client-secret`, `auth-database-url` (`sslmode=no-verify`: TLS without CA pinning), `break-glass-token` |
| Egress | router NetworkPolicy: infra-pg :5432. Keycloak is reached on the existing public-443 rule, through Cloudflare |
| Monitoring | Gatus "Keycloak (id.chifor.me) llm-router realm discovery" |

**Byte-identical pairs** (compare by sha256 prefix, never print):
- `oidc-client-secret` = `LLM_ROUTER_OIDC_CLIENT_SECRET` in `keycloak-secrets.sops.yaml`.
- The password in `auth-database-url` = `password` in `infra-pg-router-auth.sops.yaml`.

### Auth hardening release, still local mode (2026-10-26, llm-router #123)

`router-0.1.0-20261026-auth-hardening` deploys llm-router main `171ff37b67fc246dabb4b11fd19f3aa9badcf470`
([#123](https://git.chifor.me/cchifor/llm-router/pulls/123)): the fixes Keycloak mode needs before production uses it.
- The auth-store pools handle errors from idle connections. Without that, a failover's dropped connections exited the
  process (reproduced: exit code 1).
- Neither PostgreSQL nor the issuer is needed to start: store initialisation and OIDC discovery run in the background,
  retried, single-flight.
- Store health is live, and the sign-in page recovers by polling `/auth/config`.
- Logout during a store outage is answered as `revoked:false`; the revocation is queued, and the session is refused
  until it is applied.
- #120 is fixed.

Each fix is covered by `tests/auth-oidc-integration.test.ts` (real PostgreSQL behind a cuttable proxy, an HTTPS mock
issuer), which also runs in llm-router CI.

Its only local-mode effects:
- `/auth/config` gains `available`;
- logout without a session clears the cookie (#120);
- a client key's browser sign-in answers 403 again.

**Image.**
- Archive `router-0.1.0-20261026-auth-hardening.tar.gz`, SHA-256
  `819b0eed2559f3bed857db0d015aacf7ef17f6035d0d651ce9964862ef85122f`, Relay v0.2.0 assets 396/397.
- Relay branch `release/router-0.1.0-20261026-auth-hardening-image`,
  [run 109682](https://git.chifor.me/cchifor/relay/actions/runs/109682).
- Image `registry.chifor.me/llm-router/router@sha256:2e4211a3549b9c98f8896d1e06105c62ed22c7c6803c005acfcead4ba32df6b5`
  (tag `parity-875d99035086-109682`). Every blob was pulled anonymously and verified.

**Isolated end-to-end run on this exact image against the real realm.** The pod `router-e2e` ran in Keycloak mode
with its own throwaway PostgreSQL and `ROUTER_AUTH_PUBLIC_URL=https://router.chifor.me`. Keycloak's redirect was
replayed to the pod, never to production, and the disposable users were deleted afterwards. 11/11 passed:
- `/auth/config` shows `oidc:true`, `local:false`, `available:true`;
- an admin signs in through the real login form, getting a Secure, HttpOnly, SameSite=Lax session;
- `/auth/me` reports the admin, and an admin route works;
- a replayed callback gets `expired`;
- logout answers `revoked:true`, and the old cookie then gets 401;
- an unverified email gets `email_unverified`;
- a verified non-member gets `not_member`, and has no session.

**Rollback.** Revert the digest and both annotations to `sha256:5e3b7677a66b7e406057194c353254879a2a98a3c69f0e96d557116557c14271` /
`2d50a7061ea64bbfebfb99b9e74d4055bc076445` / `router-0.1.0-20261026-auth`. No data step is needed.

Rolled by ailab #1442 on 2026-10-26 (~21:00 UTC). After the rollout:
- the public checks passed 17/17;
- `validate-live` matched the baseline, the same three `MODEL_REQUIRED` failures, with the image check skipped:
  cloud2 is powered off at night (ADR 0033), and `192.168.0.28` does not answer.

### Keycloak sign-in switched on (2026-10-26, llm-router#121)

`router.chifor.me`'s console signs in through Keycloak: realm `llm-router` at `id.chifor.me`, its own realm per
ADR 0038. Settings are in `router.yaml`, next to `ROUTER_AUTH_MODE`.
- **Browser sign-in** is "Continue with Keycloak" (authorization code with PKCE S256, state and nonce). Pasting a token
  is no longer accepted: `/auth/login` answers 404, except for break-glass.
- **Sessions** are rows in `router_auth` on infra-pg, and last 8 hours. They are not ended by a Keycloak logout,
  password reset or user disable (`keycloak.md`, "Members (llm-router)").
- **To end someone's sessions now** (a compromised account, for example), disable the Keycloak user, then delete their
  rows on the infra-pg primary. Their next request is signed out.

  ```sh
  P=$(kubectl --context admin@ai -n databases get cluster infra-pg -o jsonpath='{.status.currentPrimary}')
  printf '%s\n' "DELETE FROM router_auth_sessions WHERE user_id IN (SELECT id FROM router_auth_users WHERE subject = :'s');" \
    | kubectl --context admin@ai -n databases exec -i "$P" -c postgres -- psql -U postgres -d router_auth -v ON_ERROR_STOP=1 \
        -v s='https://id.chifor.me/realms/llm-router|<keycloak user id>'
  ```

  The SQL goes in on stdin because psql does not substitute `:'s'` inside a `-c` string (checked 2026-10-26: a syntax
  error).

  Also remove the membership (`DELETE FROM router_auth_memberships WHERE user_id IN (...)`), or the person signs in
  again once Keycloak lets them. For the administrator named by `ROUTER_AUTH_ADMIN_SUBJECT`, remove the variable too.
- **Bearer API keys are unchanged**, including `ROUTER_ADMIN_TOKEN`: `validate-live`, operators, every client.
  Neither PostgreSQL nor Keycloak is on their path, or on the router's start-up path (#123).
- **Who gets in:** a Keycloak identity with `email_verified` AND a membership in `router_auth`, matched by its exact
  `issuer|sub`. Self-registration is open (owner decision) but grants nothing without a membership.
  - The first administrator is `ROUTER_AUTH_ADMIN_SUBJECT`: `chifor@gmail.com`, user id
    `83354ded-97b6-417f-8267-566ab816c4fd`, email verified by the operator, with a one-time password delivered to the
    owner out of band.
  - Anyone else needs SQL for now (`keycloak.md`); a membership API or UI is a follow-up.

**Break-glass (Keycloak down).** The token is `break-glass-token` in Secret `llm-router-oidc`.
1. `kubectl --context admin@ai -n llm-router port-forward deploy/llm-router 8787:8787`.
2. Open `http://127.0.0.1:8787`. Browsers send Secure cookies to localhost.
3. In the devtools console run
   `await fetch('/auth/login', {method:'POST', headers:{'content-type':'application/json'}, body: JSON.stringify({token: '<break-glass token>'})})`,
   then reload.

The token never goes into a URL. The same request through the public host answers 404. Break-glass needs PostgreSQL;
during a PG outage, operate with the bearer admin token instead. Sign out afterwards.

**After the switch** (ailab #1443, merge `0efc27a5` at 21:15 UTC on 2026-10-26; the new pod was ready at about 21:16):
- The new pod logged no `auth.*` warning: the store initialised and the administrator was seeded. `router_auth` holds
  that subject as `admin`, plus the `local:admin` record behind break-glass.
- **Public checks:** 18 of 19 passed as written; the 19th was blocked earlier than it tested (below).
  - `/health`, `/ready` and the SPA answer 200. `/auth/config` shows `oidc:true`, `local:false`, `available:true`.
  - `/auth/oidc` sends a 302 to the realm, with the exact callback, client `llm-router`, S256, state and nonce. The
    `lr_oidc` cookie is HttpOnly, Secure, SameSite=Lax, Path=/auth.
  - Token sign-in with the admin token answers 404. The break-glass token through the public host answers 404.
  - The unauthenticated 401s hold. Bearer `/admin/v1/config`, `/v1/models` and `/v1/routes` answer 200.
  - Break-glass through a port-forward:
    - it issues an admin session;
    - signing out answers `revoked:true`;
    - the old cookie then gets 401.
  - **The 19th** sent the break-glass token with a forged `cf-connecting-ip: 127.0.0.1` through the public host. It
    was blocked at Cloudflare's edge: a 403 served by Cloudflare (`Server: cloudflare`, `error code: 1000`), with no
    `x-request-id` from the router. That is all it shows: this one request did not get a session. It is not a test of
    the router, which by design trusts the header whenever it is present. That control is the ingress boundary
    (`router.yaml`, at `ROUTER_AUTH_CLIENT_ADDRESS_HEADER`): only the edge path, behind Cloudflare, and a cluster-admin
    port-forward reach `:8787`. The router's per-header behaviour is covered by llm-router's integration suite, where
    a non-loopback header gets 404 and loopback gets a session.
- `validate-live` matched the baseline: the three known `MODEL_REQUIRED` failures, and the image check skipped
  because cloud2 is powered off at night.
- **Still owed:** the owner's first browser sign-in. It uses the one-time password and sets their own password.

**Rollback.** Revert this PR, removing every `ROUTER_AUTH_*` and `ROUTER_OIDC_*` variable together: the router goes
back to local token sign-in. Sessions issued in Keycloak mode live in PostgreSQL and stop working. Local sessions issued
before the switch are still in SQLite (KV `auth.sessions`, up to 30 days) and work again: they belong to the
administrator's own browsers. Keep the realm, the client and the `router_auth` database: they are harmless when unused.
The revert also removes `ROUTER_AUTH_CLIENT_ADDRESS_HEADER`, so the sign-in throttle keys on the edge proxy's address
again and becomes one budget for every visitor, as it was before the switch.

### Account menu visibility fix (2026-10-27, llm-router#124)

`router-0.1.0-20261027-account-menu` deploys llm-router main `1f92b9d1e920a110808378472ebf83670c282b6b` ([#124](https://git.chifor.me/cchifor/llm-router/pulls/124)). The profile menu is now rendered through a document portal, so the expanded navigation rail cannot clip it; viewport collision handling covers desktop and mobile layouts. Opening focuses the first action, arrow/Home/End navigate actions, Escape restores the trigger, and Tab/Shift+Tab close the menu without stranding focus.

**Image.**
- Archive `router-0.1.0-20261027-account-menu.tar.gz`, SHA-256 `c1b491d1c180d552cd3a79771664b310ec030e883c3a2ba4cc91d1ab18c40b60`, Relay v0.2.0 assets 399/400.
- Relay branch `deploy/router-account-menu`, [run 110130](https://git.chifor.me/cchifor/relay/actions/runs/110130), receipt `deployment-images-110130.json`.
- Image `registry.chifor.me/llm-router/router@sha256:731d43fa2f3bf9a7a48cd0d724eeee47e4677ca2c01d025a83ca68572f2d8b73` (tag `parity-8f6eb6ba8d10-110130`).

The archive passed the production smoke check, Node 24 typecheck/build, focused expanded-rail Playwright regression, Relay image packaging checks, and CI. No database migration or secret change is required.

**Rollback.** Revert the image digest and both pod-template annotations together to `sha256:2e4211a3549b9c98f8896d1e06105c62ed22c7c6803c005acfcead4ba32df6b5` / `171ff37b67fc246dabb4b11fd19f3aa9badcf470` / `router-0.1.0-20261026-auth-hardening`.

## Claude output limit, effort and early stops release (2026-10-27, llm-router#125)

`router-0.1.0-20261027-claude-output-limit` deploys llm-router main `f5c0c412b1a4f23248013dafa62ac25a7308a64f`
([#125](https://git.chifor.me/cchifor/llm-router/pulls/125)), on the owner's go.

**Why.** reviewer-1's fable reviews of workbricks docs PRs failed three times with
`SEAT_PROTOCOL_ERROR: SDK transport exceeded one model turn` (10-26 08:59Z and 11:04Z, 10-27 08:39Z), each after
~530 s of streaming. The fable runs reached Claude Code's default output limit (64000 tokens). Claude Code then asked
the model again in the same run ("Output token limit hit. Resume directly..."), past `--max-turns 1`, and the router's
one-turn guard failed the whole request. The opus fallback reviewed those PRs.

**What changes** (Multi-turn, `sdk-resume`, only; Single-turn is unchanged).
- **Early stops end the answer instead of failing it.** A first response that stops at the output limit
  (`max_tokens`, `model_context_window_exceeded`) finishes with `length` (Responses: `incomplete`,
  `max_output_tokens`); a refusal finishes with `content_filter`. The run is stopped at the first response's end, so
  the answer never waits on, or fails with, the request Claude Code makes next; the caller decides what comes next.
  Any other extra model turn is still `SEAT_PROTOCOL_ERROR`, and the message now names how the first response ended.
- **The caller's output limit** (`max_tokens`, `max_completion_tokens`, `max_output_tokens`) is passed to Claude Code
  as `CLAUDE_CODE_MAX_OUTPUT_TOKENS`, but only for accounts with `capabilities.maxOutputTokens: true`. Elsewhere it is
  dropped and listed in `x-router-ignored-params` on a lenient route (`pool-claude`), or skips the target on a strict one.
- **Reasoning effort** (`reasoning_effort`, `reasoning.effort`): `low`, `medium`, `high`, `xhigh` or `max` are passed as
  `CLAUDE_CODE_EFFORT_LEVEL`. Before this release any effort was refused with a 400. Other values, and any effort for
  haiku, are refused with a 400, because Claude Code would drop them silently.

**Image.**
- Archive `router-0.1.0-20261027-claude-output-limit.tar.gz`, SHA-256
  `49f1f71b854be9540a5277b3452b6e7ac6e1755357bbc868cb01a9a6b16a7294`, Relay v0.2.0 asset 402. It was built on
  dev-worker-1 in the pinned Node 26.10.0 image; the production smoke check passed.
- Relay branch `release/router-0.1.0-20261027-claude-output-limit-image`,
  [run 110442](https://git.chifor.me/cchifor/relay/actions/runs/110442), receipt `deployment-images-110442.json`.
- Image `registry.chifor.me/llm-router/router@sha256:6c9db895a9a3ee0dd7f4551d87f9b381d1874e91f83105be5cc64509f51ad013`
  (tag `parity-68b1ebbe28b0-110442`). The registry's digest for the tag matches, and the image's `SOURCE_COMMIT` is
  `f5c0c412`.
- No database migration or secret change.

**After the rollout** (live config, admin API): set `capabilities.maxOutputTokens: true` on `claude`, `claude-2`,
`claude-3`, `claude-4` and `claude-5` (all `false` at config rev 1791). Only then does a caller's limit reach Claude
Code.
- **Precondition: the new image is the one serving.** Check that `kubectl --context admin@ai -n llm-router get pods -l
  app=llm-router` shows exactly one router pod, Ready, whose `imageID` ends in `6c9db895…d013`, and that its
  `/app/SOURCE_COMMIT` is `f5c0c412…`. The Deployment is one replica with `Recreate` (RWO volume), so no old pod
  serves the admin API alongside it. Written earlier, the old image refuses the write. reviewer-1 already sends `max_tokens: { fable: 40000 }` (ailab #1449, deployed 2026-10-27 12:36Z); until the
flag is on, the router drops it and says so.

**Rollback.**
1. First, while this image still serves, set `capabilities.maxOutputTokens` back to `false` on the Claude accounts.
   The old image starts and serves with the flag on, but its Claude provider refuses every config write while any
   Claude account has it on, so the flag cannot be cleared through the admin API once the revert runs.
   - If the revert is already running with the flag on: roll forward to this digest again, clear the flag, then revert.
     That is safer than editing the stored config in the router's SQLite volume by hand.
2. Then revert the image digest and both pod-template annotations together to
   `sha256:731d43fa2f3bf9a7a48cd0d724eeee47e4677ca2c01d025a83ca68572f2d8b73` /
   `1f92b9d1e920a110808378472ebf83670c282b6b` / `router-0.1.0-20261027-account-menu`.

## Step-timeouts release: slow local models in the Assistant (2026-10-31, llm-router#126)

`router-0.1.0-20261031-step-timeouts` deploys llm-router main `372ce1ee829f665a489a6afe7e513ab13e4ef868`
([#126](https://git.chifor.me/cchifor/llm-router/pulls/126)). It is WS1 of `plans/2026-10-31-local-models-improvement-plan.md`.

**Why.** The Assistant answered *"The model route `local/qwen3.8-27b` failed (CANCELLED). I'll answer in guided mode
for now."* whenever a local model needed more than 90 s. The trajectory showed `client.closed` at 89.99 s, cause
`CLIENT_CLOSED`, agent `router-agent`, while cloud3 was still loading the model.
- **The step cap:** the Assistant loop capped every model step at 90 s, request to end of stream.
- **Step size:** a step carries 13–15.5k prompt tokens, so a slow-prefill model missed that cap even when warm.
- **Cold loads:** a cold 122B on cloud3 (~325 s from NFS, up to ~490 s after a vLLM unload) also exceeded the
  engine's 300 s first-byte wait.

**What changes.**
- **No deadline per Assistant step.** The engine's timers bound a silent upstream: wait before output, idle after,
  both reset by raw upstream bytes. Over both sits the turn cap.
- **The turn cap is 15 minutes (was 10).** It is an absolute deadline counted from the turn's start, not an
  inactivity timer: output does not reset it. When the cap, not Stop, ends a turn, the user sees one line: *"The model
  did not finish within 15 minutes."*
- **Where the wait happens.** An Assistant turn runs in the router, not on a held connection: the browser follows it
  over the console's event feed, which sends heartbeats, and reconnects to a running turn after a reload
  (`GET /admin/v1/chat`). So no proxy between the browser and the pod sees ten silent minutes. API clients that
  stream get SSE headers at once and a `: keepalive` comment every 15 s. A non-streaming API call to a cold model
  was expected to be cut at Cloudflare's edge (~100–125 s). One non-streaming request on 2026-10-31, to a cold
  `local/qwen3.8-27b-fp8`, returned 200 after 130.3 s: the cut is not at ~100–125 s, but the real edge limit is
  unknown. This is no clearance for multi-minute non-streaming calls (a cold 122B takes ~250 s): stream them.
- **A restart cancels in-flight steps.** The drain grace is unchanged (`terminationGracePeriodSeconds: 60`), so a
  rollout or pod restart during a long cold-load wait ends that step. The user sees a failed step, not a hang;
  that is expected.
- **A waiting label.** After 15 s with no event the step shows *"Waiting for <route>'s answer… Ns"*, refreshed every
  5 s.
- **`Account.timeouts { waitMs?, idleMs? }`.** It applies to models requested by name: direct requests,
  `local/<model>`, and the Assistant's pinned model. When several accounts serve the model, the largest applies, and
  an account that sets nothing counts at its default. Named routes ignore it. Bounds: wait 1 s–30 min, idle
  5 s–10 min.
- **`STEP_TIMEOUT_MS` stays exported, deprecated and unused**, because cchifor/platform's harness re-exports it from
  its vendored copy.

**Image.**
- **Archive:** `router-0.1.0-20261031-step-timeouts.tar.gz`, SHA-256
  `271a85a7c2c581b6a26d7d213937feaae2a73d1ee5010a15f0bd50a6242d5324`, Relay v0.2.0 assets 406 (archive) and 407
  (`.sha256`). It was built in a volume-free pod on the pinned Node 26.10.0 runtime; the production smoke passed.
- **Relay:** branch `release/router-0.1.0-20261031-step-timeouts-image`,
  [run 114726](https://git.chifor.me/cchifor/relay/actions/runs/114726), receipt `deployment-images-114726.json`
  (asset 408).
- **Image:** `registry.chifor.me/llm-router/router@sha256:dad0e721e2a83afc89432ce2328a378c89873e3f2c37874bfa35d0b3e960685f`
  (tag `parity-5ade03fd21af-114726`). Anonymous pull of the index, the manifest, the config and all 9 layers checked.
  `SOURCE_COMMIT` is `372ce1ee`.
- **No database migration, no secret change.** The new account field is optional.

**Before the roll.**
- A backup was taken in the live pod: `/data/backups/pre-step-timeouts-20261031`. It holds a `VACUUM INTO` copy of
  `router.sqlite` (integrity ok, 311 MB, sha256
  `f27e82ec10658d9a45a255e0d3172a6fd9180df88311c041d7bbc6957e36c43d`) plus `router.secrets.key` (mode 600).
- `validate-live` (script from llm-router main, run in the live pod) gave **6/9**: the three known `MODEL_REQUIRED`
  Codex failures, everything else served.

**After the rollout** (live config, admin API): set `timeouts: { waitMs: 600000 }` on `lan-192.168.0.26-8080`.
- **Why 600 s:** up to 120 s for a vLLM unload, ~367 s for the worst 122B NFS load, plus prefill.
- **Precondition: the new image is the one serving.** One router pod, Ready, `imageID` ending `dad0e721…685f`,
  `/app/SOURCE_COMMIT` `372ce1ee…`. The old image does not reject the field; it silently drops it on load.
- **How.** Do it inside the router pod with its admin bearer, which never leaves the pod:
  1. `GET /admin/v1/config`.
  2. Set `accounts[id == "lan-192.168.0.26-8080"].timeouts = { waitMs: 600000 }` on the object read.
  3. `PUT /admin/v1/config` with header `If-Match: <the revision read>` and the whole object as the body; the body
     keeps its `revision`. A 409 means someone changed the config in between: read it again and retry.
  4. Record the new revision here: **2158** (2026-10-31; read back `{"waitMs":600000}`).
- **Read-back.** `GET /admin/v1/config`, then select `.accounts[] | select(.id == "lan-192.168.0.26-8080") |
  .timeouts`. It must show `{"waitMs":600000}`.

**Rollback.** Revert the image digest and both pod-template annotations together to
`sha256:6c9db895a9a3ee0dd7f4551d87f9b381d1874e91f83105be5cc64509f51ad013` /
`f5c0c412b1a4f23248013dafa62ac25a7308a64f` / `router-0.1.0-20261027-claude-output-limit`. Nothing has to be undone
in the config first, because the old account schema strips the unknown `timeouts` key. The cloud3 account then waits
300 s again, and Assistant steps are capped at 90 s again.
- **Persistence.** The stored config keeps `timeouts` until the old image writes the configuration, which any admin
  change does. That write drops the field. So after rolling forward again, run the read-back above and re-apply the
  step if the value is gone.

### Results of the local-models plan (2026-10-31)

Every change of `plans/2026-10-31-local-models-improvement-plan.md` landed the same day. Still open: the next-day
durability check of flash-next's prefill (WS4.5), and the owner's decisions on the fp8 and 122B Assistant failures
below. The record is `plans/2026-10-31-local-models-improvement-impl-review.md`.

**Router configuration, changed through the admin API with `If-Match` PUTs:**

| Revision | Change |
|---|---|
| 2093 | `qwen3.8-27b-w4a16` turned off on `lan-192.168.0.26-8080` |
| 2128 | `qwen3.8-27b` and `qwen3-coder-30b-a3b` turned off there too |
| 2136 | The three dropped from that account's `allowedModels`; they answer 404 `MODEL_NOT_FOUND` from then on. **Partly superseded on 2026-11-01:** the NAME `local/qwen3.8-27b` answers again, now served by cloud2's vLLM (revision 2198, see "Results of the local follow-ups"). Do not re-apply 10-31's D3 (`exposeModels: false` on `lan-192.168.0.28-18020`) from the plan file. |
| 2158 | `timeouts.waitMs: 600000` on that account (the step above) |

**Benchmark.** Measured through the router with `scripts/bench-router-local.mjs`: decode tok/s, prefill tok/s at
9.3k and 15k tokens, load in seconds.

| Model | Before | After |
|---|---|---|
| `local/qwen3.8-flash-next` (b10857 → b12020) | decode 44, prefill 505 / 564 | decode 60, prefill 1,469 / 1,555 |
| `local/qwen3.8-27b-fp8` | decode 70, prefill 1,294 / 1,353, load 183 | decode 88, prefill 1,381 / 1,408, load 129 |
| `local/qwen3.5-122b` | cold call `TIMEOUT` at 300 s; decode 58 | cold call served, load 246 s; decode 67, prefill 1,642 / 1,757 |
| `local/qwen3.8-27b-ailab` (`.45`, shared) | decode 10–22, prefill 149 | decode 13, prefill 178 |
| route `qwen3.8-27b` (cloud2) | decode 104, prefill 1,430 | decode 116, prefill 1,414 |

- **Measurement noise.** fp8's decode varies with its MTP acceptance. The `.45` node is shared with tenants.
- **The flash-next A/B of record** is cloudlab runbook §13d: backend mode, file-cold. Prefill went 575/605 →
  1,633/1,677, decode 46.1 → 59.7.

**Assistant turns.** Each model was pinned in its own conversation with Apply set to ask, given a read-only tool
task, and started cold:

| Model | Result |
|---|---|
| `qwen3.8-27b-ailab` | Pass in 160 s. Its first step read 16,315 tokens in 130 s, which the old 90 s cap failed. |
| `qwen3.8-flash-next` | Pass in 36 s from cold. |
| `qwen3.8-27b-fp8` | **Fail.** It reasoned without calling a tool until the 15-minute cap, which ended the turn with its message. **Superseded on 2026-11-03:** on GPU0+GPU1 (TP=2), without the faulty GPU3, it passes; see "`qwen3.8-27b-fp8` re-qualified as an Assistant model". |
| `qwen3.5-122b`, swapped in over a resident fp8 | **Fail.** The swap and the tool call work (step 1: 331.7 s), but the model gives no real answer, and its tool calls leak template text into the arguments on both llama.cpp builds. |
| Stop during a cold wait | Ended at once, silently; the upstream request was cancelled. |

The two failures are model behaviour, not router behaviour, and are the owner's call.

**Consumers.**
- **Open WebUI's default** `qwen3.8-27b-vllm-cloud` answers through both gateways, served by cloud2.
- **dsh's five router models** answer through the public URL, streaming, with dsh's own key. fp8's cold start took 142 s.

**cloud3 outage during the benchmark (15:58 UTC).** cloud3 dropped off the network while vLLM was cold-starting fp8.
- **What was seen:** no log lines before the stop; the NVMe peaked at 90.9 °C and the CPU at 90 °C over the
  preceding 20 minutes.
- **Recovery:** the owner powered it on, and the boot preload of fp8 then ran cleanly at normal temperatures.
- **Re-runs** used a thermal guard (abort at NVMe > 85 °C or CPU > 92 °C) and peaked at 70.8 °C and 83 °C.
  The NVMe limit is the one that guards against the recorded condition (90.9 °C); the CPU limit was only a
  ceiling and would not have fired at the outage's 90 °C. Lower it if the CPU is ever the suspect.

## Local follow-ups release (2026-11-01, llm-router#127)

`router-0.1.0-20261101-local-followups` deploys llm-router main `1f897ac390debd78eea85c747d97ec013d926d7e`
([#127](https://git.chifor.me/cchifor/llm-router/pulls/127)). It is section A of
`plans/2026-11-01-router-local-models-followups-plan.md`.

**Why.**
- **The Assistant's model list** offered every model of a tools-capable account. cloud3's account serves three, and
  two of them fail as Assistant models: `qwen3.8-27b-fp8` reasons until the turn cap without calling a tool, and
  `qwen3.5-122b` puts template text (`</think>`) in its tool arguments.
- **The dev workers' Codex** could not use any local model. Codex 0.166 sends its own Responses dialect even for a
  non-OpenAI model, and the router's Responses subset refused it: `include`, `prompt_cache_key`, `client_metadata`,
  `reasoning.summary`, a `namespace` tool group and a `web_search` tool.

**What changes.**
- **`Account.assistantModels`.** Set, it alone decides which of the account's models the Assistant may run on: the
  model list, a pinned conversation, the automatic route choice, and routing (reason `assistant_excluded`, for the
  Assistant's own requests with tools). `[]` means none; unset keeps the old behavior. `inspect_account` shows it and
  `update_account` sets it.
- **The Codex CLI on chat-backed routes.** On a non-native route, a request whose `originator` header starts with
  `codex_` is first brought into the subset; every subset check then applies.
  - **Dropped:** hints (`prompt_cache_key`, `client_metadata`, `reasoning.summary`, `text.verbosity`, an `include` of
    only `reasoning.encrypted_content`), non-function tools, and `reasoning` input items.
  - **Moved:** `additional_tools` into `tools`, and tool-output images after the tool results.
  - **Still refused, by name:** unknown top-level keys and `custom_tool_call` items.
  - **Not affected:** the conversation identity is read from the raw request, and the header never affects
    authorization.
  - **Disclosed** as `x-router-adapted: codex-responses`, with the names of what was dropped in the journal's
    `parameters_adjusted.changes`. For these requests, usage leaves `output_tokens_details` out when no reasoning
    count was reported: Codex 0.166 requires `reasoning_tokens` inside it.
- **Reasoning effort is a planned control.** On a lenient route a provider without it (local servers, the Anthropic
  API) gets it dropped and disclosed (`x-router-ignored-params: reasoning_effort`). On a strict route the target is
  skipped. Before this release, that provider refused the attempt in its own guard. An account's `params.drop` /
  `params.reject` can name it.
- **`PATCH /admin/v1/keys/:id`** changes a key's `routes` and `defaultRoute` in place, for administrators only.
  - An omitted field keeps its value.
  - Revoked or expired keys get 409 `KEY_NOT_ACTIVE`; relay-managed ones get 409 `KEY_MANAGED`.
  - The live principal is replaced at once, and the change is audited as `key.updated`.
  - The token, id, expiry and usage history do not change.
- **One behavior change for every Responses caller:** consecutive `function_call` input items become one assistant
  message with several tool calls.

**Verified before release.**
- Full suite: 1959 passed, 19 skipped. `check:architecture`: only the known #79 line.
- The real Codex 0.166 CLI ran through the branch's router to a fake chat backend: tool call → tool result → final
  answer, exit 0. Its first runs found the two fixes above, the reasoning-effort control and the usage shape.
- Reviews: reviewer-codex and reviewer-claude approved after one round (their findings fixed: `CONTROL_PARAMS`,
  usage keyed on the caller, the shared key view).

**Image.**
- Archive `router-0.1.0-20261101-local-followups.tar.gz`, SHA-256
  `d572004de1770c3b1e918d46107906d0e65d854f7ec50476b15773fece7da9eb` (relay v0.2.0 assets 409/410).
- Relay branch `release/router-0.1.0-20261101-local-followups-image`,
  [run 115361](https://git.chifor.me/cchifor/relay/actions/runs/115361), receipt `deployment-images-115361.json`
  (asset 411).
- `registry.chifor.me/llm-router/router@sha256:5add0d2c80b797c8307596a184c9d19404bf860bdf22495be67251d7642a5f22`,
  tag `parity-061d471fef1a-115361`. Every blob was pulled anonymously and verified, and `/app/SOURCE_COMMIT` =
  `1f897ac3…`.

**Before the roll:**
- backup `/data/backups/pre-local-followups-20261101`: integrity ok, 37,346 trajectories, SHA-256
  `8c4cc3a7e6077f4443f89fc647fa68c8f720ebb44e6eca9fa4c6b8c5277914f9`, key 600;
- `validate-live` 6/9, the known baseline (the 3 `codex` checks send a bare `model: 'codex'`, answered with
  `MODEL_REQUIRED`).

**Configuration with this release** (If-Match `PUT /admin/v1/config` and `PATCH /admin/v1/keys/:id`, each read back):
1. Before the roll, valid on the old image too:
   - `visionModels` on the four local accounts (rev 2182). The five models that read a test image, through the
     router: one image, three images, and mixed content. `qwen3.5-122b` has no vision projector and is refused
     before any upstream call.
   - Route `qwen3.8-flash-next`: cloud3, `timeoutMs` 600000, lenient (rev 2183).
   - Pointers `qwen-27b` → `qwen3.8-27b` and `flash-next` → `qwen3.8-flash-next` (rev 2192).
2. After the roll:
   - cloud3's account `assistantModels: ["qwen3.8-flash-next"]`;
   - the four dev-worker keys get `routes: [dw-N, qwen-27b, flash-next]`, keeping `defaultRoute: dw-N`. Codex's
     default model still takes `dw-N`, while a request naming a local model is route mode on its pointer.
   - Done: revision **2197** for `assistantModels`. The key PATCHes are audit entries 2396-2399 (`key.updated`,
     2026-11-01 ~15:14Z, actor `administrator`): `key_056782fff988`, `key_f68566fbf013`, `key_23f0823b6934` and
     `key_dc874b9d0a75`, each from `routes: [dw-N]` to `[dw-N, qwen-27b, flash-next]`, `defaultRoute: dw-N`
     unchanged. Rollback PATCHes them back to `[dw-N]`.

**Rollback, in this order.**
1. While this image is still live:
   - PATCH the four keys back to `[dw-N]`;
   - remove the pointers and the `qwen3.8-flash-next` route;
   - turn the dev workers' local models off: `dev_worker_codex_local_models_enabled: false` in
     `group_vars/dev_workers.yml`, then `ansible-playbook dev-workers.yml -t codex`. That removes the profiles, the
     AGENTS.md/CLAUDE.md blocks and the skill, and keeps the router provider and the default `dw-N` path.
2. Then revert to `registry.chifor.me/llm-router/router@sha256:dad0e721e2a83afc89432ce2328a378c89873e3f2c37874bfa35d0b3e960685f`
   (source `372ce1ee829f665a489a6afe7e513ab13e4ef868`, release `router-0.1.0-20261031-step-timeouts`).

The old image has no PATCH endpoint. Its account schema is not strict, so it strips `assistantModels`, and fp8 and
122B reappear in the Assistant. `visionModels` stays valid.

### Results of the local follow-ups (2026-11-01)

**The roll.** ailab #1553 merged, and Flux rolled the pod in ~2 minutes. It runs `sha256:5add0d2c…`, with
`/app/SOURCE_COMMIT` `1f897ac3…` and no error lines in the log. Public `/health` answers 200 and an unauthenticated
`/v1/models` 401. `validate-live` gives 6/9, the same as the baseline: the three that do not pass are `codex text`,
`codex stream` and `codex tool call`. They send a bare `model: 'codex'` and get `400 MODEL_REQUIRED` from the live
configuration, as on every run since ≤10-26; that is not a release regression.

**Configuration after the roll.**
- Revision **2197**: cloud3's account has `assistantModels: ["qwen3.8-flash-next"]`.
- The four dev-worker keys were PATCHed in place to `routes: [dw-N, qwen-27b, flash-next]`, keeping
  `defaultRoute: dw-N`. Each change is in the audit log as `key.updated`.

**The Assistant.**
- The model list shows `local/qwen3.8-flash-next` and `local/qwen3.8-27b-ailab`, plus the two image models in
  image mode. `qwen3.8-27b-fp8` and `qwen3.5-122b` are gone.
- Pinning `local/qwen3.8-27b-fp8` is refused: "That model is not available here."
- A turn on flash-next passes: `list_routes` and an answer in 18.8 s.
- **cloud2's Qwen3.8-27B joins the list** (revision **2198**, 2026-11-01 ~16:20Z). The owner's rule: the models
  tested and approved, with the higher token rates, are visible. `lan-192.168.0.28-18020` no longer sets
  `exposeModels: false`, which reverses the 10-31 decision D3 that had retired the name `local/qwen3.8-27b`. The name
  is now served by cloud2's vLLM (~116 tok/s), not the retired cloud3 Q6_K.
  - An Assistant turn on `local/qwen3.8-27b` passes in 14.8 s, with a 16,283-token step in 11.3 s. On the same
    16k-token step, flash-next takes 30.5 s cold and `.45` 130.1 s; decode is ~116 tok/s here, against ~60 and
    ~13-22 (this runbook's 10-31 benchmark).
  - The list is now `local/qwen3.8-flash-next`, `local/qwen3.8-27b` and `local/qwen3.8-27b-ailab`, plus the image
    models.
  - **Side effect:** API clients may call `local/qwen3.8-27b` directly again. It is the same name but a different
    model build: cloud2's vLLM W4A16 (AutoRound), 262144-token window, instead of the retired cloud3 llama.cpp
    Q6_K. A client that pinned the old name should re-validate its outputs rather than assume the old model came
    back. The route `qwen3.8-27b` and the pointer `qwen-27b` (already cloud2) are unchanged.
  - **To undo:** set `exposeModels: false` on that account again.

**Images.** Each enabled model was checked through the router with one image, three images, and mixed text and
image content:
- `qwen3.8-27b` (cloud2), `local/qwen3.8-27b-ailab`, `local/qwen3.8-27b-fp8` and `local/qwen3.8-flash-next` all read
  the test image;
- `local/qwen3.5-122b` is refused with `vision_unsupported`, before any upstream call.

**The dev workers** (role applied with `-t codex`; a `--check` run first changed only the local-model tasks):
- **Every key works.** An agent on each model, on each of the four workers, ran a command and wrote its file.
  - `qwen-27b` took 6-12 s.
  - `flash-next` took 12-19 s, or 220 s for the first request after `fp8` had to be swapped out on cloud3.
  - **cloud3 holds one model at a time.** `qwen3.8-27b-fp8` (the boot preload until 2026-11-03; since then
    flash-next is the resident default, cloudlab #53), `qwen3.8-flash-next` and
    `qwen3.5-122b` cannot be co-resident, so a request for one may first wait for a swap: ~1-4 minutes, the
    longest when vLLM's fp8 has to unload. That applies to API callers pinning `local/qwen3.8-27b-fp8` while dev
    workers or the Assistant use flash-next, and the other way round.
  - The journal shows `qwen-27b` → route `qwen3.8-27b` → cloud2 and `flash-next` → `qwen3.8-flash-next` → cloud3,
    all complete, with `reasoning_effort` disclosed as dropped.
- **From Codex**, in plain language: "spawn an agent on qwen-27b that writes … to cx.txt". Codex ran
  `local-agent qwen-27b` on its own, and the agent wrote the file (30 s).
- **From Claude Code**, in plain language: "spawn an agent on flash-next …". Claude used the `local-model-agent`
  skill and started `local-agent flash-next` in the background. It waited for it and checked the file (47 s).
- `scripts/validate-codex-fleet.sh dev_workers`: 4/4 OK. The workers' default Codex path through `dw-N` is
  unchanged.
- **Found on the way and fixed in ailab #1554:**
  - Codex 0.166's `spawn_agent` refuses a model outside its built-in catalog ("Unknown model `qwen-27b` for
    spawn_agent").
  - A plain `codex exec` started from inside a Codex session cannot run: `~/.codex` is read-only there, and a nested
    sandbox cannot be built.
  - `local-agent` (dev-workers runbook, "Local models") is the way both CLIs start a local-model agent.

**MTP for flash-next** was qualified and rejected: no median decode gain, about 30% less prefill, and broken image
answers (cloudlab runbook 13e, cloudlab #48).

**Follow-ups.**
- **cloud3 lost power abruptly twice during 4-GPU cold loads** (2026-10-31 15:58Z alone; 2026-11-01 09:47Z together
  with cloud2 and the owner's workstation). Hypothesis: the circuit. If it happens again, stop multi-GPU cold loads
  and inspect the circuit, the PSUs and the hosts' logs before resuming (cloudlab runbook 13e).
- **Dated cleanup on 2026-12-01:** delete `/models-local/qwen3.8-flash-next/MTP/mtp-Qwen3.8-Flash-Next-Q8_0.gguf`
  (4.1 GB) on cloud3, together with the NFS GGUFs of the models retired on 10-31.
- **llm-router#128:** an Anthropic-compatible endpoint, so Claude Code itself can run on a router route. It holds the
  plan and its codex review.
- **Native Codex sub-agents on the local models:** the router could serve Codex catalog entries for chat-backed
  routes, so that `spawn_agent` accepts them. A `model_catalog_json` file on the workers would do it too, but it
  freezes the GPT models' metadata, so it is not used.
- **flash-next garbles copied values** in about 55% of samples (cloudlab 13e): treat its reports of exact values with
  care.
- **The console does not show `assistantModels`.** `inspect_account` in the chat does. Editing cloud3's account does
  not drop it:
  - the console has no full account editor;
  - its two direct account writes change only their own fields: the label, and the model catalog
    (`PUT /admin/v1/accounts/:id/models`, `disabledModels`/fallback);
  - "Change in chat" uses the Assistant's `update_account`, which sets or clears `assistantModels` only when asked.
  The one way to lose it is a hand-written `PUT /admin/v1/config` built from a body that lacks the field.
- **There is no chat tool for changing a key's routes:** use `PATCH /admin/v1/keys/:id` (admin API).
- **The Activity page and `explain_request`** show an adaptation-only `parameters_adjusted` event with an empty
  "ignored" list (llm-router#127 notes).

## Reply-shape release: agents on local models no longer stop early (2026-11-01, llm-router#129, #130)

`router-0.1.0-20261101-reply-shape` deploys llm-router main `6e8104a4a236ae1f8285476403d3bcc7e07e3a5d`
([#129](https://git.chifor.me/cchifor/llm-router/pulls/129) and [#130](https://git.chifor.me/cchifor/llm-router/pulls/130)).

**Why.** A Codex agent on `qwen-27b` (cloud2's qwen3.8-27b) sometimes ends a turn with only a narration, such as
"Target test passes. Running the whole file:", with `finish: stop` and no tool call. `codex exec` takes that as its
final answer, so the run stops partway. It is the model's own choice, not lost output: the visible text accounts for
the output tokens that are not reasoning, and the stop reproduces when the router's request goes straight to vLLM. The
cause is the prompt the router builds:
- the Responses→chat converter turned one reply, stored by Codex as a `message` item followed by its `function_call`
  items, into **two** assistant messages (the text, then `content: null` with the calls);
- Qwen's template renders each as a turn ending in `<|im_end|>`, so the history shows the model, turn after turn,
  ending a turn right after a narration, and the model copies it.

Measured on the four turns of a real 38-turn Codex run where the model stopped, replayed to the same vLLM (streamed,
the model's own sampling, temperature 1.0, thinking on), 12 samples per turn and variant, interleaved:

| History | Replies with no tool call |
|---|---|
| Split, as the router sent it | 8 of 48 |
| Text and calls in one message | 0 of 48 |

Ruled out:
- streaming vs not: no difference;
- dropping `reasoning_effort`: cloud2's template default is `xhigh`, which is what Codex sends, so the prompt is
  identical (`high` would be a 400 from vLLM);
- `chat_template_kwargs.preserve_thinking=false`: the same token count;
- the 10-31/11-01 router changes: before ff853cd (#127) every call was its own message; #127 grouped the calls but
  left the text separate. #127 is what first ran Codex agent loops through this converter.

**What changes.**
- **#130, the fix:** a `function_call` input item attaches to the assistant text message directly before it.
  - Adjacency only: a user message or a tool output in between keeps them apart.
  - The text becomes a string (assistant parts are text only). A reply with no text gets `content: null`, the
    same as a message that only has calls.
  - Native routes, which forward the body unchanged, are not affected.
- **#129, the journal:** `attempt.completed` records `finish` (the provider's finish reason, or `length` after an
  enforced cut) and `output: { textChars, toolCalls, refusalChars?, tools?, toolsTruncated? }`. `tools` holds each
  tool name once, at most 8, and `toolsTruncated` is set only when the cap left a name out. The text, refusal text and
  tool arguments are never recorded. Activity shows `Answered · stop · no tool call · 98 chars`; `explain_request`
  shows `· ended stop · 0 tool call(s) · 98 chars of text`. A stream without a finish is still a failed attempt
  (INCOMPLETE_STREAM), so `finish: stop` is always a real stop. This makes the early-stop rate measurable from the
  journal: `finish: stop`, `toolCalls: 0`, `textChars > 0` in the middle of an agent session.

**Verified before release.**
- Full suite on a dev worker, twice: 1973 passed, 14 skipped, 0 failed. Main before these changes has two flaky
  tests under full-suite load (`smoke-pool` / `subscription-login` teardown, `system-messages` failover), recorded in
  #129.
- The four stop turns rebuilt through #130's router: no consecutive assistant messages, and the prompt sizes equal
  the merged replay's (state 15: 30961 tokens).
- Reviews:
  - #129: three rounds; findings fixed: the truncation mark, the refusal count, the guard test;
  - #130: codex reviewed the plan first (one claimed blocker rejected with evidence, four findings accepted), then
    one review round (a reply with empty text gets `content: null`).

**Image.**
- Archive `router-0.1.0-20261101-reply-shape.tar.gz`, SHA-256 `e2f0cd0de55af25fbd46b588668684595a4d2cfe8e7e01fe4bb0aca3fbeeb438` (relay v0.2.0 assets 412/413).
- Relay branch `release/router-0.1.0-20261101-reply-shape-image`,
  [run 116010](https://git.chifor.me/cchifor/relay/actions/runs/116010), receipt `deployment-images-116010.json` (asset
  414).
- `registry.chifor.me/llm-router/router@sha256:f3390a7c7e13e9ff79e3ddced468dc173935d79f63e0cfae48c061db770df5be`, tag `parity-584ce8899be5-116010`. Every blob (index, manifest, config, 9 layers,
  attestation) was pulled anonymously and verified, and `/app/SOURCE_COMMIT` = `6e8104a4…`.

**Before the roll:**
- backup `/data/backups/pre-reply-shape-20261101`: integrity ok, 36,226 trajectories, SHA-256
  `2015406452137791c3c0d1a570b44e21c4be8310c648846f81a297a72400edf7`, key 600;
- `validate-live` 6/9, the known baseline (the three `codex` checks send a bare `model: 'codex'`).

**Rollback:** revert to
`registry.chifor.me/llm-router/router@sha256:5add0d2c80b797c8307596a184c9d19404bf860bdf22495be67251d7642a5f22`
(source `1f897ac390debd78eea85c747d97ec013d926d7e`, release `router-0.1.0-20261101-local-followups`). Neither change
touches the database schema or the config. The journal entries this build writes carry two extra fields of
`attempt.completed` data (`finish`, `output`). The older build reads them safely: its Activity line is `Answered`, its
`explain_request` line has no outcome suffix, and metrics and OTel read only `usage` and `code`. Older entries without
the fields keep their plain lines on this build.

### Results of the reply-shape release (2026-11-01)

**The roll.** ailab #1559 merged, and Flux rolled the pod. Checks after the roll:
- the pod runs `sha256:f3390a7c7e13e9ff79e3ddced468dc173935d79f63e0cfae48c061db770df5be` (the image above), with
  `/app/SOURCE_COMMIT` `6e8104a4a236ae1f8285476403d3bcc7e07e3a5d`;
- no error lines in the log;
- public `/health` answers 200 and an unauthenticated `/v1/models` 401;
- `validate-live` gives 6/9, the same three failures as the baseline: `codex text`, `codex stream` and
  `codex tool call`, each a 400 `MODEL_REQUIRED` because the check sends a bare `model: 'codex'`.

**The journal.** `attempt.completed` now carries the outcome, for example
`{"finish":"tool_calls","output":{"textChars":120,"toolCalls":1,"tools":["exec_command"]}}`.

**The early stops, through the live router.** The four turns of the 38-turn Codex run where `qwen-27b` stopped were
sent again, as the Codex requests that were captured. They went to `https://router.chifor.me/v1/responses` as
dev-worker-1's own key with `originator: codex_exec`, on cloud2's qwen3.8-27b (the model's own sampling), one request
at a time.

| Router | Replies with no tool call |
|---|---|
| `router-0.1.0-20261101-local-followups` (before) | 4 of 48 (12 per turn) |
| `router-0.1.0-20261101-reply-shape` (after) | **0 of 96** (24 per turn) |

The one-sided Fisher exact p is about 0.01. Together with the direct replay (8 of 48 split, 0 of 48 merged), this
confirms the fix. The narrations are still there ("The file uses single quotes. Let me check exact bytes:"), but each
one now comes with its tool call.

**Measuring it from now on.** The journal never records content, so it can't tell an early stop from a normal final
answer: both are an `attempt.completed` with `finish: stop`, `output.toolCalls: 0` and `output.textChars > 0`, with no
further request in the session. That pattern only gives **candidates**, and a count of them includes every finished
task.
- **The authoritative signal is the agent's own result:** whether the task finished. For example, the task asks for
  a completion marker (`ALL-STEPS-DONE`) in its final message, and a final message without it is an early stop.
- **A candidate that the same conversation follows with a new user turn** (a resume such as "continue") is very
  likely an early stop.
- **To measure the rate on known turns,** replay them as above.

## Progress-events release: Codex agents on local models survive long thinking (2026-11-02, llm-router#131)

`router-0.1.0-20261102-progress-events` deploys llm-router main `08c0fc35a475bf36e9ae1ce7de7d3bdc2d8305e6`
([#131](https://git.chifor.me/cchifor/llm-router/pulls/131)). The plan is `plans/2026-11-02-router-progress-events-plan.md`
(codex, two rounds) and the implementation review `plans/2026-11-02-router-progress-events-impl-review.md` (codex, one
round, every finding fixed).

**Why.** A Codex agent on a local model died whenever one turn thought for more than 300 s:
`stream disconnected before completion: idle timeout waiting for SSE` after its reconnects, exit 1.
- **The router drops reasoning.** The chat adapter forwards only content, refusals and tool calls, so until the first
  output a Responses stream carried only `: keepalive` comments.
- **Codex counts events, not bytes.** Its `stream_idle_timeout_ms` (300 s by default; the dev_worker role does not set
  it) is reset only by parsed SSE events. It hung up, resent the same request, which thought from scratch again, and
  gave up after its retries.
- **Evidence, 2026-11-02 09:29-10:15Z:** dev-worker-2's conversation `ba741bcd` sent 9 identical requests. Each was
  `CLIENT_CLOSED` at 300.0 s with no `stream.first_content` and router utilization 0.25, while cloud2's vLLM decoded it
  the whole time (2 running, 0 waiting, 0 preemptions, KV cache at most 44 %). Such kills: 10 on 11-01 and 9 on 11-02
  on cloud2, 1 on cloud3 (flash-next, 11:16Z). The sibling run's turns reached first content after 218-234 s of
  thinking (18-22k reasoning tokens), so the 300 s cliff was routinely close.

**What changes.**
- **Progress events.** A Responses stream on a non-native route, before its first output item, with no event for 15 s
  (`streamProgress`) and upstream bytes since its last event, gets `response.in_progress` instead of the next keepalive
  comment. The event repeats exactly the envelope `response.created` carried (`output: []`, the same `id` and
  `created_at`).
  - The keepalive timer writes it synchronously: never while the socket needs drain, never after a terminal state.
  - A silent upstream (a queue, a prefill, a cold model load) still gets comments only, so a client's idle timer still
    bounds it. Once output began, comments only.
  - Progress events are not output: not `stream.first_content`, not upstream activity, no change to failover.
- **The engine exposes upstream activity** (`Execution.upstreamActivity`, an optional contract addition): a count of
  raw body chunks, visible while the running attempt has received bytes. An attempt owns it once `open()` returned its
  iterator and until its read ends; a failover's abandoned provider calling back late never counts.
- **One `created_at`** on every envelope of a streamed response (`response.created` and `response.completed` differed).
- **Unchanged:** Chat Completions streams, native routes, non-streaming requests, the journal and the engine's timers.

**Verified before release.**
- **The real Codex CLI** (docker): 0.162.1 (the dev workers') and 0.166.0 through the router in-process, against a fake
  vLLM-style server streaming only `reasoning_content` for 45 s per turn, with `stream_idle_timeout_ms` 20000.
  - `main` (`6e8104a`): exit 1, "idle timeout waiting for SSE", each turn resent.
  - The release: a text turn exits 0 with 1 upstream request; tool-then-answer exits 0 with exactly 2.
- **The OpenAI SDK stream helpers**, Node `openai@7.47.0` `finalResponse()` and Python `openai==3.42.1`
  `get_final_response()`: for text, a tool call, an empty `length` ending and a `maxDurationMs` failure, the outcomes
  are identical to `main` (the Python helper raises on a non-completed ending on both).
- **Suite in docker (node 24), at `8b45cd0` (the merged code; `503d506` after it changed only comments):** 1992 passed,
  14 skipped, 0 failed; typecheck, build, build:lib and test:production
  clean; `check:architecture` reports only the known #79 line, as on `main`. 19 new tests, and mutation checks for
  the drain guards, the attempt-ownership fixes and the envelope capture.
- **Reviews:** codex on the plan (two rounds) and the implementation (one round). reviewer-codex and reviewer-claude
  approved #131; reviewer-claude's one nit (two defensive clears with an inaccurate comment) was answered in `503d506`.

**Owner decision D1 (2026-11-02): no wall-clock cap.** The local routes `qwen3.8-27b` and `qwen3.8-flash-next` keep no
`maxDurationMs`, and direct `local/<model>` requests have none either. A degenerate thinking loop now runs until the
model stops or the adapter's 16 MiB / 200 000-event stream limits end it (about 70k streamed tokens), instead of being
cut by Codex at 300 s and retried from scratch. Progress tracks transport activity: an upstream that sends its own
keepalives while stalled keeps progress events coming, as it keeps the wait and idle timers alive. No configuration
changes with this release.

**Not covered: cloud3 cold loads.** llama-swap sends no bytes while it loads a model, so there is no upstream activity and
no progress event; a Codex client still gives up at its 300 s idle timeout during a long swap (the route waits up to its
`timeoutMs` 600 s). That is the dev_worker profile's `stream_idle_timeout_ms`, not the router.

**Image.**
- Archive `router-0.1.0-20261102-progress-events.tar.gz`, SHA-256 `cbd485d6e8c4633baa0a01bc00b2d0a340b5939351fd0dabe6b91dd4efa8f376` (relay v0.2.0 assets 415/416).
- Relay branch `release/router-0.1.0-20261102-progress-events-image`,
  [run 117327](https://git.chifor.me/cchifor/relay/actions/runs/117327), receipt `deployment-images-117327.json`
  (asset 417).
- `registry.chifor.me/llm-router/router@sha256:b59d918b0b0d5c10c582c0be782009f30c4c6abdba637be74806fedbacd9dd5b`, tag `parity-77cd30ac5652-117327`. Every blob (index, amd64 manifest, config, 9 layers,
  attestation) was pulled anonymously and verified, and `/app/SOURCE_COMMIT` = `08c0fc35a475bf36e9ae1ce7de7d3bdc2d8305e6`.

**Before the roll:**
- backup `/data/backups/pre-progress-events-20261102`: integrity ok, 33,920 trajectories, 224.8 MB, SHA-256
  `0a7f737771da6147d8ee580a00ded77da6a9948e376fa6ff2d918c42f85e7fdb`, key 600;
- `validate-live` 5/9 (13:13Z). Three are the known baseline: `codex text`, `codex stream` and `codex tool call` send a bare
  `model: 'codex'` and get 400 `MODEL_REQUIRED`. The fourth, `codex image (vision model)`, got 429 `CAPACITY_UNAVAILABLE`
  because no Codex seat could serve then (`codex` and `codex-3` had exhausted their primary window, `codex-2` was cooling
  down, `codex-4` is disabled pending re-authentication); it does not involve this release. The acceptance bar after the
  roll stays the known baseline, 6/9: the vision check is re-run once a Codex seat can serve it.

**Rollback:** revert to
`registry.chifor.me/llm-router/router@sha256:f3390a7c7e13e9ff79e3ddced468dc173935d79f63e0cfae48c061db770df5be`
(source `6e8104a4a236ae1f8285476403d3bcc7e07e3a5d`, release `router-0.1.0-20261101-reply-shape`). There is no schema,
config or secret change, so the image digest and its two annotations are the whole rollback.

### Results of the progress-events release (2026-11-02)

**The roll.** ailab #1567 merged; Flux applied `4ae5a378` and the pod `llm-router-7645967764-s5wp8` came up Ready at
13:33:35Z on `sha256:b59d918b0b0d5c10c582c0be782009f30c4c6abdba637be74806fedbacd9dd5b`. Checks after the roll:
- `/app/SOURCE_COMMIT` `08c0fc35a475bf36e9ae1ce7de7d3bdc2d8305e6`; no error lines in the log;
- public `/health` 200, unauthenticated `/v1/models` 401;
- `validate-live` **6/9**, the known baseline: only `codex text`, `codex stream` and `codex tool call` (bare
  `model: 'codex'`, 400 `MODEL_REQUIRED`). The vision check that got 429 before the roll passed on `codex-2`.

**Live acceptance, qwen-27b (cloud2).** On dev-worker-1, Codex 0.166.0 with `stream_idle_timeout_ms` lowered to 60 000,
on a task that makes the first turn think before any output (count the 6x6 0/1 matrices with two 1s per row and column,
by reasoning alone):
- exit 0 at 14:18:36Z, the right answer (67950), 0 reconnects;
- the journal: request `5d7d1adb` on `lan-192.168.0.28-18020`, **first content after 94.1 s** (13,284 reasoning
  tokens), completed in one request; then the final turn (1.6 s).

Before the release that turn would have been cut at 60 s and resent. flash-next's acceptance waits for cloud3: the
same day a VRAM test found one of its four GPUs faulty (confirmed that evening; see the results of the
reasoning-forwarding release below).

## Reasoning-forwarding release: the upstream's thinking, for accounts that opt in (2026-11-02, llm-router#132)

`router-0.1.0-20261102-forward-reasoning` deploys llm-router main `93108f5e308a7333b5f11acb8db8e48908250bed`
([#132](https://git.chifor.me/cchifor/llm-router/pulls/132)). The plan is `plans/2026-11-02-router-reasoning-forwarding-plan.md`
(codex, two rounds) and the implementation review `plans/2026-11-02-router-reasoning-forwarding-impl-review.md` (codex,
two rounds; every finding fixed, one withdrawn on evidence).

**Why.** The owner asked for the router to forward a local model's thinking, as a pass-through would. The chat adapter
read only content, refusals and tool calls, so an agent's thinking was invisible: a run that "went silent for 7 minutes"
could not be told from a stall.

**What changes.**
- **`Account.forwardReasoning`** (optional boolean). Unset or false: nothing changes for that account. Set, the chat
  adapter yields the upstream's `reasoning_content` (else `reasoning`).
- **Responses:** one leading reasoning item (`rs_<id>`, `summary: []`, one `reasoning_text` part, no
  `encrypted_content`) at output index 0, streamed as `response.reasoning_text.delta`, closed exactly once before the
  first visible delta or before a completed/incomplete terminal. Reasoning after visible output is not forwarded on this
  protocol (it is counted). Codex shows it with `show_raw_agent_reasoning = true`.
- **Chat:** `reasoning_content` deltas (every segment); non-streaming `message.reasoning_content`.
- **Replays:** a reasoning item of the shape the router emits (the Codex echo and the OpenAI SDKs' dumps included) and
  chat assistant `reasoning_content`/`reasoning` are accepted and dropped: the model never sees its past reasoning.
- **Once the adapter has yielded reasoning, the request is treated as having output:** the idle timer replaces the
  wait timer and it is no longer failed over, for every caller.
- **Journal:** `attempt.completed.output.reasoningChars` (a count); Activity and `explain_request` show it. Activity
  says "nothing was sent" only when `emitted` is false (every account).
- **Telemetry:** for a forwarding account the HTTP span's `ttfbMs` is now the time to the first reasoning event (the
  first event the engine yields), so it drops for thinking models; the journal's `stream.first_content` stays the time
  to the first visible output. Compare first-content latency across the release on `stream.first_content`, not
  `ttfbMs`.
- **Budget:** reasoning counts in the 8 MiB stream guard (code units).

**Verified before release.**
- **The real Codex CLI** 0.162.1 and 0.166.0 (docker, router in-process, forwarding on, 25 s of reasoning per turn
  against a 20 s idle timeout): every scenario exits 0 with the expected 1 or 2 upstream requests; Codex displays the
  thinking each turn; the turn-2 upstream request carries no reasoning.
- **OpenAI SDK helpers** (Node `openai@7.23.0`, Python `openai==3.42.1`): the Responses final response holds the
  reasoning item first; a second turn echoing it is accepted; chat chunks carry `reasoning_content`. The Node chat
  stream helper keeps only the last `reasoning_content` delta in its final message (the raw chunks keep all of it).
- **Suite in docker (node 24), at `2fad440`, plus the reasoning suites at `f422bf4`:** typecheck, build, build:lib,
  test:production clean; 2032 passed; the two load-flaky tests recorded in #129 pass alone; `check:architecture` only
  the known #79 line. Mutation checks for the drain guards, the close's separation from `routerTerminal`, and the
  budget's code-unit and late-reasoning counting.
- **The deployed commit is the tested tree.** `93108f5e` is Gitea's merge of #132: first parent `08c0fc35` (the
  progress-events release, main before the merge), second parent `f422bf4`, and no other commit. Its tree is
  byte-identical to `f422bf4`'s (`git rev-parse 93108f5e^{tree}` = `git rev-parse f422bf4^{tree}` =
  `d58db0df2fc730293e3442f4375774e1e0a1f92e`; `git diff f422bf4 93108f5e` is empty), so the gates above cover the
  image's source exactly. `f422bf4` changed only the accumulator field `lead` to a length, a docstring and the README on
  top of `2fad440`; the reasoning suites were rerun on it.
- **Reviews:** reviewer-codex and reviewer-claude approved #132; reviewer-claude's notes (`lead` as a length, the replay
  docstring, the progress sentence) were fixed in `f422bf4`.

**Image.**
- Archive `router-0.1.0-20261102-forward-reasoning.tar.gz`, SHA-256 `1167889e3ec254411bd5f435c8eed40fb8ee12f668065e1bcff4ab0402a3f828` (relay v0.2.0 assets 418/419).
- Relay branch `release/router-0.1.0-20261102-forward-reasoning-image`,
  [run 117742](https://git.chifor.me/cchifor/relay/actions/runs/117742), receipt `deployment-images-117742.json`
  (asset 420).
- `registry.chifor.me/llm-router/router@sha256:7ec9726b6f4e42e5535bc108a87d1fac5e84207b02f950a44bdfc280428b05a3`, tag `parity-5b04446d6ff9-117742`. Every blob (index, amd64 manifest, config, 9 layers,
  attestation) was pulled anonymously and verified, and `/app/SOURCE_COMMIT` = `93108f5e308a7333b5f11acb8db8e48908250bed`.

**Before the roll:**
- backup `/data/backups/pre-forward-reasoning-20261102`: integrity ok, 33,535 trajectories, 221.0 MB, SHA-256
  `d15a8e8377e51ec5e7a512426fa1b85b71c710d737266ee0f2f62c3d5cda064a`, key 600;
- `validate-live` 6/9, the known baseline (`codex text`, `codex stream`, `codex tool call`: a bare `model: 'codex'`, 400
  `MODEL_REQUIRED`).

**After the roll (R1):** `forwardReasoning: true` on `lan-192.168.0.28-18020` (cloud2) **only**, through
`PUT /admin/v1/config` with `If-Match` and a read-back, run in the router pod with its admin bearer. Every client of
that account then gets reasoning: the dev workers' Codex, the Assistant (which discards it), and chat clients (dsh, the
platform eval key) as `reasoning_content` deltas, the field they would get from vLLM directly.

**cloud3 (`lan-192.168.0.26-8080`) is deferred** (the plan's R1 named both accounts). The same day a VRAM test found
one of cloud3's four GPUs faulty (stuck bits in fixed blocks; under investigation, with flash-next to be re-tested on
the three good cards). Turning forwarding on there now would put the faulty card's output in front of every client as
visible thinking, and the validation could not tell a router fault from a hardware one. cloud3's opt-in waits until
that investigation closes and is recorded with its result.

**Rollback, in this order.**
1. `forwardReasoning: false` on every account that has it (`If-Match`, read-back). The old image's account schema is not
   strict: its loader accepts the unknown `forwardReasoning` key at startup and strips it from the in-memory config
   (no error, no effect), but the saved config keeps the field until the next validated config write, so a later
   roll-forward would turn forwarding back on silently. Turning it off first makes the saved state explicit.
2. Revert to `registry.chifor.me/llm-router/router@sha256:b59d918b0b0d5c10c582c0be782009f30c4c6abdba637be74806fedbacd9dd5b`
   (source `08c0fc35a475bf36e9ae1ce7de7d3bdc2d8305e6`, release `router-0.1.0-20261102-progress-events`) with its two
   annotations. No schema or secret change. After an image rollback, non-Codex clients whose saved histories carry
   reasoning get 400 on a replay and start a new conversation; Codex is unaffected.

### Results of the reasoning-forwarding release (2026-11-02)

**The roll.** ailab #1570 merged; Flux applied `cd5b31da` and the pod `llm-router-6b7c9876c9-fc7hq` came up Ready at
16:36:48Z on `sha256:7ec9726b6f4e42e5535bc108a87d1fac5e84207b02f950a44bdfc280428b05a3`. Checks after the roll:
- `/app/SOURCE_COMMIT` `93108f5e308a7333b5f11acb8db8e48908250bed`, both annotations as rolled; the log's only warning
  was a client-cancelled `codex-2` request;
- public `/health` 200, unauthenticated `/v1/models` 401;
- `validate-live` **6/9**, the known baseline (`codex text`, `codex stream`, `codex tool call`: bare `model: 'codex'`,
  400).

**R1, cloud2 only.** `forwardReasoning: true` on `lan-192.168.0.28-18020`: config revision 2212 → 2213 at 16:43:33Z,
read back `true`. cloud3 stays off (see below).

**Live acceptance, qwen-27b (cloud2).** On dev-worker-1, Codex 0.166.0,
`codex exec -p qwen-27b -c show_raw_agent_reasoning=true` on a counting question that the model checked with a tool
call:
- exit 0, the right answer (76);
- Codex printed the model's thinking before the tool call and again before the final answer (before the release a
  chat-backed route showed nothing until the answer);
- the journal, filtered on `lan-192.168.0.28-18020`: `667f1079` (turn 1, `reasoningChars` 572) and `9c24d8fa` (the
  turn after the tool, 183), both `complete`. Turn 2 carried Codex's echo of the turn-1 reasoning item, and the replay
  rule accepted and dropped it.

**cloud3.** The GPU investigation closed the same evening: GPU3 (PCI `4D:00.0`) has a hard VRAM fault (a contiguous
~2.47 GiB region with bits stuck at 1, the same words at 150 W and at a 47 % lower memory clock, so not temperature).
With GPU3 left out, flash-next's saved 27k-token probe picks the right token at p=0.999 and its garble probe is 0/20
(11/20 on four cards): the card, not the model or llama.cpp, produced flash-next's junk. The owner chose RMA; in the
meantime cloud3 moves to GPUs 0-2 through a cloudlab change. cloud3's `forwardReasoning` opt-in, and flash-next's
agent acceptance, wait for that change.

## cloud3 on three cards; `qwen3.5-122b` withdrawn (2026-11-03)

cloudlab #49 put every cloud3 model on GPUs 0-2 (selected by UUID). It was applied 06:47-07:29Z:
- fp8 runs TP=2 on GPU0+GPU1: 155k KV tokens, about 1.2 full-length requests, 70-74 tok/s;
- flash-next keeps `-c 262144 --parallel 2 --kv-unified`, and every functional probe passed (the `rim` replay
  p=0.999, garble 0/20, a 250k-token needle);
- GPU3 stayed at 0 MiB.

The router account `lan-192.168.0.26-8080` is unchanged except for one model.

**`qwen3.5-122b` withdrawn.** Its 71 GiB of weights do not fit on three cards, and the CPU-offload layout was never
qualified, so the owner removed it until the repaired card returns. The order was consumers first, then cloud3:
1. **The router:** removed from the account's `allowedModels` (`If-Match` PUT, read back) at 07:54:23Z, config
   revision 2213 → 2214. No policy, alias, `visionModels` or `assistantModels` entry named it. Since 10-31 its only
   traffic was the bench key and the administrator.
2. **ailab:** LiteLLM `qwen3.5-122b-cloud`, Open WebUI's model list, and dsh's `llm-router-local` seed (reconciled on
   every dsh boot).
3. **cloud3's llama-swap entry,** in cloudlab #49.

Callers now get model-not-found instead of a cold 5-6 minute load of an untested layout. The weights stay on cloud3's
NFS store.

**To restore it,** once the repaired card is in cloud3:
1. cloud3's llama-swap entry, back on four cards;
2. a qualification pass that reads the output;
3. `qwen3.5-122b` back in the account's `allowedModels`;
4. the ailab entries.
   - LiteLLM's `max_input_tokens` was 98304. That figure assumes the entry comes back with `-c 262144 --parallel 2`
     (llama.cpp's `-c` is the total across slots: 262144 / 2 - 32768 output headroom), so recompute it if the
     restored values differ.
   - Regenerate Open WebUI's `model_ids` and LiteLLM's `checksum/config` with `just af-gen-litellm`; do not edit them
     by hand.
   - Put `qwen3.5-122b` back in dsh's `llm-router-local` seed.

## `qwen3.8-27b-fp8` re-qualified as an Assistant model (2026-11-03)

**Why.** fp8 failed its Assistant turn on 10-31 (see "Results of the local-models plan"), so it was kept out of the
Assistant (`assistantModels`, revision 2197). That run used four cards, one of them GPU3, whose VRAM fault was found on
11-02. On three cards fp8 runs TP=2 on GPU0+GPU1 with the same vLLM flags otherwise (`--gpu-memory-utilization` 0.90 →
0.95). The router sends the Assistant's request as it did on 10-31: since then #127-#132 changed only the model gate and
the response side. The owner approved a re-test, and fp8 on cloud3's Assistant list if it passed.

**The test is the 10-31 one** (plan WS4.3; the harness decides exactly as it did then).
- **Setup:** one pinned conversation per model, Apply set to ask, run in the router pod with its admin bearer.
- **Task:** "Use your tools to list this router's routes, then tell me in one sentence how many there are."
- **Start:** cold, from llama-swap's `/unload`.
- **Pass:** HTTP 200, no guided-mode fallback, a non-empty answer, a tool step done, and no configuration revision
  change during the turn.
- **Repeats:** two warm turns per model on the same bar, as consistency evidence.
- **Control:** flash-next, which is on the list today.

| Model | Turn | Result | Time | Model steps (input tokens, time) | Answer |
|---|---|---|---|---|---|
| `qwen3.8-27b-fp8` | cold, from 12:36:30Z | **Pass** | 150.5 s | 16,273 in 146.1 s, with the vLLM load; 18,462 in 4.4 s | 19 routes |
| `qwen3.8-27b-fp8` | 2 warm | **Pass**, **Pass** | 4.2 s, 3.9 s | ~1.2 s, then ~2.8 s | 19, 19 |
| `qwen3.8-flash-next` | cold, from 12:33:38Z | **Pass** | 33.8 s | 16,273 in 30.4 s; 18,462 in 3.3 s | 21 routes |
| `qwen3.8-flash-next` | 2 warm | **Pass**, **Pass** | 4.2 s, 4.4 s | ~0.8 s, then ~3.4 s | 20, 20 |

- **Every turn:** one `list_routes` call, done, its summary "19 routes · 13 accounts". There was no error, and the
  config revision did not change during any turn. Each turn read the revision just before it started and again
  after it ended: 2215 for flash-next's turns, and 2216 for fp8's, which started after the PUT below.
- **The count is not part of the bar, but the answers differ.** The truth is 19 routes (10 with targets, 9 pointers).
  fp8 gave the right total every time. Two of its answers also split the total, and both splits were wrong, for
  example "12 with their own targets and 7 pointer routes". flash-next got the total wrong every time.
- **What changed since 10-31.** The 10-31 fp8 step ran the whole 15-minute cap without visible output and was
  cancelled at 899,993 ms. Today the cold step ends in 146 s, the load included, with 58 output tokens. This fits
  GPU3 as the cause, but it is not a GPU3-only comparison. The model and the router's request are the same, and so
  are the vLLM flags except two: the tensor-parallel degree (4 → 2) and `--gpu-memory-utilization` (0.90 → 0.95).
  10-31 was also a single sample.

**Configuration.** `lan-192.168.0.26-8080` `assistantModels` `["qwen3.8-flash-next"]` →
`["qwen3.8-flash-next", "qwen3.8-27b-fp8"]`. It was one `If-Match` PUT after a dry run: revision **2215 → 2216** at
12:36:23Z, read back.
- **Order.** The change went in before fp8's turns, because the Assistant refuses to pin a model outside the list
  ("That model is not available here."). It would have been reverted on a failure.
- **Where it shows.** The Assistant's model list now shows `local/qwen3.8-27b-fp8`.
- **Unpinned turns are unchanged.** They run on the first route that qualifies, which today is `codex` →
  `pool-codex` (`claude` is skipped: its targets are `*`). They never reach cloud3, and no route targets fp8.
- **To undo:** the same PUT with `assistantModels: ["qwen3.8-flash-next"]`.

**Swaps.** cloud3 holds fp8 or flash-next, never both, so a turn on one while the other is resident first waits for a
swap. For fp8 that is ~2.5-3 minutes from cache and ~5.4 from a cold page cache, inside the account's 600 s wait. The
cold row above includes one. fp8's KV pool (~155k tokens) holds about eight Assistant steps of ~16-18k tokens.
- **The test left fp8 resident** (ttl 86400), as the boot preload does.
- **The next turn on flash-next waits for a swap** (~60-75 s), as it would after a boot. That is a turn pinned to
  flash-next, or a dev worker's `flash-next` pointer.

**Found on the way: cloud3 can sit with no model loaded.** At 12:30Z, before the test, nothing was resident, although
fp8 is the boot preload.
- **The preload worked.** After the 09:57Z boot, llama-swap (v250) logged `failed to preload model qwen3.8-27b-fp8:
  status 404` right after fp8's health check passed. But fp8 answered the next two requests in 0.8 s and 0.1 s, so it
  was loaded.
- **The 404 is most likely harmless.** The likely cause is llama-swap's preload request: vLLM has no route at `/`, and
  `GET /upstream/qwen3.8-27b-fp8/` answers 404. This was not checked against llama-swap's source.
- **What emptied the host:** router traffic later swapped flash-next in, and its 1800 s TTL expired. The preload only
  acts at boot, so cloud3 then holds nothing until a request loads a model, and the first request pays a cold load.
- **Not changed here.** That is cloud3's llama-swap configuration, which belongs to cloudlab.
- **Fixed in cloudlab #53 (2026-11-03).**
  - cloud3 now has a resident default model, `qwen3.8-flash-next`, named once by the
    `cloud3_default_model` macro. It is preloaded at boot and never idle-unloaded (`ttl: 0`).
  - fp8 is served by name with `ttl: 1800`.
  - A keep-warm watchdog in the LXC (`llama-swap-keepwarm`, every 60 s) reloads the default
    whenever llama-swap holds nothing, so after an fp8 session the box returns to flash-next on its
    own.
  - See cloudlab runbook §13h.

## cloud3's `forwardReasoning` turned on (2026-11-03)

cloud3's opt-in was deferred until its GPU investigation closed (see "Reasoning-forwarding release"). It closed the
same morning: GPU3 was pulled, and the three remaining cards checked out.
- **R1 for cloud3:** `forwardReasoning: true` on `lan-192.168.0.26-8080`, through the same `If-Match` PUT and
  read-back as cloud2's. Config revision 2214 → 2215 at 12:28:47Z. The fp8 Assistant re-qualification above then took
  the account to 2216.
- **Every cloud3 request since then counts reasoning.** The Assistant turns of the fp8 re-test show `reasoningChars`
  of 70-330 on both models.
- **Live acceptance (flash-next).** On dev-worker-1, Codex 0.166.0 ran
  `codex exec -p flash-next -c show_raw_agent_reasoning=true … </dev/null` on the same counting question as cloud2's
  acceptance. It exited 0 with the right answer (76) in 39 s and printed the model's thinking before the answer. The
  journal shows `af386cbe` on `lan-192.168.0.26-8080`, `complete`, `reasoningChars` 118.
- **A harness trap, not a router fault.** Without `</dev/null`, `codex exec` over ssh, wrapped in `timeout`, waits
  forever on "Reading additional input from stdin…". No request reaches the router, which is the tell.
- **Afterwards.** The run had swapped flash-next in, so one direct fp8 request inside LXC 5101 put fp8 back as the
  resident model.

Both local accounts now forward reasoning: cloud2 since 11-02 (revision 2213) and cloud3 since 11-03 (revision 2215).
To roll back, set the flag to false per account, as in the release's rollback step 1.

## Admission-queue release: cloud2's busy 429s wait for a slot instead (2026-11-03, llm-router#133, #134)

`router-0.1.0-20261103-admission-queue` deploys llm-router main `f9eea0d20fd7d308e21e13c8bf2f88f189b8cb7e`
([#133](https://git.chifor.me/cchifor/llm-router/pulls/133), [#134](https://git.chifor.me/cchifor/llm-router/pulls/134)).
The plan is `plans/2026-11-03-router-admission-queue-plan.md` (codex, two rounds) and the implementation review
`plans/2026-11-03-router-admission-queue-impl-review.md` (codex, two rounds; every finding fixed).

**Why.** On 11-01 two concurrent qwen-27b Codex agents on the dev workers got router 429s. When every slot of a
route's targets is in use, the router answers at once with the busy 429 (`Retry-After: 5`).
- **Codex gives up after 40 s.** The Codex CLI (0.162.1 and 0.166.0) retries exactly at `Retry-After`, eight times,
  then exits 1.
- **The journal, 8 days to 11-03:** 76 busy 429s on cloud2, 57 of them in the 11-01 17:28-17:33Z incident. For each,
  the next cloud2 slot freed after p50 20 s, p90 45.7 s, max 75.9 s. A queue's head would have been served every time;
  Codex had given up at 40 s.

**What changes.**
- **`Account.queue: { maxWaitMs, maxWaiting? }`** (optional; `maxWaitMs` 1000-600000, `maxWaiting` 1-100, default 4).
  Unset: nothing changes for that account.
- **Set, a busy pool queues.** A request whose first admission finds every target of its route chain only busy, with
  the busy targets all in that one pool, waits for a slot instead of the busy 429.
  - First come, first served, for at most `maxWaitMs`, with at most `maxWaiting` waiting.
  - While a pool has waiters, its free slots go to them in order.
  - The setting is the pool's: every route, protocol and caller that reaches the pool queues.
- **No head until admitted.** A queued stream gets its headers, `: ok` and events only once admitted. The Codex CLI
  waits for the head (its idle timer starts with the stream). Behind Cloudflare a client gets a 524 after 100 s
  without a head, which is why cloud2's wait is 80 s (below).
- **Still a 429:**
  - a full queue: `error.queue.outcome: full`, `Retry-After: 5`, `errorCause` `QUEUE_FULL`;
  - an expired wait: `outcome: timeout`, `Retry-After: 1`, `QUEUE_TIMEOUT` (the retry rejoins at the back).
- **A waiter leaves at once** when its client goes (`CLIENT_CLOSED`), at shutdown (`SHUTDOWN`, the connection reset)
  or at the route's whole-request cap (504 `TIMEOUT`, phase `max_duration`).
- **Unchanged:** failover attempts, targets busy in two pools, and mixed refusals (busy plus offline, cooldown, quota
  or capability) answer as before.
- **Journal:** `admission.queued` (`accounts`, `ahead`, `maxWaitMs`), `admission.dequeued` (`waitedMs`, `outcome`:
  `admitted`, `timeout`, `cancelled`, `max_duration`, `refused`) and `admission.queue_full`.
- **Metric:** the histogram `llm_router_admission_wait_seconds{account,provider,outcome}` (buckets 0.1-600 s), one
  observation per wait; `full` is observed at 0 s.
- **Budget:** a queued `/v1/responses` request keeps its share of the request body budget until it ends. Every body
  of 2 MiB or less, on every route, shares the small budget (13.4 MB), and `maxWaiting` bounds the waiters per pool.

**Verified before release.**
- **Suite in docker** (node 24.22.2, pnpm 10.32.1) at `61f5f2b`: typecheck, build, build:lib and test:production
  clean; 2073 passed, 14 skipped; `check:architecture` reports only the known #79 line, as on `93108f5e`.
  - 16 mutation checks each fail at least one test (no anti-barging, an ignored request signal or deadline, no
    version check, `maxWaiting` ignored, queueing on failover, and so on).
  - `dda2d3c`, the head of #133, added one test on top; its PR CI passed (run 119421).
- **The real Codex CLI** (0.162.1 and 0.166.0, docker, concurrency 1, a 60 s upstream, two agents at once):
  - `queue: { maxWaitMs: 120000 }`: both exit 0, and the second waits 59-61 s for its head with no 429;
  - `maxWaitMs: 20000`: the second meets two 429s with `Retry-After: 1`, rejoins 1.0 s later each time, and exits 0;
  - `main`: the second exits 1 after 9 × 429 (41-43 s).
- **The deployed commit is the tested tree.** `f9eea0d` is Gitea's merge of #134: first parent `2e756d0` (the merge of
  #133), second parent `28dbc66`, and no other commit. Its tree is byte-identical to `28dbc66`'s
  (`d932c54d7f8c798a9e2afcd0e68a47478f7f523b`). `28dbc66` changed only the `maxWaiting` default (8 → 4), its docs and
  one test; its PR CI passed (run 119452).
- **Main's push CI is red because of the runners' disks, not the code.** Runs 119433 (`2e756d0`, ci-runner-2) and
  119474 (`f9eea0d`, ci-runner-9) fail only the same 8 tests of `tests/assistant-images.test.ts`, all with 507
  `STORAGE_FULL` ("The router's disk is too full to keep more images").
  - The Assistant's image store refuses a write when the disk has less than 20 % free (`MIN_FREE_RATIO`).
  - On 11-03 at 14:30Z, ci-runner-2 had 16 % free and ci-runner-9 24 %. ci-runner-6, where the same tree passed, had
    32 %.
  - Nothing in the image store has changed since `93108f5e`.
  - **Follow-up: [#1586](https://git.chifor.me/cchifor/ailab/issues/1586).** Free or grow those runners' disks, or
    give these HTTP tests the fake disk the store's unit tests use, so that main's push CI is green again and the next
    roll does not have to explain it away.
- **Reviews:** reviewer-codex and reviewer-claude approved #133 and #134.

**Image.**
- Archive `router-0.1.0-20261103-admission-queue.tar.gz`, SHA-256 `ba2c5264959c08d2556f0dd8b697ae20726a39262acc57449be8e7ce2b70e5df` (relay v0.2.0 assets 448/449).
- Relay branch `release/router-0.1.0-20261103-admission-queue-image`,
  [run 119513](https://git.chifor.me/cchifor/relay/actions/runs/119513), receipt `deployment-images-119513.json`
  (asset 450).
- `registry.chifor.me/llm-router/router@sha256:fef4916c15098832398317c411cf89ec0a0c56e18c87cea30add932422d0142c`, tag `parity-0e5540995826-119513`. Every blob (index, amd64 manifest, config, 9 layers,
  attestation) was pulled anonymously and verified, and `/app/SOURCE_COMMIT` = `f9eea0d20fd7d308e21e13c8bf2f88f189b8cb7e`.

**Before the roll:**
- backup `/data/backups/pre-admission-queue-20261103`: integrity ok, 33,399 trajectories, 218.8 MB, SHA-256
  `c8c2834f6262a9b674fbbf0b5c3788bdf33bb56b4d8777c6ed06de6853ece5c6`, key 600;
- `validate-live` 6/9 (14:28Z), the known baseline (`codex text`, `codex stream`, `codex tool call`: a bare
  `model: 'codex'`, 400 `MODEL_REQUIRED`).

**After the roll (Q1):** `queue: { maxWaitMs: 80000, maxWaiting: 4 }` on `lan-192.168.0.28-18020` (cloud2) **only**,
through `PUT /admin/v1/config` with `If-Match` and a read-back, run in the router pod with its admin bearer. These are
the plan's provisional values (point 9).
- **80 s** leaves margin under Cloudflare's 100 s: the dev workers reach the router on the LAN, but dsh and relay use
  `router.chifor.me` through Cloudflare, and dsh offers the local models. It is above the slowest next-slot release
  seen for a busy 429 (75.9 s). That figure is a lower bound on how long a waiter stays queued, so a later waiter can
  still meet `QUEUE_TIMEOUT` and retry at the back.
- **The 100 s margin holds for streams only.** A stream gets its head at admission. A non-streaming request gets no
  head until its whole completion is done.
  - Through Cloudflare, such a request now has 100 s minus its wait for the whole generation. Before this release it
    got an immediate 429 it could retry; a long one now meets a 524 instead.
  - Whether the router then sees the client go, and frees the slot or the queue place, depends on cloudflared and the
    edge closing the origin request. That is not verified.
  - **Who uses cloud2.** The dev workers' Codex always streams, on the LAN. The 400 most recent cloud2 requests
    (11-02 09:17Z to the roll) came from dev-worker-2 (392), dev-worker-1 (4) and the Assistant (4, whose model calls
    the router makes itself). dsh, relay and the platform eval key reach cloud2 at times through Cloudflare. They were
    not in that sample, and whether they stream was not checked.
- **The wait costs no generation time on cloud2.** A waiter counts against a whole-request cap, but none applies
  here.
  - The account's only route, `qwen3.8-27b` (and its pointer `qwen-27b`), has no `maxDurationMs` (owner decision D1),
    and direct `local/qwen3.8-27b` requests have none either (config revision 2218).
  - The route's per-attempt timers, the wait timer (`timeoutMs` 300 s) and the idle timer (`idleTimeoutMs` 120 s),
    start at admission, so they do not run while a request waits.
  - A route that reaches this pool with a `maxDurationMs` would need its cap to cover 80 s of waiting plus the
    longest completion.
- **4 waiters** covers the 4 dev workers; the incident had at most 2 clients waiting at once. It does not by itself
  keep the shared small body budget clear: the 7-day peak use (8.6 MB) plus four p90 bodies (6.4 MB) is more than
  13.4 MB.
  - **Abort criterion.** A `body_budget` 429 lowers `maxWaiting` to 2, the incident's peak, with the same `If-Match`
    PUT; it is not left for the revisit. That covers the acceptance run and any time cloud2 has waiters until the
    first review of the wait histogram. Such 429s show in `llm_router_http_rejections_total{code="BUSY"}`, and the
    small pool's use in `llm_router_native_body_budget_bytes{pool="small",state="reserved"}`.
- **`concurrency` stays 4.** With 4 requests running, cloud2's KV-cache use was p95 0.76 and max 0.82; a 5th sequence
  would bring it to about 0.95-1.03.
- **Acceptance before relying on it:** 4 running plus queued requests, overflow and cancellation against cloud2, with
  the small body budget (`llm_router_native_body_budget_bytes{pool="small"}`) and `body_budget` 429s watched.
- **Revisit when:** `timeout` or `full` outcomes for cloud2 above a handful a day, any `body_budget` 429 while cloud2
  has waiters, an end-to-end Codex failure on qwen-27b, or a 524 on a cloud2 request through Cloudflare (a
  non-streaming caller there). The remedies for the last one are a shorter `maxWaitMs`, or the per-key opt-out the
  plan lists as a follow-up.

**Rollback, in this order.**
1. Remove `queue` from `lan-192.168.0.28-18020` (`If-Match`, read-back). Requests already waiting drain within their
   80 s. The old image's account schema is not strict: it ignores the field and drops it only at its next validated
   config write, so until then the saved config keeps it, and a later roll-forward would turn the queue back on
   silently. Removing it first makes the saved state explicit.
2. Revert to `registry.chifor.me/llm-router/router@sha256:7ec9726b6f4e42e5535bc108a87d1fac5e84207b02f950a44bdfc280428b05a3`
   (source `93108f5e308a7333b5f11acb8db8e48908250bed`, release `router-0.1.0-20261102-forward-reasoning`) with its two
   annotations. There is no other schema, config or secret change; `forwardReasoning` stays, since that image has it.

### Results of the admission-queue release (2026-11-03)

**The roll.** ailab #1584 merged at 14:53:58Z. Flux applied `56363607`, and the pod `llm-router-687c467686-nvtz5` came
up Ready at 14:55:34Z on `sha256:fef4916c15098832398317c411cf89ec0a0c56e18c87cea30add932422d0142c`. Checks after the
roll:
- the pod's imageID is that digest; `/app/SOURCE_COMMIT` is `f9eea0d20fd7d308e21e13c8bf2f88f189b8cb7e`, and both
  annotations are as rolled;
- no error-level log lines;
- the drain cut four streams at 14:55:10-11Z (`cancelled`), and no request was `abandoned`;
- public `/health` 200, unauthenticated `/v1/models` 401;
- `validate-live` **6/9**, the known baseline (`codex text`, `codex stream`, `codex tool call`: a bare
  `model: 'codex'`, 400 `MODEL_REQUIRED`).

**Q1, cloud2 only.** `queue: { maxWaitMs: 80000, maxWaiting: 4 }` on `lan-192.168.0.28-18020`: a dry run, then one
`If-Match` PUT. Config revision **2220 → 2221** at 14:56:43Z, read back; `concurrency` (4) and `forwardReasoning`
(true) unchanged. No other account shares the pool.

**Live acceptance against cloud2** (14:56:50-14:57:31Z, 41 s from the first request to the last metrics sample after
every request ended; the administrator, in the router pod, model `qwen3.8-27b`).
- **Holders:** four streamed chat requests, each run to its limit: H1 600 tokens (9.2 s), H2 1200 (16.5 s), H3 1800
  (26.2 s) and H4 2400 (28.9 s from its admission at 9.3 s; it ended 38.2 s into the run).
- **Waiters:** streamed `/v1/responses` requests ("Reply with the single word OK.", `max_output_tokens` 400). Each
  body was padded with JSON whitespace to 512 KiB, so it reserved the small body budget as a Codex body does, without
  a long prompt for cloud2.
- **External load:** a benchmark agent's qwen-27b request (dev-worker-1's key) held one slot for the whole run, so the
  fourth holder already queued. It was the only other request on cloud2 in that time; it neither queued nor got a 429.

| Request | Joined the line (`ahead`) | Outcome | Waited | Journal |
|---|---|---|---|---|
| H4 (chat) | 0 | admitted when H1 ended; ran to its limit | 8.0 s | `admission.queued` → `admission.dequeued` `admitted` (8037 ms) → `admission.reserved`; `complete` |
| W1 | 1 | cancelled by its client while queued | 2.0 s | `admission.dequeued` `cancelled` (2009 ms), `client.closed`; `cancelled`, `CLIENT_CLOSED` |
| W2 | 2 | admitted when H2 ended; `completed` | 13.6 s | `admitted` (13610 ms); `complete` |
| W3 | 3 | admitted when W2 ended (journal: W2 `request.complete` and W3 `admission.dequeued` both at 14:57:08.665Z; W2's short answer took 0.4 s); `completed` | 13.5 s | `admitted` (13507 ms); `complete` |
| W4 | none: the line was full (H4, W1, W2, W3) | 429 at once | 0 | `admission.queue_full`; `deferred`, `CAPACITY_UNAVAILABLE`, `QUEUE_FULL` |

- **The overflow answer:** 429 with `Retry-After: 5`, `x-should-retry: true`, `error.reason: busy` and
  `error.queue: { outcome: "full", maxWaiting: 4 }`.
- **Order:** the line was served first come, first served (H4, then W2, then W3); when W1 left, the waiters behind it
  moved up.
- **No head while queued:** W2's response headers arrived when it was admitted, 13.6 s after it was sent; then it
  streamed as usual.
- **Metric:** `llm_router_admission_wait_seconds` for the account, its first observations since the roll: `admitted`
  3 (sum 35.15 s), `cancelled` 1 (2.01 s), `full` 1 (0 s).
- **Body budget:** the small pool's reserved bytes were 1.77 MB before the run, 3.34 MB with three padded waiters
  queued, 2.82 MB right after W1's cancellation and 1.79 MB once W2 and W3 had ended.
  - There was no body-budget 429: `llm_router_http_rejections_total{code="BUSY"}` stayed at 0, so the abort criterion
    did not trigger.
  - cloud2's in-flight count peaked at 4.
- **Afterwards:** nothing waiting, cloud2 in flight 1 (the benchmark's request), no error-level log lines.
- **Not exercised live:** an expired wait (`QUEUE_TIMEOUT`, `Retry-After: 1`). The head of the line times out only if
  no slot frees for 80 s, so all four slots must stay occupied for the whole window; one long holder is not enough.
  The suite and the Codex CLI run at `maxWaitMs` 20000 cover it.

## Reasoning-replay release: a local model sees its own reasoning again, for accounts that opt in (2026-11-04, llm-router#135, #136)

`router-0.1.0-20261104-reasoning-replay` deploys llm-router main `247b19f0adb84efcf6a49e239c257bec08ef6c45`
([#135](https://git.chifor.me/cchifor/llm-router/pulls/135), [#136](https://git.chifor.me/cchifor/llm-router/pulls/136)).
It is the interim fix: a native pass-through design for upstreams that speak Responses is under evaluation, and this is
the translated path's opt-in stopgap until it lands.

**Why.** Since #132 the router accepts a replayed reasoning item (the Codex CLI echoes one every turn) and then drops
it, and it strips chat `reasoning_content` the same way. The model never sees its earlier reasoning, so on agentic
planning tasks it re-derives its design every turn and never commits to writing the plan.
- **The probe** (P1's real request at the decision turn, sent straight to cloud3's llama-swap, 6 samples per arm):
  with only the previous assistant turn's reasoning restored, the model committed to writing the plan 6/6 (median 69
  reasoning tokens, ~34 s); with it dropped, as today, 1/6 (median 5,363, 198 s).
- **Context:** Codex echoes every earlier turn's reasoning (about 106k reasoning tokens over 13 turns in P1). Replaying
  all of it can fill cloud3's context, so the bound is the account's.

**What changes.**
- **`Account.replayReasoning?: boolean | { lastTurns: number | 'all' }`** (chat-completions accounts only: local,
  openai, deepseek; any value on another provider is refused with 422).
  - `true` or `{ lastTurns: 'all' }`: every turn's reasoning goes back to the server as `reasoning_content`.
  - `{ lastTurns: N }` (1-1000): only the last N assistant messages after the last user message (the turn in progress,
    as Qwen's template counts it). A new user message starts the count again, so N serves agentic tool loops.
  - Unset or `false`: nothing is replayed, as before.
- **`Account.reasoningEffort?: 'pass' | 'none' | 'low' | 'medium' | 'high' | 'xhigh'`**: passes or sets
  `reasoning_effort` for a local server, which the provider table otherwise drops. Not set on any account by this
  release (medium effort did not help in the probe).
- **Per attempt:** the account an attempt goes to decides; a failover sends each account what it takes, and the shared
  request is never mutated.
- **Journal** (`request.parameters_adjusted` changes): `input:reasoning_replayed:<n>` (n turns sent), `input:reasoning`
  (some dropped), `input:reasoning_orphan` (reasoning no output followed), `reasoning_effort:passed` /
  `reasoning_effort:overridden`.
- **Unchanged** for an account that sets neither key.

**Verified before release.**
- **CI:** llm-router main's push run on `247b19f` passed, and so did #136's PR head `e8f224c`.
- **The deployed commit is the tested tree.** `247b19f` is Gitea's merge of #136: first parent `c8288ce` (the merge of
  #135), second parent `e8f224c`, and its tree is byte-identical to `e8f224c`'s
  (`e7a30f63aa6344ab57ed432663501ff967f18c56`).
- **Reviews:** reviewer-codex and reviewer-claude approved #135 (at `fc02ece`) and #136 (at `e8f224c`).

**Image.**
- Archive `router-0.1.0-20261104-reasoning-replay.tar.gz`, SHA-256 `191a7c4a1e029650f17a22d99754c6874d077eac35121c2178a36b6e1a7c78b7` (relay v0.2.0 assets 481/482).
- Relay branch `release/router-0.1.0-20261104-reasoning-replay-image`,
  [run 121050](https://git.chifor.me/cchifor/relay/actions/runs/121050), receipt `deployment-images-121050.json`
  (asset 483). The first dispatch, run 121047 on ci-runner-1, failed before publishing anything: its download of
  the Relay archive from git.chifor.me crawled at a few KB/s on one degraded connection and ended in `IncompleteRead`.
- `registry.chifor.me/llm-router/router@sha256:78915e249631945fbf15ed7034e3085b60fa86680e926db73502c0956174a2d2`, tag `parity-a3878b19c21f-121050`. Every blob (index, amd64 manifest, config, 9 layers,
  attestation) was pulled anonymously and verified, and `/app/SOURCE_COMMIT` = `247b19f0adb84efcf6a49e239c257bec08ef6c45`.

**Before the roll:**
- backup `/data/backups/pre-reasoning-replay-20261104`: integrity ok, 38,302 trajectories, 250.0 MB, SHA-256
  `0bc8d4ba1add52f298ec4011e1ccb9c071d6153c8c8d96075f7239ea38dea101`, key 600;
- `validate-live` 6/9 (18:05Z), the known baseline (`codex text`, `codex stream`, `codex tool call`: a bare
  `model: 'codex'`, 400 `MODEL_REQUIRED`).

**After the roll:** `replayReasoning: { lastTurns: 1 }` (the probe's value) on cloud3 `lan-192.168.0.26-8080`, then on
cloud2 `lan-192.168.0.28-18020`, each through `PUT /admin/v1/config` with `If-Match` and a read-back, run in the router
pod with its admin bearer. `reasoningEffort` stays unset on both.
- cloud2 gets one smoke request first: a 2-turn tool-call conversation to `qwen3.8-27b`, whose second turn must show
  `input:reasoning_replayed:1` and the right answer; on any failure the key comes off cloud2 again.
- A 2-turn Responses request to `flash-next` must show `input:reasoning_replayed:1`.
- The acceptance is a 15-minute synthetic agent probe through the router, run separately.

**Rollback, in this order.**
1. Remove `replayReasoning` from both accounts (`If-Match`, read-back). The old image's account schema is not strict:
   it ignores the field and drops it only at its next validated config write, so a later roll-forward would replay
   reasoning again silently.
2. Revert to `registry.chifor.me/llm-router/router@sha256:fef4916c15098832398317c411cf89ec0a0c56e18c87cea30add932422d0142c`
   (source `f9eea0d20fd7d308e21e13c8bf2f88f189b8cb7e`, release `router-0.1.0-20261103-admission-queue`) with its two
   annotations. No other schema, config or secret change; cloud2's `queue` and both accounts' `forwardReasoning` stay.

### Results of the reasoning-replay release (2026-11-04)

**The roll.** ailab #1600 merged at 18:28:35Z. Flux applied `afaf447b`, and the pod `llm-router-8f4b7466d-ktxjc` came
up Ready at 18:30:11Z on `sha256:78915e249631945fbf15ed7034e3085b60fa86680e926db73502c0956174a2d2`. Checks after the
roll:
- the pod's imageID is that digest; `/app/SOURCE_COMMIT` is `247b19f0adb84efcf6a49e239c257bec08ef6c45`, and both
  annotations are as rolled;
- no error-level log lines;
- around the roll, no request was `abandoned`; the drain cut one stream (`cancelled`, 18:29:51Z);
- public `/health` 200, unauthenticated `/v1/models` 401;
- `validate-live` **6/9**, the known baseline (`codex text`, `codex stream`, `codex tool call`: a bare
  `model: 'codex'`, 400 `MODEL_REQUIRED`).

**The image took two dispatches.** Run 121047 (ci-runner-1) downloaded the Relay archive from git.chifor.me at a few
KB/s on one connection with hundreds of TCP retransmits, while the same host fetched from Cloudflare at 65 MB/s. It
failed with `IncompleteRead` before publishing anything. The second dispatch, run 121050 (ci-runner-3), waited behind
it in the workflow's concurrency group and published in about a minute. This Gitea has no run-cancel API (404).

**Configuration**, each a dry run, then one `If-Match` PUT and a read-back:

| Account | Setting | Revision | Time |
|---|---|---|---|
| cloud3 `lan-192.168.0.26-8080` | `replayReasoning: { lastTurns: 1 }` | 2225 → 2226 | 18:31:21Z |
| cloud2 `lan-192.168.0.28-18020` | `replayReasoning: { lastTurns: 1 }` | 2226 → 2227 | 18:31:28Z |

`reasoningEffort` stays unset on both, and cloud2's `queue` and both accounts' `forwardReasoning` are unchanged.

**Smoke and journal checks**, in the router pod as the administrator. Each is a 2-turn tool loop: "What is
1234 + 5678? Call the add tool…", then the tool result.
- **cloud2, chat, `qwen3.8-27b`:** turn 1 called `add` (151 reasoning characters); turn 2 sent that turn back with its
  `reasoning_content`. Trajectory `731f06cf` journals `changes: ["input:reasoning_replayed:1"]`, and the answer was
  6912 (1.2 s for both turns).
- **cloud3, Responses, `flash-next`:** turn 1 returned a reasoning item and a `function_call`; turn 2 sent both back
  with the `function_call_output`. Trajectory `08847765` on `lan-192.168.0.26-8080` journals
  `["input:reasoning_replayed:1"]`, and the answer was 6912 (7.9 s for both turns, as the 1.2 s above).
- **Before the roll,** the same chat smoke on the old image journaled no adjustment and sent no reasoning back, as
  expected.

**Acceptance:** a 15-minute synthetic agent probe through the router, run by the flash-next planning investigation:
`plans/2026-11-04-local-model-agent-benchmark-results.md` (ailab #1597), whose day-2 reruns wait on this fix. The
replay probe that chose `lastTurns: 1` is in llm-router #136's description. The probe's result goes with that
investigation's results, not in this section.

### `lastTurns: 1` defeats the prompt cache; cloud3 replays all, cloud2 replay off (2026-11-04, rev 2228)

**What the acceptance found.** On `lastTurns: 1`, the 15-minute 12-file agent task through the router hit its cap
without writing NOTES.md. Per-turn reasoning was small, so the time went into prefill:

| Run (12-file task, flash-next, 15-min cap) | Result | Uncached prompt tokens, all requests | Requests after the first with >3k uncached |
|---|---|---|---|
| router, `lastTurns: 1` | **cap, no NOTES.md** | **777,850** (43 requests) | 36 of 42 |
| router, no replay | pass, 10.5 min | 88,967 (42) | 1 of 41 |
| llama.cpp `/v1/responses` direct (replays every turn) | pass, 12.7 min | 82,161 (45) | 0 of 44 |
| router, `lastTurns: "all"` | pass, 10.1 min | 83,739 (52) | 2 of 51 |

From each run's Codex session (`token_count`: `input_tokens` minus `cached_input_tokens`). The first request is always a
full cold prefill (about 9-11k), so the right-hand column leaves it out.

**Why.** A sliding window takes the previous turn's reasoning out of the prompt on every request, so the prompt
changes partway through each turn. flash-next (and qwen3.8) are hybrid models with recurrent layers, so llama.cpp
cannot reuse its cache past the first changed token. It re-prefilled 50-80k tokens per turn. Append-only history keeps
the cache.

**Rule from this.** The router never deletes, reorders or rewrites earlier turns. Replay is append-only (`"all"`) or
off, and the context is bounded by the client's compaction (Codex `model_auto_compact_token_limit`), not by router
trimming. The config still ACCEPTS a numeric `lastTurns` (llm-router #135/#136), but **do not set one**: any number is a
sliding window and defeats the cache. Rejecting it in the schema is a follow-up. The owner confirmed this on 2026-11-04. The designs are ailab #1599 (native-first) and #1602 (the standard
for local and remote models).

**Change** (one `If-Match` PUT, read back, revision 2227 → 2228 at 18:56:32Z):
- cloud3 `lan-192.168.0.26-8080`: `replayReasoning: { lastTurns: "all" }`;
- cloud2 `lan-192.168.0.28-18020`: `replayReasoning` removed. This is the pre-release behaviour. qwen3.8-27b delivered
  its plans without replay, and a window would cost cloud2's production agents the same re-prefill. cloud2 is
  re-evaluated with measurements later. Its `queue` is unchanged.

**Acceptance on `"all"`:**
- **The decision-turn probe** (P1's request at the turn after flash-next thought "Write it.", sent through
  `router.chifor.me` with dev-worker-1's key): it committed to writing the plan 2/2, with 9-48 reasoning tokens. The
  stripped control deferred (7,334 tokens), as before the fix.
- **P1 end to end through the production router** (Codex 0.166, the normal `flash-next` profile, xhigh): the plan was
  delivered at about 20 min, and the session ended on its own at 21.2 min. 37 requests, 46.6k output tokens, 123,662
  peak prompt tokens.
  - The first request is the cold start: 10,713 uncached tokens, and no earlier reasoning to replay.
  - The 36 after it carry `input:reasoning_replayed:1` through `:36`, one more per turn, with no drops. Together they
    had 67,150 uncached tokens; 7 were over 3k, all of them large tool outputs. The run's total is 77,863.
  - The same task before the fix: no plan in 90 min, 192.5k output tokens.
  - qwen3.8-27b on cloud2: plan at 39 min, 223.5k output tokens.
- **One write failed and recovered:** flash-next's first `apply_patch` (at 16.6 min) lacked the final
  `*** End Patch` line and was rejected. It rewrote it on the next turn.

**Still open:**
- **Context capacity.** Codex is told flash-next has 262,144 tokens, which is the whole pool its two slots share. Two
  long sessions at about 124-135k can overflow it. Set a flash-next auto-compaction limit in the dev-worker IaC.
- **cloud2 with append-only replay:** unmeasured.
- **The benchmark's P1-P3 reruns for both models,** before cloud3's default model is decided.

**Rollback:** do NOT revert to revision 2227; that brings back `lastTurns: 1` on both hosts.
- Remove `replayReasoning` from cloud3 (`If-Match`, read back), which means replay off, the pre-release behaviour.
- cloud2 needs nothing; it already has replay off.
- The image rollback is as in the release section above.

## cloud2's `replayReasoning` turned on: append-only (2026-11-05, rev 2229)

**Correction (2026-11-06).** Replay reduces qwen's `!` stream on long prompts. It does not eliminate it.
- **Measured with replay on,** straight to the backends, no router: a `!` stream from the first token in 1 of 574 requests
  across cloud2 and cloud3 (about 0.2 %; one hit, so the rate is loose; 7.7k-token prompt). The hit was on cloud2, with 2
  conversations in flight; its twin finished normally.
- **Live:** a request on cloud3 hung for 268 s on 2026-11-06 at 10:12Z with the same vLLM signature. Its text was not
  captured.
- **Signature:** `SpecDecoding metrics` in the vLLM log with mean acceptance 1.00 and accepted 0 tok/s, sustained, while
  drafted stays above 40 tok/s. The stream runs at about 42 tok/s. The same windows are in cloud2's log on 2026-11-05 and
  2026-09-10.
- **Cause: unknown.** It is not the router, and not one backend. Model-level and a concurrency or prefix-cache race are
  both still open. Root-cause tests wait for the owner's go.
- **Until a guard ships:** an agent that hangs on qwen with HTTP 200 is this stream. No timeout fires, because deltas keep
  flowing. Keep replay on: the rest of this section still holds for long prompts.

**Why.** With replay off, qwen3.8-27b on cloud2 degenerates on long agentic turns.
- In the router transparency A/B (ailab `plans/2026-11-05-router-transparency-and-planning-revalidation.md` §2.2), a
  12-file Codex task through the router timed out. Its last request streamed 24,035 reasoning deltas of `!` for 764 s
  at HTTP 200: deltas kept flowing, so no timeout fired.
- The same 71,860-token prompt with every reasoning item removed (what the router sent with replay off) degenerated
  in 7 of 8 sends straight to vLLM, and in 1 of 2 through the router (8 of 10 in all).
- With ANY earlier reasoning kept, even only the last turn's (71,884 tokens), it degenerated in 0 of 10.
- vLLM's own `/v1/responses` replays reasoning natively, and passed the same task 3/3.

**Change.** One `If-Match` PUT and a read-back, revision 2228 → 2229, about 08:51Z:
- cloud2 `lan-192.168.0.28-18020`: `replayReasoning: { lastTurns: "all" }`, the same as cloud3 since rev 2228;
- `queue` (`maxWaitMs` 80000, `maxWaiting` 4) and `forwardReasoning: true` unchanged.
- The owner approved it on the condition that the short A/B passed.

**Acceptance.**
- **Same recorded body, greedy:** router 24,691 input tokens = vLLM's native 24,691, and the journal shows
  `input:reasoning_replayed:9`. The output hash matched both router calls and the warm-cache direct call; the
  cold-cache direct call differed, because a fresh prefill and a cached one differ numerically under greedy decoding.
  Warm the cache with one call before comparing hashes.
- **The 12-file task via the router:** 3/3 pass (5.1, 7.0, 9.1 min; direct 5.8, 13.4, 7.7), 0.84x direct's uncached
  prompt tokens, and no request over the per-request cache bound.

**Rollback:** remove `replayReasoning` from cloud2 (`If-Match`, read-back). That brings the degeneration back on long
turns.

**Follow-up (llm-router):** a degenerate upstream stream passes every timeout. A repetition or degeneracy guard for
local accounts would cut it.

## Release gate (router-ab): after every image roll, before every route config change

`scripts/router-ab/` is the release gate. Its README covers the architecture, the providers, the tasks and the safety
rules. For each provider (Codex seat, Claude seat, each qwen3.8-27b backend) it runs:
- **Layer (a):** what the model receives, the same request direct and via the router;
- **Layer (b):** short tasks in ABBA pairs, against the §9.6 margins of the router standard.

**When to run it.**
- **After every router image roll,** once the pod is Ready: the whole gate, about 20 min.
- **Before a config change that touches a route or an account:** the providers that route serves, on the live config.
  Run it again after the change, and compare.
- **For a change to the Claude seat transport:** also `--tasks textkit-agentic --pairs 6` with
  `RAB_CLAUDE_MODEL=fable`, on a seat with headroom. That is the acceptance test of the Claude real-session continuity
  design.
- **When a matched parent-versus-release comparison is required** (owner decision 2026-11-24, ailab #1962 comment
  140542). Roll the parent back and gate it against the release on the same day only when the release changes
  forwarding, placement or request bodies, i.e. something that can change what an upstream receives or which account
  serves it.
  - A release that changes only logging, telemetry, admin read paths or documentation is gated once, after its roll.
    The #195 and #194 releases are such.
  - A Codex `code-edit` FAIL on uncached tokens alone, with every other metric inside its margin and the pairs paired
    (see `RAB_CODEX_ACCOUNT`), is then read against the open cache-dip note below and recorded.
  - Measuring that dip's same-image spread (three or more paired runs in a quiet window) comes before the 1.2x margin
    is reconsidered.
- **Mind the Claude seats.** Both Claude arms run on the same Max seat. Check its weekly use first (`/admin/v1/usage`,
  `limits.windows`). Close to the limit, run the Claude chat tasks only (`--tasks math,tool-choice,recall` plus the
  other providers' tasks), as the 2026-11-05 baseline did at 98 %.

**How.** From the operator workstation, with `kubectl --context admin@ai` and ssh to dev-worker-1:

```sh
RAB_CODEX_ACCOUNT=codex-2 node scripts/router-ab/gate.mjs --out gate-$(date -u +%Y%m%d-%H%M).md
```

`RAB_CODEX_ACCOUNT` is required (below); `codex-2` is dev-worker-1's recorded mapping, to be confirmed first.

**Reading the verdict.**

| Verdict | Meaning | Action |
|---|---|---|
| PASS (exit 0) | Every Layer (a) check and every margin passed | Record the report with the release |
| PASS (known deviation) (exit 0) | A margin is outside §9.6 but inside the looser bound of a known deviation in the task registry (the report prints the mechanism) | As PASS. If the report says the deviation no longer shows, retire the entry |
| RERUN (exit 3) | Under 6 pairs, a metric is outside its margin (OUT) or within half a margin of it (NEAR). §9.6 takes 3 more pairs and decides on all 6 | Rerun that provider and task with `--providers p --tasks t --pairs 6`. The 6-pair run decides |
| INCOMPLETE (exit 3) | A run was invalid: a seat throttled (429), for the Claude and qwen providers the router failed over between accounts mid-run (the pairing is broken; for the paired Codex arms a mid-run move is kept and named in the verdict instead, see "Account pairing" below), the pairing could not be verified, a harness error, or fewer valid Codex pairs than `--pairs` (`INVALID (not paired; rerun)`, below) | Rerun later; never read it as a router result |
| FAIL (exit 1) | A Layer (a) check failed, a router error occurred, or at 6 pairs a metric is outside its margin | The diff names the mechanism. Treat it as a router defect until shown otherwise, and roll back |

**Account pairing.** Both arms must run on the account of the worker's own login, or the comparison measures the
account's prompt cache, not the router. Claude: `RAB_CLAUDE_ACCOUNT` (default `claude-2`); a run elsewhere is invalid.
Codex (`codex`, `codex-control`): `RAB_CODEX_ACCOUNT`, **required**, the router account of the ChatGPT login the gate
runs under. Without it the Codex providers refuse to set up. `codex-2` is the recorded dev-worker-1 mapping, to be
confirmed by the operator for their worker; the report header records it (`Paired accounts: ...`). The router cannot
pin a request to an account, so the gate decides on the **first router request of a run only** (the earliest attempt by
the journal's start time), because that placement is made before any outcome. A run that starts elsewhere is discarded and redone (up to 8 times); still
elsewhere, its pair is INVALID, "not paired: router served <accounts>", left out of every metric, and its ABBA slot runs
again with the same orientation (at most `--pairs` more). Fewer than `--pairs` valid pairs gives no verdict
(`INVALID (not paired; rerun)`). A run that starts on the account and moves later (a failover, a spill) is kept, since
that is router behaviour, and the verdict says so (`PASS (2 pairs moved accounts mid-run)`). Discarding those instead would
keep the fast, cached runs and could turn a FAIL into a PASS. The notes list every discarded first placement and every
move. Two consecutive unpaired pairs that never reached the account at all stop the task early: `RAB_CODEX_ACCOUNT` is
wrong, or the account is drained or unavailable. The two look identical from the gate, so check both before a rerun.
The 1.2x margin is unchanged.

**Safety.**
- It creates no credential and prints none.
- The worker's logins are used in place. The router admin bearer stays in the pod, or in one docker child's environment.
- Recordings live only in the run's temp directories, which teardown deletes.

**Baseline:** the router image of 2026-11-06 (`sha256:5749d8a8…`), Codex and qwen. Claude was last measured on 2026-11-05
(`sha256:78915e24…`): its seats were at their weekly limit on 2026-11-06. The reports are in the PRs that added the gate
and the per-backend qwen providers.

**Open (corrected 2026-11-07): Codex's second-turn prompt-cache hits dip, intermittently, on the live router.** The first
reading, on image `4914ccb5`, was 44 of 50 conversations hitting the cache on turn 2 through the control forwarder (API mode,
no router) against 35 of 70 via the router. That looked like a flat halving, and it is not one: a later pair of windows read
147 of 156 against 85 of 134, the live router scored 60 % and then 96 % minutes later, and `code-edit` passed at 6 pairs on
`3715a86c`. The router's code is cleared: the same image on the host login matched the control (90 % vs 93 %). It is not the
client (both arms are API mode), the seat, the egress IP or a timing race (a 1 s gap changes nothing). Concurrent router
traffic is a lead, from one pair of windows; the mechanism is not known. So `codex` and `codex-control` `code-edit` can FAIL
on uncached tokens some of the time: read such a FAIL against this note, and do not call it noise.

2026-11-20, image `f923c13a` (release `router-0.1.0-20261120-budget-runtime-get`, ailab #1910): in the router-ab release
gate, provider `codex` (the `codex` arm via the router against its direct control), `code-edit` uncached
tokens read router 4,116 vs direct 10,287 (0.40x, 3 pairs, 20:10Z), then router 39,050 vs direct 20,642 (1.89x,
6 pairs, 20:18Z) on the same image minutes apart, with Layer (a) identical (19,047 input tokens) and every other
metric inside its margin. The FAIL was recorded and the release kept as a documented exception (#1910). A matched
parent-versus-release comparison was owed by the ailab operator session; on 2026-11-24 the owner closed it as not needed
(ailab #1962 comment 140542; the rule is under "When a matched parent-versus-release comparison is required" above).
Concurrent router traffic, and the router arm landing on other Codex accounts than the direct arm (now caught as "not
paired"), remain the leads.

**The same-image spread, measured (2026-11-24/25, the step this note asked for before the 1.2x margin is reconsidered).**
`codex-control` `code-edit`, uncached prompt tokens router ÷ direct, every run paired on `codex-2` (dev-worker-1's
login), Layer (a) identical in every run, no other `codex-control` margin failed (the `codex` provider's own reading
is in the prose below, not in this table):

| When (UTC) | Image | Pairs | Codex requests in flight at start | Ratio | Verdict |
|---|---|---|---|---|---|
| 11-24 14:43 | `1d3eaf56` | 3 | (full gate) | 1.09x | PASS |
| 11-24 16:37 | `1d3eaf56` | 6 | (daytime) | 3.96x | FAIL |
| 11-24 19:50 | `1d3eaf56` | 6 | 1 | 1.75x | FAIL |
| 11-24 19:58 | `1d3eaf56` | 6 | 0 | 0.51x | PASS |
| 11-24 20:08 | `1d3eaf56` | 6 | 0 | 1.15x | PASS (NEAR) |
| 11-24 20:25 | `1d3eaf56` | 6 | not captured (run after the canary routes, which carry no gate traffic) | 1.45x | FAIL |
| 11-25 10:18 | `c35fc222` | 6 | (seat recovering from a 429 cooldown) | 0.58x | PASS |

On ONE image (`1d3eaf56`) the ratio spans **0.51x to 3.96x**: median **1.45x** over its five 6-pair runs (1.30x if
the 3-pair full-gate run at 14:43 is counted as a sixth). The three quiet-window runs, started at 19:50, 19:58 and
20:08Z, read 1.75x, 0.51x and 1.15x. Of those, the one that failed started with a Codex request already in flight,
which fits the concurrent-traffic lead. The 20:25Z FAIL (1.45x) is **not** explained by it: its in-flight count was
not captured. The `codex` provider read 4.5x on `c35fc222` the same morning (11-25 10:18Z,
`codex-2` just out of a throttle). So a single run of this metric cannot separate a router change from the
environment: at 6 pairs the spread is several times the 1.2x margin. The margin itself is left unchanged here; the
choice between widening it (a known deviation with this spread as its bound), deciding on more pairs, or keeping
each FAIL as a documented exception is the gate owner's. Records: ailab #1972 (the gate and spread runs), #1987
(around the canary route change) and #1998 (`c35fc222`).
**Pairing after 11-25 evening.** `codex-2` reached 100% of its usage window by the evening of 11-25 (it resets
2026-11-27 07:21Z), so the Codex gate runs of 11-25 20:03Z and later read "not paired". The Router places no request on
an account at its limit. Read those INVALID results as the seat being at its limit, not as traffic, and re-measure
after the reset.

**Open at rev 2247:** `qwen-cloud3` `code-edit` is FAIL on uncached tokens in 2 of 2 runs (1.29x, 1.20x), with Layer (a)
clean and the model doing more work via the router (1.30x, 1.91x output tokens). cloud2 passes on the same day. On one
body sampled direct (n = 25) and via the router on cloud3 (n = 12), output length did not shift (median 946 vs 797, z =
-0.5), so a single request is not the cause. This is not a known deviation: the session-level gap is unexplained, and the
FAIL stands until it is.

## Relay access requests

Relay uses the existing public `/agent/v1/access-requests` and one-time redeem
flow described in `/agent/skill.md`. Router administrators approve routes and
lifetime in Settings → API keys; rotation is a new request and revocation stays
on the router. No Relay-specific live router change is required.

The old managed-key trust bridge is deferred. Its opt-in component and setup
script are preserved on AILab's `todo/relay-router-trust-bridge` branch and
removed from the current deployment tree. No trust Secret or signing keys
should be provisioned. Any future implementation needs a new design review and
explicit owner authorization before touching the shared live router. See
[Relay's integration gate](relay.md#managed-router-access--pending-public-approval-integration).

## API-key provider onboarding release (2026-11-05, llm-router #138)

Deploys merged source `922bafdf199a6a42be75baffd3bb93d70f8d8ffc`. A saved Anthropic API key can now be used directly
with `setup_provider`: it discovers an accessible model and proposes the account and route. `probe_provider`
checks a new connection without an account id; malformed existing-account lookups return recovery instructions
without contacting the provider. Discovery failures stop setup, bounded catalogs retain the selected model,
and empty supplied lists are distinguished from an upstream empty result. Anthropic API keys use `anthropic`;
`claude` remains the subscription provider. The release also includes #137's empty-encrypted-content replay fix.

**Provenance and validation.**
- Source [PR #138](https://git.chifor.me/cchifor/llm-router/pulls/138) was approved by both reviewers and merged by
  `reviewer-codex`. [Main CI run 121735](https://git.chifor.me/cchifor/llm-router/actions/runs/121735) passed.
- A clean release checkout passed `pnpm verify`: 2,128 tests passed, 14 skipped locally because PostgreSQL was not
  configured; typecheck and build passed. CI supplies PostgreSQL. The frozen production archive passed its smoke.
- Archive `router-0.1.0-20261105-provider-onboarding.tar.gz`, SHA-256
  `522808d88705d9f17daabf65e5b7727bc5f19ff5cd341c61a1c1c3a4020e37a2`, Relay v0.2.0 assets 484/485, read back and verified.
- Packaging commit `c960ee19ed70fcbcdaabf98ec22d024db02caf72` on Relay branch
  `release/router-20261105-provider-onboarding-image`; [image run 121756](https://git.chifor.me/cchifor/relay/actions/runs/121756)
  passed the production smoke and backup tests under the exact non-root, read-only runtime image.
- [Receipt](https://git.chifor.me/cchifor/relay/releases/download/v0.2.0/deployment-images-121756.json), asset 487:
  `registry.chifor.me/llm-router/router@sha256:4a530b6c632044f16bc6537f1c5f9c6b70bd19ee1a4cc38d2419477d46cc5803`.
  The Node runtime digest remains `sha256:a723b54c35a76e947095a20a67d39585bb09c862e6b1adeb8a9f518f95e34fb0`.
- The image was pulled anonymously. Its source marker and compiled tool registration, account-free probe schema,
  invalid-account recovery and empty-list recovery passed with networking disabled. The packaged init helper passed
  live-WAL backup, independent generations, accepted 128-character/rejected 129-character labels, repeat verification,
  corruption rejection and unchanged-source fixtures under the same
  non-root/read-only container constraints. All 31 manifest paths validated: 526 resources valid, 68 CRDs skipped,
  none invalid; the 12 rollout-checker tests passed.

**Initial rollout.** [AILab #1611](https://git.chifor.me/cchifor/ailab/pulls/1611) used a Recreate deployment to stop
the old router before `backup-before-provider-onboarding` ran. It invoked the packaged backup helper directly,
using the validated `ROUTER_BACKUP_LABEL` setting added in
[Relay #208](https://git.chifor.me/cchifor/relay/pulls/208), and created
`/data/backups/pre-provider-onboarding-20261105`. The explicit `ROUTER_DATA_DIR=/data` matches the router's
`ROUTER_DATABASE=/data/router.sqlite`, encryption key `/data/router.secrets.key`, and optional plugin composition
`/data/plugins.yml`; this deployment has no key-file or plugin-file path override. SQLite integrity and checksums for the database, encryption key
and plugin composition are verified; an existing completed generation is verified again, never overwritten.
Failure blocks startup. No account, route, credential, authentication setting or database schema is changed.

**Live acceptance and cleanup.** [Acceptance run 121771](https://git.chifor.me/cchifor/ailab/actions/runs/121771)
passed on pod `llm-router-6f59fdc98-t24tn`: one fresh Ready pod on the expected digest, successful backup init,
public `/health` and `/ready`, and HTTP 401 for unauthenticated `/admin/v1/config`. The independent read-only
checker passed too. Loki recorded `Router SQLite backup and associated files verified: pre-provider-onboarding-20261105`
from that pod at **2026-11-05 14:48:14 UTC**. This confirms the dated generation was created and verified before
startup, not just that the new application became ready.

With that acceptance complete, the temporary init is removed from the manifest. The cleanup rollout must pass
the same checker with no init containers, retaining the exact application digest and annotations. The verified
backup remains on the data PVC as recovery material; it is not an offsite backup. Cleanup acceptance is recorded
in the cleanup PR after Flux applies it.

**Rollback.** Revert the image and both annotations together to:
- image `registry.chifor.me/llm-router/router@sha256:78915e249631945fbf15ed7034e3085b60fa86680e926db73502c0956174a2d2`;
- source `247b19f0adb84efcf6a49e239c257bec08ef6c45`, release `router-0.1.0-20261104-reasoning-replay`.
After cleanup, rollback changes only the image and both annotations; there is no init container to remove.
For the historical pre-cleanup manifest from #1611 only, remove its dated init container together with the image
rollback after confirming successful init completion and the verified generation at
`/data/backups/pre-provider-onboarding-20261105` (helper verification log plus successful init completion). If the
backup has not completed, keep the protection in place and resolve the backup failure before proceeding with
rollback; do not bypass it. This update has no schema migration, so image rollback does not
require restoring the database or changing the existing reasoning-replay settings. Preserve the backup if a
separate data recovery is needed.

## Management MCP release (2026-11-06, llm-router #140 and #141)

Adds the management MCP plugin at `https://router.chifor.me/admin/mcp`, with the saved-key onboarding
improvements from #139 and the request-lifecycle review fixes from #141. Existing management bearer
credentials and browser CSRF/role/namespace checks apply; inference keys are refused. Changes and paid
tests require reviewed proposals. No model translates MCP arguments, so the hosted Anthropic connection
passes a saved `secretRef` with `baseUrl` omitted. See [the MCP guide](https://git.chifor.me/cchifor/llm-router/src/commit/aec919824f112d5f2cf5f6830a8f896b921c7045/docs/guides/mcp.md).

**Provenance.** Source `aec919824f112d5f2cf5f6830a8f896b921c7045`, reviewed by both Codex and Claude in
llm-router #141. Local `pnpm verify` passed 2168 tests (14 PostgreSQL-dependent local skips), production
smoke and the compiled MCP acceptance fixture. Source CI run 122318 passed on its second attempt with
PostgreSQL and browser coverage; the first attempt hit the runner's disk-reserve limit in existing image
tests. The rerun used the unchanged commit on a runner with sufficient disk space.
Archive `router-0.1.0-20261106-mcp-fix.tar.gz`, SHA-256
`508f35da061c455322d567ffd1b831abae5cf4f5b552a2f2d6164782ba12f976`, is Relay v0.2.0 asset 496 (checksum 497).
Packaging commit `d866bbbaee1cd92d3c8f43c3d6a835e6d474e690`, branch `release/router-20261106-mcp-fix`,
[run 122319](https://git.chifor.me/cchifor/relay/actions/runs/122319) passed the exact non-root/read-only image's
production smoke and backup checks. Its [receipt](https://git.chifor.me/cchifor/relay/releases/download/v0.2.0/deployment-images-122319.json)
pins `registry.chifor.me/llm-router/router@sha256:5749d8a8ba1b6912efda3db939f3b82f9bf4416f54886dab0150b3b59e6f78a3`.
The Node runtime digest is unchanged. This cumulative release supersedes the #139-only deployment in #1615.

**Live verification and user-requested removal (2026-11-06).** Deployment PR #1616 reached
source `aec9198` on the pinned image above. Authenticated MCP initialized and listed 48 tools;
public health/readiness returned 200 and unauthenticated `/admin/mcp` returned 401.
The original acceptance Job stopped at `list_secrets`: two unused Anthropic/Claude-labelled keys
matched. It created no account or route and sent no discovery or inference. Failed session
`7a57f124-a8f5-49c3-84df-0f1ddc30b25f` remains available. Read-only inspection #1627 identified
the two saved references. The user then explicitly requested deleting both keys and adding a
fresh one through the router UI; the pending acceptance rerun #1628 was closed before merge
and was never deployed. Live Anthropic inference was therefore **not** verified.

Removal PR #1629 was approved by both reviewers and merged with all six CI checks green
(`b4b17350a5d87ad8604e58e1a73ed853acc140ca`). At **2026-11-06 09:49:50 UTC**, the live Job
`router-mcp-key-removal-20261106` completed the normal MCP proposal/approval flow for:

- `store:sec_ebc130865c32ef3c` (`claude subscription token`), proposal `p_c8017ed7-c`.
- `store:sec_18cd60c0c91260f3` (`anthropic`), proposal `p_c2c1f16a-2`.

Its durable session is `a371f994-4621-4c17-a52f-274491cc4b0b`. Safe logs contain two
`mcp.key_removed` events and final `mcp.key_removal_passed` after `list_secrets` confirmed both
references absent; Prometheus recorded Job success `1`. No provider discovery or inference ran.
Both exact labels and unused status were checked before either proposal, each approved diff
contained only the corresponding deletion, and no call was retried. Credential values never
entered the logs. The successful session and normal deletion audits remain in the router.

The removal script passed six guard/error tests and a real compiled MCP fixture verifying two
deletion audits, an unrelated key preserved, unchanged configuration revision and zero inference.
These fixtures verify the control flow; they do not establish live Anthropic connectivity.

All three temporary Jobs (acceptance, inspection, removal), their script ConfigMaps and sources,
their dedicated tests, and the two temporary NetworkPolicies are now removed from desired state.
The runtime image/configuration, unrelated/new saved keys, accounts/routes, backup and investigation
sessions remain intact. This prevents later image/script edits from recreating the deletion Job.
The steady-state `python3 scripts/check-router-rollout.py` checks the exact Ready image,
init-container composition, public health/readiness and unauthenticated management refusal.
The checker discovers canaries by globbing `kubernetes/apps/apps/llm-router/*-canary.yaml`;
removing `mcp-canary.yaml` selects the no-canary path automatically, without a checker change.

The owning Kustomization is `flux-system/apps`, declared with `prune: true` in
`kubernetes/apps/clusters/ai/apps.yaml`. With an operator's cluster read access, verify its
Ready status and applied revision include this cleanup merge, then check all temporary objects:

```sh
flux get kustomizations apps -n flux-system
set -o pipefail
kubectl -n llm-router get jobs,networkpolicies,configmaps -o json | python3 -c '
import json, sys
remaining = [i["kind"] + "/" + i["metadata"]["name"] for i in json.load(sys.stdin)["items"]
             if "router-mcp-" in i["metadata"]["name"]]
if remaining:
    sys.exit("Temporary MCP resources remain: " + ", ".join(remaining))
print("No temporary MCP Jobs, policies or ConfigMaps remain")'
python3 scripts/check-router-rollout.py
```

The resource check must exit zero with no matching objects. A failed Kubernetes read fails the
pipeline; it is not evidence of absence. The rollout checker independently verifies service health.
The removed scripts and their tests remain available in the #1629 merge commit for investigation;
do not restore or rerun them. Any further management action requires its own explicit scope.

**Backup and rollback.** No schema migration is introduced. Preserve the verified
`/data/backups/pre-provider-onboarding-20261105` generation (verified 14:48:14 UTC); no new backup init is needed.
If rolling back to the release observed before this work, restore image
`registry.chifor.me/llm-router/router@sha256:4a530b6c632044f16bc6537f1c5f9c6b70bd19ee1a4cc38d2419477d46cc5803`,
source annotation `922bafdf199a6a42be75baffd3bb93d70f8d8ffc` and release `router-0.1.0-20261105-provider-onboarding`
together, while keeping the already-removed temporary Jobs, ConfigMaps and policies absent.
Image rollback does not restore the database or the deleted saved credentials. Any separate
configuration undo needs its own review through the normal configuration proposal/history flow.

## Degeneracy guard release (2026-11-06)

Release `router-0.1.0-20261106-degeneracy-guard`: source `2e6615b2c7fc734da35a8dd587d21338bb6c6c97` (llm-router #142, #143),
archive `router-0.1.0-20261106-degeneracy-guard.tar.gz`, SHA-256
`605f9f6f46d1280976d748fbd8905ed0f680e984bb7e672e85b0ae9b68ec720c`, branch
`release/router-20261106-degeneracy-guard-image`, [Relay run 122576](https://git.chifor.me/cchifor/relay/actions/runs/122576),
image `registry.chifor.me/llm-router/router@sha256:4914ccb5c01c8fbe3293bb1739009f36e6d9a37099e25a144a8a0694708a124f`.
An anonymous pull of the index, both manifests and all 12 blobs verified their digests.

**Before the roll.** Backup `/data/backups/pre-degeneracy-guard-20261106`: integrity ok, 39,151 trajectories, SHA-256
`ee4307fb6d92b3c89874af5b6b34709b0528c893c67b5563502731d9d02ef9ff`, key 600. This release has no database schema change
(no migration between `aec9198` and `2e6615b`), so rolling the image back needs no restore. `validate-live` 6/9, the known
baseline. The first run was 5/9: Assistant images refused with `/data` under its 1 GiB free-space floor. Two old backups
(`pre-auth-20261026`, `pre-oidc-20261026`) were gzipped in place, each checked against its original's hash first.

**What it adds.** A stream-inspector extension point with the degeneracy guard as its first entry, and a refusal of a numeric
`replayReasoning.lastTurns` on a new or changed setting (a saved one is tolerated while unchanged). No account names the
guard, and no account has a numeric `lastTurns` (checked at revision 2251: cloud2 and cloud3 both hold `{ lastTurns: "all" }`; the
accepted forms are a boolean or `{ lastTurns: "all" }`), so nothing changes at the roll apart from the declared corrections: a non-streaming local reply with several tool
calls returns all of them, and a stale write of an invalid configuration answers 409 rather than 422.

**Turning the guard on (owner's decision, per account, with `PUT /admin/v1/config`).**
`streamInspectors: { "degeneracy-guard": true }` only journals (`stream.degenerate`, metric
`llm_router_stream_inspector_marks_total`). `{ "degeneracy-guard": { "reasoning": "enforce" } }` stops a loop: a unit of at
most 8 characters at 256 characters of reasoning (6 s of the captured one-character stream), or a unit up to 1/32 of
`reasoningChars` at that window. Under `enforce` the first 256 characters of forwarded reasoning are held back, so a loop
from the first token, or any other failure in that span, fails over to the route's next target and the client sees
nothing of it; this needs `maxAttempts` of at least 2 and a second target, which `qwen3.8-27b` has. A loop after the hold
reaches the client as `response.failed` `DEGENERATE_OUTPUT`, and the Codex CLI reconnects and resends the turn. A route with
one target or `maxAttempts: 1` gets that same retryable error for a loop inside the hold, so a second target is what makes
the retry invisible, not what makes the guard work.

**Rollback.** Remove `streamInspectors` from the accounts first: the older image drops an unknown key only at its next
validated write. Skipping this step can't stop the router starting: the older account schema is not strict, so the key is
ignored at load, never rejected. Then revert the image and both annotations together to:
- image `registry.chifor.me/llm-router/router@sha256:5749d8a8ba1b6912efda3db939f3b82f9bf4416f54886dab0150b3b59e6f78a3`;
- source `aec919824f112d5f2cf5f6830a8f896b921c7045`, release `router-0.1.0-20261106-mcp-fix`.

## Provider billing release (2026-11-06)

Release `router-0.1.0-20261106-provider-billing` ships source
`5f6151e9c2f672d5018c31eaa7f03156e45914a0` ([llm-router #144](https://git.chifor.me/cchifor/llm-router/pulls/144)).
Source PR #144 merged as `88254474e64aef1f66b4a1b454e03ebbfbe4049c`; the packaged commit
is its second parent and has the identical tree (normal merge, no squash/rebase rewrite).
It adds Anthropic provider-reported month/seven-day spending, a user-selected monthly tracking budget,
percentage consumed and remaining/over-budget amounts to Status. Administrators can configure, report
and disconnect billing through the Assistant or authenticated MCP; configuration still requires a proposal.

Provenance: archive `router-0.1.0-20261106-provider-billing.tar.gz`, SHA-256
`2b79fcfd5a3397acc7162f0ef0315b9a7c6b9a86b895d7775bc6a7f12a0b16fd`; packaging commit
`a7bf11c32c79c610f7b24a3f6b86e1158daf59a6`; [image CI 122647](https://git.chifor.me/cchifor/relay/actions/runs/122647)
and its [receipt](https://git.chifor.me/cchifor/relay/releases/download/v0.2.0/deployment-images-122647.json).
Image: `registry.chifor.me/llm-router/router@sha256:9e141215271a01522c664492e214a677a8880dcd5f7182b39ad85f2d24a51145`.
The Node runtime base is unchanged. No database migration or backup generation is introduced; preserve
the verified `pre-degeneracy-guard-20261106` backup described above.

Billing starts disconnected. Connect a separate Anthropic Admin API credential through the secure key
field and select the inference API key ID; inference credentials must already be saved in the encrypted
store. Anthropic's Analytics API reports costs after discounts and before credits, normally delayed by
hours. Prepaid balance remains in Anthropic Console. A tracking budget is a reporting target and never
stops requests. Rotating/re-encrypting the stored inference credential requires reconnecting billing.
This rollout does not add credentials, select a key ID, set a budget, change routes, or send inference.

Acceptance: run `python3 scripts/check-router-rollout.py` after Flux reconciliation. It verifies the
expected digest on one Ready pod, expected init composition, public health/readiness and refusal of
unauthenticated management. The source suite and desktop/mobile browser coverage pass; the packaged
runtime's MCP proposal/approval/report path is verified with a local Analytics schema fixture and
production dependencies. That fixture does not establish live Anthropic billing access. A real cost
read requires an administrator to connect their Admin API credential through Status → Connect billing.

Also verify the public HTML selects this release's JavaScript and CSS and that the bytes served through
the production edge match the tested bundles:

```sh
python3 - <<'PY'
import hashlib, json, urllib.request
base = 'https://router.chifor.me'
def fetch(path):
    request = urllib.request.Request(base + path, headers={'User-Agent': 'router-billing-acceptance/1.0 (dev-worker-3)'})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()
html = fetch('/').decode()
assets = {
    '/assets/index-BzuHOYpN.js': '4391796fe4b3ff27ea70e06778beaf9146f0d4029522a09f785b59bb7e5cbe4c',
    '/assets/index-CjNGhj14.css': '46fb99b752c03235044b7e28da6a6b75e9c12d756ae23abdb08dc1c79d2df186',
}
for path, expected in assets.items():
    assert path in html, f'Production HTML does not select {path}'
    assert hashlib.sha256(fetch(path)).hexdigest() == expected, f'Unexpected bundle: {path}'
print(json.dumps({'status': 'passed', 'publicBundles': list(assets)}))
PY
```

Rollback through a reviewed PR by restoring all three values together:

- Image `registry.chifor.me/llm-router/router@sha256:4914ccb5c01c8fbe3293bb1739009f36e6d9a37099e25a144a8a0694708a124f`.
- Source `2e6615b2c7fc734da35a8dd587d21338bb6c6c97`.
- Release `router-0.1.0-20261106-degeneracy-guard`.

The previous version ignores billing settings retained in SQLite; no database restore is needed.
Keep saved billing credentials until the reporting connection is deliberately disconnected on a version
that understands those references. Existing inference accounts and the degeneracy guard remain intact.

## Native response head release (2026-11-06)

Release `router-0.1.0-20261106-native-head`: source `02cb559df5eedbf379e2266da2f1a82608985103` (llm-router #145), archive `router-0.1.0-20261106-native-head.tar.gz`, SHA-256
`9de41d2a2cc0c7293c4aad7c5561df7ab3a6342fd62d90ca4ad9a7fd6fc4b4c2`, branch `release/router-20261106-native-head-image`,
[Relay run 122705](https://git.chifor.me/cchifor/relay/actions/runs/122705), image
`registry.chifor.me/llm-router/router@sha256:225bb804acc8cab0ebc65bdc6ec32186a432712c09434a50595f372e6f971ab0`.
An anonymous pull of the index, both manifests and all 12 blobs verified their digests.

**What it fixes.** The Codex-native path dropped every upstream response header, so the client never received its
sticky-routing token `x-codex-turn-state`. It now gets the headers Codex 0.166 reads, from a declared allowlist; a seat's
rate limits, credits and plan headers stay private. This fixes the dropped header. It is not claimed to close the router's
cache gap: echoing the token made no measurable difference in the validation lead's two-request probe, and the effect is
to be measured after the roll.

**What changes at the roll, on every Codex-native stream.** The response head waits for the upstream's answer, at most 30 s,
where it used to go out at selection, so `: ok` and keepalives come later. The lifecycle hold and failover are unchanged. The
token reaches the client sealed for the seat that issued it, under a key that lasts for the process
(`ROUTER_TURN_STATE_KEY` is unset). A request that lands on another seat, or echoes a token from before a restart, loses it,
journaled as `native:turn_state_stripped` in `request.parameters_adjusted`; `response.head_relayed` names what went out. No
account, route, credential, schema or configuration changes.

**Checked before the roll.**
- Replicas: `llm-router` runs one replica with the `Recreate` strategy, so the per-process seal key is shared by every
  request. A restart strips only the tokens of turns in flight across it, and the next response issues a new one.
- The 30 s head wait: the edge Caddy sets no response or read timeout (`edge.yaml`), and Cloudflare's limit is about
  100 s. Codex's `stream_idle_timeout` counts events and is 300 s. Each is above 30 s.
- Drain: a stream waiting for its head at drain is treated like any other stream in flight: `ROUTER_DRAIN_MS` is 20 s, so one
  still waiting then is cut and Codex resends it, as a long stream already is. The grace period is unchanged.

**How the effect is measured.** After the roll, with the gate's control arm: `node scripts/router-ab/gate.mjs --providers
codex-control --tasks code-edit --pairs 6`. Success is uncached tokens at most 1.2x the control. The result goes in this section.

**Rollback.** Revert the image and both annotations together to:
- image `registry.chifor.me/llm-router/router@sha256:9e141215271a01522c664492e214a677a8880dcd5f7182b39ad85f2d24a51145`;
- source `5f6151e9c2f672d5018c31eaa7f03156e45914a0`, release `router-0.1.0-20261106-provider-billing`.
A token sealed by the new image then reaches the upstream unopened for the rest of that turn, which ends it.

## Restore shared API-key usage cards (2026-11-06)

At the user's request, release `router-0.1.0-20261106-billing-rollback-r2` reverts
[llm-router #144](https://git.chifor.me/cchifor/llm-router/pulls/144) through
[source #146](https://git.chifor.me/cchifor/llm-router/pulls/146). API-key accounts use the same
Usage card as subscriptions: request history, daily tokens, seven-day totals and error rate.
The separate spending/budget panel, provider-billing plugin, HTTP routes and Assistant/MCP billing
tools are removed. The later #145 native response-head fixes, provider onboarding and management MCP
remain included. Deploy only after source #146 merges; the deployment PR has an enforced dependency.
Reviewer automation (`ansible/roles/pr_reviewer/files/reviewbot.py`, `maybe_merge`) uses
`Do: merge` with `head_commit_id`, preserving the packaged source SHA as a merge parent.
Confirm its ancestry and identical tree after source merge; rebuild if the actual merge rewrites it.

Provenance:
- Source `d1b537a2fb98a6266e08d8965fc0aa173c304328`; archive `router-0.1.0-20261106-billing-rollback-r2.tar.gz`.
- Archive SHA-256 `788df6b2a042917a407ad1188948e96abaac1f0f4e7843713e7600546e6fba0e`.
- Packaging `c4439e48dcfdeecb58861071f5d5f60dc62b805e`; [image CI 122782](https://git.chifor.me/cchifor/relay/actions/runs/122782)
  and [immutable receipt](https://git.chifor.me/cchifor/relay/releases/download/v0.2.0/deployment-images-122782.json).
- Image `registry.chifor.me/llm-router/router@sha256:aed7162dc14724f04e700449fd49f15e39013f1be6042409b4cf84acf9cf5f61`. Runtime base unchanged.

Validation: `pnpm verify` passes (2,290 tests, 14 local PostgreSQL skips; CI covers PostgreSQL).
All 24 browser checks outside the existing #80 quarantine pass; an ambiguous setup assertion was
scoped to the approval-card heading. Desktop/mobile fixture checks confirm matching API/subscription
card layout and height, both charts and totals, no billing polling and no horizontal overflow.
A clean production build and frozen production-dependency smoke pass. A compiled-runtime restart
with the removed plugin in persisted composition and billing KV settings also passes: the normal
composition loader drops the unknown entry, the dormant KV settings remain, billing HTTP is 404,
and billing MCP tools disappear while management and provider setup remain available.

No schema migration, database restore, credential deletion, inference or live configuration change is
part of this release. Existing billing-only saved credentials remain encrypted but are no longer
marked in use by billing. Preserve the existing verified backup; do not delete credentials as part of
this roll. Old billing proposals cannot execute because their tools no longer exist.

After merge, run `python3 scripts/check-router-rollout.py` to verify one Ready pod on the exact image,
public health/readiness and unauthenticated management refusal. Verify the public HTML selects these
bundles and their served SHA-256 matches the tested build:
- `/assets/index-CYzhH4BZ.css`: `dff42fb8e0c29d1f4846f51d71162b0c2045807acef64e39324b3fbe1e89f672`.
- `/assets/index-DJ6IalHH.js`: `3d0a05d111075cc4eeca5fdba918145fa3a68a50e4b99936a5dc0d134c2feeec`.

To undo this rollback through a reviewed GitOps PR, restore the preceding native-head image and both
annotations together:
- Image `registry.chifor.me/llm-router/router@sha256:225bb804acc8cab0ebc65bdc6ec32186a432712c09434a50595f372e6f971ab0`.
- Source `02cb559df5eedbf379e2266da2f1a82608985103`, release `router-0.1.0-20261106-native-head`.

The recovery archive is `router-0.1.0-20261106-native-head.tar.gz`, SHA-256
`9de41d2a2cc0c7293c4aad7c5561df7ab3a6342fd62d90ca4ad9a7fd6fc4b4c2`, from
[Relay run 122705](https://git.chifor.me/cchifor/relay/actions/runs/122705). Restore the
source/release annotations and the corresponding source/run/archive comments together with the image.

That image restores billing. Its catalog re-adds the removed plugin enabled; retained billing settings
can resume reporting if their credentials remain valid. No database restore is needed.

## Account failing every attempt

`LlmRouterAccountFailing` fires when a hosted account has failed at least 3 attempts in 30 minutes and completed none.
Cancelled requests and rate limits do not count, and neither do local servers. The Status page can still say `ready`:
a 404 is not retried, so a pool keeps sending the account its share.

**What to do.**
1. Read the failure: the Activity page, or the request's `attempt.failed` event in
   `GET /admin/v1/trajectories/<id>`, which carries the upstream `status`.
2. Prove it is one account. Each Anthropic account has its own route, `claude-api-1` to `claude-api-4`, for `anthropic`
   to `anthropic-4`. Send each one a tiny request.
3. Find the cause:
   - **A 404 within about 200 ms:** the account's base URL or model. Compare `baseUrl` with the sibling accounts in
     `GET /admin/v1/config`. `POST https://api.anthropic.com/messages` answers 404 even without a key, and
     `/v1/messages` answers 401.
   - **A 401:** the key. See "API-key provider onboarding release".
4. Fix the account, repeat step 2, then send enough requests through the pool to reach every account: three rounds of
   the pool's size is enough. Check the serving account of each in the journal.

**2026-11-06, `anthropic-2`.** `baseUrl` was `https://api.anthropic.com`, without `/v1`, so the adapter posted to
`/messages`.
- **Effect:** every request on that account failed, plain and streaming: 404 `anthropic upstream error (HTTP 404)`, or
  `upstream` on a stream. `pool-claude-api` failed one request in four (3 of 12, all on `anthropic-2`), because it has
  `maxAttempts: 1` and a 404 is not retried. A client that simply tried again usually landed on another account, so the
  fault looked like a bad request.
- **Fix:** config revision 2273 removed the override, the only change to the config. All four accounts then answered
  plain and streaming requests, and the pool served 12 of 12, 3 per account.
- **So it does not return:** `llm-router#149` resolves a hosted provider's bare host to its API root, however the value
  reached the configuration. This alert covers every other cause.

## Key editing and provider address release (2026-11-06)

Release `router-0.1.0-20261106-key-edit`: source `d5217887867f84ad4ab5d6b88ba4cb0f0edf7982`, archive
`router-0.1.0-20261106-key-edit.tar.gz`, SHA-256 `f9cae4614d6bffed3b3a72e5a8841aaa33a1542a538e1001f6115acbd8ea71a3`, branch
`release/router-20261106-key-edit` in both `cchifor/llm-router` and `cchifor/relay`,
[Relay run 122989](https://git.chifor.me/cchifor/relay/actions/runs/122989), packaging commit
`f53f6a21908a69f2be8760ee834ca8de1604dd22`, image
`registry.chifor.me/llm-router/router@sha256:3715a86c3b110fd66f1071deb83028cbceadb48fbe4aaad8d37e5362f5fde5d9`.
An anonymous pull of the index, both manifests and all 12 blobs verified their digests.

**A narrow release, on purpose.** The source is the live commit `d1b537a2` plus the commits of
[llm-router #149](https://git.chifor.me/cchifor/llm-router/pulls/149),
[#150](https://git.chifor.me/cchifor/llm-router/pulls/150) and the test-only
[#152](https://git.chifor.me/cchifor/llm-router/pulls/152), cherry-picked, so it is not a commit of `main`. `main` also holds
the native wires (#148, #151), which are not released here and ship under their own release and gate. Every touched file
is identical to `main` except `README.md`, which there also documents the wires. The next release from `main` includes
all of this.

**What it adds.**
- **A key's routes from inside the router.** The Assistant's `update_api_key` takes the routes to add and remove, and shows
  a card you apply, even with "apply automatically" on. The console's API keys page has Edit routes. Both make the same
  in-place change as `PATCH /admin/v1/keys/:id`.
- **A bare provider host cannot break an account again.** Entering `https://api.anthropic.com` for a hosted provider is
  refused with `INVALID_BASE_URL`, naming the address to use. A value already stored still reaches the API.

No account, route, credential, schema or contract changes. The Assistant's system prompt gains the tool.

**Before the roll.** `validate-live` 6/9 at 19:28Z, the known baseline (`codex text`, `codex stream`, `codex tool call`: a
bare `model: 'codex'`). No storage, migration or contract file changed between `d1b537a2` and `d5217887`, so rolling the
image back needs no restore, and no new backup was taken. `/data` had 1.8 GB free. Verified on the release tree: Node 24,
2,327 tests passed and 14 skipped, `tsc --noEmit` clean, `check:architecture` only the known
`packages/modules/inference/index.ts` line. The production smoke passed in the pinned Node 26.10.0 image.

**Rollback.** Revert the image and both annotations together to:
- image `registry.chifor.me/llm-router/router@sha256:aed7162dc14724f04e700449fd49f15e39013f1be6042409b4cf84acf9cf5f61`;
- source `d1b537a2fb98a6266e08d8965fc0aa173c304328`, release `router-0.1.0-20261106-billing-rollback-r2`.

The old image has no `update_api_key`, and a card already shown then fails. Keys changed through it keep their routes.

**Rolled.** 2026-11-06 19:45:35Z ([ailab #1649](https://git.chifor.me/cchifor/ailab/pulls/1649)), about 20 s without a ready
pod.

**Checked after the roll, on the new image.**
- `validate-live` 6/9, the same three known failures as before the roll.
- Each `anthropic` account answered plain, streaming and repeated requests, and `pool-claude-api` served 12 of 12, 3 per
  account.
- Through the live Assistant, on the unused key `key_135428e61ec8`: a route added and removed, each a card and then Apply,
  with its token, expiry and default route kept. The request that failed before this release, on `key_056782fff988`, now
  gives a card. It was rejected, and the key did not change.
- `PUT /admin/v1/config` with `https://api.anthropic.com` on `anthropic-2` answered 422 `INVALID_BASE_URL` and wrote nothing.

**Release gate.** `codex`, `codex-control` and both qwen backends. Both reports are in a comment on
[ailab #1653](https://git.chifor.me/cchifor/ailab/pulls/1653).

| Provider | Layer (a) | Task | Verdict |
|---|---|---|---|
| `codex` | PASS | `code-edit`, 6 pairs | PASS |
| `codex` | | `secret-continuity`, 3 pairs | PASS |
| `codex-control` | PASS | `code-edit`, 6 pairs | PASS |
| `qwen-cloud3` | PASS | `code-edit`, 3 pairs | PASS |
| `qwen` (cloud2) | PASS in the first run; FAIL in the rerun, hosts off | `code-edit`, 3 pairs, then 6: neither finished | **Not decided** |
| `claude` | not run | not run | **Not run** |

**Closed 2026-11-07, on the same image, `3715a86c`,** with every host up, at 6 pairs. `claude` ran on `claude-4`, Sonnet, by
`RAB_CLAUDE_ACCOUNT=claude-4` (the gate's default is `claude-2`):

| Provider | Layer (a) | Task | Direct | Router | Verdict |
|---|---|---|---|---|---|
| `qwen` (cloud2) | PASS | `code-edit` | 6/6, 14.0 s | 6/6, 12.7 s | PASS |
| `claude` | PASS | `math` | 6/6, 2.5 s | 6/6, 2.8 s | PASS |
| `claude` | | `tool-choice` | 6/6, 2.5 s | 6/6, 2.9 s | PASS |
| `claude` | | `stock-agentic` | 6/6, 22.9 s | 6/6, 30.6 s | PASS (known deviation) |
| `claude` | | `recall` | 6/6, 3.95 s | 6/6, 5.0 s | **FAIL**, wall time 1.27x, limit 1.25x |

The overall report reads FAIL on that one line. Quality is unchanged, 24 of 24 in both arms. `recall`'s extra second is the
cost `stock-agentic` already records as known, one Claude Code start per model call, and it is not new in this release. It
is not registered as known, because that would loosen the gate, and that decision is the owner's.

The first run that morning, at 3 pairs, is void: dev-worker-1's access token had expired, so every direct run failed with
a 401 in 2.5 s, and the gate still printed PASS for `recall`. ailab #1659 makes that case INVALID.

- **`code-edit` at 3 pairs was RERUN for both Codex providers** (uncached tokens: `codex` 1.28x, `codex-control` 1.22x; wall
  time about 1.3x on each), and passed at 6 pairs, as Section 9.6 decides.
- **`qwen` (cloud2) was not decided that night.** The cloud hosts power off at night, and all of them went offline at 20:02Z. The first
  run reached this provider around then, and its direct arm failed too (16 retries, 360 s). The 6-pair rerun then failed
  Layer (a) with `No route to host` on the direct arm, so the overall report says FAIL. That is the power-off, not the
  router: nothing reached a backend. It ran the next morning, in the table above.
- **`claude` was not run that night.** `claude`, `claude-2` and `claude-3` were at 100 % of their weekly window, and the gate's Claude
  arm uses `claude-2`.

This release does not change how requests are forwarded, and the closing run bore that out: quality was the same in both
arms on every row. The one FAIL is `recall`'s wall time, a cost that predates this release.

**After the guard went to `enforce` and the card move, 2026-11-07 13:39Z, same image, 6 pairs:** `codex` `code-edit` and
`secret-continuity`, and `qwen` `code-edit` (both backends on the route, re-pinned to their new cards), all PASS, 6/6 in
both arms. qwen's greedy output via the router matched the direct output byte for byte.

## cloud1 as the third qwen3.8-27b backend (in service since 2026-11-07)

cloud1 (LXC 5102, `192.168.0.27:8080`) runs `qwen3.8-27b` as its default model, behind llama-swap. Qwen-Image loads there
on demand and evicts qwen (cloudlab runbook §16). The design is cloudlab `plans/2026-11-05-cloud1-flex-host-plan.md` §6
and D6: cloud1 joins route `default/qwen3.8-27b` only through an **availability probe**, so that no qwen work reaches it
while the image model is pending or resident.

**How the router keeps cloud1 out while the image is in use.** The account opts in with
`availability: {probe: "llama-swap", intervalMs: 3000, maxAgeMs: 9000, settings: {models: {"qwen3.8-27b": "qwen3.8-27b"}}}`.
- Every 3 s the router reads llama-swap's `/running` and the first in-flight snapshot of `/api/events`. Neither read can
  load a model.
- An image request queued or running gives `swap_pending`; the image resident, or an empty box, gives
  `model_not_resident`; loading gives `model_loading`.
- Each of these excludes cloud1, and a conversation bound to it moves to cloud2 or cloud3.
- A failed or stale check also excludes cloud1 (`availability_unknown`): the probe fails closed. cloud1 is back after two
  good checks in a row.
- `GET /admin/v1/availability`, the Assistant's `server_availability` and `llm_router_availability` show the state.
- Offline, in docker, with the real cloud1 llama-swap build: cloud1 was excluded 3.0 s after an image request reached
  llama-swap, and was back 6.1 s after qwen reloaded (llm-router #155).

**The pieces.**
- The probe: llm-router #153, #154 and #155, all default-off, in release `router-0.1.0-20261107-availability` (§ Availability
  release, below).
- The account: `lan-192.168.0.27-8080`, a copy of cloud2's account (the same vLLM build and checkpoint). It has
  concurrency 4, cloud2's queue, the degeneracy guard `{reasoning: "enforce"}`, `replayReasoning {lastTurns: "all"}` and
  `forwardReasoning`; its models are `qwen3.8-27b` only; and it has the probe above. It joins as a deployment that starts
  **disabled**.
- The config change: a script run in the router pod. `STEP=add` adds the account and the deployment, `enable`, `disable`
  and `remove` follow; `DRY=1` validates with the release's own `validateConfig` and the probe's own settings schema, and
  sends nothing. It refuses to run on an image without the probe, because an older account schema drops `availability`
  silently. `enable` also raises `maxAttempts` to 3, so a race `503 model_start_failed` is retried on the other two
  backends, and refuses while cloud1 is not eligible.
- The gate: provider `qwen-cloud1` (`scripts/router-ab`). It was opt-in until cloud1 passed its gate; since 2026-11-08
  the full gate (no `--providers`) runs it with `qwen` and `qwen-cloud3`. With cloud1 off the route (`STEP=disable`), it is
  refused at setup, in seconds, like any qwen provider whose backend is not an enabled deployment of the route. The run
  goes on: the report marks `qwen-cloud1` INVALID, the other providers are judged as usual, and the overall verdict is
  not PASS. So while cloud1 is off the route, name the rest of the full gate:
  `--providers claude,codex,codex-control,qwen,qwen-cloud3`.
- The alerts: `LlmRouterAvailabilityUnknown` (no verdict for 5 min) and `LlmRouterModelNotResident` (20 min). Both are
  silent at night, when every cloud host is off.

**Order** (each router roll and each route change waits for the owner's go):
1. Roll the release. Then run the gate with cloud1 not on the route: `--providers qwen,qwen-cloud3,codex --pairs 6`, plus
   `claude` if a seat has headroom.
2. `STEP=add`: `DRY=1 PROBE=1` first (one real probe check), then apply. Read `GET /admin/v1/availability` until cloud1
   shows `available`, eligible.
3. Watch the probe before cloud1 carries any routed traffic. Send one image request through route
   `qwen-image-2.1-fast-cloud`. Expect `swap_pending` within about 5 s, then `model_not_resident`, then `available` again
   after the 600 s TTL and keep-warm's reload.
4. `STEP=enable`, then gate cloud1: `--providers qwen-cloud1,qwen,qwen-cloud3 --pairs 6`. Never run this while an image is
   in use on cloud1: its direct arm would get `503 model_start_failed`.
5. Steering, the plan's T5: three agents on the route and one image request to cloud1. Within about 5 s no new
   `qwen3.8-27b` attempt starts on `lan-192.168.0.27-8080` (journal by account), and cloud1's conversations are `moved`.
   The image is served once cloud1 has drained, and qwen does not reload before the TTL.
6. T6: six concurrent agents across the three backends. Then, with cloud1 excluded and cloud2 and cloud3 full, a new
   request is a retryable 429.

**Rollback.** `STEP=disable` takes cloud1 out at once, and its conversations move. `STEP=remove` deletes the account and
the deployment.

**Costs.**
- Each probe read is logged by llama-swap (two lines every 3 s in cloud1's journal).
- Each check reads about 230 KB, because llama-swap replays its log histories before the snapshot.
- Names that bypass routes (`local/qwen3.8-27b`, the Assistant's direct model choice) can reach the enabled account even
  while its deployment is off. They do so only while the probe says `available`.

**Applied, 2026-11-07.**
- Steps 1-2: the release rolled at 16:34Z and `validate-live` gave 6/9, the baseline. The gate with cloud1 not on the route
  passed: `codex` `code-edit` and `secret-continuity`, `qwen` and `qwen-cloud3` `code-edit`, 6 pairs each, Layer (a) on all
  three. `STEP=add` took config revision 2284.
- Step 3, the probe watch:
  - qwen's natural reload: `model_loading` at 16:46:16Z, `available` at 16:47:55Z, eligible at 16:47:58Z (the second good
    check).
  - One image request: cloud1 was excluded within about 1 s (`model_unloading` at 16:48:19Z, then `model_not_resident`).
    The image was served. qwen reloaded, and cloud1 was eligible again at 16:51:50Z.
- Step 4: `STEP=enable` took revision 2285 at 16:56:40Z (`maxAttempts` 3). The first cloud1 gate was INVALID, because the
  kit's arm script had no `flex` target (ailab #1665). The rerun at 16:58Z passed: `code-edit` 6/6 in both arms; Layer
  (a) with identical model input tokens (6948), and greedy output on cloud1 matching direct; wall time median 12.0 s in
  both arms.
- Load through the route, 17:11-17:19Z, from dev-worker-1's own key: 12 concurrent decode-sized requests ran 4/4/4 across
  the three backends, with nothing queued. That gave 771 output tok/s, against 791 tok/s for the same requests sent
  direct, 4 per backend. 12 concurrent agent-sized prompts (about 34k tokens, distinct) ran 3 per backend with 3 queued.
  There were 0 errors in 273 requests.
- Not run yet: step 5 (T5 steering), and step 6's retryable-429 check with cloud1 excluded.
- Overnight: when the cloud hosts power off at 20:00Z, the probe reads `probe_failed` and cloud1 is `unknown`, so it is
  excluded. After the morning boot: `model_loading` at 06:01Z, `available` at 06:03Z.

## Availability release (2026-11-07)

The next prepared release has a separate [worker-budget rollout and recovery
runbook](llm-router-worker-budgets-rollout.md). Its KV accounting changes require
a pre-start backup and stricter downgrade fencing; the historical availability
release's no-restore guidance below does not apply to active worker budgets.

Release `router-0.1.0-20261107-availability`: source `92c7c28a744e33963882a2dfea4b6fdc99d58a8c` (llm-router `main`),
archive `router-0.1.0-20261107-availability.tar.gz`, SHA-256
`88fa5726536f6af974ea51d2572d3e7d389d4cdace162407a4b84f239b153bdd`, Relay branch `release/router-20261107-availability`,
[Relay run 123636](https://git.chifor.me/cchifor/relay/actions/runs/123636), packaging commit
`391cb5104f0031bcc94b8f90fd9f89bf1b07c2ff`, image
`registry.chifor.me/llm-router/router@sha256:55ee00f0521046baffa0b0e8809e2b42526710abd2f05b4b0e1a23777cd7dc5c`.
An anonymous pull of the index, both manifests and all 12 blobs verified their digests.

**What it adds to the live release** (`d5217887`). The live release's #149, #150 and #152 are on `main` too.
- **Availability probes** ([#153](https://git.chifor.me/cchifor/llm-router/pulls/153),
  [#154](https://git.chifor.me/cchifor/llm-router/pulls/154), [#155](https://git.chifor.me/cchifor/llm-router/pulls/155)).
  An account opts in with `availability`. No account does, so no target is excluded. One answer changes for every route:
  a route with a target offline and the rest full now answers a retryable 429 (`CAPACITY_UNAVAILABLE`, Retry-After)
  instead of a non-retryable one. A route with no target offline answers as before.
- **Native wires** ([#148](https://git.chifor.me/cchifor/llm-router/pulls/148),
  [#151](https://git.chifor.me/cchifor/llm-router/pulls/151)). Default-off: no route sets `nativeWires`, so no request
  takes a native wire.
- New plugins, enabled on upgrade and inert until configured: `availability-probes`, `availability`,
  `availability-llama-swap`, `wires`.
- Docs only: #147, a plan, on hold.
- The env change in the same roll: the discovery-network `servers` list gains `http://192.168.0.27:8080` (cloud1). That list
  only names hosts a full scan always checks; nothing becomes an account from it.

No storage, migration or KV file changed between `d5217887` and `92c7c28a`, and none of the four new plugins writes to the
store, so a rollback needs no restore. The one file on the data volume the upgrade changes is `plugins.yml`, which gains the
new plugins' entries; the old image drops them (rehearsed below). By the recipe, no backup is taken in this case; one is
cheap if wanted.

**Verified on the release tree.**
- On Node 24: `pnpm verify` passed (typecheck, 2,504 tests with 14 skipped, build). `check:architecture` reports only the
  known `packages/modules/inference/index.ts` line.
- The production smoke passed in the pinned Node 26.10.0 image.
- The archive has the live archive's layout: the same top-level entries, owner 1000:1000, and 18,194 entries against
  18,140.
- **A rollback, rehearsed** in the pinned runtime with both archives on one data directory:
  1. This release added an account with `availability` and its deployment, enabled, and wrote the four new plugins into
     `plugins.yml`.
  2. The live release (`d5217887`) then started on that directory: `/ready` 200, 47 plugins, none failed. It dropped the
     four entries from `plugins.yml`.
  3. It kept the account, the enabled deployment and the stored `availability` key. It never reads that key (no code in
     `d5217887` does), and a config write there would strip it.
  4. Rolling forward again found `availability` intact.

**Rollback.** Revert these together: the image and the three-line comment above it, both annotations, and the `servers`
line. Revert them to:
- image `registry.chifor.me/llm-router/router@sha256:3715a86c3b110fd66f1071deb83028cbceadb48fbe4aaad8d37e5362f5fde5d9`;
- source `d5217887867f84ad4ab5d6b88ba4cb0f0edf7982`, release `router-0.1.0-20261106-key-edit`.

The old image does not know `availability`. It neither refuses nor enforces the key: it keeps a stored one and ignores it,
and strips it on a config write. So before rolling back with cloud1 on the route, remove cloud1 (`STEP=disable`, then
`STEP=remove`). Otherwise cloud1 stays on the route with no probe, and the image model can then evict qwen under live
traffic.

**At the roll.** One replica with `Recreate`: the router restarts, and streams in flight are cut, as at every release.

**After the roll,** in order (§ cloud1 as the third qwen3.8-27b backend):
1. `validate-live`: 6/9 is the known baseline.
2. The router-ab gate with cloud1 not on the route: `--providers qwen,qwen-cloud3,codex --pairs 6`, plus `claude` if a
   seat has headroom.
3. The cloud1 steps of that section.

## Model-scoped cooldowns release (2026-11-12, llm-router #179)

Release `router-0.1.0-20261112-model-cooldown`: source `3c0d78a279cb3994be7e1d86b9f2411ea3ca4e97` (llm-router branch
`release/router-20261112-model-cooldown`: the live `737d447b` plus [#179](https://git.chifor.me/cchifor/llm-router/pulls/179)
cherry-picked; `main` carries unreleased provenance work), archive `router-0.1.0-20261112-model-cooldown.tar.gz`, SHA-256
`1eb78102b44f989a051ebf1d861742480185869498e7ab502df0f3f549c53de9`, Relay branch `release/router-20261112-model-cooldown`,
[Relay run 129389](https://git.chifor.me/cchifor/relay/actions/runs/129389), packaging commit
`895286dc63b6e0bcfae8a1c179209197bd76c00e`, image `registry.chifor.me/llm-router/router@sha256:05b2d8401e3369ed254baa8572c8099ff8e9249f145cfba22c3985e18290e414`.
An anonymous pull of the index, both manifests and all 12 blobs verified their digests.

**Why.** On 2026-11-12 Fable was spent on `claude` and `claude-2`, the two Claude accounts with weekly room left. Opus
kept serving on both. Each Fable 429 still cooled both accounts down for 60 s (`account_cooldown`), so reviewer-claude's
immediate Opus fallback was refused with `CAPACITY_UNAVAILABLE`, and so were other keys' Opus requests that landed in
that minute. reviewer-claude managed about four reviews an hour. Claude Code itself names the refused limit in its
`rate_limit_event` and calls `seven_day_opus`, `seven_day_sonnet` and `seven_day_overage_included` (the Fable limit)
model limits; the router treated every 429 as account-wide.

**What it adds.**
- With `ROUTER_CLAUDE_MODEL_SCOPED_LIMITS=1` (set in `router.yaml` by this roll), a Claude 429 is model-scoped when the
  last `rate_limit_event` before the result refused one of those three types and none refused the account. Such a 429
  pauses only that model on the account's pool for 60 s (routing reason `model_cooldown`). The account's other models keep
  serving.
- The account itself records nothing: no `cooldownUntil` and no `account.health_changed`. The pause is in memory and a
  restart forgets it.
- `attempt.failed` in the journal carries `limitScope: "model"` and `pausedUntil`.
- Any other 429, including one with no limit report, cools the account down as before. With the variable unset, the
  image behaves exactly like the live release.

**No storage change.** No schema, migration, KV or plugin-settings change between `737d447b` and `3c0d78a2`, so no backup
is taken and a rollback needs no restore. The switch is a process variable, never saved: the old image ignores it.

**Verified on the release tree.**
- Docker, Node 24: `tsc --noEmit` clean, 2,637 tests passed (14 skipped). On the PR head (`main` + #179), 3,104 passed.
- The production smoke passed in the pinned Node 26.10.0 runtime.
- The archive has the live archive's layout: the same top-level entries, owner 1000:1000, and 18,214 entries against
  18,214.
- `validate-live` before the roll: 6/9, the known three Codex checks failing (baseline).

**Rollback.** Revert the image, the three-line comment above it, both annotations and the
`ROUTER_CLAUDE_MODEL_SCOPED_LIMITS` entry together, to image
`registry.chifor.me/llm-router/router@sha256:61100143a90c66219d1e2acb1d7b6cd484dfea3c9622a779c92c8229599b1bb7`,
source `737d447bb5238fbe6ede0383e135641b7cda7cb6`, release `router-0.1.0-20261109-workers-quota`. To turn the behaviour
off without a rollback, remove the variable (or set it to `0`): the router restarts on the old behaviour.

**At the roll.** One replica with `Recreate`: the router restarts, and streams in flight are cut, as at every release.

**After the roll.**
1. `validate-live`: 6/9 is the known baseline.
2. The next Fable refusal on a seat (reviewer-claude asks Fable first): its trajectory has `attempt.failed` with
   `limitScope: "model"`, and the following Opus request is served on the same account. On reviewer-1,
   `journalctl -u reviewbot` shows `reviewed …` right after `primary model failed (… fable)`, with no `deferred` line.

### Results of the model-scoped cooldowns release (2026-11-12)

- ailab #1727 merged at 12:08:05Z. Flux applied `507164ac` after a source nudge, and the new pod started at 12:09:34Z:
  image `sha256:05b2d840…`, both annotations, `ROUTER_CLAUDE_MODEL_SCOPED_LIMITS=1` in the container, 0 restarts.
- `validate-live`: 6/9, the same three Codex checks failing as before the roll (`codex text`, `codex stream`,
  `codex tool call`); Claude streaming and the image checks passed.
- The first Fable refusal, at 12:10:06Z (reviewer-claude, both attempts, `claude` then `claude-2`): `attempt.failed` with
  `RATE_LIMITED`, `limitScope: "model"` and `pausedUntil` 60 s later. On real traffic, this confirms that Claude Code
  reports the Fable refusal as a model limit (`seven_day_overage_included`).
- The Opus fallback at 12:10:11Z found `claude` and `claude-2` eligible and was served on `claude-2`. Before the roll this
  request got `CAPACITY_UNAVAILABLE` with `account_cooldown` on both accounts.
- reviewer-1: no `deferred: subscription rate-limited` line since the roll. It completed 13 reviews between 12:09 and
  12:24Z, where it had managed about four an hour since 04:00Z.
- Fable stays spent on `claude` and `claude-2` until their weekly resets, so reviewer-claude reviews on Opus until then.

## `max_completion_tokens` release (2026-11-14, llm-router #188)

Release `router-0.1.0-20261114-max-completion-tokens`: source `a17f60dbd19a10f1de7b0d259a60126acf227e27` (llm-router
branch `release/router-20261114-max-completion-tokens`: the live `3c0d78a2` plus
[#188](https://git.chifor.me/cchifor/llm-router/pulls/188) cherry-picked; `main` still carries unreleased provenance
work), archive `router-0.1.0-20261114-max-completion-tokens.tar.gz`, SHA-256
`01ffa2ad239448dd9da8ca15d8001c5cd15d26c88d4118b06d0a2f55d735e5d6`, Relay branch
`release/router-20261114-max-completion-tokens`, [Relay run 132166](https://git.chifor.me/cchifor/relay/actions/runs/132166),
packaging commit `30bcab8372cb7dab06d5170616e21927eba6767c`, image
`registry.chifor.me/llm-router/router@sha256:0064706f905dc35f3d63f775d04b62f22d904ec16f34e74021f7f139c9566f05`.
An anonymous pull of the index, both manifests and all 12 blobs verified their digests, and the image's
`org.opencontainers.image.revision` label is the source commit.

**Why.** On 2026-11-14 the first Relay provider-qualification run (relay#277, comment 121330) stopped at its first call.
A 163-byte chat request with `max_completion_tokens: 16` through route `codex-api-1` (`gpt-6-luna` on an `openai` API-key
account) got `400 openai upstream error (HTTP 400, unsupported_parameter)`. The Chat Completions adapter sent every
output limit upstream as `max_tokens`. OpenAI has deprecated that parameter in favor of `max_completion_tokens`, and its
current models refuse it. A worker budget requires an output limit on every attempt, so every budgeted request to an
OpenAI API account failed.

**What it changes.**
- Accounts of provider `openai` get the output limit as `max_completion_tokens`, whichever name the client used:
  `max_tokens`, `max_completion_tokens`, Responses `max_output_tokens`, or a Codex request adapted to chat.
- DeepSeek and local servers (cloud1-3, llama-swap) keep `max_tokens`, exactly as before.
- The worker budget reserves and charges the same limit the upstream receives. Usage accounting is unchanged.
- Nothing else changes. Against the live archive, only `dist/packages/adapters/providers/chatcompletions.*` differs,
  apart from `SOURCE_COMMIT`, pnpm's own bookkeeping files and the `.bin` shims that name the staging directory. The
  web bundle and every dependency file are byte-identical.

**No storage change.** No schema, migration, KV, plugin-settings or configuration change between `3c0d78a2` and
`a17f60db`, so no backup is taken and a rollback needs no restore. `ROUTER_CLAUDE_MODEL_SCOPED_LIMITS=1` stays: the
release still contains #179.

**Verified on the release tree.**
- Node 24.22.0: `tsc --noEmit` clean, 2,649 tests passed (14 skipped): the 2,637 of the live release plus the 12 new
  ones. On the PR head (`main` + #188), 3,183 passed. PR and `main` CI passed.
- The archive was built from `git archive a17f60db` in the pinned Node 26.10.0 runtime. The production smoke passed
  there with no network, uid 1000, a read-only root and all capabilities dropped. The publisher's smoke and backup
  checks passed again in run 132166.
- The archive has the live archive's 18,214 entries, the same paths, and owner 1000:1000. The live archive stored 2,644
  duplicate dependency files as hard links. This one stores them as regular files, so it is 31.8 MB against 29.0 MB.
- The image's seven runtime layers are the live image's. Only the `WORKDIR` and application layers differ.

**Rollback.** Revert the image, the three-line comment above it and both annotations together, to image
`registry.chifor.me/llm-router/router@sha256:05b2d8401e3369ed254baa8572c8099ff8e9249f145cfba22c3985e18290e414`,
source `3c0d78a279cb3994be7e1d86b9f2411ea3ca4e97`, release `router-0.1.0-20261112-model-cooldown`.

**At the roll.** One replica with `Recreate`: the router restarts, and streams in flight are cut, as at every release.

**After the roll.**
1. `validate-live`: 6/9 is the known baseline.
2. Relay qualification resumes as run 2 (relay#277). Its first call, chat with `max_completion_tokens: 16` through
   `codex-api-1`, returns 200 instead of `unsupported_parameter`.
3. A request with an output limit to a local route (cloud3) still succeeds: llama.cpp still gets `max_tokens`.

## Adapted-Codex release (2026-11-14, llm-router #189 and #190)

Release `router-0.1.0-20261114-adapted-codex`: source `5a5181b78350a6f740cc65fb7412e1c009732a32` (llm-router branch
`release/router-20261114-adapted-codex`: the live `a17f60db` plus [#189](https://git.chifor.me/cchifor/llm-router/pulls/189)
and [#190](https://git.chifor.me/cchifor/llm-router/pulls/190) cherry-picked; `main` still carries unreleased provenance
work), archive `router-0.1.0-20261114-adapted-codex.tar.gz`, SHA-256
`3b5ffcee4bbdf66687809d66d2134abae12aa1e7c0b75c5e3de5f75f9523afeb`, Relay branch
`release/router-20261114-adapted-codex`, [Relay run 132490](https://git.chifor.me/cchifor/relay/actions/runs/132490),
packaging commit `21d38924c3fa2c08d53d8f6391906d7e086c8906`, image
`registry.chifor.me/llm-router/router@sha256:54735b64a017d46c2828d1d421acf7696e036e0259eefae827785fcb8db0eb0b`.
An anonymous pull of the index, both manifests and all 12 blobs verified their digests, and the image's
`org.opencontainers.image.revision` label is the source commit.

**Why.** Relay's budgeted researcher runs the Codex CLI on an API-key route where the router adapts Codex's Responses
request to chat (relay#277, comments 121330 and 121932). It needs three things the live release lacks:
- Relay's holder admits `codex-responses` only on a route that `/v1/routes` says is adapted.
- Codex sends its MCP tools as one `mcp__relay` namespace, which the adapter dropped, so the researcher had no Relay tools.
- Responses usage reported `cached_tokens: 0` when the provider reported nothing, so a client-visible 0 proved nothing.

**What it changes.**
- #189: `GET /v1/routes` lists `adaptedResponses: { "protocol": "codex-responses" }` on a route whose own configuration
  never passes the Codex protocol through (`native` set without `codex-responses`, in practice `native: []`; no
  `nativeWires`; `translate` not `never`). A pointer is listed with what its route does. The marker comes from route
  configuration only, grants no access, and changes neither routing nor authorization. The roll changes no route
  configuration: a route gains the marker only once an administrator sets `native: []` on it.
- #190: on an adapted route, the function tools of an MCP namespace (`mcp__<server>`) join the request's tools under
  their own names, and the namespace's description is appended to the instructions once. For a Codex caller, every
  `function_call` the router returns names that namespace again, which Codex requires before it runs the call. A name
  defined twice is refused (400 `INVALID_REQUEST`). Built-in namespaces are still dropped.
- #190: cached input tokens are reported only when the provider reports them. That means Chat
  `prompt_tokens_details.cached_tokens`, and Responses `input_tokens_details.cached_tokens`. For a Codex caller, an
  unreported count leaves `input_tokens_details` out. The router's internal usage, which budgets and billing use, is
  unchanged.
- Nothing else changes. Against the live archive, only `dist/packages/modules/protocol/index.*` and
  `dist/packages/plugins/api-openai/index.*` differ, apart from `SOURCE_COMMIT`, pnpm's own bookkeeping files and the
  `.bin` shims that name the staging directory. The web bundle and every dependency file are byte-identical.

**No storage change.** No schema, migration, KV, plugin-settings or configuration change between `a17f60db` and
`5a5181b7`, so no backup is taken and a rollback needs no restore. `ROUTER_CLAUDE_MODEL_SCOPED_LIMITS=1` stays.

**Verified on the release tree.**
- The changed lines are exactly those of the merged #189 (`09a16602`) and #190 (`46f2130e`).
- Node 24.22.0: `tsc --noEmit` clean, 2,654 tests passed (14 skipped). `main` CI passed for both merges.
- The archive was built from `git archive 5a5181b7` in the pinned Node 26.10.0 runtime. The production smoke passed
  there with no network, uid 1000, a read-only root and all capabilities dropped. The publisher's smoke and backup
  checks passed again in run 132490.
- The archive has the live archive's 18,214 entries, the same paths, modes and owner 1000:1000 (31.8 MB).
- The image's seven runtime layers are the live image's. Only the `WORKDIR` and application layers differ.

**Rollback.** Revert the image, the three-line comment above it and both annotations together, to image
`registry.chifor.me/llm-router/router@sha256:0064706f905dc35f3d63f775d04b62f22d904ec16f34e74021f7f139c9566f05`,
source `a17f60dbd19a10f1de7b0d259a60126acf227e27`, release `router-0.1.0-20261114-max-completion-tokens`.

**At the roll.** One replica with `Recreate`: the router restarts, and streams in flight are cut, as at every release.

**Before the roll.** Take the `validate-live` baseline, and save `GET /v1/routes` as the administrator for comparison.

**After the roll.** This roll changes no route, so the checks are about what stays the same.
1. `validate-live`: 6/9, the known baseline.
2. `GET /v1/routes` matches the pre-roll copy, and no route lists `adaptedResponses`. The only exception would be a
   route whose saved configuration already sets `native` without `codex-responses`. If one shows the marker, check
   that route's configuration rather than assuming the roll changed it.
3. Usage shape for Codex on chat routes. This affects every Codex caller on a chat-backed route, not only Relay's
   researcher. If the provider does not report `prompt_tokens_details.cached_tokens`, Responses usage now leaves out
   `input_tokens_details` (before the roll it carried `cached_tokens: 0`). A provider that reports the count still
   gets it. #190 checked the pinned Codex 0.159.1 binary: it reads a missing object as 0, and only an empty
   `input_tokens_details: {}`, which the router never sends, fails to parse. Check one Codex turn on an existing
   local chat route, such as a dev worker's qwen route on cloud3:
   - the turn completes;
   - the CLI shows no `failed to parse ResponseCompleted`;
   - the trajectory's usage is the upstream's.

### Follow-up, separate from the roll: open the researcher's route to adapted Codex

The roll itself changes nothing that clients can see in routing. The change that does is setting `native: []` on
Relay's researcher route, the API-key route that serves the budgeted researcher. That change is not part of this PR,
and it needs its own go-ahead.
- **Who and when.** The operator, after the owner approves the Relay researcher qualification step that needs it.
- **How.** Ask the setup chat to `configure_route` that route with `native: false`, which saves `native: []`, or
  make the same change with `PUT /admin/v1/config`. Change nothing else on the route.
- **Verify.**
  - `GET /v1/routes` lists `adaptedResponses: { "protocol": "codex-responses" }` on that route only, along with its
    `available`, `capabilities.tools` and `targets`, which Relay's holder checks.
  - A Codex request naming the route gets `x-router-adapted: codex-responses`.
  - The researcher sees its `mcp__relay` tools, and Codex runs a call the router returns.
- **Revert.** Run `configure_route` on that route with `native: null`, which removes the setting, or restore its
  previous configuration revision. `GET /v1/routes` then no longer lists the marker, and Relay's holder stops
  admitting `codex-responses` there.

## Worker-budget authority release (2026-11-20, llm-router #192)

Release `router-0.1.0-20261120-budget-runtime-get`: source `1d65206575251e3f450a3b6c41650b40d17f42b8` (llm-router branch
`release/router-20261120-budget-runtime-get`: the live `5a5181b7` plus the one-line fix of
[#192](https://git.chifor.me/cchifor/llm-router/pulls/192) and its test), archive
`router-0.1.0-20261120-budget-runtime-get.tar.gz`, SHA-256
`791e9ee726f8c1d5fb4fde704e86bfae9d9b6ace0332bd4949c0918edcc4e382`, Relay branch
`release/router-20261120-budget-runtime-get`, [Relay run 143129](https://git.chifor.me/cchifor/relay/actions/runs/143129),
packaging commit `8a69c44cebd5b114f8d80d555529a1097c08f25e`, image
`registry.chifor.me/llm-router/router@sha256:f923c13a40de9e52948c122eb1528d77886cf0d431581ebce93da2b0a4a87647`.
An anonymous pull by digest succeeded; the image's `org.opencontainers.image.revision` label and `SOURCE_COMMIT` are the
source commit.

**Why.** On 2026-11-20 at 19:27:16Z the File B Router check (ailab #1753) sent one signed `worker-budget-preflight` to
`/register/relay-keys` and got HTTP 500 `INVALID_REQUEST`, after the Router had consumed its nonce.
- **The bug.** The api-keys plugin built its `KeyMeter` with `workerBudgetRuntime: () => c.routerWorkerBudgetAuthority`.
  - `c` does not inject that service; the separate `worker-budget-authority` plugin provides it.
  - cordis 4.0.0-rc.10 throws a plain `Error('cannot get property … without inject')` on such a read.
  - `5a5181b7:packages/kernel/http.ts:465` turns any non-`RouterError` into a 500.
- **The effect.** Every worker-budget path through the meter threw on `5a5181b7`: preflight, authorize, inspect and
  revoke. No worker budget could be used. Step 8's "available" readback only observed the plugin's own refresh loop.

**What it changes.** One line: the meter reads the authority with `c.get('routerWorkerBudgetAuthority')`. It returns
the service while the plugin is enabled and `undefined` otherwise. With no authority, the meter refuses with
`RouterError` `WORKER_BUDGET_UNAVAILABLE` (503). Nothing else changes.
- Against the live archive, only `dist/packages/plugins/api-keys/index.js` and its map differ, apart from
  `SOURCE_COMMIT`, pnpm's own bookkeeping files and the `.bin` shims that name the staging directory.
- No schema, migration, KV, plugin-settings or configuration change.

**Verified on the release tree.**
- **New test.** `tests/worker-budget-runtime-wiring.test.ts` boots the real router (`createRuntime` +
  `createHttpServer`) with a fake authority from a separate plugin. It fails 3/3 on `5a5181b7` with the live error and
  passes with the fix.
- **Suite.** Node 26.10.0: `tsc --noEmit` clean, 2,657 passed, 14 skipped.
- **Archive.** Built from `git archive 1d652065` in the pinned Node 26.10.0 runtime. The production smoke passed with
  no network, uid 1000, a read-only root and all capabilities dropped. The publisher's smoke and backup checks passed
  again in run 143129.
- **Contents.** The archive has the live archive's 18,214 entries, with the same paths, modes and owner 1000:1000.

**Worker budgets: the release changes the qualification.** `executingRelease` on the published image gives
`routerReleaseDigest` `414e8520031dae7fb20cc3548c3fbb837cb8f446b64e397335205b63556af6a5` (the live image:
`597e19f5acf12dd9c774df934a18b02b4b7a08793b6c1128383f0e62a4b22dc0`). `adapterDigests.openai` is unchanged (`bae4379dd7e924b2cf045475101955b54a8fd92993037f8cb5a31331be0061ba`). The committed File B row (`02d0ddb1501c851b58183ff2427f32e811598b6e35724595b94677d1efac1ff7`)
names the old release digest, so after the roll the Router filters it out
(`1d652065:packages/plugins/worker-budget-authority/runtime.ts:115-124`). The steps are under "The roll and what follows" below.

**Rollback.** Revert the image, the three-line comment above it and both annotations together, to image
`registry.chifor.me/llm-router/router@sha256:54735b64a017d46c2828d1d421acf7696e036e0259eefae827785fcb8db0eb0b`,
source `5a5181b78350a6f740cc65fb7412e1c009732a32`, release `router-0.1.0-20261114-adapted-codex`. That brings the 500
back, and a rolled-back release digest needs File B reissued again.

**Before the roll.** Take the `validate-live` baseline and save `GET /v1/routes` as the administrator.

**The roll and what follows, in this order.** Stop at the first step that fails.
1. **Merge = the roll.** Flux applies the new image and `Recreate` replaces the one replica: one outage, and streams in
   flight are cut. Do not also run `roll_deploy`, which would be a second outage. Read back with
   `rollstate llm-router llm-router app=llm-router` (relay-researcher-remaining-live-steps.md, step 5 helpers):
   - the revision rises by exactly 1, and one Pod of image `f923c13a40de9e52948c122eb1528d77886cf0d431581ebce93da2b0a4a87647` runs;
   - after Flux's next reconcile of `apps` (at least 11 minutes later), the revision and the Pod are the same.
2. **Router readback.**
   - Plugins: `provider-openai` `active` with generation 1, `relay-keys` `active`, `worker-budget-authority` `active`.
   - The ledger reader: `rreader` shows the new pid, stable, with `query_start` advancing.
   - `lerrors` since the roll is empty.
   - `rident`: `ROUTER_WORKER_BUDGET_DEPLOYMENT_DIGEST` is still `547353ac649b454646cad921598d8e231c5e9db41c8e99b028351969e1a261ad`.
   - `validate-live`: 6/9, the known baseline. The three failures are `codex text`, `codex stream` and
     `codex tool call`, which send a bare `model: 'codex'` and get `MODEL_REQUIRED`. Any other failure stops here.
   - `GET /v1/routes` matches the pre-roll copy.
3. **Release gate (router-ab) on the live router.** Codex and Claude. The qwen hosts are off at night, so qwen is
   recorded as "not verified" until the morning run. A FAIL means: roll back ("Rollback" above) and stop.
4. **Readings R1-R5 again** and a new File B evidence file (budget runbook, "Generating File B"). Expected:
   `routerReleaseDigest` `414e8520031dae7fb20cc3548c3fbb837cb8f446b64e397335205b63556af6a5`, the same openai adapter
   digest, and `providerGeneration` 1.
5. **Reissue File B** with `--supersede` (budget runbook, "Reissuing File B (supersede)"):
   - the owner confirms the new digest;
   - one transaction, then the readback-line check;
   - `file_b_check` passes.
6. **`file_b_router_check`, once** (a second nonce). It must return exit 0, `status: pass` and `signingReady: true`.

No other Router change may follow before the canary.

## Budget status on stdout release (2026-11-23, llm-router #195)

Release `router-0.1.0-20261123-budget-stdout`:
- source `50d879ca96c2b62ada9e37a4119bdcda786dec66`, on llm-router branch `release/router-20261123-budget-stdout`: the live
  `bf19ce6f` plus a cherry-pick of [#195](https://git.chifor.me/cchifor/llm-router/pulls/195), which closes #191;
- archive `router-0.1.0-20261123-budget-stdout.tar.gz`, SHA-256
  `d2149bd58cab1a97927f7bbd6612e05179239ddcf5c4bdf20cf0a888eb685a41`, as asset 967 on Relay release v0.2.0;
- Relay branch `release/router-20261123-budget-stdout`, packaging commit `00ef176f6`, Relay run
  [146982](https://git.chifor.me/cchifor/relay/actions/runs/146982);
- image `registry.chifor.me/llm-router/router@sha256:eb2243e96a84c4ba85ef64f4051c88fe7fa21d1dec9f3ee1aaf24fda24f61be8`.
  The image's revision label is `50d879ca`.

**What it changes.** The worker budget authority's status lines now reach stdout, so `kubectl logs deploy/llm-router -c router`
shows them. Only eight enumerated lines are exported:
- the disabled-configuration warning;
- the unlinked-witness warning;
- `Worker budget authority available`;
- `Worker budget authority unavailable: <code>` for each of the five status codes.

A line is exported only if its logger name, severity and single string argument match one of these exactly, and the
canonical text is written through the telemetry pino. Every other cordis plugin log line, with its arguments, errors and
causes, stays in the in-memory buffer as before. A first version that exported everything leaked formatted secrets in
review, so the allowlist is deliberate. The older pino paths that already print raw exception text are llm-router #194.
- Against the live archive, only the telemetry plugin's `dist` files (`index`, `otel`, and the new `plugin-logs`),
  `SOURCE_COMMIT` and pnpm's bookkeeping timestamps differ.
- No schema, migration, KV, plugin-settings or configuration change.

**Stale-witness detection.** This supersedes the 11-21 note below that `rlinks_ok` is the only detection: the hourly
unlinked-witness warning is now on stdout too. `rlinks_ok` stays the check after a Secret change.

**Verified on the release tree.** The tests ran under docker compose in the pinned Node 26.10.0 image:
- `tests/plugin-logs.test.ts`: 10/10;
- the worker-budget runtime tests: 10 passed, 1 skipped (the opt-in bind-mount test);
- the full suite: 2676 passed, 8 skipped;
- `tsc --noEmit`: clean.

The production smoke passed with no network, uid 1000, a read-only root and all capabilities dropped. `executingRelease`
gives these values, both on the archive and inside the published image:
- `routerReleaseDigest` `46a42f3ee469ac3018bdf6c96d33360ab053c88217913dfdf07222a629f5ae60`;
- `adapterDigests.openai` unchanged (`bae4379dd7e924b2cf045475101955b54a8fd92993037f8cb5a31331be0061ba`).

**Worker budgets: File B is not reissued after this roll** (decided 2026-11-23: Codex and an Opus review both chose
skip-reissue; the record, with source references, is
[llm-router #191 comment 139216](https://git.chifor.me/cchifor/llm-router/issues/191#issuecomment-139216)).
- **What happens.** The release digest changes, so the Router filters out the qualified File B row (`5c0f84f4…`, which
  expires 2026-11-27 anyway). Router `capabilities` then report `workerBudgets: false`, and a budget preflight
  answers `WORKER_BUDGET_UNQUALIFIED`.
- **What does not change.** The plugin's `available` status depends only on the snapshot identity and policy-digest
  checks, not on a release-matching qualification. The hub observer and the `RelayWorkerBudget*` alerts read no
  qualifications.
- **Why that is acceptable.** No candidate, canary or ordinary worker budget path is configured: the qualification
  campaign is obsolete (ailab #1753).
- **Before any future worker-budget use:** reissue File B (budget runbook, "Reissuing File B (supersede)") and pass
  `file_b_router_check`.

**Rollback.** Revert the image, the comment above it and both annotations together:
- image `registry.chifor.me/llm-router/router@sha256:9687bdc673a62046b5b13b89c8962be0b5d31e1b6973d051b578ba219e63c9e7`;
- source `bf19ce6f6078df130e51b458e79664fc86cb83a3`;
- release `router-0.1.0-20261121-witness-unlinked`.

A rollback restores the old release digest, which the existing File B row matches only until it expires on
2026-11-27T10:00Z. After that, a rolled-back Router also needs File B reissued before any worker-budget use.

**Before the roll.** Take the `validate-live` baseline and save `GET /v1/routes` as the administrator.

**The roll, in this order.** Stop at the first step that fails.
1. **Merge = the roll** (no `roll_deploy`). Expect one Pod of image `eb2243e9…1be8`. The revision rises by exactly 1 and
   is unchanged after Flux's next reconcile of `apps`.
2. **Router readback,** as in "Worker-budget authority release":
   - `rlinks_ok` (in [relay-researcher-remaining-live-steps.md](relay-researcher-remaining-live-steps.md)) shows
     links 1 on the fresh Pod;
   - `plugins` shows `worker-budget-authority` `active`.
3. **The new log lines.** Each exported line is a pino JSON line with `"name":"worker-budget-authority"`, and its `msg`
   is one of the eight canonical texts. No release before this one wrote that `name`, so these lines are exactly the export:

   ```sh
   kubectl --context admin@ai -n llm-router logs deploy/llm-router -c router \
     | jq -Rr 'fromjson? | select(.name == "worker-budget-authority") | .msg' | sort | uniq -c
   ```

   Expect `Worker budget authority available` and no `unavailable:` line. Every printed `msg` must start with
   `Worker budget authority available`, `Worker budget authority unavailable: `, `Worker budget authority is disabled: `
   or `Worker budget witness file is unlinked: `. Anything else means the allowlist leaked: stop and roll back.
4. **The ledger side is unchanged:** `rident` (the readers row's `deployment_digest`, the authority `instance_id`)
   equals the values before the roll, the hub's budget metrics are unchanged by the roll, and no `RelayWorkerBudget*`
   alert fires.
   - **The hub's expected state, as of 2026-11-24,** is H6's, not a running authority:
     `relay_control_worker_budget_authority_start_failed` 1, `observer_started` 0 and `check_succeeded` 0. It has been
     so since the R0b reset on 2026-11-21 at 22:17Z
     ([relay-researcher-r0-relay-drills.md](relay-researcher-r0-relay-drills.md) §10 step 2). The roll of
     2026-11-23 read it as unchanged, 1/0/0 (ailab #1962). A Router roll does not change it.
   - **Confirm that precondition during the roll** (the hub logs nothing about it): the hub starts its budget authority
     only with `RELAY_INFRASTRUCTURE_INSTALLATIONS=1` and a worker-profiles file that loads, and in H6 the second is
     absent. This prints `RELAY_INFRASTRUCTURE_INSTALLATIONS=1` and no `RELAY_WORKER_PROFILES_FILE` line:

     ```sh
     kubectl --context admin@ai -n relay get deploy relay -o json | jq -r '.spec.template.spec.containers[]
       | select(.name == "relay") | .env[]? | select(.name | test("INFRASTRUCTURE_INSTALLATIONS|WORKER_PROFILES")) | .name + "=" + (.value // "(ref)")'
     ```

     If a profiles file is configured, the authority is meant to start, and `check_succeeded` must then be 1.
   - **The alerts stay quiet in H6**
     ([relay-worker-rules.yaml](../../kubernetes/components/relay-worker-monitoring/relay-worker-rules.yaml)):
     - `RelayWorkerBudgetStartupFailed` needs a hub Pod with the `candidate-session-key` init container, and there is
       none;
     - `RelayWorkerBudgetCheckFailed` needs `authority_started` 1;
     - `RelayWorkerBudgetAlertJoinBroken` fires only if the hub series stops joining its Pod's init containers, which
       is a monitoring fault in any state.
   - Bringing worker budgets back needs the profiles file as well as File B.
5. **Release gate (router-ab)** on the live router, then compare with the baseline taken before the roll:
   `validate-live` is clean, and `GET /v1/routes` is byte-identical to the saved copy. The release changes no route.

## Unlinked witness release (2026-11-21, llm-router #193)

Release `router-0.1.0-20261121-witness-unlinked`: source `bf19ce6f6078df130e51b458e79664fc86cb83a3` (llm-router branch
`release/router-20261121-witness-unlinked`: the live `1d652065` plus a release port of
[#193](https://git.chifor.me/cchifor/llm-router/pulls/193) and its tests; main has since moved the reader into
`packages/adapters/`, so the port keeps it in the plugin index), archive
`router-0.1.0-20261121-witness-unlinked.tar.gz`, SHA-256
`89d1cd282b21eecc4b4a111d38dc1eab4e5f38064b64dd72862b9853d38f083b`, Relay branch
`release/router-20261121-witness-unlinked`, packaging commit `f49d08356cea6926b944bbff281b5364afbc0f56`,
Relay run [144626](https://git.chifor.me/cchifor/relay/actions/runs/144626), image `registry.chifor.me/llm-router/router@sha256:9687bdc673a62046b5b13b89c8962be0b5d31e1b6973d051b578ba219e63c9e7`.

**Why.** R0 drill A (2026-11-21, ailab #1753) failed at O1. The Router mounts its worker-budget files as `subPath`
files. When the Secret's data changes, kubelet's atomic writer unlinks the bound file, so the inode keeps its
start-time bytes with zero links. `readBudgetWitness` required exactly one link. After any change to the Secret, the
plugin could not start or re-enable (500), and an active plugin's 5 s refresh went `read_failed` until the next
rollout.

**What it changes.** The witness reader accepts zero or one link. Hard links (two or more), symlinks, a path that does
not resolve to itself, another inode behind the path, group or world write, another owner and files over 4 KiB are
refused as before. While the file stays unlinked, the plugin logs a fixed warning at most once an hour. Note that the
cordis logger on this release buffers in memory only (llm-router #191), so the warning is not on stdout yet.
- Against the live archive, only `dist/packages/plugins/worker-budget-authority/index.{js,d.ts,js.map}` differ, apart
  from `SOURCE_COMMIT` and pnpm's bookkeeping timestamps (`deploy/backup-router.mjs` is added by the publisher).
- No schema, migration, KV, plugin-settings or configuration change.

**After an intentional worker-budget Secret change.** This release turns a loud failure into a quiet one: after a change
to the Router's worker-budget Secret (witness, DSN or CA), the running Router keeps serving its start-time bytes, and the
only in-process signal is the hourly warning, which this release does not write to stdout (llm-router #191). So:
- **Roll the Router in the same step** as any change under `af/relay-budget/*` or to that Secret (the interim rule),
  exactly once:
  - **Secret-only change** (no image or manifest change in Git, so Flux applies nothing): `roll_router`
    ([relay-researcher-remaining-live-steps.md](relay-researcher-remaining-live-steps.md)), one `roll_deploy` under the field manager Flux keeps (#1906).
  - **Together with an image or manifest change:** the merge is the roll; do not also run `roll_router`.
- **Prove the new value is live** (helpers in [relay-researcher-remaining-live-steps.md](relay-researcher-remaining-live-steps.md)): `rlinks_ok` shows links 1 on
  every file of the fresh Pod, and `wsha_router` shows the new witness hash. Links 0 on a running Pod means it still
  serves the old value.
- A Secret change that is not followed by a roll is an incident: roll, then re-check as above.
- **Until llm-router #191 lands, `rlinks_ok` is the only detection of a stale witness** (the hourly warning is not on
  stdout).

**Verified on the release tree.**
- `tests/worker-budget-runtime-io.test.ts` and `tests/worker-budget-runtime-wiring.test.ts`: 10 passed, 1 skipped
  (the opt-in bind-mount test). `tsc --noEmit` clean.
- The bind-mount test (`ROUTER_TEST_BIND_MOUNT=1`, root with `CAP_SYS_ADMIN`) binds a witness, unlinks the source as
  kubelet does, and reads it twice: 8/8 passed.
- **Archive.** Built from `git archive bf19ce6f` in the pinned Node 26.10.0 runtime. The production smoke passed with
  no network, uid 1000, a read-only root and all capabilities dropped.

**Worker budgets: the release changes the qualification.** `executingRelease` on the archive gives
`routerReleaseDigest` `28c8bd496299bf2680b8df2467119cc094ed995489f63026dabe06c2f9ddaea3` (the live image, reproduced
by the same method: `414e8520031dae7fb20cc3548c3fbb837cb8f446b64e397335205b63556af6a5`). `adapterDigests.openai` is
unchanged (`bae4379dd7e924b2cf045475101955b54a8fd92993037f8cb5a31331be0061ba`). The qualified File B row (digest
`7cebab8d…6e4c`) names the old release digest, so after the roll the Router filters it out, and File B is reissued.

**Rollback.** Revert the image, the comment above it and both annotations together, to image
`registry.chifor.me/llm-router/router@sha256:f923c13a40de9e52948c122eb1528d77886cf0d431581ebce93da2b0a4a87647`,
source `1d65206575251e3f450a3b6c41650b40d17f42b8`, release `router-0.1.0-20261120-budget-runtime-get`. A rolled-back
release digest needs File B reissued again.

**Before the roll.** Take the `validate-live` baseline and save `GET /v1/routes` as the administrator.

**The roll and what follows, in this order.** Stop at the first step that fails. Steps 1-6 are the same as in
"Worker-budget authority release" above, with these values:
1. **Merge = the roll** (no `roll_deploy`). One Pod of image `9687bdc673a62046b5b13b89c8962be0b5d31e1b6973d051b578ba219e63c9e7`; the revision rises by exactly 1 and is
   unchanged after Flux's next reconcile of `apps`.
2. **Router readback** as above; `rlinks_ok` ([relay-researcher-remaining-live-steps.md](relay-researcher-remaining-live-steps.md)) shows links 1 on the fresh Pod.
3. **Release gate (router-ab)** on the live router.
4. **Readings R1-R5** and a new File B evidence file: expected `routerReleaseDigest`
   `28c8bd496299bf2680b8df2467119cc094ed995489f63026dabe06c2f9ddaea3`, the same openai adapter digest, and
   `providerGeneration` 1.
5. **Reissue File B** with `--supersede`; the owner confirms the new digest.
6. **`file_b_router_check`, once.** Exit 0, `status: pass`, `signingReady: true`.

Then a new R0 with a fresh K5 under the [R0 runbook](relay-researcher-r0-relay-drills.md) as of ailab #1922. No other Router change may follow before the
canary.

## ailab qwen accounts removed (2026-12-08, config revision 2905)

Step A2 of `plans/2026-12-07-qwen-cloud-only-plan.md` (ADR 0044): the on-prem `qwen3.8-27b-ailab` is retired, and the
router keeps only the cloud qwen route `qwen3.8-27b`.

- **What changed.** One full `PUT /admin/v1/config` (`If-Match: 2904`) removed the accounts `lan-192.168.0.45-8082`
  and `lan-192.168.0.46-8082`. Revision 2904 became 2905. A diff of the whole document before and after shows nothing
  else changed. No policy, key, pointer or fallback referenced them. The journal's `qwen3.8-27b-ailab` "policy" was the
  synthetic `direct:` route.
- **Read-back.**
  - A request for `qwen3.8-27b-ailab` answers `404 MODEL_NOT_FOUND`.
  - Neither `/v1/models` nor `/v1/routes` lists it.
  - `GET /admin/v1/health/upstreams` no longer probes `.45` or `.46`.
- **Gate (router-ab, qwen providers).**
  - Before: `qwen` and `qwen-cloud1` PASS at 3 pairs. `qwen-cloud3` read RERUN at 3 pairs and PASSED at 6.
  - After: PASS at 6 pairs on all three backends (`qwen`, `qwen-cloud1`, `qwen-cloud3`), 2026-12-08 07:44Z.
- **Rollback.** `PUT` the two objects saved in `docs/runbooks/evidence/ai-lxc-retirement-2026-12/router-accounts-removed-rev2904.json`
  back into `accounts` (whole document, `If-Match` on the current revision). This only helps while the LXCs exist;
  after the destroy, the rollback is the rebuild in ADR 0044.
- **Network discovery** cannot re-add them: it scans only when asked, and its results are suggestions. Its `servers`
  entries for `:8082` and the router's 8082 egress go in a separate change, merged in a quiet window because editing
  `ROUTER_PLUGIN_CONFIG` restarts the router. They have no effect now that the accounts are gone.

## Claude over native Messages (2026-12-12, llm-router #217, ADR 0047)

The image `main` 3e8d8cb (ailab #2311, `docs/runbooks/relay-router-main-3e8d8cb-20261212.md`) carries the code. Three
live settings switch it on, each a recorded operation of `scripts/llm-router/claude-native-config.py` (a dry run unless
`--execute`; every execute reads the settings back and waits for the synced route):

| Part | Command or change | Effect |
|---|---|---|
| Client hints | `client-hints drop` | A Claude Code seat drops the client hints it cannot pass upstream (the `anthropic-beta` header, system and tool `cache_control`) and discloses them in `request.parameters_adjusted`, instead of refusing the request. Message-level hints are kept, within the 4-breakpoint budget. |
| Declaration | `declare` | `pool-claude` is declared Messages-native (`anthropicMessages: true`): the pool only admits Claude seats with tools and output limits on, and a write that would bring a new problem into it is refused. |
| Guard | `ROUTER_PLUGIN_CONFIG` `"messages-native-routes":{"required":["pool-claude"]}` (`router.yaml`) | The declaration cannot be undone from the settings editor or the Assistant: `undeclare` is refused with 422 `MESSAGES_NATIVE_REQUIRED` while the route is listed. |

`pool-claude` is the route pi-web's `llm-router-claude` provider calls (`X-Router-Route: pool-claude`). The last Claude
seat cannot be deleted while `pool-claude` is declared. While the guard lists `pool-claude`, `undeclare` is refused
too (422 `MESSAGES_NATIVE_REQUIRED`), so retiring the last seat takes three steps in order: remove `pool-claude` from
the guard list in `router.yaml` (an owner merge; the router restarts), then `undeclare`, then delete the seat.

### Stored pool defaults and Pi thinking "off"

- **Pool defaults are stored explicitly.** The router stores the raw PATCH body, and for `smart-pools` the script sends the schema-filled
  view, so every pool's default fields (`maxAttempts`, `spread`, `reservePercent`, `credits`, `resetAware`,
  `loadAware`, and the rest) are stored explicitly. This was already so before 2026-12-12: the pool arrays are
  hand-tuned. Consequence: a future router release that changes a pool default does not reach existing pools. Check the
  router release notes on each upgrade, and re-apply such a change deliberately.
- **Thinking "off" in Pi.** Pi's "off" sends no thinking and no effort, so Claude Code's default effort applies on the
  seat. Pi does not offer "off" for opus, sonnet and fable (`thinkingLevelMap` `off: null`), and haiku has no thinking.

### Rollout record (2026-12-12)

1. Image: ailab #2311, owner merge 14:55:12Z (`aacc0f75`). Flux rolled it at about 14:56Z: pod `llm-router-656d946f78-nnxc2`,
   image `feaa3607…`, 0 restarts. 57 plugins active, `messages-native-routes` active with `required: []`, config revision
   2935 unchanged by the start, no error in the log.
   - Requests: `claude/haiku` over Chat Completions 200 (seat `claude`); `pool-claude` over `/v1/messages` 200 (`claude-4`);
     `pool-codex` over `/v1/responses`, streamed, `response.completed`; 5 message-level `cache_control` hints → the
     router's 400 ("7 cache breakpoints with Claude Code's own 2; the upstream accepts at most 4"), nothing sent upstream;
     a body over 2 MiB → 413 `request_too_large` in the Anthropic envelope on `/v1/messages` and `/v1/messages/`.
   - `validate-live`: 6/9, the same failing set as on 2026-12-10 (`codex text`, `codex stream`, `codex tool call`:
     `MODEL_REQUIRED`). The pre-roll baseline run was cut by the roll itself, so the 12-10 record was the baseline.
   - 13 minutes of traffic (Codex, Claude, local): no failure class other than the probes above.
2. `client-hints drop --execute` at 15:09:39Z, applied and verified. A request shaped like an unmodified Pi
   (`anthropic-beta`, system and tool `cache_control`) → 200, with `request.parameters_adjusted` listing the three dropped
   hints. 10 minutes of traffic (149 Codex Responses, 29 local, 8 Claude chat): no new failure class. The one `anthropic`
   API-account failure in the window (`pool-claude-api`, `invalid_request_error`) is the same as every request of that
   account since 2026-12-05, unrelated to this release.
3. `declare --execute` at 15:20:46Z, applied and verified (config revision 2938, the pool sync). `pool-claude` over
   `/v1/messages` 200.
4. Guard list: ailab #2314, owner merge 16:03:34Z (`afa8b4bd`). The router rolled at about 16:05Z (pod
   `llm-router-5b9c84d67c-7bzgd`, 0 restarts). The guard reports `source: deployment`, `required: [pool-claude]`;
   57 plugins active; `clientHints: drop` and the `pool-claude` declaration (`placement: conversation`) survived
   the restart; config revision 2938; `pool-claude` over `/v1/messages` 200; no error in the log. A real
   `undeclare --execute` at 16:05:40Z was refused with 422 `MESSAGES_NATIVE_REQUIRED`, and nothing changed.
   10 minutes of traffic (Codex Responses and chat, Claude chat and Messages): every request complete.

### Rollback order

The forward state (plan `2026-12-12-claude-native-messages`, T20) has four parts, applied in this order: the image
with llm-router #217; `provider-claude` `clientHints: drop`; `anthropicMessages: true` on the smart pool `pool-claude`;
and `"messages-native-routes":{"required":["pool-claude"]}` in `ROUTER_PLUGIN_CONFIG`. Roll back in the reverse order,
and finish each step before you start the next. If a part was never applied, skip its step.

1. **The guard list.** Revert the `ROUTER_PLUGIN_CONFIG` change in `router.yaml`. It is an owner merge, and the router
   restarts (Recreate). Check that `GET /admin/v1/plugins/messages-native-routes/config` shows `source: plugin` and
   `required: []`. This step comes first because, while `pool-claude` is listed, step 2 is refused with
   422 `MESSAGES_NATIVE_REQUIRED`. That refusal is by design and was rehearsed.
2. **The declaration.** `python scripts/llm-router/claude-native-config.py undeclare` (a dry run), then the same
   command with `--execute`. The script waits until the synced `pool-claude` route in `/admin/v1/config` no longer
   has `anthropicMessages`. The pool keeps `placement`, `timeoutMs` and `idleTimeoutMs`: they predate this change
   (R6). Use `unplace` only to remove placement itself; it is not part of this rollback.
3. **The client hints.** `python scripts/llm-router/claude-native-config.py client-hints remove` (a dry run), then
   with `--execute`. The removal deletes the key; setting it to `refuse` is not enough. The save re-checks the
   installed Claude CLI (`/data/tools`, 2.1.283), and that check is instant on the live volume. The save also writes the
   provider's other defaults (`warmSessions: false`, `warmIdleMs: 300000`) into `plugins.yml`. The older image knows
   both keys.
4. **The image.** Revert the image-pin change in `router.yaml` (an owner merge). After the roll, check
   `GET /admin/v1/plugins`: 56 plugins, none `pending` or `failed`. `/ready` alone is not enough (see below). Then check
   `/v1/routes`: `claude`, `pool-claude`, `claude-sub-opus` and `canary-pi-claude` show `anthropicMessages: true`
   again, and `pool-codex` and `codex` are available. This `/v1/routes` flag is not the declaration undone in step 2:
   it is the capability every image reports for a route served by Claude subscription seats (the old image showed it
   before this release too). It disappears only when `provider-claude` is not running (see below).

### Why the order matters

Starting the older image (cc6d358) directly on the final state was rehearsed. `/ready`
answered 200, so the rollout looks healthy, but `provider-claude` and `smart-pools` stayed `pending`: their strict
schemas refuse `clientHints` and `anthropicMessages`. With no Claude subscription provider running, `/v1/routes`
dropped `anthropicMessages` from every Claude subscription route, Claude requests could not be served, and the pools
stopped syncing. A running router overwrites `plugins.yml`, so do not edit that file by hand. To recover, roll the new
image forward again, run steps 2 and 3, then roll the image back.

### Safe partial states (rehearsed)

- The older image ignores the `messages-native-routes` entry in `ROUTER_PLUGIN_CONFIG`. On a volume where steps 2 and
  3 are done, it started with 56 active plugins and the same settings and routes. A missed step 1 therefore does not
  break the image rollback; missed steps 2 and 3 do.
- The new image with the live `ROUTER_PLUGIN_CONFIG` and neither setting applied (the image-only state) differs from
  the old image in one way: the required plugin `messages-native-routes` is active with an empty list. The first pool
  sync writes nothing.
- Steps 2 and 3 are independent of each other. Either one on its own leaves the new image working.

### Rehearsal record (2026-12-12)

Run in local Docker on a `VACUUM INTO` copy of the live database (config
revision 2935, with the journal, chat history, images and sign-in sessions deleted from the copy) and the live
`plugins.yml`. There was no `router.secrets.key`, and the network was internal with no egress. The new image was built
from llm-router `895a816` (the #217 head) on the pinned runtime; the old image was the live `2083af0e…` (cc6d358).
- Forward: all 15 assertions passed. These covered the effective settings, the `pool-claude` route in
  `/admin/v1/config` and in `/v1/routes`, `pool-codex` and `codexNativeRequired` unchanged, the refused `undeclare`, an
  unrelated configuration write (200), and a refused settings PATCH on the deployment-managed guard
  (409 `PLUGIN_CONFIG_MANAGED`).
- Rollback, steps 1 to 4: the older image started with 56 plugins and none failed. Its settings, routes and
  `/v1/routes` were identical to the pre-change baseline, apart from settings revisions and key order in `plugins.yml`.
  A no-op configuration write on the older image returned 200, so the Codex pools and the Claude routes still
  validate.
- Staging artefact: a staging volume has no `/data/tools`. On an internal network, the `client-hints` save then hangs
  on the CLI install (`installTimeoutMs`, 10 min). Install `@anthropic-ai/claude-code@2.1.283` into the staging volume's
  `/data/tools/_anthropic-ai_claude-code_2.1.283` first, with the installer's npm command from a sidecar container.
- Repeated on the published image (`3e8d8cb`, `feaa3607…`) from a fresh volume: 15/15 forward, the refused `undeclare`,
  and a rollback that matched the baseline.
