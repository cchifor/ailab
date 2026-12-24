# ADR 0014 — registry.chifor.me as a pull-through cache for CI base images

**Status:** ACCEPTED (2026-06-22). Zot `sync` (on-demand) added to the `registry_zot` role; runner
`daemon.json` points `registry-mirrors` at `https://registry.chifor.me`. Validated end-to-end by
`cchifor/platform`'s `scripts/ci/verify-registry-mirror.sh` (a real Zot v2.1.2 container, fail-closed
on an internet-less network). Pairs with `cchifor/platform` PR for issue #565.
**Relates to:** ADR 0013 (self-hosted runners — the consumers), ADR 0001 (OpenTofu + Ansible).

## Context
`cchifor/platform` CI builds ~21 Docker images. Their base images are pulled from Docker Hub
**anonymously** (`python:3.13-slim` in 26 Dockerfiles, `node:22-slim`,
`nginxinc/nginx-unprivileged:1.27-alpine`, `busybox`; plus `quay.io/keycloak/keycloak:25.0` and
`mcr.microsoft.com/playwright`). Under load the anonymous pulls hit Docker Hub's rate limit:

```
toomanyrequests: You have reached your unauthenticated pull rate limit.
```

reddening `smoke`/`e2e`/`build`. The only defense was `scripts/ci/with-retry.sh` backoff — a band-aid
that has exhausted its attempts. We already run **Zot** (`registry.chifor.me`, ADR 0013's push/pull
target) but only for *our own* images, not as an upstream cache.

## Decision
Turn `registry.chifor.me` into an **on-demand pull-through cache** for the upstream base images, and
point the runners' container runtime at it as a **mirror** — without hardcoding `registry.chifor.me`
into any Dockerfile `FROM` line (images stay portable; local dev is unaffected).

1. **Zot `sync`, `onDemand: true`, transparent path layout** (`registry_zot/templates/config.json.j2`).
   Three upstreams with **disjoint** `content.prefix` and **no `destination`/`stripPrefix`**, so Zot
   serves each upstream at the exact requested path (`/v2/library/python/...`, `/v2/keycloak/...`,
   `/v2/playwright/...`) — which is what a Docker daemon `registry-mirrors` and a BuildKit
   `[registry."docker.io"] mirrors` require:
   - `quay.io` → `keycloak/**`, and since 2026-12-24 `kubevirt/**` (ADR 0049: the KubeVirt v1.9.1 components,
     which the cluster pulls by digest). The list is `registry_zot_sync_quay_prefixes`, asserted at apply time
     like the docker.io allowlist.
   - `mcr.microsoft.com` → `playwright`, `playwright/**`
   - `registry-1.docker.io` → `library/**`, `nginxinc/**`  (no global `**` — avoids flat-namespace
     ambiguity across upstreams)
2. **Runner daemon mirror** (`github_runner/templates/daemon.json.j2`):
   `"registry-mirrors": ["https://registry.chifor.me"]`. The Docker **daemon** mirror is Docker-Hub-only
   but transparently covers every `docker.io` pull on the **Engine** path (`docker compose build`) —
   the actual 429 source. quay/mcr are mirrored on the **BuildKit** path via config in the platform
   workflows (`build.yml`, `e2e-preflight.yml`), not here.
3. **Upstream auth on the cache (recommended).** On a cache miss Zot pulls from Docker Hub itself,
   copying the *full multi-arch manifest list* per image — anonymous egress exhausts Docker Hub's
   100-pulls/6h limit fast and the cold fetch then 429s (observed during validation). A free Docker
   Hub token on the docker.io upstream (`registry_zot_sync_dockerhub_user` + SOPS
   `registry_sync_dockerhub_token`) lifts the cache's own egress to 200/6h+. Optional but advised.

## Alternatives rejected
- **Hardcode `registry.chifor.me/dockerhub/...` in `FROM`** — couples images to the private registry,
  breaks local dev + portability. ❌
- **`with-retry.sh` backoff as the fix** — masks, doesn't resolve. Kept only as a thin backstop. ❌
- **`docker login docker.io` on the runners** — raises the limit but no caching, no outage resilience. ❌
- **Polled mirroring** — Zot's docs warn against polled Docker Hub mirroring (rate limits, no catalog);
  on-demand is the supported shape.
