# Hosted SpecPulse with Google sign-in on ailab (2026-12-14)

## Codex Review

- The final origins, dedicated identity database, isolated Flux reconciliation and single-pod SQLite topology are sound choices. The web and worker secret lists match PR #112.
- The proposed default-deny policies block essential CNPG, installer, application ingress and authority traffic. Resolve these before implementing the respective phases.
- Phase 2 needs explicit startup ordering, the hosted entrypoint, persistent volume permissions and an installer recovery procedure.
- Phase 3 conflicts with the current private-host and DNS contracts. The existing tunnel connector, certificate reloader and DNS tooling also need changes before the new hosts can work reliably.
- Public rollout needs a tested, consistent recovery set, stronger authentication and isolation checks, and a rollback procedure that preserves customer data.

Status: PLAN, for review. Owner decisions in the operator session on 2026-12-13/14: build the private cluster part
first ("go ahead"); `specpulse.ai` is a new zone in our Cloudflare account; PUBLIC exposure of `specpulse.ai` (the app)
and `auth.specpulse.ai` (Keycloak's public sign-in paths only, admin private) is approved; the broker realm stays
`sp-login`. The Google OAuth web client exists (one redirect URI,
`https://auth.specpulse.ai/realms/sp-login/broker/google/endpoint`) and is stored, encrypted, on this branch.

Source: `cchifor/specpulse` PR #112 (`feat/realm-tenancy`, head `db830ac7`, CI green, not merged), whose
`compose.hosted.yaml` and `docs/hosted.md` define the stack. The app image is published only by the normal protected
Publish run after #112 merges. The existing private app at `specpulse.chifor.me` (namespace `specpulse`) is untouched.
<!-- codex: Recheck the hosted contract against the merged revision and verify the published image's OCI revision and digest before pinning all three application roles. -->

## Decisions

**D1. One environment, born with its final origins.** `SP_ORIGIN=https://specpulse.ai`,
`SP_AUTHORITY=https://auth.specpulse.ai` from the first start. The stack's own doc: changing the origins on a populated
deployment invalidates stored issuers and client redirects. So a private stage on `*.chifor.me` names would be a SECOND
environment (its own storage, keys and Google client, which the owner would have to create), not a step of this one.
Instead the one environment stays closed until it is verified: no ingress (phase 1-2), then LAN-only through the edge
(phase 3), then public (phase 4). `auth.specpulse.ai` is a subdomain of the app host, the pair the stack has supported
from the start. A separate staging environment can be added later if it is ever wanted.

**D2. A dedicated CNPG Cluster, not a database on `infra-pg`.** This Keycloak faces the Internet. Its database should
not share an instance, superuser and failure domain with Gitea, Authelia and the estate's Keycloak. `sp-identity-pg` in
namespace `specpulse-hosted`: 2 instances, `qnap-iscsi`, 10Gi, `ghcr.io/cloudnative-pg/postgresql:17.11` (infra-pg's
image; the stack was tested on 17.12, same major), `bootstrap.initdb` database `identity` owner `identity`. Keycloak's
password is the operator-generated `sp-identity-pg-app` Secret, so there is no `postgres` SOPS secret. No CNPG
`Database` CRD (the operator is 1.24.1; see the databases kustomization's note).
<!-- codex: Require hostname anti-affinity for the two instances as infra-pg does. Both clusters still share the QNAP and its outage risk. -->
<!-- codex: Set a WAL retention budget for the 10Gi volumes and monitor replication and free space. CNPG 1.24.1 can report two Ready instances with a lost replication slot, and the existing automatic reclone job targets infra-pg. -->

**D3. Its own Flux Kustomization.** `kubernetes/apps/clusters/ai/specpulse-hosted.yaml` -> path
`./kubernetes/apps/specpulse-hosted`, `dependsOn: databases` (the CNPG CRDs and operator), SOPS decryption, `wait: true`,
`prune: true`. A failing CNPG or Keycloak resource then cannot wedge the shared `apps` layer. The path goes into the
manifest-paths allowlist in the same PR.
<!-- codex: The external platform repo installs CNPG. Depending on databases provides an indirect readiness gate but also blocks hosted fixes during unrelated infra-pg failures. -->
<!-- codex: Add a CNPG Ready condition healthCheckExpr and a bootstrap-sized timeout as in clusters/ai/databases.yaml. Flux's generic health assessment does not understand this CRD. -->

**D4. Keycloak as the stack runs it.** Deployment `identity`, 1 replica (no clustering), `strategy: Recreate`, the
pinned image `quay.io/keycloak/keycloak@sha256:37dbaf6f0722c9ec246335f36e1ef8b2e6cb960f7c27e0d8c615121a3d475a85`
(26.7.5), `kc.sh start`, env exactly as `compose.hosted.yaml`: `KC_DB=postgres`, `KC_DB_URL` -> the CNPG `-rw` Service,
`KC_HOSTNAME=https://auth.specpulse.ai`, `KC_HTTP_ENABLED=true`, `KC_PROXY_HEADERS=xforwarded`, `KC_HEALTH_ENABLED=true`,
`KC_HTTP_ACCESS_LOG_ENABLED=false`, `KC_LOG_LEVEL=error`, `KC_BOOTSTRAP_ADMIN_CLIENT_ID=sp-install`, the bootstrap secret
from the `install` key. Probes on 9000 `/health/ready` and `/health/live`. Service `identity` port 8080 only (9000 is not
in the Service). Non-root (uid 1000), no service-account token, `allowPrivilegeEscalation: false`, all capabilities
dropped. Root filesystem writable for now: `kc.sh start` (not `--optimized`) rebuilds at start, which writes under
`/opt/keycloak`. Resources: requests 500m / 1Gi, limit 2Gi.
<!-- codex: Include KC_DB_USERNAME=identity and the database path in jdbc:postgresql://sp-identity-pg-rw:5432/identity. Map the generated password and install key to KC_DB_PASSWORD and KC_BOOTSTRAP_ADMIN_CLIENT_SECRET respectively. -->
<!-- codex: Account for database bootstrap, the Keycloak rebuild and schema migrations with a startup probe and bounded database readiness wait. Compose explicitly waits for a healthy database before starting Keycloak. -->

**D5. Secrets: SOPS files in the namespace directory, generated without being shown.** `specpulse-hosted-google`
(done: `google_id`, `google_secret`); `specpulse-hosted-keys` with `install`, `provision`, `clients`, `root` (each 32
random bytes, hex), written by a sops EDITOR shim that generates them (`secrets.token_hex(32)`); the operator never sees
a value. `policy.toml` is a SOPS key too (`policy`), starting closed: `personal_limit = 0`, no domains, until the
owner names the admission policy. The files live in `kubernetes/apps/specpulse-hosted/` (D3); the Google file is
moved there from `kubernetes/apps/apps/specpulse-hosted/` in the phase 1 PR. Each container mounts only the keys the stack lists for it, as files under
`/run/secrets` (projected `items`), never env, except the two Keycloak needs as env by design (DB password,
bootstrap secret).
<!-- codex: The executable reads /run/secrets/policy literally. Project the TOML there and use distinct projected volumes per role with restrictive modes readable by the intended UID. -->
<!-- codex: Generate keys only once and document recovery and rotation separately. Replacing root breaks existing encrypted data and sessions, while replacing clients changes derived client secrets and realm ownership markers. -->
<!-- codex: Plan a coordinated web and worker restart for policy changes and a worker restart for Google credential changes. Updating mounted Secrets alone leaves the running processes on their startup configuration. -->

**D6. NetworkPolicy: default deny in the namespace, then only:**
- `identity` ingress 8080 from the app pod (phase 2) and from `edge/edge-proxy` (phase 3); 9000 from nobody (kubelet
  probes are host traffic, allowed by Cilium);
  <!-- codex: The installer is a separate pod and needs both egress to identity:8080 and matching identity ingress. The installer and worker use the hardcoded internal HTTP endpoint for master tokens, signing keys and administration. -->
  <!-- codex: Add the application's ClusterIP Service and allow TCP 8000 ingress from the edge namespace AND edge-proxy pod labels in phase 3. Default deny otherwise blocks Caddy. -->
- `sp-identity-pg` ingress 5432 from `identity` and its own instances; 8000 from the CNPG operator (status);
  <!-- codex: Allow CNPG instance and bootstrap pods outbound replication and base backups on 5432 plus Kubernetes API access for their instance managers. Verify the selectors cover the generated join and initdb pods under Cilium. -->
  <!-- codex: If using the estate's replication alerts, add a release-labelled PodMonitor with a distinct name and admit monitoring traffic on 9187. Include an explicit database ingress grant for whichever backup client is selected. -->
- egress: DNS; `identity` -> 5432; `identity` -> 443 to the world (the Google broker's code exchange and JWKS); the app
  pod -> `identity:8080` and 443 to the world (phase 2, scoped later if the stack allows);
  <!-- codex: The VIP is translated by Cilium to edge-proxy pods on TCP 8443. Both identity and the application pod need that specific egress grant, following edge/proxy/cluster-egress.yaml, before authority TLS can work. -->
  <!-- codex: Apply the existing SpecPulse private and link-local address exclusions to public HTTPS egress from the start. Customer-configured repositories and model endpoints make unrestricted internal HTTPS access especially risky. -->
  <!-- codex: NetworkPolicy applies to the whole pod, so web also reaches the worker's internal administration endpoint and the worker inherits web's outbound permissions. Record this shared trust boundary and preserve the separate secret mounts. -->
- nothing else. Admin console and master realm: `kubectl --context admin@ai port-forward` only, never a host.
  <!-- codex: After installation no human administrator exists by default. Document the private offline bootstrap-admin recovery procedure, MFA operator creation and temporary account removal, and verify console redirects work with the fixed public hostname. -->

## Phases

**Phase 1: database and Keycloak, private (this PR after review).** Namespace, CNPG Cluster, Keycloak Deployment and
Service, NetworkPolicies, the two SOPS Secrets, the Flux Kustomization and allowlist entry. No app image, no edge, no DNS.
<!-- codex: Apply the restricted Pod Security labels used by the existing namespaces and specify RuntimeDefault seccomp and non-root settings. Validate the rendered manifests and admission of the operator-generated pods. -->
<!-- codex: Only the bootstrap credential and database password are consumed in phase 1. Consider deferring reconciliation of the Google Secret until phase 2 and minimize the time the privileged bootstrap client remains active. -->
Verify:
- CNPG healthy (2/2), Keycloak Ready, 0 restarts.
  <!-- codex: Verify actual streaming replication, separate node placement and Keycloak reconnection after a controlled switchover. Check that the generated app Secret works and the master realm persists through a restart. -->
- Through a port-forward with the forwarded headers set: `/realms/master/.well-known/openid-configuration` names the
  issuer `https://auth.specpulse.ai/realms/master`; only the master realm exists; the `sp-install` client exists.
- From a throwaway pod in another namespace, 8080 and 5432 are refused.
  <!-- codex: Also test an unselected pod inside the namespace, management port 9000 and positive connectivity from allowed workloads. Policy drops can time out, so distinguish a denied connection from an unhealthy backend. -->

**Phase 2: the app, still with no ingress (after #112 merges and its Publish run gives a digest).**
- One-shot `install` Job, the image pinned by digest. The Job's name carries the digest prefix, so a re-pin is a new Job,
  never a mutated one (the immutable-Job wedge).
  <!-- codex: Override the image entrypoint with python -m specpulse.hosted and pass install, provision or web as the respective argument. All three require both origins, and install requires exactly policy, clients, install and provision under /run/secrets. -->
  <!-- codex: Flux wait does not order resources within one reconciliation. Gate the Job on healthy identity and the Deployment on successful installation, including during a fresh rebuild, or the worker exits during its initial authentication. -->
  <!-- codex: A digest suffix misses same-image Job template changes and reruns the installer on every upgrade. Define an explicit retry or revision mechanism and test interrupted installation with the original credentials, including rejection of a mismatched worker credential. -->
- One Deployment `specpulse-hosted`, replicas 1, Recreate, with two containers that share the `control` volume (SQLite
  WAL, uid 10001, the stack asks for one web and one worker in the same pod): `web` (port 8000; `policy`, `clients`,
  `root`; also mounts `customers` at `/data`) and `provision` (`policy`, `clients`, `provision`, `google_id`,
  `google_secret`). PVCs `control` 1Gi and `customers` 20Gi on `qnap-iscsi`. Read-only root, `/tmp` emptyDir, uid 10001.
  <!-- codex: Mount the same filesystem at /control in both containers, use ReadWriteOnce block-backed PVCs and set fsGroup 10001 for writable roots. Verify concurrent first-start migrations, WAL locking and persistence through rescheduling. -->
  <!-- codex: Give each container a separate writable /tmp and disable service-account token mounting for the Deployment and Job. Preserve the existing app's non-root, dropped-capability and privilege-escalation restrictions. -->
  <!-- codex: Specify resource requests and limits for PostgreSQL, web and provision plus storage alerts. The existing SpecPulse deployment already needed a higher memory limit for analysis, and hosted web also runs the scheduler across customers. -->
- `SPECPULSE_UI=all`.
Verify: the installer exits 0; `sp-install` is gone and `sp-provision` holds create-realm; the worker creates `sp-login`
with the Google broker and the app client (redirect `https://specpulse.ai/auth/callback`); `/healthz` with the
configured Host answers 200 inside the pod.
<!-- codex: Configure the web readiness probe with Host specpulse.ai. The endpoint only queries the registry, so independently verify worker reconciliation and monitor persistent reserved or linked enrollments and provisioning failures. -->

**Phase 3: the edge, LAN-only.** Needs edge changes, reviewed on their own (ADR 0040 amendment):
<!-- codex: Define the staging exposure explicitly. Current private hosts admit only the admin tier, reject cluster_access and generate public DNS-only A records pointing at the VIP, so an unrelated DNS apply could publish the names early. -->
- **Multi-zone registry.** Today `hostnames.yaml` has one `zone: chifor.me`, the Cloudflare module a single `zone_id`
  and a `zone == "chifor.me"` precondition, and `gateway.py` builds names as `<host>.<zone>`. Add a per-host `zone`
  (default `chifor.me`) and a zone map in the Cloudflare module (`specpulse.ai` = `d1529cf706dc047f91da5c71abe722f6`).
  An apex host (`specpulse.ai` itself) needs a name form the registry does not have today.
  <!-- codex: Use stable registry identifiers distinct from DNS names, validate unique resolved FQDNs and preserve existing OpenTofu resource addresses. Update both artifact and per-record preconditions, generated DNS and LAN files, gateway reconciliation and smoke coverage together. -->
  <!-- codex: Define the direct-mode target independently of the host's zone to avoid an apex CNAME pointing to itself. Pin these hosts to tunnel initially and test the global mode switches without changing existing chifor.me records. -->
  <!-- codex: The Cloudflare module README scopes its DNS token to chifor.me. Verify separate OpenTofu and cert-manager permissions for the active, delegated specpulse.ai zone before relying on either. -->
- **Certificate.** A second Certificate for `specpulse.ai` and `auth.specpulse.ai` from `letsencrypt-cloudflare`
  (DNS-01; the ClusterIssuer has no zone selector and the token covers all zones of the account), mounted beside the
  `*.chifor.me` one in Caddy.
  <!-- codex: Wait for issuance before rolling the shared DaemonSet. The renderer loads one pair, cert-reloader.sh hashes only /certs and cert-probe.sh checks one chifor.me SNI, so extend all three and test independent renewal without disrupting existing hosts. -->
- **Caddy.** `specpulse.ai` -> the app Service 8000. `auth.specpulse.ai` with `routes_default: 404` and only
  `/realms/sp-[a-z0-9-]+/` and `/resources/` routed to `identity:8080`; `/admin`, `/realms/master`, health and metrics
  are never routed. `uri_guard: true`. Forwarded headers overwritten. No request or response body, query or cookie
  logging on either host.
  <!-- codex: Quote routes_default as "404" for the validator and anchor both regexes. The actual realm names are sp-login and sp- followed by 32 lowercase hex digits, and a whole-realm prefix also exposes account endpoints beyond sign-in. -->
  <!-- codex: Explicitly keep the application's /healthz private. The proposed catch-all app backend currently forwards it. -->
  <!-- codex: The existing edge_upstream snippet omits X-Forwarded-Port. Set it to 443, preserve Host, and verify forwarded and identity header handling on both listeners. -->
  <!-- codex: Existing log filters redact request URI queries but do not cover every Location or Referer value. Check synthetic callback data against access and error logs and disable caching, challenge pages and URL rewriting on authentication paths. -->
- **LAN DNS.** UniFi local records for both names -> the VIP (`lan_dns`), so the owner's browser reaches them from the
  LAN before any public DNS record exists. Google never calls `auth.specpulse.ai`; the broker calls Google.
  <!-- codex: Use the gateway's CNAME to edge-vip.lan pattern, verify A resolution and absence of AAAA answers, and commit gateway-state.yaml after the hash-bound plan and apply. -->
- **The pods must reach the authority over TLS** (the stack's requirement: Keycloak and the web process fetch
  `https://auth.specpulse.ai`). Pods resolve public DNS and would find no record. Options, to be decided in the edge
  review: (a) `cluster_access: true` on `auth.specpulse.ai` plus Talos host entries, which today's validator refuses on a
  host with restricted paths (it would need the cluster tier admitted to the routed paths only); (b) `hostAliases` in
  the two pods to the VIP, plus the cluster tier admitted on that host, same validator question; (c) an in-cluster TLS
  hop. Recommendation: (a), with the validator rule made "cluster tier admitted only where the LAN tier is, never to
  restricted paths".
  <!-- codex: The proposed allowlist uses routes, which the validator already permits with cluster_access on public native hosts. The staging blocker is private exposure, so avoid weakening the general restricted_paths safeguard. -->
  <!-- codex: Talos entries affect every pod and require rollout across node configurations. For two callers, compare scoped hostAliases with the operational cost of a cluster-wide DNS change and retain the same source-tier checks. -->
  <!-- codex: From both workloads verify authority resolution, certificate chain and hostname validation, broker token exchange and JWKS retrieval. Keep the master and administration endpoints inaccessible through the VIP even to cluster sources. -->
Verify (owner, from the LAN): one permitted and one denied real Google login, consent screen, signup and returning
login, logout and re-login with another account, as in the stack's doc step 7.
<!-- codex: The initial policy admits nobody new. Obtain an explicit test policy and enable the intended Google consent audience first, verifying domain ownership and founder authorization for managed accounts. -->
<!-- codex: Complete step 7 with verified Workspace claims, denied ordinary-member settings writes, isolated personal workspaces and theme persistence. Include session refresh after a role change and verify that lowering personal_limit leaves existing customers able to sign in. -->
<!-- codex: Run the edge unit and runtime fixtures plus LAN smoke before publication. Test the form POST callback, denied master and administration paths, ambiguous URI rejection and refusal of external sources during staging. -->

**Phase 4: public.** `exposure: public` on both hosts (approved), Cloudflare DNS records via `just` (tofu apply, plan
first), the edge smoke. Gates before it: a backup of `sp-identity-pg` (the estate's nightly dump covers infra-pg
only: extend it, or a CNPG-native backup) and of the two PVCs (Velero), and the rate limit on sign-in starts the stack's
doc asks for (Caddy has no rate-limit module in our build today: Cloudflare's free-plan rule, or a module, decided in
the edge review).
<!-- codex: The checked-in edge/cloudflared.yaml still lists individual host routes ending in a catch-all 404. Add both tunnel routes to edge-proxy-tunnel and bump the connector config revision before DNS publication, or verify an independently deployed catch-all. -->
<!-- codex: Specify edge: tunnel, auth: native and access_gated: false for both public hosts. A Cloudflare rate limit only protects proxied traffic, so ensure a later direct-mode switch cannot silently bypass this gate. -->
<!-- codex: Cover POST /auth/start for both signin and signup intents and verify the limit with real client attribution while exempting callbacks from challenges. Confirm the selected Cloudflare plan supports the required rule. -->
<!-- codex: The hosted recovery contract requires closed ingress and stopped web, worker and Keycloak for coordinated encrypted PostgreSQL and SQLite backups including journals, plus separately protected secrets and image versions. Independent nightly copies can disagree about realm membership. -->
<!-- codex: Verify the backup mechanism actually captures both offline PVCs. The estate's filesystem backup pattern skips unmounted volumes, so use supported offline snapshots or a controlled read-only holder and inspect the resulting backup artifacts. -->
<!-- codex: Rehearse an isolated restore before opening traffic, checking SQLite integrity and foreign keys, founder uniqueness, realm mappings and credential readability. Invalidate restored tickets and verify role enforcement and a real login before cutover. -->
<!-- codex: Review an OpenTofu plan showing only intended record changes and test both hosts from outside the LAN after publication, including OAuth callbacks, TLS, denied paths and the unchanged private specpulse.chifor.me host. -->

## Out of scope

The existing `specpulse` namespace and host; the estate Keycloak (`id.chifor.me`); any realm created by hand.

## Rollback

Phase 1-2: delete the Flux Kustomization (prune removes the namespace's objects; the CNPG PVCs go with the Cluster).
<!-- codex: Namespace pruning is destructive teardown and the root Flux reconciliation can recreate a manually deleted Kustomization. Preserve storage and keys during ordinary rollback, use a Git-managed suspension or compatible image rollback, and reserve teardown for confirmed disposable data. -->
<!-- codex: qnap-iscsi uses Retain. Inventory released PVs and their underlying LUNs and document explicit recovery or secure disposal, since deleting claims does not erase the stored data. -->
Nothing else references them. Phase 3-4: revert the registry change and re-render; `tofu apply` removes the DNS records.
<!-- codex: Close routes first and verify denial through both listeners while DNS caches expire. Reconcile UniFi state, connector routes, pod or Talos name overrides and certificate mounts as applicable, preserving the complete recovery set for any data rollback. -->

<!-- codex-review-status: complete -->