# Hosted SpecPulse with Google sign-in on ailab (2026-12-14)

Status: PLAN, finalized after two Codex review rounds and an independent design review. Owner decisions in the operator
session on 2026-12-13/14: build the private cluster part first ("go ahead"); `specpulse.ai` is a new zone in our
Cloudflare account; PUBLIC exposure of `specpulse.ai` (the app) and `auth.specpulse.ai` (Keycloak's public sign-in paths
only, admin private) is approved; the broker realm stays `sp-login`. The Google OAuth web client exists (one redirect
URI, `https://auth.specpulse.ai/realms/sp-login/broker/google/endpoint`) and is stored, encrypted, on this branch.

Source: `cchifor/specpulse` PR #112 (`feat/realm-tenancy`; reviewed at `db830ac7`, now `45c18945`; not merged), whose
`compose.hosted.yaml` and `docs/hosted.md` define the stack. The app image is published only by the normal protected
Publish run after #112 merges. The existing private app at `specpulse.chifor.me` (namespace `specpulse`) is untouched.

The stack's author confirmed on the bus (2026-12-14), and verified on #112 head `45c18945` in an internal-only compose
stack with synthetic origins: Keycloak may start with the final `KC_HOSTNAME` before DNS exists; neither web nor
provision does public OIDC discovery at startup (install and provision use the private `identity:8080`; the broker has
explicit endpoints); PostgreSQL, Keycloak, the installer (exit 0), the worker (created `sp-login` and a customer realm)
and web (`/login` with the right Host) all start with no DNS and no public TLS. Before sign-in, web and Keycloak must
reach the authority over trusted TLS and Keycloak must reach Google.

Each phase is its own PR with its own Codex review. The checklists under each phase are acceptance criteria that PR
must meet; they came out of the plan reviews.

## Decisions

**D1. One environment, born with its final origins.** `SP_ORIGIN=https://specpulse.ai`,
`SP_AUTHORITY=https://auth.specpulse.ai` from the first start, hostname strict. Origins cannot change on a populated
deployment, so a private stage on `*.chifor.me` names would be a second environment (own storage, keys and Google client)
that would still not test this one. This environment stays closed until verified: no ingress (phases 1-2), the LAN and
cluster tiers only (phase 3), then public (phase 4). Accepted cost: the first restore and the first Keycloak upgrade are
rehearsed on this environment's data (restores in an isolated namespace). A staging environment can be added later.

**D2. A dedicated CNPG Cluster `sp-identity-pg`** in namespace `specpulse-hosted`, not a database on `infra-pg`: an
Internet-facing Keycloak should not share an instance, superuser and failure domain with Gitea, Authelia and the estate
Keycloak. Both instances are on the QNAP, like the control plane: two instances give a rolling restart and a fast
failover, not storage availability. No CNPG `Database` CRD: there is one database, created once by `initdb` (the live operator, 1.30.1, has the CRD). The lost-slot re-clone CronJob targets
infra-pg only; here the alerts detect a lost slot and the runbook handles it.

**D3. Three Flux Kustomizations of their own,** independent of `apps` and `databases`, in
`kubernetes/apps/clusters/ai/specpulse-hosted.yaml`, paths `./kubernetes/apps/specpulse-hosted/<part>`,
`dependsOn: infrastructure` (as `databases`: the CNPG operator and CRDs come from the platform repo), SOPS decryption,
`wait: true`:
- `specpulse-hosted-identity` (phase 1): namespace, default-deny and identity policies, CNPG, Keycloak, `install` Secret;
- `specpulse-hosted-install` (phase 2, `dependsOn` identity): `specpulse-hosted-keys`, the install Job's network grants,
  the Job itself (Flux waits for completion);
- `specpulse-hosted-app` (phase 2, `dependsOn` install): the Google Secret, the app's policies, Service and Deployment.
Every object a later layer needs lives in that layer or an earlier one (no deadlock on a fresh reconciliation). Stored
data and its isolation survive any Git change: `kustomize.toolkit.fluxcd.io/prune: disabled` on the Namespace, both PVCs,
the CNPG Cluster, `specpulse-hosted-keys`, `specpulse-hosted-install` and the default-deny policy.