- **A dedicated `registry:2` proxy cache** — viable fallback if Zot couldn't serve transparent paths;
  validation proved Zot can, so we reuse the registry we already run. ✅

## Consequences
- **Mutable-tag staleness.** On-demand caches a tag's content on first fetch and does not re-pull a
  mutable tag (`:3.13-slim`) without polling (which we don't enable). For CI base images this is an
  acceptable, *more reproducible* trade-off. Manual refresh: see `docs/runbooks/registry-cache.md`.
- **Single point of dependency.** If `registry.chifor.me` is down, the Docker daemon mirror **soft-falls
  back** to Docker Hub directly (degraded, not broken). `with-retry.sh` remains the backstop.
- **Disk.** Cached upstream images share the registry LXC's 64 GiB data disk with our own images; Zot
  `gc`/`dedupe` (already on) bound growth. Watch headroom; bump the `mp0` disk if needed.
- **Contract sync.** The runner `daemon.json` mirror is also encoded in `cchifor/platform`'s
  `infra/runner/provision.sh` and asserted by its `runner-health.yml` canary — keep the two in step.

## Update (2026-06-23) — mirror.gcr.io upstream, catch-all docker.io, retention, 192 GiB

A CI outage exposed three gaps in the original shape; all fixed here (applied live, then committed):

1. **Anonymous Docker Hub 429.** The "soft fallback / `with-retry` backstop" was insufficient: on a
   cache miss Zot pulled Docker Hub **anonymously** and hit `toomanyrequests: unauthenticated pull
   rate limit`, failing CI. Fix: point the **docker.io sync upstream at Google's anonymous Docker
   Hub pull-through `https://mirror.gcr.io`** (primary), with `registry-1.docker.io` as failover.
   mirror.gcr.io serves the **same digests** (digest-pinned pulls match) and has no anon cap, so
   `registry_zot_sync_dockerhub_user` is now optional (it only authenticates the failover path).
2. **Disjoint prefixes were too narrow.** docker.io was `library/**` + `nginxinc/**` only, so the
   platform stacks' other docker.io images (`pgvector`, `grafana`, `prom`, `qdrant`, `valkey`,
   `rustfs`, `curlimages`, `dpage`, …) 404'd on the mirror. Fix: docker.io is now the **catch-all**
   (`"**"`), kept LAST in the registries list; quay.io (`keycloak/**`) and mcr (`playwright*`) keep
   specific prefixes and are listed first, so the "no upstream confusion" guarantee holds via order.
3. **`gc`/`dedupe` did NOT bound growth** (the optimistic bit of the old "Disk" consequence): with no
   retention, one `sha-<commit>` tag accrued per repo per platform `main` build until the 64 GiB
   store hit 100% → blob writes failed (`blob upload unknown` / `provided digest did not match`)
   while reads still served. Fix: a `storage.retention` policy — `strive/**` keeps `latest` + the 100
   most-recently-pushed sha tags (GC reclaims the rest); the mirror/cache repos are explicitly
   **protected** (`deleteUntagged:false`, keep all) so digest-pinned base images are never collected.
   The mp0 data disk was bumped **64 → 192 GiB** for headroom.

## Update (2026-06-28) — strive retention 25 → 100

`registry_zot_strive_keep_recent` was raised **25 → 100**. The count-based depth of 25, at the
measured ~5-6 strive builds/day, only covered ~4 days of `sha-<commit>` history — so it GC-pruned
the **deployed** `sha-b80a376c` build family (9 strive services + 2 workers) out from under the
live ailab pins. The blobs stayed on node caches, so running pods kept working, but every reschedule
hit a registry **404 → ImagePullBackOff** (and wedged the gatekeeper HelmRelease into an
upgrade→rollback loop). A deployed digest that's GC'd is unrecoverable (a bare digest can't be
re-pulled, only rebuilt), and re-pinning forward off a pruned sha can surface newly-required config
— so the retention window must comfortably exceed how far the ailab pin can lag main. 100 sha tags
≈ 2-3 weeks of headroom; still count-based (NOT a time window, which prunes non-deterministically).
Repos sit ~28 tags today, so no immediate disk impact; the 192 GiB disk + `gc`/`dedupe` bound growth.

## Update (2026-09-02) — agentforge/** had no retention policy at all

