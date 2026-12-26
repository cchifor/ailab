# ADR 0015 — Headlamp Flux plugin (its "safe-ops" RBAC ended 2026-12-26)

**Status:** ENDED 2026-12-26 for the write role (point 2 of the decision); the plugin and the edge gate (points 1 and 3)
stay. **The rule now: Headlamp only reads.** Its ServiceAccount has `get`, `list` and `watch`, reads no Secret, and
changes nothing. Reason: a console is for looking, and everybody behind its login shares one account. Who changes a Flux
object decides what Flux applies, so that belongs to a reviewed commit or to the operator's own context. What to do instead of
a button is in "Instead of the buttons" below, and only there. Held by `scripts/tests/test_headlamp_built_rights.py` (what
kustomize builds) and `scripts/tests/test_headlamp_rights.py` (the files).
Original status: ACCEPTED (2026-06-30), the Headlamp **Flux** plugin (v0.6.0) in the existing in-cluster Headlamp, with a
right to `patch` Flux objects for reconcile, suspend, resume and force. Plan:
`plans/2026-06-30-flux-ui-headlamp-plugin-plan.md`; evaluation:
`docs/superpowers/specs/2026-06-30-flux-ui-headlamp-plugin-design.md`. Both are records of that day.
**Relates to:** ADR 0006 (Talos+Flux), ADR 0012 (Authelia SSO), ADR 0007 (exposure/MFA roadmap), ADR 0014
(Zot registry — the plugin image is mirrored there).

## Instead of the buttons
The plugin reads as before: the lists, the state, the conditions, the events and the inventory of a Kustomization. It has no
switch for its buttons, so they are still drawn, and the API server refuses what they ask for. **Suspend, Resume and Force**
show the refusal in a red message. The **Sync** buttons do not: at most "Starting sync" appears, and then nothing more.
Nothing was started.

| Button | Instead |
|---|---|
| Sync | `flux --context admin@ai reconcile kustomization <name> -n flux-system`; for a HelmRelease `flux --context admin@ai reconcile helmrelease <name> -n <namespace>` |
| Sync with source | the same command with `--with-source` |
| Suspend, Resume | A stop that has to last is a commit: `spec.suspend: true` in the object's file, and a commit that takes it out. For minutes: `flux --context admin@ai suspend kustomization <name> -n flux-system`, and the same with `resume`. The next apply of `flux-system` ends a stop made that way; the form that holds until it is resumed is in `docs/runbooks/relay-researcher-qualification-campaign.md`, "Suspending a Kustomization" |
| Force | A commit: `spec.force: true` in the Kustomization's file. Once, for a HelmRelease: `flux --context admin@ai reconcile helmrelease <name> -n <namespace> --force` |

Without the flux command, a sync is one annotation: `kubectl --context admin@ai -n flux-system annotate --overwrite
kustomization/<name> reconcile.fluxcd.io/requestedAt="$(date -u +%Y-%m-%dT%H:%M:%SZ)"`.

A narrower right in the console, only the two fields of a sync and a stop and held by an admission policy, can come later
with a decision of its own.

## Context (2026-06-30)
The lab GitOps's on Flux v2.8.8 but had no web UI for Flux (sync state, events, reconcile/suspend). PR #20
deployed **Headlamp** read-only behind Cloudflare Access (`k8s.chifor.me`) and explicitly deferred "the
Headlamp Flux plugin". A 2026 agentic eval confirmed the Headlamp Flux plugin as the best fit for this lab
(reuses the deployed UI + exposure + tile) vs the first-party **Flux Operator Web UI** (graduation path),
**Weave GitOps** (EOL after Weaveworks' 2024 shutdown), and **Capacitor** (legacy, no release since Jan 2025).

Headlamp runs with `config.unsafeUseServiceAccountToken: true` — every Cloudflare-Access'd browser acts as the
single `headlamp` ServiceAccount, which was bound only to the read-only `headlamp-readonly` ClusterRole. The
Flux plugin's actions (reconcile = patch `reconcile.fluxcd.io/requestedAt`; suspend/resume = patch
`spec.suspend`; force = patch the force annotation / `spec.force`) are all Kubernetes **PATCH** calls, which
403 under a read-only role.

## Decision
1. **Deliver the plugin GitOps-natively.** An `initContainer` copies the pinned, **Zot-mirrored** plugin image
   (`registry.chifor.me/headlamp-k8s/headlamp-plugin-flux@sha256:055377…`, mirrored from
   `ghcr.io/headlamp-k8s/headlamp-plugin-flux:v0.6.0`, multi-arch index digest) into a shared `emptyDir`
   mounted at `config.pluginsDir: /build/plugins` in both containers. Stateless (re-seeds on restart), pinned,
   and hermetic at pod-pull time (the kubelet pulls from Zot on the LAN, anon). Allowed under the namespace's
   **baseline** PSA (a root copy + `chown 100:101`); a future `restricted` PSA would require a baked image.
2. **A write role of its own. ENDED 2026-12-26.** ClusterRole `headlamp-flux-safeops`, bound to the same account, gave
   `patch` on `kustomizations`, `helmreleases` and the `source` group's repositories. It and its file `rbac-flux.yaml` are
   gone, and Flux prunes both objects. What the account reads is in `kubernetes/apps/apps/headlamp/rbac.yaml`: API groups by
   name and no Secrets, so the plugin shows no object list of a HelmRelease.
3. **Keep the existing edge gate.** No exposure change: `k8s.chifor.me` + Cloudflare Access already gates the whole Service.
   The Homepage tile says "read-only" again.

## Alternatives rejected
- **Flux Operator Web UI now** — strongest dedicated Flux UI with `flux-web-user`/`flux-web-admin` +
  `SelfSubjectAccessReview` per-user gating, but requires adopting the Flux Operator and exposing a second
  SSO-fronted app. Recorded as the graduation path. ⏸
- **Weave GitOps / Capacitor** — EOL / legacy; unpatched-CVE or staleness risk once exposed. ❌
- **`update` verb / notification write / image-automation GVKs** — broader than the plugin needs; dropped. ❌
- **Per-user OIDC for Headlamp now** — correct end-state for per-user audit/least-privilege, but a larger
  change (apiserver OIDC + group→role wiring); deferred as a graduation path. ⏸
- **An admission policy that limits the patch to the fields of a sync and a stop** — put off in 2026-06, and not a part of
  the change of 2026-12-26 either: the right went away as a whole. ⏸

## Consequences
- **One account for everybody.** There is no identity per person: the API server's audit log shows the shared `headlamp`
  account, whoever sits at the browser. Whatever the account gets, everybody behind the login gets, so it gets reads only.
  A right for one person needs an identity for that person first (per-user OIDC, above).
- **A new verb or a read of Secrets fails the tests**, whatever the role is called and wherever its file is. A right that
  the console really needs is a change of this record first.
- **Git is the place for changes.** A stop or a sync by hand is done with the operator's context (`admin@ai`), not in the console.
- **Plugin image lifecycle.** Bumps require re-mirroring to Zot (`just mirror-image …`) and re-pinning the
  digest; the Zot catch-all retention (`deleteUntagged:false`, keep all tags) protects the mirrored tag.