**D4. Keycloak as the stack runs it,** with the env of `compose.hosted.yaml`, `KC_HOSTNAME_STRICT=true` and
`KC_PROXY_TRUSTED_ADDRESSES=10.244.0.0/16`. Forwarded-header trust, decided: pod IPs cannot tell the edge proxy from the
app pod, so trust is the pod CIDR, and D6 narrows 8080 to the edge proxy, the installer and the app pod. With a full-URL
strict hostname, forwarded headers cannot change the issuer or generated URLs, only the recorded client address and
scheme. The internal clients send no forwarded headers (phase 2 checks the code and tests a forged header from the app
pod: issuer and redirect URIs unchanged). Accepted residual: a compromised web container could spoof client addresses
in Keycloak's brute-force detection; it already holds `clients` and `root`.

**D5. Secrets: SOPS, generated once, never shown.** Values are generated by a sops EDITOR shim; nobody sees one.
`install` (phase 1) is generated before Keycloak first starts and is 64 hex characters (the entrypoint refuses fewer than
32). `provision`, `clients`, `root` (32 random bytes each, hex) and `policy` (phase 2). Never re-generated: replacing
`root` breaks encrypted data and sessions, replacing `clients` changes derived client secrets and realm ownership
markers; rotation is its own reviewed runbook. The Google Secret (done) moves into the phase 2 app directory and is not
reconciled in phase 1. Mounted Secret updates do not reach running processes: a policy change is a restart of web and
worker together, a Google credential change a worker restart (a pod-template annotation bumped in the same commit).

**D6. NetworkPolicy: default deny (ingress and egress), then exactly the grants listed per phase.** "The Internet" is
`0.0.0.0/0` except 10/8, 172.16/12, 192.168/16 and 169.254/16 (the existing SpecPulse rule), from the start: tenant-set
repositories and model endpoints must not reach the LAN or the cluster. NetworkPolicy is per pod, so the web and
provision containers share permissions and reachability; their separation is the secret mounts only. The admin console
and the master realm are never on a public host.

**D7. Edge staging state (ADR 0040 amendment, phase 3).** A private host today admits the admin tier only, refuses
`cluster_access`, and gets a public DNS record pointing at the VIP. Add a host field `publish` (default `true`): with
`publish: false` there is no Cloudflare record and no tunnel route. Both new hosts start `exposure: public`,
`edge: tunnel` (explicit), `auth: native`, `access_gated: false`, `cluster_access: true`, `lan_dns: true`,
`publish: false`: reachable on the direct listener from the LAN tier (which includes dev-workers and CI runners, accepted
for sign-in paths that will be public) and the cluster tier, from nowhere else. Phase 4 flips `publish: true`. The
renderer refuses `publish: false` with `edge: direct` or `edge: default` (a later `edge_default: direct` would serve the
WAN), and refuses `edge` other than `tunnel` on these two hosts while their only rate limit is at Cloudflare.

**D8. The pods reach the authority with `hostAliases`** (`auth.specpulse.ai`, and `specpulse.ai` for the app pod, ->
the VIP `192.168.0.51`) plus egress to edge-proxy 8443 and `cluster_access: true` on the hosts. No Talos change: the
registry separates cluster admission (`cluster_access`) from node DNS pinning (today every `cluster_access` host lands
in `lan-hosts.json` `cluster_hosts`, which the Talos modules read), and the phase 3 PR shows both Talos plans unchanged.
The `routes`/`routes_default` allowlist is already allowed with `cluster_access` on a public native host;
`restricted_paths` are not used and the validator is not loosened.

## Phase 1: database and Keycloak, no ingress (first PR after this plan)