Deploy blocker: agentforge's `images.yml` build-push started failing at `docker push
registry.chifor.me/agentforge/orchestrator` with `error from registry: blob upload unknown to
registry` on every level-triggered retry from ~14:20Z, while reads still answered 200 — the exact
"full zot store" symptom this ADR's 2026-06-23 update fixed for `strive/**`. Root cause: the
`storage.retention` policies only ever covered `strive/**` explicitly; the `**` catch-all
(deliberately `deleteUntagged:false`, keep all — it protects the mirror/cache repos' digest-pinned
base images from GC) matches *everything else*, including the four `agentforge/**` repos
(orchestrator, sandbox, p1-worker, agentforge-platform), and none of it was ever reclaimed: the
registry API listed 184/184/183/240 tags across the four repos at incident time. The four repos do
NOT all push the same tag shape (re-checked live via `GET /v2/agentforge/<repo>/tags/list` for all
four repos on 2026-09-02, after a review round found the first draft of this policy covered only
three of the four): orchestrator, sandbox and p1-worker (agentforge's `images.yml`:
`VER=$(git rev-parse --short HEAD)`, `docker push ${repo}:${VER}` + `${repo}:latest`) push one
bare `<short-sha>` tag (no `sha-` prefix — a different shape from strive's `sha-<commit>`) plus
`latest` per engine merge; agentforge-platform (`agentforge-platform/images.yml`: `docker push
"$IMAGE:${{ github.sha }}"` + `"$IMAGE:${{ steps.sha.outputs.short }}"`) pushes BOTH the full
40-hex `github.sha` tag and the short-sha tag per build, and never pushes `latest` at all — the
live check found 240 tags = 120 full-sha + 120 short-sha, no `latest`.

Fix: a dedicated `agentforge/**` retention policy in `config.json.j2`, placed **before** the `**`
catch-all (Zot evaluates `storage.retention.policies` in list order, same as the existing
`strive/**` policy) — `deleteUntagged: true`, keeps `^latest$` and, under the new
`registry_zot_agentforge_keep_recent` (default **40**) knob, the most-recently-pushed tags
matching EITHER `^[0-9a-f]{7,12}$` (the short-sha shape all four repos push) OR `^[0-9a-f]{40}$`
(agentforge-platform's additional full-sha tag) — two separate `mostRecentlyPushedCount` rules
under the same knob rather than one merged pattern, so a build's two tags each get their own
40-deep window instead of splitting one shared window in half. Same digest-pin / un-rollback-able
reasoning as `registry_zot_strive_keep_recent` (the deployed ailab / agentforge-platform pins
reference these images by digest; a GC'd digest can only be rebuilt, not re-pulled) — 40 covers
the current + previous pin per repo plus deep rollback headroom. Count-based, not a time window,
for the same non-determinism reason as the strive knob. See `docs/runbooks/registry-cache.md`
"Disk / retention" for the operator-facing summary and the immediate-unblock steps (grow the disk
/ delete old tags by hand) this ADR update does not itself perform — this is a role change only;
the operator applies it (`ansible-playbook ansible/registry.yml`).

## Update (2026-09-26) — docker.io is an allowlist again, never `**` (ailab#420)

The 2026-06-23 catch-all (`"**"`) also matched the namespaces this registry **publishes**
(`strive/**`, `agentforge/**`, `testpool/**`, `trueswarm*/**`, `muse-stream/**`). Every tag lookup
of our own images then started an on-demand docker.io sync for an image that cannot exist upstream
(9,036 `failed to sync image` on 2026-09-26, almost all `strive/*`), and a sync that never settled
wedged every later read of that reference (`image already demanded, waiting on channel`): tag
manifest reads hung while `/v2/` and `tags/list` stayed green, failing platform builds and the
`ailab-pins` gate (cchifor/platform#788). A restart clears it for hours, not for good.

An explicit allowlist fixed it on 2026-08-26, but it was applied by hand, and the role's next
render (2026-09-25) silently reverted it. It now lives in the role:
`registry_zot_sync_dockerhub_prefixes` (every namespace in the store plus every docker.io reference
in the platform and ailab repos), with `registry_zot_local_namespaces` asserted disjoint at apply
time and both pinned by `scripts/tests/test_registry_zot_sync_allowlist.py`.

**Accepted cost:** a docker.io namespace missing from the list 404s on the mirror and falls back to
anonymous Docker Hub, i.e. the pre-2026-06-23 failure mode, now for NEW dependencies only. The
remedy is one line in `defaults/main.yml` plus `just registry`.
