# ADR 0051: Workbricks cell images: an in-cluster signer signs, Kyverno admits

**Status:** ACCEPTED (2026-12-25), operator-directed (cross-check on Relay, 14:54Z). Scope: the Workbricks cell `c1`
(`docs/runbooks/workbricks-cell.md`) and the new namespace `workbricks-release`. Nothing else on the cluster changes.

**Related:** `docs/runbooks/relay-image-signing.md` (the checks the signer ports), the platform repo's Kyverno HelmRelease.

## Context

Only a reviewed merge to Workbricks `main` should produce an image the cell can run. Three facts stand in
the way:

1. **Any branch's CI can read every repository and org Actions secret.** A signing credential handed
   to CI is a signing credential for every branch.
2. **The forge cannot vouch for a job's branch.** Gitea Actions OIDC (`id-token: write`) ships in Gitea
   29.0.0; git.chifor.me runs 28.4.0 (`/api/actions/oidc/.well-known/openid-configuration` answers 404).
   OpenBao here has `kubernetes` and `approle` auth, no `jwt`.
3. **The runners are shared, persistent, host-mode org runners.** A branch job is root on its host and
   can persist there. Asking for a dedicated label does not help: any workflow can ask for any label.

## Decision

1. **CI builds and pushes, unsigned.** Workbricks' `release.yml` job `build`, on `push` to `main` only,
   builds each unit with `--no-cache`, pushes it as `workbricks-ci` (OR-12), and prints
   `IMAGE <repo> sha256:<hex>` and `MANIFEST <repo> <json>` per unit. It holds no vault address, token or
   AppRole. A branch can push images too; they are unsigned, so admission refuses them.