Namespace (Pod Security `restricted` enforce/audit/warn, as `specpulse`), CNPG Cluster, PodMonitor, alert coverage,
Keycloak, the `install` Secret, policies, the identity Kustomization and its manifest-paths allowlist entry.
- CNPG: 2 instances, required hostname anti-affinity (as infra-pg), `qnap-iscsi` 10Gi,
  `ghcr.io/cloudnative-pg/postgresql:17.11` (infra-pg's image; the stack was tested on 17.12, same major),
  `bootstrap.initdb` database `identity` owner `identity`, `max_slot_wal_keep_size: 1GB`, `max_wal_size` sized for
  10Gi, explicit requests and a memory limit (the namespace has no LimitRange). Keycloak's password is the
  operator-generated `sp-identity-pg-app` Secret.
- Flux health: a CNPG expression that requires an actual `Ready=True` condition (`exists`, not `filter(...).all`, which
  passes on an empty set); the Kustomization timeout covers the full cold start.
- Alerts: `CNPGVolumeNearlyFull` (`monitoring/cnpg-replication-rules.yaml`) enumerates PVC prefixes and the missing-scrape
  check (`ha-rules.yaml`) covers infra-pg only: both extended to `sp-identity-pg`. PodMonitor with the release label and
  its own name.
- Keycloak: Deployment `identity`, 1 replica, Recreate, image
  `quay.io/keycloak/keycloak@sha256:37dbaf6f0722c9ec246335f36e1ef8b2e6cb960f7c27e0d8c615121a3d475a85` (26.7.5),
  `kc.sh start`; `KC_DB=postgres`, `KC_DB_URL=jdbc:postgresql://sp-identity-pg-rw:5432/identity`,
  `KC_DB_USERNAME=identity`, `KC_DB_PASSWORD` from `sp-identity-pg-app`, `KC_HOSTNAME=https://auth.specpulse.ai`,
  `KC_HOSTNAME_STRICT=true`, `KC_HTTP_ENABLED=true`, `KC_PROXY_HEADERS=xforwarded`,
  `KC_PROXY_TRUSTED_ADDRESSES=10.244.0.0/16`, `KC_HEALTH_ENABLED=true`, `KC_HTTP_ACCESS_LOG_ENABLED=false`,
  `KC_LOG_LEVEL=info` (phase 1 only: no traffic, and the operator needs the startup lines; the phase 2 bootstrap-retirement commit sets it back to `error`, as the stack runs it), `KC_BOOTSTRAP_ADMIN_CLIENT_ID=sp-install`, `KC_BOOTSTRAP_ADMIN_CLIENT_SECRET` from `install`.
  An init container waits for `sp-identity-pg-rw:5432` (bounded); a startupProbe, then readiness `/health/ready` and
  liveness `/health/live` on 9000. The init wait plus the startup budget stay inside the Deployment's
  `progressDeadlineSeconds` and the Kustomization timeout, both set explicitly. Service `identity`, port 8080 only.
  uid 1000, `runAsNonRoot`, seccomp `RuntimeDefault`, no service-account token, no privilege escalation, all
  capabilities dropped, on every container including the init container. Root filesystem writable (`kc.sh start`
  rebuilds under `/opt/keycloak`), `/tmp` emptyDir. Requests 500m / 1Gi, limit 2Gi.
- Policies: `identity` ingress 8080 from nobody yet (so nobody reaches the bootstrap client); 9000 not in the Service
  and admitted to nobody (kubelet probes are host traffic). `identity` egress: DNS, 5432, the Internet (Google's token,
  userinfo and JWKS endpoints). CNPG instances: ingress 5432 from `identity` and from pods labelled
  `cnpg.io/cluster: sp-identity-pg` (instances, join and initdb pods), 8000 from the CNPG operator, 9187 from
  Prometheus; egress 5432 to the same pods, DNS, and the Kubernetes API through a CiliumNetworkPolicy with
  `toEntities: [kube-apiserver]` on 443/6443 (plain NetworkPolicy CIDR grants failed against the API here:
  `apps/ci-rerun-watchdog/api-egress-cilium.yaml`).
Verify:
- 2 instances on different nodes, streaming replication active (`pg_stat_replication`), Keycloak Ready, 0 restarts; a
  controlled switchover, after which Keycloak reconnects; a Keycloak restart keeps the master realm.
- Port-forward: `/realms/master/.well-known/openid-configuration` has the issuer
  `https://auth.specpulse.ai/realms/master`; only master exists; client `sp-install` exists.
- Policies, each with a positive control: from a pod in another namespace and from an unlabelled pod in the namespace,
  8080, 9000 and 5432 are refused; `identity` reaches 5432; the instances replicate; the operator reads status;
  Prometheus scrapes 9187; the new alerts' selectors match.
- Every pod admitted under `restricted`, including the operator's.

## Phase 2: the app, still no ingress (after #112 merges)

- Gate: the merged revision's `compose.hosted.yaml`, `docs/hosted.md` and entrypoint re-read against this plan; the
  Publish run's image checked (`org.opencontainers.image.revision` = the merge commit), pinned by digest for all three
  roles, entrypoint `python -m specpulse.hosted` with `install`, `provision` or `web`; env `SP_ORIGIN`, `SP_AUTHORITY`,
  `SPECPULSE_UI=all`.
- Secrets mount: each role gets exactly its stack-defined files at `/run/secrets/<name>` from its own projected volume,
  mode 0440 with `fsGroup: 10001` on both the Job and the app pod (a root-owned 0400 file is unreadable to uid 10001):
  install `policy clients install provision`; provision `policy clients provision google_id google_secret`; web
  `policy clients root`. The initial `policy` is closed: `personal_limit = 0`, no domains (a non-empty file; the
  entrypoint refuses an empty one).
- Install Job `install-r1` (suffix bumped by hand when a re-run is wanted; the installer is idempotent upstream for
  fresh, repeated and interrupted runs), `backoffLimit` 3, uid 10001, `runAsNonRoot`, seccomp `RuntimeDefault`, no
  privilege escalation, capabilities dropped, read-only root, `/tmp` emptyDir, no service-account token. An interrupted
  install is retried with the ORIGINAL credentials only.
- App Deployment `specpulse-hosted`, replicas 1, Recreate, no service-account token, `runAsNonRoot`, uid 10001,
  `fsGroup: 10001` with `fsGroupChangePolicy: OnRootMismatch` (as the existing app: a recursive change would add group
  bits that `agent/credentials.py` rejects on owner-only keys), seccomp `RuntimeDefault`: containers `web` (port 8000)
  and `provision`, both mounting PVC `control` (RWO, `qnap-iscsi`, 1Gi) at `/control`; `web` also PVC `customers` (RWO,
  20Gi) at `/data`. Read-only roots, a separate `/tmp` emptyDir each, no privilege escalation, capabilities dropped.
  Requests/limits: web 500m/1Gi -> 2/4Gi (it also runs the scheduler across customers), provision 100m/256Mi -> 1/512Mi.
  Readiness `/healthz` with `Host: specpulse.ai`. Service `specpulse-hosted` 8000.
- Policies: `identity` ingress 8080 from the install Job's pods and the app pod; their egress to `identity:8080`; the
  app pod's egress to DNS and the Internet.
- Monitoring: the worker catches reconciliation errors and keeps running, so readiness cannot see a stalled queue. An
  alert on repeated "Provisioning deferred" log lines and on enrollments sustained in `reserved` or `linked` (the
  mechanism, a log-based rule or an exported metric, chosen in the PR).
- Bootstrap retirement: once the Job succeeded, a follow-up commit removes `KC_BOOTSTRAP_ADMIN_*`; Keycloak restarts and
  `sp-install` is NOT recreated.
- Runbooks:
  - empty-database bootstrap, for a rebuild from current Git (which no longer carries the bootstrap env): ingress
    closed, the env re-added by a commit, `install-rN`, then retired again. Rehearsed once, separately from a restore;
  - Keycloak administration: no human administrator exists after install. The console needs its own private path: the
    estate Keycloak's `KC_HOSTNAME_ADMIN` approach with an admin-tier host, or a local trusted TLS proxy with private
    name resolution; decided and tested end to end (a complete console login) in this PR, plus the offline
    `kc.sh bootstrap-admin` recovery, a permanent MFA-protected operator and removal of the temporary one.
Verify: the Job completes; `sp-install` is gone and `sp-provision` holds create-realm; the worker creates `sp-login` with
the Google broker and the app client (redirect `https://specpulse.ai/auth/callback`); both containers start on a fresh
`control` volume (concurrent first-start migrations, WAL locks); the pod is rescheduled once and the data persists; a
populated workspace keeps owner-only modes after a remount; a forged `X-Forwarded-*` from the app pod changes neither the
issuer nor redirect URIs (D4).

## Phase 2.5: offline backup and restore mechanics, before any real sign-in

The stack requires a matched, offline set: ingress closed; web, worker and Keycloak stopped and verified exited; an
encrypted PostgreSQL dump; offline copies of `control` and `customers` (with SQLite journals); the secrets separately;
the image versions and configuration. Its own reviewed runbook PR, with a `just` recipe:
- quiesce in order: commit zero replicas for the app, then Keycloak, wait until both app containers and Keycloak have
  exited (a suspended Kustomization ignores later replica changes in Git, so suspension, if used, comes after the zero
  replicas are applied and verified), and define the resume order;
- the dump runs on the CNPG primary over its local socket (no new 5432 client), encrypted;
- the PVC copies: a CSI snapshot stays on the same NAS and is deleted with its VolumeSnapshot, so the set is also copied,
  encrypted, off the NAS; whichever mechanism is chosen is checked by inspecting the artifacts (the estate's file-level
  backup skips unmounted volumes);
- after publication: a recurring schedule with failure and staleness alerts.
Gate here: a full restore of the set into an isolated namespace that starts and passes SQLite integrity and foreign-key
checks. The membership checks need real members, so they are phase 3's.

## Phase 3: the edge for the LAN and cluster tiers (D7, D8; a separate edge PR, ADR 0040 amendment)

- Registry: hosts keyed by stable identifiers, with `zone` (default `chifor.me`) and `name` (`@` for the apex); resolved
  FQDNs validated unique; existing OpenTofu resource addresses unchanged (the plan shows no change to chifor.me records).
  The Cloudflare module gets a zone map (`specpulse.ai` = `d1529cf706dc047f91da5c71abe722f6`); `dns.tf`'s
  one-record-per-host checks (artifact output and resource preconditions) derive the expected set from the published
  hosts, keep the binding checks, and reject an unpublished record even in a targeted plan. The direct-mode target is
  defined independently of a host's zone (no apex CNAME to itself). Generated DNS and LAN files, the gateway and the
  smoke follow; D8's separation of cluster admission from node pinning, with both Talos plans unchanged.
- Credentials: an unpublished host creates no record, so a plan cannot prove write access. The token's scope (DNS edit on
  all zones of the account, read 2026-12-14; the module README's "chifor.me only" is corrected) and the zone's active
  delegation are checked directly; cert-manager is proven by the issued certificate.
- Certificate `specpulse-ai` for `specpulse.ai` and `auth.specpulse.ai` (DNS-01, `letsencrypt-cloudflare`), issued
  BEFORE the edge DaemonSet rolls. The renderer, `cert-reloader.sh` and `cert-probe.sh` learn a second pair and SNI;
  `EdgeCertExpiringSoon` (`monitoring/edge-proxy-rules.yaml`, today the `edge-wildcard` selector only) and the served
  certificate metrics distinguish each SNI; renewal of each pair is tested independently.
- Caddy upstreams are namespace-qualified (`http://identity.specpulse-hosted.svc.cluster.local:8080`,
  `http://specpulse-hosted.specpulse-hosted.svc.cluster.local:8000`). Policies: the app pod's ingress 8000 and
  `identity`'s 8080 from the `edge` namespace AND `edge-proxy` pod labels; both pods' egress to edge-proxy TCP 8443 (the
  Cilium-translated VIP, as `edge/proxy/cluster-egress.yaml`).
- `specpulse.ai`: the app, with `/healthz` answered 404 at the edge by an explicit, tested matcher (not
  `restricted_paths`, which D8 precludes).
- `auth.specpulse.ai`: `routes_default: "404"`; routed only an anchored allowlist in `sp-login` and
  `sp-[0-9a-f]{32}` realms: the OIDC auth, token, certs, logout and userinfo endpoints, the discovery document,
  `login-actions/`, the `google` and `central` broker login and endpoint paths in their realms, and the
  first-broker-login continuation; plus `^/resources/`. No account console, admin or master path. Exercised with a fresh
  Google identity and an existing one through the actual allowlist. `uri_guard: true`. Forwarded headers overwritten,
  `X-Forwarded-Port: 443` added, Host preserved. Synthetic callback data absent from access and error logs (queries,
  `Location`, `Referer`); no caching, no challenge, no URL rewriting on authentication paths.
- LAN DNS: the gateway's CNAME-to-`edge-vip.lan` pattern; A answers checked, no AAAA; `gateway-state.yaml` committed
  after the hash-bound plan and apply.
- From both pods: resolution, certificate chain and hostname validation, the broker's token exchange and JWKS fetch;
  master and admin paths refused through the VIP for the cluster tier too.
- Before the owner's test: the edge unit and runtime fixtures and the LAN smoke pass; the form POST callback works;
  master and admin paths, ambiguous URIs and an outside source are refused; both global switches (`force_tunnel`,
  `edge_default`) are tested, and the unpublished names are absent from the tunnel listener.
Verify (owner, from the LAN). Access control in this phase is the LAN tier plus the admission policy (Google's Testing
mode does not restrict basic openid/email/profile sign-ins to listed users, and `personal_limit` admits in arrival
order). The owner names a TEST policy first: `personal_limit = 2` for two controlled personal accounts and, only after
the DNS ownership challenge and founder authorization of `docs/hosted.md` step 4, one managed domain the owner controls.
Checks: one permitted and one denied real login, the consent screen and Workspace claims, signup and returning login, an
ordinary member's denied settings write, isolation between the two personal workspaces, theme persistence, logout and
re-login with another account, session refresh after a role change, and that lowering `personal_limit` keeps existing
customers able to sign in. The test memberships persist: the production policy accounts for them.
Then a populated restore rehearsal with the phase 2.5 recipe, in an isolated namespace whose workloads and test browser
resolve the origins to the restored pair only, with the restored scheduler disabled and the live environment checked to
receive no test callbacks: membership counts, founder uniqueness, realm mappings, credential readability, role
enforcement, tickets invalidated before restart, and a real login against the restored set.

## Phase 4: public (approved)

`publish: true` on both hosts, `edge: tunnel`. Before DNS publication:
- tunnel routes for both hosts in `edge/cloudflared.yaml`, ahead of its catch-all 404, targeting
  `http://edge-proxy-tunnel.edge.svc.cluster.local:8080` (never a backend directly, which would bypass Caddy's path and
  header controls); connector config revision bumped; all connector replicas rolled;
- Cloudflare zone settings for `specpulse.ai`, in the module: Bot Fight Mode off; a cache bypass and no challenge on the
  authentication paths; the free plan's rate-limiting rule as a path-only match on `/auth/start` (the free plan has no
  method predicate) with a stated per-IP threshold and supported window, verified for both intents, per-client
  attribution and untouched callbacks through the tunnel. The token has no WAF, cache or bot permissions today: the owner
  adds the zone-scoped permissions, and each rule is applied and verified while publication is still disabled;
