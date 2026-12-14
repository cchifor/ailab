# Hosted SpecPulse with Google sign-in on ailab (2026-12-14)

Status: PLAN, for review. Owner decisions in the operator session on 2026-12-13/14: build the private cluster part
first ("go ahead"); `specpulse.ai` is a new zone in our Cloudflare account; PUBLIC exposure of `specpulse.ai` (the app)
and `auth.specpulse.ai` (Keycloak's public sign-in paths only, admin private) is approved; the broker realm stays
`sp-login`. The Google OAuth web client exists (one redirect URI,
`https://auth.specpulse.ai/realms/sp-login/broker/google/endpoint`) and is stored, encrypted, on this branch.

Source: `cchifor/specpulse` PR #112 (`feat/realm-tenancy`, head `db830ac7`, CI green, not merged), whose
`compose.hosted.yaml` and `docs/hosted.md` define the stack. The app image is published only by the normal protected
Publish run after #112 merges. The existing private app at `specpulse.chifor.me` (namespace `specpulse`) is untouched.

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

**D3. Its own Flux Kustomization.** `kubernetes/apps/clusters/ai/specpulse-hosted.yaml` -> path
`./kubernetes/apps/specpulse-hosted`, `dependsOn: databases` (the CNPG CRDs and operator), SOPS decryption, `wait: true`,
`prune: true`. A failing CNPG or Keycloak resource then cannot wedge the shared `apps` layer. The path goes into the
manifest-paths allowlist in the same PR.

**D4. Keycloak as the stack runs it.** Deployment `identity`, 1 replica (no clustering), `strategy: Recreate`, the
pinned image `quay.io/keycloak/keycloak@sha256:37dbaf6f0722c9ec246335f36e1ef8b2e6cb960f7c27e0d8c615121a3d475a85`
(26.7.5), `kc.sh start`, env exactly as `compose.hosted.yaml`: `KC_DB=postgres`, `KC_DB_URL` -> the CNPG `-rw` Service,
`KC_HOSTNAME=https://auth.specpulse.ai`, `KC_HTTP_ENABLED=true`, `KC_PROXY_HEADERS=xforwarded`, `KC_HEALTH_ENABLED=true`,
`KC_HTTP_ACCESS_LOG_ENABLED=false`, `KC_LOG_LEVEL=error`, `KC_BOOTSTRAP_ADMIN_CLIENT_ID=sp-install`, the bootstrap secret
from the `install` key. Probes on 9000 `/health/ready` and `/health/live`. Service `identity` port 8080 only (9000 is not
in the Service). Non-root (uid 1000), no service-account token, `allowPrivilegeEscalation: false`, all capabilities
dropped. Root filesystem writable for now: `kc.sh start` (not `--optimized`) rebuilds at start, which writes under
`/opt/keycloak`. Resources: requests 500m / 1Gi, limit 2Gi.

**D5. Secrets: SOPS files in the namespace directory, generated without being shown.** `specpulse-hosted-google`
(done: `google_id`, `google_secret`); `specpulse-hosted-keys` with `install`, `provision`, `clients`, `root` (each 32
random bytes, hex), written by a sops EDITOR shim that generates them (`secrets.token_hex(32)`); the operator never sees
a value. `policy.toml` is a SOPS key too (`policy`), starting closed: `personal_limit = 0`, no domains, until the
owner names the admission policy. The files live in `kubernetes/apps/specpulse-hosted/` (D3); the Google file is
moved there from `kubernetes/apps/apps/specpulse-hosted/` in the phase 1 PR. Each container mounts only the keys the stack lists for it, as files under
`/run/secrets` (projected `items`), never env, except the two Keycloak needs as env by design (DB password,
bootstrap secret).

**D6. NetworkPolicy: default deny in the namespace, then only:**
- `identity` ingress 8080 from the app pod (phase 2) and from `edge/edge-proxy` (phase 3); 9000 from nobody (kubelet
  probes are host traffic, allowed by Cilium);
- `sp-identity-pg` ingress 5432 from `identity` and its own instances; 8000 from the CNPG operator (status);
- egress: DNS; `identity` -> 5432; `identity` -> 443 to the world (the Google broker's code exchange and JWKS); the app
  pod -> `identity:8080` and 443 to the world (phase 2, scoped later if the stack allows);
- nothing else. Admin console and master realm: `kubectl --context admin@ai port-forward` only, never a host.

## Phases

**Phase 1: database and Keycloak, private (this PR after review).** Namespace, CNPG Cluster, Keycloak Deployment and
Service, NetworkPolicies, the two SOPS Secrets, the Flux Kustomization and allowlist entry. No app image, no edge, no DNS.
Verify:
- CNPG healthy (2/2), Keycloak Ready, 0 restarts.
- Through a port-forward with the forwarded headers set: `/realms/master/.well-known/openid-configuration` names the
  issuer `https://auth.specpulse.ai/realms/master`; only the master realm exists; the `sp-install` client exists.
- From a throwaway pod in another namespace, 8080 and 5432 are refused.

**Phase 2: the app, still with no ingress (after #112 merges and its Publish run gives a digest).**
- One-shot `install` Job, the image pinned by digest. The Job's name carries the digest prefix, so a re-pin is a new Job,
  never a mutated one (the immutable-Job wedge).
- One Deployment `specpulse-hosted`, replicas 1, Recreate, with two containers that share the `control` volume (SQLite
  WAL, uid 10001, the stack asks for one web and one worker in the same pod): `web` (port 8000; `policy`, `clients`,
  `root`; also mounts `customers` at `/data`) and `provision` (`policy`, `clients`, `provision`, `google_id`,
  `google_secret`). PVCs `control` 1Gi and `customers` 20Gi on `qnap-iscsi`. Read-only root, `/tmp` emptyDir, uid 10001.
- `SPECPULSE_UI=all`.
Verify: the installer exits 0; `sp-install` is gone and `sp-provision` holds create-realm; the worker creates `sp-login`
with the Google broker and the app client (redirect `https://specpulse.ai/auth/callback`); `/healthz` with the
configured Host answers 200 inside the pod.

**Phase 3: the edge, LAN-only.** Needs edge changes, reviewed on their own (ADR 0040 amendment):
- **Multi-zone registry.** Today `hostnames.yaml` has one `zone: chifor.me`, the Cloudflare module a single `zone_id`
  and a `zone == "chifor.me"` precondition, and `gateway.py` builds names as `<host>.<zone>`. Add a per-host `zone`
  (default `chifor.me`) and a zone map in the Cloudflare module (`specpulse.ai` = `d1529cf706dc047f91da5c71abe722f6`).
  An apex host (`specpulse.ai` itself) needs a name form the registry does not have today.
- **Certificate.** A second Certificate for `specpulse.ai` and `auth.specpulse.ai` from `letsencrypt-cloudflare`
  (DNS-01; the ClusterIssuer has no zone selector and the token covers all zones of the account), mounted beside the
  `*.chifor.me` one in Caddy.
- **Caddy.** `specpulse.ai` -> the app Service 8000. `auth.specpulse.ai` with `routes_default: 404` and only
  `/realms/sp-[a-z0-9-]+/` and `/resources/` routed to `identity:8080`; `/admin`, `/realms/master`, health and metrics
  are never routed. `uri_guard: true`. Forwarded headers overwritten. No request or response body, query or cookie
  logging on either host.
- **LAN DNS.** UniFi local records for both names -> the VIP (`lan_dns`), so the owner's browser reaches them from the
  LAN before any public DNS record exists. Google never calls `auth.specpulse.ai`; the broker calls Google.
- **The pods must reach the authority over TLS** (the stack's requirement: Keycloak and the web process fetch
  `https://auth.specpulse.ai`). Pods resolve public DNS and would find no record. Options, to be decided in the edge
  review: (a) `cluster_access: true` on `auth.specpulse.ai` plus Talos host entries, which today's validator refuses on a
  host with restricted paths (it would need the cluster tier admitted to the routed paths only); (b) `hostAliases` in
  the two pods to the VIP, plus the cluster tier admitted on that host, same validator question; (c) an in-cluster TLS
  hop. Recommendation: (a), with the validator rule made "cluster tier admitted only where the LAN tier is, never to
  restricted paths".
Verify (owner, from the LAN): one permitted and one denied real Google login, consent screen, signup and returning
login, logout and re-login with another account, as in the stack's doc step 7.

**Phase 4: public.** `exposure: public` on both hosts (approved), Cloudflare DNS records via `just` (tofu apply, plan
first), the edge smoke. Gates before it: a backup of `sp-identity-pg` (the estate's nightly dump covers infra-pg
only: extend it, or a CNPG-native backup) and of the two PVCs (Velero), and the rate limit on sign-in starts the stack's
doc asks for (Caddy has no rate-limit module in our build today: Cloudflare's free-plan rule, or a module, decided in
the edge review).

## Out of scope

The existing `specpulse` namespace and host; the estate Keycloak (`id.chifor.me`); any realm created by hand.

## Rollback

Phase 1-2: delete the Flux Kustomization (prune removes the namespace's objects; the CNPG PVCs go with the Cluster).
Nothing else references them. Phase 3-4: revert the registry change and re-render; `tofu apply` removes the DNS records.

<!-- codex-review-status: pending -->