2. **An in-cluster signer signs only digests from a reviewed main merge.**
   - It is a Job (from a CronJob, applied by ailab's Flux), never a service, in namespace
     `workbricks-release`, as ServiceAccount `workbricks-image-signer`, image pinned by digest.
   - It logs in to OpenBao with Kubernetes auth, role `workbricks-c1-image-signer`: a projected token
     for audience `openbao-workbricks-image-signer`, a 10-minute non-renewable vault token, no `default`
     policy, a use cap. The policy grants `update` on `transit/sign/workbricks-c1-image/sha2-256`,
     `read` on both image keys (public keys) and `revoke-self`. Nothing else.
   - The namespace is guarded by ValidatingAdmissionPolicies: its pods come only from the job-controller
     for a Job; its Jobs only from Flux or the cronjob-controller (no manual run, not even by the
     operator: a hand-made Job could run any image as the signer, and admission cannot pin it to the
     CronJob's template); its CronJobs only from Flux; a Job or CronJob Flux writes must carry the label
     `kustomize.toolkit.fluxcd.io/name: workbricks-release`, which stops a misdirected apply from another
     Kustomization and nothing more (any Flux source can set the label, R4); tokens for its ServiceAccounts only from a
     kubelet for a Pod, or from External Secrets for `release-secrets` with C7's audience; its
     SecretStores, ExternalSecrets and PushSecrets only from Flux; its ConfigMaps (the signer's code and
     pinned keys among them) only from Flux, and `kube-root-ca.crt` also from the controller-manager's
     root-ca-cert-publisher; every ClusterSecretStore and
     ClusterGenerator in the cluster only from Flux (none exists today; either can ask External Secrets
     for a token of a ServiceAccount here on more provider paths than a policy can list), and none
     names one of its ServiceAccounts on the three paths that hand the token to an endpoint the store
     names (vault kubernetes and jwt logins, the kubernetes provider); no exec, attach, port-forward,
     proxy or ephemeral container.
   - It ports the checks of `docs/runbooks/relay-image-signing.md`: the run is a successful `push` run of
     `release.yml` on `refs/heads/main` (job `build`); the SHA is on main's first-parent chain; it is the
     merge of a PR whose head is its second parent and which the bots (or the owner, on owner-approval
     paths) approved at that exact head; main's protection is no weaker than a pinned form; exactly one
     `IMAGE` line per unit, served by the registry at that unit's repository; each manifest's revision
     equals the SHA. It never builds or runs Workbricks code beyond the pinned signing command.
   - It pushes the legacy `.sig` and `.att` tags as `workbricks-ci`, the zot user the release CI pushes
     with. The right to push a `.sig` grants nothing: a signature verifies only if the transit key made
     it, and Kyverno checks that. So there is no separate signer user in zot.
3. **Admission verifies.** A Kyverno `ImageValidatingPolicy` (Kyverno v1.19.1, chart 3.9.1, the
   platform's HelmRelease) on namespaces labelled `workbricks/cell=c1` (all three cell namespaces):
   an image passes only if it is `registry.chifor.me/workbricks/<unit>@sha256:<hex>` with a signature
   from the active or standby key, or a digest on the policy's allowlist. Containers, initContainers and
   ephemeralContainers; `failurePolicy: Fail`; no digest mutation; tlog and SCT ignored (offline).

   **Amendment (2026-12-26):** the allowlist is admitted in `workbricks-c1-data` only; the other cell namespaces take
   signed images alone (ailab#2753).

   **The ReplicaSet guard, staged first (review of #2732).** CloudNativePG puts its own image, by tag, as the
   initContainer `bootstrap-controller` in every pod it makes in `workbricks-c1-data`, the Pooler's Deployment
   included, and that image is neither signed nor a digest. The exception that will admit it (#2732) trusts a pod the
   replicaset-controller creates for a ReplicaSet it controls. That is sound only if a ReplicaSet there that carries
   `bootstrap-controller` is the deployment-controller's, made for a Deployment that passed the image policy;
   otherwise anyone allowed to create a ReplicaSet there would get exempt pods from the real controller. Kyverno
   cannot carry that check: its `resourceFilters` (chart 3.9.1's default `config`, which the platform's HelmRelease
   does not override; the live ConfigMap `kyverno/kyverno` holds `[ReplicaSet,*,*]` and `[ReplicaSet/?*,*,*]`,
   confirmed by the operator) drop every ReplicaSet request before any policy runs, though the webhook covers
   `replicasets`. Measured on kind: with autogen on `replicasets`, a ReplicaSet carrying the init container was
   admitted in all three cell namespaces. Removing the filter is cluster-wide, a load on every ReplicaSet in the
   estate, and lives in the platform repository, so it was ruled out. So a native `ValidatingAdmissionPolicy`, which
   the API server evaluates itself, carries it: `workbricks-c1-data-replicasets` (`policy/replicaset-guard.yaml`, in
   the policies' unit), scoped by `namespaceSelector` to `workbricks-c1-data`, on `apps/v1` `replicasets` CREATE and
   UPDATE, `failurePolicy: Fail`, binding `validationActions: [Deny]`. It refuses a ReplicaSet whose pod template has
   an initContainer named `bootstrap-controller` (in the object as it would be stored, so an UPDATE that adds one is
   checked too) unless the requester is `system:serviceaccount:kube-system:deployment-controller`, or, on an UPDATE of
   one whose old object already carried it, the replicaset-controller or the garbage collector (they touch metadata
   only, so neither can turn an ordinary ReplicaSet into a carrying one): kube-controller-manager's own usernames (it runs each controller under its ServiceAccount,
   `--use-service-account-credentials`, as Talos and kind run it). It checks no image and looks at no other
   ReplicaSet, so a ReplicaSet's scale-down never waits on the registry, the allowlist or a key.

   It ships, and is verified enforcing, BEFORE the exception, in its own change: the operator's ruling on the review
   of #2732 (a guard and an exception in one Flux apply would enable the exception before anything could show the
   guard live, and the replicaset-controller does not wait for the cell's unit, suspended or not). On its own it is
   only a restriction: the image policy still checks every image of every pod. The exception's change merges only
   after the operator has confirmed the guard enforcing and that `workbricks-c1-data` holds no ReplicaSet carrying
   `bootstrap-controller` (also none scaled to 0), and its gate admits none that predates the guard's binding
   (`docs/runbooks/workbricks-cell.md`). The kind run proves the guard with real writes and the real
   deployment-controller, signed images only (`replicaset-guard.json`): a standalone ReplicaSet carrying the init
   container, with replicas and scaled to 0, and an admin's label patch on a Deployment's ReplicaSet that carries it
   are refused with the guard's message; the deployment-controller's CREATE of that ReplicaSet and its scale-down
   are admitted, and so are the replicaset-controller's and the garbage collector's metadata writes on it; an ordinary
   ReplicaSet is admitted and patched, and an UPDATE adding the init container to it is refused as admin and as either
   of those two controllers. Like every guard here, cluster-admin can delete it
   (R4).

   **Amendment (2026-12-26, operator's ruling): CloudNativePG's `bootstrap-controller`.** The operator puts its own
   image, by tag (`OPERATOR_IMAGE_NAME`, `ghcr.io/cloudnative-pg/cloudnative-pg:1.30.1`), as the initContainer
   `bootstrap-controller` in every pod it makes: the instance pods, its Jobs and the Pooler's Deployment. That image
   is neither signed nor a digest. One exception admits it, per container and decided by the REQUESTER, with the
   same text in both policies and their messages unchanged:
   - `cnpgImages`: the exact strings admitted, a list so an operator upgrade can overlap the old and new strings
     (`docs/runbooks/workbricks-cell.md`);
   - `cnpgWrite`, in `workbricks-c1-data` only: the operator's ServiceAccount
     (`system:serviceaccount:cnpg-system:cnpg-operator-cloudnative-pg`) writing a Pod, Job or Deployment; the
     job-controller or replicaset-controller CREATING a Pod with a controller ownerReference to a `batch/v1` Job or
     an `apps/v1` ReplicaSet (kube-controller-manager runs each controller under its own ServiceAccount, so the
     requester is the controller); and an UPDATE of a Pod, Job or Deployment by the job, replicaset or deployment
     controller or the garbage collector. Trusting the replicaset-controller's pods is sound only because of the
     ReplicaSet guard above. The UPDATE clause is required: the
     job-controller removes the `batch.kubernetes.io/job-tracking` finalizer with an UPDATE of the pod, and a Job is
     Complete only after that, so without it CloudNativePG's initdb and join Jobs would never complete; the
     deployment-controller writes the revision annotation with an UPDATE of the Deployment itself, which the autogen
     rule re-checks; the garbage collector changes ownerReferences;
   - `specImages` drops an initContainer only when `cnpgWrite` holds, its name is `bootstrap-controller` and its
     image is on `cnpgImages`. Every other container of such a write, and this one under any other name or image, is
     checked as before, so none of these requesters can bring in another image.

   Not a `PolicyException` and not a `matchCondition` keyed on the operator: either would also admit the images the
   operator copies from `Cluster.spec.imageName` and the Pooler template, which the allowlist decides. Pods in the
   other two cell namespaces, the reconciler's writes, and anyone else's are refused with `[digest]` as before.
   These stay refused, fail closed by design (the operator's ruling): an admin's `kubectl debug` (an ephemeral
   container) or label patch on a CloudNativePG pod in `workbricks-c1-data`, and the reconciler updating a
   Deployment the CloudNativePG operator owns (the Pooler's), because neither requester is on `cnpgWrite`. A pod's own
   `bootstrap-controller` makes every such write refused, whatever it changes. The kind run proves it through the
   real controllers (`scripts/tests/test-workbricks-c1-images-kind.sh`, `cnpg-controllers.json`): a Job and a
   Deployment written as the operator reach Complete and Available; the same label or finalizer patch as admin, a
   job-controller update that changes the image and a hand-made pod carrying the Job's ownerReference are each
   refused with `[digest]`. `live_gate.py` checks that the live operator's `OPERATOR_IMAGE_NAME` is on both live
   policies' `cnpgImages` and that its ServiceAccount is their requester string.

   **The guard with the exception.** The Pod clause's trust in the replicaset-controller's pods rests on the
   ReplicaSet guard above, merged and verified enforcing before this amendment. The Kyverno autogen stays on
   Deployments, StatefulSets, DaemonSets, Jobs and CronJobs (never `replicasets`, which Kyverno never sees), so no
   ReplicaSet write is image-checked and a scale-down never waits on the registry, the allowlist or a key. The kind run
   also proves the two together through the real controllers: a standalone ReplicaSet carrying the init container,
   written as the operator, is refused by the guard too; a rollout of the operator's Deployment completes (the
   deployment-controller's new ReplicaSet, and its scale-down of the old one); an ordinary ReplicaSet whose pods the
   image policy refuses is admitted and scaled to 0 as the deployment-controller.

   **Migration precondition (review of #2732, the operator's ruling).** The guard checks ReplicaSet writes from the
   moment it takes effect; it does not re-check a ReplicaSet stored before, and one carrying the init container would
   get exempt pods from the replicaset-controller without ever meeting it. Suspending the cell's Flux unit does not
   stop the replicaset-controller, and an ownerReference is no provenance: whoever wrote a ReplicaSet before the guard
   could have set a real Deployment's name and uid by hand. So the provenance is the guard's own. `live_gate.py` reads
   the guard's policy and binding and refuses unless both exist, the binding is `validationActions: [Deny]` for that
   policy with nothing narrowing it, and the policy is `failurePolicy: Fail` with its current generation type-checked
   and no warnings; and unless every ReplicaSet in `workbricks-c1-data` whose template carries an initContainer named
   `bootstrap-controller` (also one scaled to 0) was created more than 60 seconds after the later `creationTimestamp`
   of the two (the API server enforces a new policy once its informer has it), so it met the guard. None on the first
   run is the expected state; deleting and re-creating the guard moves that time forward, so a ReplicaSet made while
   it was gone fails. A ReplicaSet without the init container raises no provenance question (its pods get no
   exception), but each ReplicaSet with replicas above 0 must still carry a template the live policy's `[annotation]`
   and `[digest]` rules admit, re-evaluated by the gate (one it no longer admits gets no new pod: the image policy
   refuses the replicaset-controller's pod). This change merges only after the operator has confirmed the guard
   enforcing and `workbricks-c1-data` free of ReplicaSets carrying the init container, also scaled to 0
   (`docs/runbooks/workbricks-cell.md`); the cell's Flux unit `workbricks-c1` stays suspended until the gate passes (it
   is suspended today). The operator runs it (`--context admin@ai`): a dev worker cannot read `workbricks-c1-data`.

   **Follow-up (b), with the next CloudNativePG operator upgrade, not before:** pin `OPERATOR_IMAGE_NAME` by digest
   (the platform repository's HelmRelease) and list that digest reference on `cnpgImages`, which closes R4's
   mutable-tag residual.
4. **The deploy stays git-only.** Workbricks' `release-publish.yml` verifies against the pinned public
   keys, writes the release record and opens the deploy PR; Flux applies `deploy/cells/c1` (OR-11).

### Keys and credentials

| # | What | Where |
|---|---|---|
| C1 | transit keys `workbricks-c1-image` and `workbricks-c1-image-standby`, ecdsa-p256, not exportable, `deletion_allowed=false`. NOT `workbricks-c1-release`: the cell's `app-control` signs release manifests with that one | `security/openbao/workbricks-c1-provision-job.yaml`, which also logs both public keys |
| C2 | k8s-auth role and policy `workbricks-c1-image-signer` (above) | same Job |
| C5 | the signer's registry login: the existing zot user `workbricks-ci` (`workbricks/**`, no delete). Its password is copied to KV `af/workbricks/release/registry` field `password`, which C7 reads. Never `af/estate/registry`: a KV policy grants a whole secret, and that one also holds the global `ci` password | the provision Job makes the copy from `af/estate/registry` `workbricks_ci_password`, only when absent or different, and a rotation's next run follows it (the copy is derived, never set by hand; `docs/runbooks/workbricks-cell.md` lists the four homes); `ansible/roles/registry_zot` leaves the global `ci` user read only on `workbricks/**` (no create, update or delete) |
| C6 | a read-only forge user for the signer (runs, logs, PRs, reviews, branch protection of `cchifor/workbricks`) | KV `af/workbricks/release/*` |
| C7 | k8s-auth role and policy `workbricks-release-secrets`: read `af/workbricks/release/*`, for the namespace's SecretStore (SA `release-secrets`, audience `openbao-workbricks-release-secrets`) | provision Job |

There is no AppRole and no Actions secret that can sign. Nothing signs with the standby key: answering a
compromise of the active key with it is a reviewed change to the policy, plus a re-sign.

### The signature format: legacy `.sig`, not the cosign bundle (spike, 2026-12-25)

On a kind cluster with Kyverno v1.19.1 (the installed version, checked live and in the chart's
`appVersion`), OpenBao transit `ecdsa-p256` keys, cosign 3.1.3 and zot v2.1.24 (the version
`registry_zot` pins):

- cosign's legacy format (`--new-bundle-format=false --tlog-upload=false --use-signing-config=false`,
  a `sha256-<digest>.sig` tag) **verifies**, with the active key and with the standby key.
- cosign 3's default bundle format **does not**: Kyverno reports "no signatures found" for the DSSE
  bundle zot serves as an OCI referrer, and for the tag-schema fallback on a registry without the
  referrers API. `cosign verify` accepts both, so the gap is Kyverno's.
- Unsigned digests, tags, foreign registries, unlisted repositories, an unsigned initContainer or
  ephemeral container, a pod pre-annotated `kyverno.io/verify-images`, and `set image` to an unsigned
  digest were all refused.

So the signer signs in the legacy format with cosign pinned at 3.1.3 (Relay signs the same way).
Kyverno fetches every image that `matchImageReferences` selects before CEL runs, so the policy selects
only `registry.chifor.me/workbricks/*` for verification and checks every image against the digest
pattern or the allowlist in a separate CEL rule.

**Follow-up:** move to the bundle format when Kyverno verifies it. Re-run the spike on every Kyverno
minor upgrade, and before cosign drops `--new-bundle-format=false` (deprecated in 3.1.3).

### The gate before the cell unit is unsuspended

The negative admission tests run as one Job per cell namespace (`workbricks-c1`, `-sandbox`, `-data`)
as the reconciler identity: an unsigned digest, a tag, a foreign registry, an init container, an
ephemeral container, a pre-annotated pod, a set image to an unsigned digest; then one positive case. The Jobs
run in `workbricks-release`, not in the cell, and their ServiceAccount may only impersonate the reconciler,
so every case is decided by the reconciler's RBAC and admission (that grant is the reconciler's write power in
the cell: only the runner's dry run keeps the tests from storing anything, and `workbricks-release`'s guards
decide who may run as that ServiceAccount) (it holds no pod writes, so the policy also
covers the pod templates of the workload kinds it writes). The same case list runs on a kind cluster in CI
with throwaway keys; those results are CI artifacts, not hand-copied logs. A Flux `dependsOn` is not a
gate: the cell unit takes none.

## Residual risks

- **R1, the shared runner pool (the main residual).** A signature means "a runner in the shared pool
  reported this digest for a reviewed main merge". A branch job that persisted on a runner, or that
  holds the runner's credential, could forge that report; the provenance checks and `--no-cache` do
  not stop it. Accepted for the LAN-only first release. Closed by an isolated build as a dated
  follow-up: an in-cluster build in `workbricks-release` (needs a less restricted Pod Security level and
  capacity for the Rust build), or a private owner-only release repository with a repo-scoped dedicated
  runner. Gitea 29 OIDC adds value only on top of that. Until then the operator can rebuild from the SHA
  and compare digests where the build is reproducible.
- **R2, merged main is trusted.** A malicious change that review merges gets signed. The same holds
  for ailab's main: a reviewed ClusterSecretStore or ClusterGenerator naming `release-secrets` on a
  provider path the store guard does not list would reach C7's credentials (not the signing key).
- **R3, replay or downgrade.** An older signed digest still verifies: admission checks neither the
  annotations nor an attestation. Lineage (ADR 0040 in Workbricks) and review decide which signed
  release deploys. Revoking every signature means a reviewed policy change to the standby key, plus a
  re-sign.
- **R4, trust roots.** OpenBao admin, the breakglass token and raft snapshots; Gitea admins (they can
  alter main, its protection, or the runs the signer reads); cluster-admin, the controller-manager's
  controllers and Kyverno's own ServiceAccounts; the platform's Kyverno HelmRelease (a namespace
  exclusion or the webhook set to `Ignore`); the signer image. And Flux, named in full because the guards
  trust its identity:
  - **`system:serviceaccount:flux-system:kustomize-controller`.** The workload, secret-store and ConfigMap
    guards admit it (`admission-guards.yaml`, variables `flux` and `fromFlux`, and the `configmaps`
    policy), and every Flux Kustomization
    without `spec.serviceAccountName` applies as it. So each such Kustomization's source can ship a Job
    into `workbricks-release` that runs as `workbricks-image-signer`, a ClusterSecretStore, or a ConfigMap
    that replaces the signer's code. In this
    repository (checked on main at 22ce7330; `scripts/tests/test_workbricks_release.py` reads every
    manifest under `kubernetes/apps` and pins this list exactly) those are every unit sourced from ailab
    itself (GitRepository `flux-system/flux-system`, the GitHub mirror, and `flux-system/relay-agent-verified`, the same
    mirror read only with the forge's signature: ADR 0052, condition 8), and these, all on `clusters/ai`,
    sourced from other repositories:
    - from `trueswarm-admin`: `trueswarm-admin`, `trueswarm-admin-foundation`, `trueswarm-admin-security`,
      `trueswarm-admin-migration`, `trueswarm-admin-qualification`, `trueswarm-admin-live-checks`,
      `trueswarm-admin-monitoring`, `trueswarm-platform-migration`, `trueswarm-platform-owner-rotation`
      and `trueswarm`;
    - from `cloudlab`: `cloudlab-monitoring`;
    - from `muse-stream`: `muse-stream`;
    - from `platform` (cchifor/platform on GitHub): `platform`;
    - and every Kustomization those trees create in turn without a serviceAccountName. Platform's
      `deploy/gitops/flux/clusters/ailab` creates nine (its main, 2026-12-25): `platform-sources`, `platform-secrets`,
      `platform-edge`, `platform-cnpg-operator`, `platform-valkey`, `platform-hatchet`,
      `platform-kyverno`, `platform-app` and `platform-gatekeeper`.

    On `clusters/ai` only `envoy-gateway-crds-upstream` and `workbricks-c1` apply as a ServiceAccount of
    their own. The label check stops an accident only: any of these sources can write the label.
  - **Whoever can change a Flux object.** Headlamp's ServiceAccount may `patch` every Kustomization,
    HelmRelease and source (ClusterRole `headlamp-flux-safeops`, `apps/headlamp/rbac-flux.yaml`, ADR 0015),
    so anyone past its Cloudflare Access can point a Kustomization or a GitRepository anywhere, or clear
    a serviceAccountName. Flux aggregates its write verbs into the built-in `admin` and `edit` roles
    (ClusterRole `flux-edit-flux-system`, `gotk-components.yaml`), and kustomize-controller runs without
    `--default-service-account`. So a subject bound to `cluster-admin`, `admin` or `edit`, in any
    namespace, is a trust root too: a Kustomization it creates there without a serviceAccountName
    applies as kustomize-controller. In this repository that is ClusterRoleBinding `dsh-k8s-admin`
    (`cluster-admin` for ServiceAccount `dsh/dsh-k8s-admin`, `apps/dsh/k8s-admin.yaml`), besides Flux's
    own controllers. The test inventories the RBAC in this repository's manifests only: what a
    HelmRelease's chart renders, and what the trees of other repositories bind, are not in it.
  - **CloudNativePG's operator: its image tag and its ServiceAccount** (decision 3's amendment). The policies admit
    `bootstrap-controller` with the exact string on `cnpgImages` in what
    `system:serviceaccount:cnpg-system:cnpg-operator-cloudnative-pg` writes (Pods, Jobs, Deployments) in
    `workbricks-c1-data`, and in what the job, replicaset and deployment controllers and the garbage collector do for
    it (the deployment-controller's ReplicaSets, which the ReplicaSet guard admits). So whoever can act as that ServiceAccount (the platform repository's `platform-cnpg-operator` unit and
    whoever can change it, the `cnpg-system` namespace's writers) can run that image there, and whoever can push to
    `ghcr.io/cloudnative-pg/cloudnative-pg` can replace what the tag `1.30.1` names: the residual is a mutable tag.
    Closed by follow-up (b), a digest-pinned `OPERATOR_IMAGE_NAME`, with the next operator upgrade.
  - **`nodes/proxy`.** The kubelet's own exec, attach and port-forward never reach API admission, so the
    no-exec rule does not bind a holder of `nodes/proxy`.
  - **ConfigMap writers in `workbricks-release`.** The signer's code and pinned keys are a ConfigMap, so
    a writer there chooses what runs with the signing token. VAP `workbricks-release-configmaps` admits
    creates and updates only from Flux (the kustomize-controller identity above) and, for
    `kube-root-ca.crt` alone, the controller-manager's root-ca-cert-publisher, both already roots here.
    A guard, not a trust-root line, because it is a policy of the same shape as the others, checked the
    same way on kind. Deletes are not matched: a deleted ConfigMap stops the next pod, it changes nothing
    that signs.
- **R5, availability.** If Kyverno or the registry is down, cell pods fail closed.
- **R6, signature overwrite.** Workbricks' CI (`workbricks-ci`) can overwrite a `.sig` with garbage:
  denial of service only (admission refuses the image). It has no delete, and the global `ci` user only
  reads `workbricks/**` (PR iv).
- **R7, the forge channel.** The signer reads runs, job logs, PRs, reviews and branch protection from the
  in-cluster forge over plain HTTP (`gitea-http:3000`), and pod traffic between nodes crosses the LAN
  unencrypted. L2 access to the nodes' segment (`192.168.0.0/23`) is enough for a man in the middle to
  present an unreviewed run as reviewed, or to read the C6 token. Closed before the unsuspend by TLS to
  the forge or Cilium's WireGuard encryption (`docs/runbooks/workbricks-cell.md`, condition 8).
- **R8, credentials before proof.** CI's push credential (`REGISTRY_*`) and the forge reader's token (C6)
  are acceptable only once admission is seen refusing unsigned images. Both wait for the live signature
  refusal (`live_gate.py --require-pass unsigned-digest,statefulset-unsigned,daemonset-unsigned`), and the
  operator turns Workbricks' publishing on (repository variable `WORKBRICKS_RELEASE_PUSH=on`) only after
  the owner approves `REGISTRY_*`, the repository-level `workbricks-ci` Actions pair is set and that
  refusal has passed (condition 10).

## Delivery

Four ailab PRs, in order: (i) this record, the keys and roles (C1, C2, C7) and the guarded namespace;
(ii) the `ImageValidatingPolicy` and the negative-test Job; (iii) the signer Job; (iv) zot (the global
`ci` user read-only on `workbricks/**`) and the forge user (C6). The Workbricks side (`publish_image.py sign`, `release.yml`, `release-publish.yml`,
`deploy/keys/`) is the Workbricks repository's.

(iii) as built: the CronJob runs a stock Python image and copies cosign 3.1.3 out of the mirrored
`ghcr.io/sigstore/cosign/cosign` (both by digest through `registry.chifor.me`). It fetches Workbricks'
`publish_image.py` at a commit it pins and runs it only when the file's sha256 is the pinned one, so no
signer image is built or published. It signs at most one release per run, so the role's use cap is
that run's measured count, 13. It stays suspended until P1 is on Workbricks main and (ii) is live
(`docs/runbooks/workbricks-cell.md`). Its credentials (the OpenBao CA, the SecretStore, the C6
ExternalSecret) are a Flux unit of their own, `workbricks-release-credentials`, with `wait: false`: the
ExternalSecret stays not Ready until C6 exists, and under `workbricks-release`'s `wait: true` it would
fail its every reconcile. C5's ExternalSecret is held until the unsuspend PR: the provision Job already
keeps C5's KV copy, so shipping it with (iii) would have put `workbricks-ci`'s push password in the
cluster at merge, against the operator's hold on the registry push credential. A test fails while
anything in the repository makes that Secret or reads the copy, and the unsuspend PR removes or flips it.