- the backup schedule from phase 2.5 running on the live data, with its alerts;
- the Google client out of Testing mode, with the production policy the owner names.
Then a `tofu plan` showing only the intended records, the apply, and checks from outside the LAN: TLS, OAuth callbacks,
denied paths, and the unchanged `specpulse.chifor.me`.

## Out of scope

The existing `specpulse` namespace and host; the estate Keycloak (`id.chifor.me`); any realm created by hand;
generalising the lost-slot re-clone job.

## Rollback

Ordinary rollback keeps storage and keys:
- an app or Keycloak problem: pin the previous image only when it is known to open the current data (Keycloak migrates
  its schema on upgrade): every upgrade takes a matched backup first, and when the older version cannot open migrated
  data the rollback is a full-set restore;
- to stop everything: commit zero replicas and verify them, then `suspend: true` in Git if reconciliation must stop
  (a deleted Kustomization would be recreated by the root reconciliation); resume in the recorded order;
- edge: close the routes first (`publish: false`, then the hosts removed), verify refusal on both listeners while DNS
  caches expire, then remove the records with `tofu apply`; reconcile the UniFi records, tunnel routes, `hostAliases`
  and certificate mounts.
Teardown (data deleted) is a separate, owner-approved step: `qnap-iscsi` volumes are `Retain`, so it inventories the
released PVs and their LUNs and disposes of them explicitly. A data rollback restores the full matched set together.

<!-- codex-review-status: finalized -->
