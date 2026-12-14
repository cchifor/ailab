# Hosted SpecPulse with Google sign-in on ailab (2026-12-14)

## Codex Review

- Phase 2 can proceed without an edge. The stack author's successful startup test at `45c18945` confirms this independently of the supplied `db830ac7` checkout.
- The Flux dependency chain addresses startup ordering, but secret placement, fresh bootstrap after installer retirement, pod admission and several NetworkPolicy grants still need attention.
- D7 needs matching OpenTofu guards and protection against inherited direct mode. D8 still changes Talos configuration through the generated `cluster_hosts` list.
- The offline backup gate is appropriately early. A meaningful restore rehearsal with real authentication requires populated data and trusted TLS, and the proposed suspension procedure does not stop running workloads.
- Public rollout needs a complete Keycloak broker allowlist, enforceable test admission and Cloudflare rules supported by the selected plan and API credentials.

Status: PLAN, review round 2. Owner decisions in the operator session on 2026-12-13/14: build the private cluster part
first ("go ahead"); `specpulse.ai` is a new zone in our Cloudflare account; PUBLIC exposure of `specpulse.ai` (the app)
and `auth.specpulse.ai` (Keycloak's public sign-in paths only, admin private) is approved; the broker realm stays
`sp-login`. The Google OAuth web client exists (one redirect URI,
`https://auth.specpulse.ai/realms/sp-login/broker/google/endpoint`) and is stored, encrypted, on this branch.

Source: `cchifor/specpulse` PR #112 (`feat/realm-tenancy`, head `db830ac7`, CI green, not merged), whose
`compose.hosted.yaml` and `docs/hosted.md` define the stack. The app image is published only by the normal protected
Publish run after #112 merges. The existing private app at `specpulse.chifor.me` (namespace `specpulse`) is untouched.

Inputs besides this repo: the stack's author (bus, 2026-12-14) confirmed that Keycloak may start with the final
`KC_HOSTNAME` before DNS exists; that neither web nor provision does public OIDC discovery at startup (install and
provision use the private `identity:8080` for master tokens, signing keys and admin calls, and the broker has explicit
endpoints), so phase 2 can run before any ingress; and that before sign-in both web and Keycloak must reach the authority
over trusted TLS and Keycloak must reach Google. Round 1 had a Codex review and an independent design review; both are
folded in below.

## Decisions

**D1. One environment, born with its final origins.** `SP_ORIGIN=https://specpulse.ai`,
`SP_AUTHORITY=https://auth.specpulse.ai` from the first start, hostname strict. Origins cannot change on a populated
deployment (the stack's doc), so a private stage on `*.chifor.me` names would be a second environment with its own
storage, keys and Google client, and would still not test this one. The one environment stays closed until verified: no
ingress (phases 1-2), then the LAN and cluster tiers only (phase 3), then public (phase 4). Cost, accepted: the first
restore and the first Keycloak upgrade are rehearsed on this environment (the restore in an isolated namespace, phase
2.5). A staging environment can be added later.

**D2. A dedicated CNPG Cluster.** This Keycloak faces the Internet; its database should not share an instance, superuser
and failure domain with Gitea, Authelia and the estate Keycloak on `infra-pg`. `sp-identity-pg` in namespace
`specpulse-hosted`:
- 2 instances with required hostname anti-affinity (as infra-pg), `qnap-iscsi`, 10Gi,
  `ghcr.io/cloudnative-pg/postgresql:17.11` (infra-pg's image; the stack was tested on 17.12, same major);
  <!-- codex: round-2: Specify PostgreSQL CPU and memory requests and a memory limit. The new namespace does not inherit the databases LimitRange or infra-pg's explicit resource budget. -->
- `bootstrap.initdb` database `identity`, owner `identity`; Keycloak's password is the operator-generated
  `sp-identity-pg-app` Secret (no `postgres` SOPS secret);
- `max_slot_wal_keep_size: 1GB` and `max_wal_size` sized for 10Gi; a PodMonitor (release label, its own name) for the
  estate's CNPG alerts (replication, slots, free space). The lost-slot re-clone CronJob targets infra-pg only: until it
  is generalised, a lost slot here is handled by the runbook, and the alert is what tells us.
  <!-- codex: round-2: CNPGVolumeNearlyFull in monitoring/cnpg-replication-rules.yaml explicitly enumerates PVC name prefixes and excludes sp-identity-pg. Extend both metric selectors and add coverage for missing scrapes, which ha-rules.yaml currently checks only for infra-pg. -->
- No CNPG `Database` CRD (operator 1.24.1).
Both instances are on the QNAP, like the control plane: two instances give a rolling restart and a fast failover, not
storage availability.

**D3. Its own Flux Kustomizations, independent of `apps` and `databases`.** In
`kubernetes/apps/clusters/ai/specpulse-hosted.yaml`, all from path `./kubernetes/apps/specpulse-hosted/<part>`,
`dependsOn: infrastructure` (as `databases`; the CNPG operator and CRDs come from the platform repo), SOPS decryption,
`wait: true`, and the CNPG `healthCheckExprs` and 15m timeout of `clusters/ai/databases.yaml`:
<!-- codex: round-2: The copied CEL expression uses filter(...).all(...), which succeeds on an empty set of Ready conditions. Require an actual Ready=True condition with exists(...) so an incomplete status cannot satisfy the gate. -->
- `specpulse-hosted-identity` (phase 1): namespace, CNPG, Keycloak, policies;
- `specpulse-hosted-install` (phase 2), `dependsOn` identity: the install Job (Flux waits for Job completion);
- `specpulse-hosted-app` (phase 2), `dependsOn` install: the app Deployment.
<!-- codex: round-2: Assign specpulse-hosted-keys and the install Job's phase-2 network grants to the install Kustomization or an earlier dependency. Putting either in app deadlocks a fresh reconciliation because app waits for the Job that needs them. -->
This orders the phase 2 start: Keycloak healthy, then a successful install, then the app. `prune: true`, but the
Namespace, both PVCs and the CNPG Cluster carry `kustomize.toolkit.fluxcd.io/prune: disabled`, so no Git change can
delete stored data. All three paths go into the manifest-paths allowlist.
<!-- codex: round-2: Pruning the identity layer can leave a running retained CNPG Cluster after deleting its isolation policies. Preserve the default-deny policies alongside retained storage and protect the durable key Secret from ordinary pruning. -->

**D4. Keycloak as the stack runs it.** Deployment `identity`, 1 replica, `strategy: Recreate`, image
`quay.io/keycloak/keycloak@sha256:37dbaf6f0722c9ec246335f36e1ef8b2e6cb960f7c27e0d8c615121a3d475a85` (26.7.5),
`kc.sh start`:
- env as `compose.hosted.yaml`: `KC_DB=postgres`, `KC_DB_URL=jdbc:postgresql://sp-identity-pg-rw:5432/identity`,
  `KC_DB_USERNAME=identity`, `KC_DB_PASSWORD` from `sp-identity-pg-app` key `password`,
  `KC_HOSTNAME=https://auth.specpulse.ai`, `KC_HOSTNAME_STRICT=true`, `KC_HTTP_ENABLED=true`,
  `KC_PROXY_HEADERS=xforwarded`, `KC_PROXY_TRUSTED_ADDRESSES=10.244.0.0/16` (forwarded headers are honoured only from
  pods, and D6 admits only the edge proxy, the installer and the app pod to 8080), `KC_HEALTH_ENABLED=true`,
  `KC_HTTP_ACCESS_LOG_ENABLED=false`, `KC_LOG_LEVEL=error`;
  <!-- codex: round-2: This trusts every admitted pod as a forwarding proxy, including the Internet-facing web container on its direct identity connection. Restrict forwarded-header trust to a distinguishable proxy source or strip those headers on the internal client path, and test that internal clients cannot assert a different address or scheme. -->
- bootstrap: `KC_BOOTSTRAP_ADMIN_CLIENT_ID=sp-install`, `KC_BOOTSTRAP_ADMIN_CLIENT_SECRET` from the `install` key.
  Both env entries are removed by a follow-up commit once the installer has succeeded (phase 2);
- probes on 9000: a startupProbe allowing 10 minutes (database bootstrap, the start-time rebuild, schema migration),
  then readiness `/health/ready` and liveness `/health/live`. An init container waits (bounded, 10 min) for
  `sp-identity-pg-rw:5432`, as compose waits for a healthy database;
  <!-- codex: round-2: The two sequential waits allow 20 minutes before readiness, beyond both the Deployment's default 600-second progress deadline and Flux's proposed 15-minute timeout. Align both deadlines with the full cold-start budget. -->
- Service `identity`, port 8080 only;
- uid 1000, `runAsNonRoot`, seccomp `RuntimeDefault`, no service-account token, no privilege escalation, all
  capabilities dropped. The root filesystem stays writable (`kc.sh start` rebuilds under `/opt/keycloak`); `/tmp` is an
  emptyDir. Requests 500m / 1Gi, limit 2Gi.

**D5. Secrets: SOPS, generated once, never shown.**
- `specpulse-hosted-google` (done: `google_id`, `google_secret`). It is consumed by the worker only, so it moves from
  `kubernetes/apps/apps/specpulse-hosted/` into the phase 2 app directory and is not reconciled in phase 1.
- `specpulse-hosted-install`: `install` (phase 1; Keycloak and the installer).
  <!-- codex: round-2: Generate this independently with at least 32 characters of random credential material before Keycloak first starts. hosted/__main__.py rejects shorter install files, and changing the bootstrap env later does not reset an existing client. -->
- `specpulse-hosted-keys` (phase 2): `provision`, `clients`, `root` (32 random bytes each, hex) and `policy`
  (`policy.toml`). Written by a sops EDITOR shim that generates the values; nobody sees one. Generated ONCE: replacing
  `root` breaks encrypted data and sessions, replacing `clients` changes derived client secrets and realm ownership
  markers. Rotation is a separate, reviewed procedure (runbook), never a re-run of the shim.
  <!-- codex: round-2: Restore the explicit closed initial policy of personal_limit = 0 with no domains until the owner approves test admission. An empty policy file also fails the entrypoint's nonempty secret check. -->
- Each role mounts exactly its stack-defined files at `/run/secrets/<name>` from its own projected volume (items, mode
  0400, readable by that container's uid): install `policy clients install provision`, provision
  `policy clients provision google_id google_secret`, web `policy clients root`. Never env, except Keycloak's two.
  <!-- codex: round-2: A root-owned 0400 Secret projection is unreadable by the installer at UID 10001, which has no fsGroup specified. Use a verified UID/group-readable projection for every role, such as 0440 with fsGroup 10001 on both pod specs. -->
- Mounted Secret updates do not reach running processes: a policy change is a restart of web and worker together, a
  Google credential change a worker restart (a pod-template annotation bumped in the same commit).

**D6. NetworkPolicy: default deny (ingress and egress) in the namespace, then exactly:**
- `identity` ingress 8080: from the install Job's pods (phase 2), the app pod (phase 2), and `edge`/`edge-proxy`
  (phase 3; namespace AND pod selector). Nothing else, so in phase 1 nobody reaches the bootstrap client. 9000 is not in
  the Service and is admitted to nobody (kubelet probes are host traffic).
  <!-- codex: round-2: The web Service now exists, but phase 3 still needs TCP 8000 ingress to the app pod from the edge namespace AND edge-proxy labels, as in apps/specpulse/manifests.yaml. Default deny otherwise blocks every app request from Caddy. -->
- `sp-identity-pg` instances: ingress 5432 from `identity` and from the cluster's own instance and join/initdb pods
  (`cnpg.io/cluster: sp-identity-pg`), 8000 from the CNPG operator, 9187 from the monitoring namespace's Prometheus;
  egress 5432 to their own instances and the Kubernetes API (the instance manager). Checked under Cilium for the
  generated join and initdb pods.
  <!-- codex: round-2: Kubernetes API access needs a separate CiliumNetworkPolicy with toEntities: [kube-apiserver] on TCP 443/6443. apps/ci-rerun-watchdog/api-egress-cilium.yaml records that ordinary NetworkPolicy CIDR grants failed against this cluster's API identities. -->
- Egress, besides DNS: `identity` -> 5432 and HTTPS to the Internet (Google's token, userinfo and JWKS endpoints); the
  install Job and the app pod -> `identity:8080`; the app pod -> HTTPS to the Internet. "The Internet" is
  `0.0.0.0/0` except 10/8, 172.16/12, 192.168/16 and 169.254/16, the existing SpecPulse rule, from the start: tenant-set
  repositories and model endpoints must not reach the LAN or the cluster. In phase 3, `identity` and the app pod also
  get egress to `edge`/`edge-proxy` TCP 8443, the Cilium-translated VIP (as `edge/proxy/cluster-egress.yaml`).
- Recorded trust boundary: NetworkPolicy is per pod, so the web and provision containers share both permissions and
  reachability; their separation is the secret mounts only.
- Admin console and master realm: `kubectl --context admin@ai port-forward` only, never a host.

**D7. Edge staging state (ADR 0040 amendment, phase 3).** Today a private host admits the admin tier only, refuses
`cluster_access`, and gets a public DNS record pointing at the VIP. Add a host field `publish` (default `true`); with
`publish: false` the renderer emits no Cloudflare DNS record and no tunnel route for the host. Both new hosts start
`exposure: public`, `edge: tunnel`, `auth: native`, `access_gated: false`, `cluster_access: true`, `lan_dns: true`,
`publish: false`: reachable on the direct listener from the LAN tier (which includes dev-workers and CI runners, accepted
for sign-in paths that will be public anyway) and the cluster tier, from nowhere else. Phase 4 flips `publish: true`.
The renderer refuses `publish: false` with `edge: direct` (the WAN-forwarded VIP would serve it).
<!-- codex: round-2: Reject edge: default as well for unpublished public hosts and for the two Cloudflare-only rate-limited hosts. A later edge_default: direct otherwise admits WAN traffic, so test both global switches and assert unpublished names remain absent from the tunnel listener. -->
<!-- codex: round-2: dns.tf currently requires exactly one record per registry host in both the artifact output and resource preconditions. Derive the expected set from published host identifiers in both places, retaining the binding checks and testing that an unpublished record is rejected even in a targeted plan. -->

**D8. The pods reach the authority with `hostAliases`.** The app pod and `identity` get `hostAliases`
`auth.specpulse.ai` (and `specpulse.ai` for the app pod) -> the VIP `192.168.0.51`, plus the D6 egress to edge-proxy
8443 and `cluster_access: true` on the host. Scoped to two workloads, in Git with them, no Talos change. The
`routes`/`routes_default` allowlist on `auth.specpulse.ai` is already allowed with `cluster_access` on a public native
host; `restricted_paths` are not used, and the validator is not loosened.
<!-- codex: round-2: render_lan_hosts() puts every cluster_access host in lan-hosts.json cluster_hosts, which both Talos OpenTofu modules consume. Separate cluster admission from node DNS pinning in the registry, renderer and tests, and verify both Talos plans remain unchanged. -->

## Phases

**Phase 1: database and Keycloak, no ingress (first PR after this plan).** Namespace (Pod Security `restricted`
enforce/audit/warn, as `specpulse`), CNPG Cluster, PodMonitor, Keycloak, the `install` Secret, NetworkPolicies, the
identity Flux Kustomization and allowlist entry.
Verify:
- CNPG Ready with 2 instances on different nodes, streaming replication active (`pg_stat_replication`), Keycloak Ready,
  0 restarts; a controlled CNPG switchover, after which Keycloak reconnects; a Keycloak restart keeps the master realm.
- Port-forward: `/realms/master/.well-known/openid-configuration` has the issuer
  `https://auth.specpulse.ai/realms/master`; only master exists; client `sp-install` exists.
- Policies, each with a positive control so a timeout is not mistaken for a denial: from a pod in another namespace and
  from an unlabelled pod in `specpulse-hosted`, 8080, 9000 and 5432 are refused; `identity` reaches 5432; the CNPG
  instances replicate; the operator reads status; Prometheus scrapes 9187.
- `kubectl --context admin@ai -n specpulse-hosted get pods` admitted under `restricted`, including the operator's pods.

**Phase 2: the app, still no ingress (after #112 merges).**
- Gate: the merged revision's `compose.hosted.yaml` and `docs/hosted.md` are re-read against this plan; the Publish
  run's image is checked (`org.opencontainers.image.revision` = the merge commit, digest pinned) and used for all three
  roles, entrypoint `python -m specpulse.hosted` with argument `install`, `provision` or `web`, env `SP_ORIGIN`,
  `SP_AUTHORITY`, `SPECPULSE_UI=all`.
- Install Job `install-r1` (revision suffix bumped by hand when a re-run is wanted; the installer is idempotent: fresh,
  repeated and interrupted runs passed upstream). `backoffLimit` 3; uid 10001, read-only root, `/tmp` emptyDir, no
  service-account token. An interrupted install is retried with the ORIGINAL credentials only (the runbook says so); a
  mismatched worker credential must stop it, which the upstream test covers.
  <!-- codex: round-2: Restricted admission also requires runAsNonRoot: true, RuntimeDefault seccomp, allowPrivilegeEscalation: false and dropped ALL capabilities on the Job, including applicable init containers. Set runAsNonRoot explicitly on the app pod too, since a numeric UID alone does not satisfy this admission check. -->
- App Deployment `specpulse-hosted`, replicas 1, Recreate, no service-account token, `fsGroup: 10001`: containers `web`
  (port 8000) and `provision`, both mounting PVC `control` (RWO, `qnap-iscsi`, 1Gi) at `/control`; `web` also mounts
  PVC `customers` (RWO, 20Gi) at `/data`. Read-only roots, a separate `/tmp` emptyDir each, uid 10001, no privilege
  escalation, capabilities dropped, seccomp `RuntimeDefault`. Requests/limits: web 500m/1Gi -> 2 / 4Gi (hosted web
  also runs the scheduler across customers; the standalone app needed a higher limit for analysis), provision
  100m/256Mi -> 1 / 512Mi. Service `specpulse-hosted` port 8000 (used in phase 3).
  <!-- codex: round-2: Use fsGroupChangePolicy: OnRootMismatch as in the existing deployment and verify a populated workspace after remount. Recursive fsGroup changes can add group permissions that agent/credentials.py rejects on owner-only API keys and their directories. -->
- Readiness: `/healthz` with `Host: specpulse.ai`. It only queries the registry, so the worker is verified separately.
<!-- codex: round-2: Add ongoing detection of repeated Provisioning deferred errors and sustained reserved or linked enrollments. The worker catches reconciliation exceptions and keeps running, so startup verification and pod readiness cannot detect a stalled enrollment queue. -->
Verify: the Job completes; `sp-install` is gone and `sp-provision` holds create-realm; the worker creates `sp-login`
with the Google broker and the app client (redirect `https://specpulse.ai/auth/callback`); both containers start on a
fresh `control` volume (concurrent first-start migrations, WAL locks); the pod is rescheduled once and the data
persists. Then the follow-up commit removes the `KC_BOOTSTRAP_ADMIN_*` env, Keycloak restarts, and `sp-install` is NOT
recreated. A runbook records Keycloak's private recovery: the offline `kc.sh bootstrap-admin` command during
maintenance, a permanent MFA-protected operator, removal of the temporary one, and that console redirects work through
a port-forward with the fixed hostname.
<!-- codex: round-2: After that follow-up commit a fresh empty database has neither sp-install nor sp-provision, so reconciliation from current Git cannot complete installation. Document and rehearse the explicit empty-database bootstrap sequence with ingress closed, separately from restoring a populated database. -->
<!-- codex: round-2: A plain HTTP port-forward does not change URLs generated from the fixed HTTPS hostname, whose public master and admin paths are denied. Specify and test a private console path through a complete login, using the estate's KC_HOSTNAME_ADMIN approach where applicable or a local trusted TLS proxy with private name resolution. -->

**Phase 2.5: backup and restore, before any real sign-in.** State becomes irreproducible at phase 2 (installer-held
credentials, realms, member bindings in both PostgreSQL and the SQLite registry). The stack requires a matched, offline
set: ingress closed; web, worker and Keycloak stopped; an encrypted PostgreSQL dump; offline snapshots of `control` and
`customers` (with SQLite journals); the secrets separately; the image versions and configuration. Mechanism, in its own
reviewed runbook PR: a `just` recipe that suspends the three Kustomizations in Git-recorded order (or scales via a
commit), dumps `identity` from the CNPG primary, snapshots both PVCs (CSI snapshot or a read-only holder pod; the
estate's file-level backup skips unmounted volumes, so whichever is chosen is checked by inspecting the artifacts), then
resumes. Gate: one full restore into an isolated namespace: SQLite integrity and foreign keys, founder uniqueness, realm
mappings, credential readability, tickets invalidated, a login against the restored set.
<!-- codex: round-2: Suspension alone leaves all processes running. Scale the app down and wait for both containers to exit, then stop Keycloak and verify quiescence before copying anything, using live scaling while suspended or Git scaling while reconciliation remains active. -->
<!-- codex: round-2: D6 admits no separate dump client on 5432. Specify a dump over the primary's local socket or grant the selected backup pod narrowly scoped database ingress and egress. -->
<!-- codex: round-2: The qnap-iscsi VolumeSnapshotClass keeps snapshots on the same NAS and deletes them with the VolumeSnapshot. Require an independently stored, encrypted copy of the complete matched set and a recurring backup schedule with failure or staleness alerts after publication. -->
<!-- codex: round-2: Phase 2 has no real members, customer credentials or trusted authority TLS, so it cannot prove the listed membership and login checks. Keep the offline backup and restore gate here, then require a populated restore rehearsal after restricted phase-3 enrollment and before publication, including membership counts, role enforcement and ticket invalidation before restart. -->
<!-- codex: round-2: An isolated namespace alone does not isolate a restored login at these fixed origins. Route the test browser and restored workloads exclusively to the restored pair during the rehearsal, prevent the restored scheduler from running live customer jobs, and verify the live environment receives no test callbacks. -->

**Phase 3: the edge for the LAN and cluster tiers (D7, D8; a separate edge PR, ADR 0040 amendment, Codex-reviewed).**
- Registry: hosts keyed by stable identifiers, with `zone` (default `chifor.me`) and `name` (`@` for the apex);
  resolved FQDNs validated unique; existing OpenTofu resource addresses unchanged (plan shows no change for
  chifor.me records). The Cloudflare module gets a zone map (`specpulse.ai` = `d1529cf706dc047f91da5c71abe722f6`) and
  per-record zone preconditions; the direct-mode target is defined independently of the host's zone (no apex CNAME to
  itself). Generated DNS and LAN files, the gateway and the smoke follow. The token's scope was read on 2026-12-14
  (DNS edit on all zones of the account; the module README's "chifor.me only" is stale and is corrected); a plan
  against the new zone proves it for OpenTofu, an issued certificate for cert-manager.
  <!-- codex: round-2: With publish: false there are no new-zone record resources, and a successful plan cannot prove write permission. Verify the OpenTofu credential's effective zone access and the active delegation independently before relying on the publication apply. -->
- Certificate `specpulse-ai` for `specpulse.ai` and `auth.specpulse.ai` (DNS-01, `letsencrypt-cloudflare`). Issued
  BEFORE the edge DaemonSet rolls. The renderer, `cert-reloader.sh` and `cert-probe.sh` learn a second pair and SNI;
  renewal of each pair is tested independently.
  <!-- codex: round-2: Extend EdgeCertExpiringSoon in monitoring/edge-proxy-rules.yaml beyond its hardcoded edge-wildcard selector and expose distinguishable served-certificate metrics per SNI. A successful probe of one certificate must not conceal failure or expiry of the other. -->
- Caddy, `specpulse.ai`: the app Service 8000, except `/healthz` (404 at the edge). `auth.specpulse.ai`:
  `routes_default: "404"`; routed to `identity:8080` only an anchored allowlist under `^/realms/sp-login/` and
  `^/realms/sp-[0-9a-f]{32}/` (the OIDC auth, token, certs, logout and userinfo endpoints, the discovery document, the
  broker endpoint and `login-actions/`) plus `^/resources/`; the account console and everything else is not routed.
  The exact path list is checked against the stack's flows (sign-in, signup, broker, logout) in the edge PR.
  `uri_guard: true`. Forwarded headers overwritten, with `X-Forwarded-Port: 443` added; Host preserved. Synthetic
  callback data checked absent from access and error logs (queries, `Location`, `Referer`); no caching, no challenge,
  no URL rewriting on authentication paths.
  <!-- codex: round-2: Caddy runs in edge, so use namespace-qualified upstream URLs for both Services, including http://identity.specpulse-hosted.svc.cluster.local:8080. The short identity name used by the installer resolves in a different namespace. -->
  <!-- codex: round-2: The current routes schema only proxies matched paths and can return 404 on the unmatched fallback. Add an explicit deny response or equivalent tested matcher for the app's /healthz exception without using restricted_paths, which D8 precludes. -->
  <!-- codex: round-2: The broker callback alone is insufficient for Keycloak's redirect flow. Cover the google and central broker login and endpoint paths in their respective realms and the first-broker-login continuation, then exercise a fresh Google identity and an existing one through the actual allowlist. -->
- LAN DNS: the gateway's CNAME-to-`edge-vip.lan` pattern; A answers checked, no AAAA; `gateway-state.yaml` committed
  after the hash-bound plan and apply.
- Pods: D8 `hostAliases` and egress. From both workloads: resolution, certificate chain and hostname validation, the
  broker's token exchange and JWKS fetch; master and admin paths refused through the VIP for the cluster tier too.
- Before the owner's test: the edge unit and runtime fixtures and the LAN smoke pass; the form POST callback works;
  master and admin paths, ambiguous URIs and an outside source are refused.
Verify (owner, from the LAN), with an explicit TEST policy the owner names first (e.g. `personal_limit = 1` and one
managed domain with a pinned founder), the Google client in Testing mode with listed test users: one permitted and one
denied real Google login, the consent screen and Workspace claims, signup and returning login, an ordinary member's
denied settings write, isolated personal workspaces, theme persistence, logout and re-login with another account, session
refresh after a role change, and that lowering `personal_limit` keeps existing customers able to sign in.
<!-- codex: round-2: Google's basic openid, email and profile scopes qualify for a Testing-mode exception that can admit unlisted users. Restrict staging access to the intended testers independently, since personal_limit admits eligible accounts in arrival order and a pinned founder only controls the first managed membership. -->
<!-- codex: round-2: Require the DNS ownership challenge and customer authorization for the founding administrator before enabling any managed domain, as specified by hosted.md step 4. -->
<!-- codex: round-2: A fresh deployment with personal_limit = 1 cannot exercise isolation between two personal workspaces. Provision at least two controlled personal accounts and explicitly account for their persistent memberships when adopting the production policy. -->

**Phase 4: public (approved).** `publish: true` on both hosts, `edge: tunnel`. Before DNS publication:
- the tunnel routes for both hosts in `edge/cloudflared.yaml` ahead of its catch-all 404, connector config revision
  bumped;
  <!-- codex: round-2: Require both routes to target http://edge-proxy-tunnel.edge.svc.cluster.local:8080 and verify all connector replicas have rolled. The existing connector routes mostly target backends directly, which would bypass the new Caddy path and header controls. -->
- Cloudflare zone settings in the module for `specpulse.ai`: Bot Fight Mode off, a cache bypass and no challenge on the
  authentication paths, and the free plan's one rate-limiting rule on `POST /auth/start` (both sign-in and signup
  intents), callbacks exempt. The renderer refuses `edge: direct` for these hosts while their only rate limit is at
  Cloudflare;
  <!-- codex: round-2: Free rate limiting restricts matching fields and does not support the proposed method predicate. Use a supported path-only match for /auth/start, specify the per-IP threshold and supported window, and verify enforcement for both intents, independent client attribution and unaffected callbacks through the tunnel. -->
  <!-- codex: round-2: The module's documented DNS and Access token scopes do not establish permission to manage WAF, cache or bot settings. Verify the required zone-scoped permissions and successful application of each rule while publication remains disabled, before an ordinary DNS apply can expose either host. -->
- the phase 2.5 backup has run on the live data within the last day;
- the Google client moves out of Testing mode with the production policy the owner names.
Then a `tofu plan` showing only the intended records, the apply, and checks from outside the LAN: TLS, OAuth callbacks,
denied paths, and the unchanged `specpulse.chifor.me`.

## Out of scope

The existing `specpulse` namespace and host; the estate Keycloak (`id.chifor.me`); any realm created by hand;
generalising the lost-slot re-clone job.

## Rollback

Ordinary rollback keeps storage and keys:
- an app or Keycloak problem: pin the previous image (or revert the commit); with prune disabled on the Namespace, PVCs
  and Cluster, a revert never deletes data;
  <!-- codex: round-2: Verify backward schema compatibility before re-pinning either image, especially after Keycloak database migrations. Require a pre-upgrade matched backup and full-set recovery when the older version cannot safely open the migrated data. -->
- to stop everything: `suspend: true` on the Kustomizations in Git (a deleted Kustomization would be recreated by the
  root reconciliation), then scale to zero by commit;
  <!-- codex: round-2: Suspended Kustomizations ignore subsequent replica changes in Git. Commit and verify zero replicas before suspension, or scale the live Deployments after suspension and define the resume order. -->
- edge: close the routes first (`publish: false`, then the hosts removed), verify refusal on both listeners while DNS
  caches expire, then remove the records with `tofu apply`; reconcile the UniFi records, tunnel routes, `hostAliases`
  and certificate mounts.
Teardown (data deleted) is a separate, owner-approved step: `qnap-iscsi` volumes are `Retain`, so it also inventories the
released PVs and their LUNs and disposes of them explicitly. A data rollback restores the full phase 2.5 set together.

<!-- codex-review-status: complete -->