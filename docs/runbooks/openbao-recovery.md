# Runbook — OpenBao privileged recovery & seal rotation (wipe + re-bootstrap ceremony)

**When to use:** (a) a policy/role must change that NO existing token can manage (the operator-
provisioner deliberately cannot rewrite its own policy); (b) the shamir seal must be rotated
(exposure); (c) raft/etcd loss. **OpenBao 2.5.5 disables BOTH `generate-root` AND `operator rekey`
(HTTP 405)** — this ceremony is the ONLY privileged path. Proven 2026-07-21, and twice on
2026-07-24 (~4 min each, zero broker restarts).

Context: `kubectl --context admin@ai`, ns `openbao`. The bootstrap Jobs run the **orchestrator
image** — its `provisioner/bootstrap.py` defines every policy/role/seed that re-materializes.

## The seed-ownership contract (canonical — every other file points here)

**Seeds are a bootstrap FLOOR, not a mirror.** Stated once, here; nowhere else in this repo should
restate it, only link to it.

1. **Empty path → the seed installs the value.** That is what makes a wipe self-heal, and it is the
   whole job of seeding. Against an *empty* vault every seeder in the estate behaves identically, so
   nothing in the ceremony below depends on the rules that follow.
2. **Live path → the live vault wins, per key.** `_apply_operator_seeds` is **create-if-absent**: a
   key already present in the KV document keeps its live value, and a seed value that differs is
   **reported as drift**, never silently resolved. (It used to be `{**existing, **values}` —
   seed-wins — which is how a stale `tenants/*` fragment reverted a corrected credential on every
   provision run and took down two worker pools plus the dispatcher.)
3. **The document is never replaced.** Every seeder here is a read-modify-write, never a KV-v2 full
   replace, so **any key the seed does not mention survives untouched** — unconditionally, and
   independently of (2). This is what protects `AF_CAPABILITY_SIGNING_KEY` / `AF_CAPABILITY_KID`,
   which the keypair lifecycle mirrors into the same tenant document. "Add-only" named *only* this
   guarantee; it never named precedence.

**Rule (2) is the OPERATOR seed only.** The estate runs three independent seeders and they do not
share a precedence — check which one owns a path before reasoning about it:

| Seeder | Engine | Precedence on a key that is already LIVE |
|---|---|---|
| `operator-seeds.sops.yaml` → `_apply_operator_seeds` (Job `openbao-provision`, orchestrator image) | Python, **create-if-absent** | **live vault wins**; divergence is reported as drift |
| `devworker-seeds.sops.yaml` → Job `openbao-devworker-provision` | shell `bao kv patch` | **seed wins** — overwrites live KV on every daily run |
| `estate-seeds.sops.yaml` → Job `openbao-estate-provision` | shell `bao kv patch` | **seed wins** — overwrites live KV on every daily run |

**Rotation: refresh the seeds file in the same change, for all three — but for different reasons.**

- *operator seeds*: **empty (`{}`) since the AgentForge retirement (2026-10-31, ADR 0041)**: every path
  they held was AgentForge's. The mechanism stays (the provision Job mounts the file, and a missing or
  empty file is fatal; `{}` is the explicit "seed nothing"). Should a path ever be added again, the
  seed can no longer revert a rotation, but it is still the **DR floor**: a stale fragment restores a
  **revoked** credential after a wipe, and reports as drift on every provision run until it is refreshed.
- *dev-worker / estate seeds*: unchanged and literal — a vault-only rotation is overwritten back to
  the old value within a day.

> **Open gap — "reported as drift" has no consumer in this repo yet.** Nothing in `kubernetes/` or
> `.gitea/` alerts on, counts, or gates a seed/vault divergence. The report lands in the
> `openbao-provision` Job's own log, which nobody reads on a green Job. (Moot while `operator-seeds` is
> `{}`, and the dev-worker and estate seeders are seed-wins, so they cannot drift.) Until an alert or CI check consumes it, **treat the same-change seeds refresh as the
> only control** — create-if-absent removed the silent *revert*, not the silent *staleness*.

**What this means for the path taxonomy below.** The classes answer *"what restores this path after a
wipe"* — **not** *"who may write it while the estate is running"*. A path can be both **seeded** (so
it comes back) and **owner-managed** (so the seed can never overwrite the owner's value);
`tenants/<org>/<ws>/orchestrator` was exactly that until the AgentForge retirement (2026-10-31). Collapsing the two questions into one is what made
this runbook and `provision-job.yaml` contradict each other for months.

## What survives a wipe (the corrected invariant)

> **A wipe restores ONLY the KV paths the SOPS `seeds.json` blob declares**, plus the structure the
> provision Job rebuilds (mounts, policies, roles, the `operator/canary` sentinel) — and, since ADR
> 0020, whatever the SEPARATE `openbao-devworker-provision` and `openbao-estate-provision` Jobs
> rebuild from their own `devworker-seeds.sops.yaml` / `estate-seeds.sops.yaml` (see those rows
> below; both Jobs are on their own daily schedule, so their half of the restore can lag by up to a
> day unless you force it). The old belief that
> *"all operator KV re-seeds from SOPS except the codex `auth.json`"* was **FALSE** and cost a ~2-day
> outage on 2026-07-24 (9 ExternalSecrets `SecretSyncedError`, KV returning 404). Everything not in
> `seeds.json` survives **only** because ESO's default `deletionPolicy: Retain` keeps the last-good target
> k8s Secret — the value is gone from the vault and must be re-seeded or re-provisioned by hand.

- **ESO Retain** → every synced k8s Secret survives the wipe; consumers keep serving from their mounts
  (no restarts).
- **The seed contract.** `provisioner/bootstrap.py::_apply_operator_seeds` merge-writes
  (**create-if-absent**, **no `options.cas`** — see the contract above) each entry of the decrypted
  `openbao-operator-seeds` blob (`operator-seeds.sops.yaml`, `kind: Secret`, single encrypted
  `stringData.seeds.json`, a flat `{ "<path>": { "<field>": "<value>" } }`) to `af/data/<logical_path>`.
  **Hard constraint — seed only NON-CAS paths:** a `cas_required=true` path cannot be seeded, because
  the no-CAS seed write **fails closed** (it would first need `bootstrap.py` to CAS-write). The blob is
  `{}` since the AgentForge retirement (2026-10-31, ADR 0041); every path it held (broker ledgers, CI
  tokens, forge PATs, the platform-dev tenant document) was AgentForge's.

### Post-wipe handling, by path class

Read this table as **"what restores this path after a wipe"**. It is not a write-permission table:
which writer owns a path *while the estate is running* is the contract above, and for the operator
seed the answer is always "the live value wins over the seed".

| Class | Paths | Post-wipe action |
|---|---|---|
| **RETIRED** — AgentForge's operator and tenant paths (2026-10-31, ADR 0041) | `operator/{broker,reaper,ci,conductor,dispatcher}/*`, `tenants/*` and `dev-workers/codex-auth` (the broker ledgers and OAuth documents, the reaper ledger, the CI registration and scaler tokens, the conductor and dispatcher forge PATs, the platform-dev orchestrator document) | **Nothing, and do not restore them.** They were deleted with the retirement, and `operator-seeds.sops.yaml` is now `{}`, so a re-provision brings none of them back. Their consumers are gone, and the Gitea PATs they held were revoked. If an old `seeds.json` fragment ever reappears in that file, it is a regression: delete it rather than letting the bootstrap floor recreate retired credentials. **Expected remnant:** the retained bootstrap image re-stamps `cas_required` on four broker `oauth` paths (`claude-max-1/2/3`, `codex-pro`) on every provision run, leaving metadata-only stubs with no versions and no data. They hold nothing; they go with #1536. |
| **SEED (dev-worker subtree)** — a SECOND, independent seed path | `dev-workers/common`, `dev-workers/<hostname>` (ADR 0020) | **Nothing for the KV** — the daily `openbao-devworker-provision` Job re-creates the `approle` mount, the six `dev-worker-*` policies/roles, and seed-patches these paths from `devworker-seeds.sops.yaml`. **But every AppRole secret-id is invalidated by the wipe** → re-run the mint ceremony for all six workers (`docs/runbooks/openbao-dev-workers.md` §Activation (e)) or the workers' `bao agent`s log `invalid role or secret ID` forever. |
| **SEED (estate subtree)** — a THIRD, independent seed path | `estate/{proxmox,qnap,cloudflare,registry,gitea,github,restic,platform,oauth,strive-realm,cloudlab-win11,unifi}` (`docs/runbooks/openbao-estate-credentials.md` — that page's table is the list; don't trust this copy of it over that one) | **Nothing** — the daily `openbao-estate-provision` Job seed-patches these from `estate-seeds.sops.yaml`, and its fail-closed matrix covers every path/field named here. Nothing logs in against them (escrow), so there is no credential to re-mint. **But the subtree is wider than the seed:** `estate/{litellm,wifi,unifi-guest-wifi}` are live in KV with no seed and no matrix entry (`estate/unifi` was seeded on 2026-10-27, ADR 0040), so a wipe loses them silently and this row does NOT cover them. `estate/unifi-guest-wifi` is only a copy of the guest Wi-Fi passphrase, which the UniFi controller holds: after a wipe the owner re-creates it once with their own login, and `put-guest-wifi` keeps it current (its own login can update it but not create it; `docs/runbooks/openbao-estate-credentials.md`, its table row). `estate/litellm` also has one reader — policy `af-app-dsh`. `estate/unifi` has one reader too — policy `home-net-unifi-read`, the workstation's login as k8s-auth role `home-net-unifi` (`docs/runbooks/openbao-estate-credentials.md`, "The UniFi key from the workstation"): the daily provision Job of `home-net-unifi-provision-job.yaml` recreates both its policies and the role, the seed restores the key, and each login is a fresh TokenRequest, so there is nothing to re-mint for it either. |
| **PUBLISHER-OWNED** — not seeded, and not restorable by any seeder (ADR 0026) | `dsh/credentials.DSH_CODEX_*`, `litellm/chatgpt.*` — the reviewer-2 seats' access tokens, projected every minute by `dsh-codex-publisher` on that host (`docs/runbooks/dsh.md` § Codex subscriptions) | **LOST until the publisher's next successful minute, and the order matters.** These are access tokens that the reviewer host renews every few days; a seed would put a stale token back daily, so there is none. Sequence: **(1)** the `openbao-chatgpt-provision` and `openbao-dsh-provision` Jobs (both `openbao-breakglass-token`-auth, both in this directory) recreate all three policies (`dsh-codex-publisher`, `af-app-litellm`, `af-app-dsh`), the k8s-auth roles `af-app-litellm` and `af-app-dsh`, and both documents with their EMPTY keys — `af/litellm/chatgpt` with its four `CHATGPT_*` fields + `CHATGPT_OPENBAO_CANARY`, `af/dsh/credentials` with ONLY its `DSH_OPENBAO_CANARY`; that document's other operator fields (forge PAT, operator SSH) follow the ceremonies in `docs/runbooks/dsh.md`. **(2)** The AppRole ceremony in `dsh.md` recreates AppRole `dsh-codex-publisher` and mints a NEW role-id/secret-id into `/etc/dsh-codex-publisher/approle.json` on reviewer-2 — the wipe invalidated the old one, exactly as it does the dev-worker secret-ids. **(3)** The publisher's next minute fills both documents. It can only **PATCH** (no put, no create), so (1) MUST come first or every run fails on a 404; and a SOFT-DELETED document is refused (`deletion_time` set on the current version) until an operator `bao kv undelete`s it or the Job's loud-failure branch ("neither readable nor creatable") is resolved. ESO Retain keeps dsh and litellm serving the last-good token throughout — until it expires (~7 days), which is the real deadline. Verify with `dsh_codex_projection_ok == 1` for both documents. |
| **GENERATED-ONCE** — not seeded; a missing document is RE-GENERATED, not restored | `loki-push/reviewer-1.password`, `loki-push/reviewer-2.password` — what the reviewer machines send their logs with (`docs/runbooks/log-store.md` § The gateway) | **Nothing to restore.** The daily `openbao-loki-push-provision` Job recreates the policy and the k8s-auth role `af-app-loki-push` and writes new passwords; the gateway and each machine read the same document. Until both have the new value the gateway refuses the machine and Alloy drops those lines: stop `alloy` on both hosts first, then follow "Change a password" from the ExternalSecret step on. **The reviewer's own credentials hang on it too:** the one bao agent of each machine renders them and this password, and it exits when a document is missing or not readable, so it renders nothing until the Job has run or a converge (`reviewers.yml -t logs,openbao`) has left the password out; after the Job, a converge puts it back. |
| **GENERATED-ONCE** — not seeded; a missing document is RE-GENERATED, not restored | `strive/pg-harness.password` — the harness service's `strive-pg` login (`docs/runbooks/infra-pg.md` § strive-pg) | **Restore the OLD value, or the harness loses its database.** The daily `openbao-strive-pg-harness-provision` Job recreates policy + k8s-auth role `af-app-strive-pg-harness` and, finding no document, writes a NEW random password; the `strive-pg-harness-bootstrap` Job in `strive-ailab` then sets the `harness` role to it, and the harness's DSN (the ESO-rendered Secret `strive-pg-harness-dsn`, key `database-url`) no longer matches once it refreshes. Take the password from that DSN (read it before the next ExternalSecret refresh, or from the harness pod) and `bao kv put -mount=af strive/pg-harness password=-` it (stdin) before the Job runs, or `bao kv patch` it after; then follow the rotation order in `docs/runbooks/infra-pg.md` (force-sync both ExternalSecrets, re-run the bootstrap Job, restart the harness). |
| **GENERATED-ONCE** — not seeded; a missing document is RE-GENERATED, not restored | `strive/pg-keycloak.password`, `strive/pg-hatchet.password`, `strive/pg-airlock-owner.password`, `strive/pg-workflow-owner.password` — the platform service roles' `strive-pg` logins (program-cutover D4 decisions A and B; `docs/runbooks/infra-pg.md` § strive-pg) | **Restore the OLD values, or each service loses its database once it uses the role.** The same Job generates a NEW value for each missing document, the `strive-pg-harness-bootstrap` Job sets the role to it, and the role's ESO-rendered Secrets (`strive-pg-<role>` with `password`, and `strive-pg-<role>-dsn` with `database-url` where the service takes a URL) follow on their next refresh, while a running pod keeps the old one. Take each value from the role's Secret before the next ExternalSecret refresh (or from a running pod's env) and `bao kv put -mount=af strive/pg-<role> password=-` it (stdin), then follow the same rotation order as the harness (force-sync the role's ExternalSecrets, re-run the bootstrap Job, restart the service). Until a platform service is switched to its role, nothing reads these values and a new one is harmless. |
| **GENERATED-ONCE** — not seeded; a missing document is neither restored nor, once the first plan was approved, re-generated | `tofu-controller/state-encryption.passphrase` — the client-side encryption of the in-cluster applier's OpenTofu states (ADR 0052, `docs/runbooks/tofu-controller.md`) | **Restore the OLD value, or every state it encrypted is unreadable; an encryption key cannot be set anew.** The daily `openbao-tofu-controller-provision` Job recreates the policy and the k8s-auth role `af-app-tofu-controller-state`, then REFUSES at the missing document, because its script has said `MAY_GENERATE=no` since the approval of the first plan. So the ESO-rendered Secret `tofu-controller-proof/tofu-controller-state-encryption` (key `TF_ENCRYPTION`, the `passphrase` line) keeps the old value: Retain, and there is nothing to refresh it from. Pipe that value into `bao kv put -cas=0 -mount=af tofu-controller/state-encryption passphrase=-` (stdin); the Job's retry then passes. If the Secret is gone too (it is not in Velero), the raft snapshot has it (§ Raft snapshot). **Never set `MAY_GENERATE` back to `yes` to get past the refusal**: the next hourly refresh would overwrite that last copy. While the script still says `yes` (before the first approval), the Job generates a new value, and the unit has to be suspended by a commit first, because the parent unit reverts a `flux suspend` by hand; but then the only state is an empty one. With only the no-op proof installed, nothing of value is lost either way. If the old value is gone everywhere, start over by hand: delete the state Secret `tofu-controller-proof/tfstate-default-noop-proof`, pipe `openssl rand -hex 32` (without its newline) into the same `bao kv put`, and run the proof again. |
| **GENERATED-ONCE** — not seeded; a missing document is neither restored nor, once the owner closed generation, re-generated | `relay-agent-iac/state-encryption-sdn.passphrase`, `relay-agent-iac/state-encryption-vm.passphrase` — the client-side encryption of the Relay agent VM workspaces' OpenTofu states (`docs/runbooks/relay-agent-applier.md`) | **Restore the OLD values, or every state they encrypted is unreadable.** The provision Job of `kubernetes/apps/relay-agent-iac` recreates the policies and roles, then REFUSES at a missing document. The order, and where the last copy is, are in that runbook, "A lost state passphrase". |
| **OPERATOR-OWNED (ceremony)** — not seeded, not generated, never written by a Job | `relay-budget/{allocator,router}.password`, `relay-budget/ca.certificate`, `relay-budget/witness.witness` — the independent Relay worker budget ledger's client files (`docs/runbooks/relay-worker-budget-authority.md` § Credential delivery). `relay-budget/witness` is the owner-accepted witness-store exception (same runbook, § External witness) | **LOST, and nothing re-creates them.** The daily `openbao-relay-budget-provision` Job (`relay-budget-provision-job.yaml`) recreates policies + k8s-auth roles `af-app-relay-budget` and `af-app-router-budget` only. ESO keeps the last rendered Secrets in `relay` and `llm-router` (Retain), and running consumers keep their mounted files until restarted. **`witness`: re-enter it ONLY from the operator's offline issuance record** (its latest entry), never from the ledger's `worker_budget.authority` row or from a snapshot, then follow § "After any restore: the Relay budget witness" below (the same comparison and deliberate roll). The passwords must equal the ledger roles' current ones; if unknown, withdraw authority and set new ones with `\password` (runbook step 5), then roll both consumers. `ca.certificate` is the public ailab root CA (`ansible/roles/openbao_agent/files/ailab-root-ca.crt`). |
| **OPERATOR-OWNED (Claude session checkpoints)** | `llm-router/claude-sessions.session_key` (llm-router decision 0008) | The `openbao-router-sessions-provision` Job restores only the `af-app-router-sessions` policy and Kubernetes auth role. Drain the router. Restore the current ring from restricted escrow, checking version IDs to avoid reviving retired keys. Wait for a fresh successful sync of ExternalSecret `llm-router/llm-router-sessions` and restart the singleton to reload its environment. ESO can retain an older Secret. If a key is lost, its checkpoints are unrecoverable. Preserve receipts and replay from client history. |
| **RELAY ROUTER CONNECTION** — operator-owned documents, an app-written escrow and an ESO-minted token; none seeded | `relay-router/relay/{admin-signer,reconciler-signer}.private_key`, `relay-router/router/trust.{admin,reconciler}_public_key`, and Relay's escrow `relay-router/escrow/<tenant>/<host-or-assistant>/<credential-id>` (`docs/runbooks/relay-router-connection.md`) | **LOST, and nothing re-creates them.** The daily `openbao-relay-router-provision` Job (`relay-router-provision-job.yaml`) recreates the three policies, the two k8s-auth roles and the token role `relay-router-escrow` only. A wipe also invalidates every escrow token minted from that role, so Relay's escrow, delivery and cleanup fail closed until ESO mints a new one: once the Job has re-created the role and the policy, force a sync of `relay/relay-router-files` (that runbook, "Escrow token"). Before that, rewrite the signer and trust documents from the operator's evidence or, if the private keys are gone, generate new key pairs with NEW kids and roll out both the Router trust and Relay together. Lost escrow documents make Relay schedule revocation of their credentials (Relay credential-operations.md); never re-create an escrow document by hand. ESO keeps the last rendered Secrets (Retain) and running consumers keep their mounted files until restarted, except the escrow token, which is a directory mount and follows the Secret. |
| **RELAY CONTROL METRICS COLLECTOR** — an operator-owned escrow; not seeded, not generated, never written or read by a Job or ESO | `relay-control/collector.token`: the raw bearer token of Relay's control-metrics collector (owner decision 2026-11-17; `docs/runbooks/relay-researcher-remaining-live-steps.md` step 3) | **LOST, and nothing re-creates it.** Its consumers are two plain Kubernetes Secrets created from pipes, which a wipe does not touch: `monitoring/relay-control-collector` (`token`, read by the ServiceMonitor) and `relay/relay-control-metrics` (`tenant-id`, `token-sha256`, `expires-at`, read by Relay's `metrics-files` init container at start). Re-escrow from the collector Secret by pipe, with the same newline normalization step 3 uses when hashing: first check that `kubectl -n monitoring get secret relay-control-collector -o jsonpath='{.data.token}' \| base64 -d \| tr -d '\n' \| sha256sum` equals `token-sha256` in `relay/relay-control-metrics`, then `kubectl -n monitoring get secret relay-control-collector -o jsonpath='{.data.token}' \| base64 -d \| tr -d '\n' \| bao kv put -mount=af relay-control/collector token=-`. If both are gone, rotate: a new token into the escrow and both Secrets, then roll Relay. The token expires at the `expires-at` key of `relay/relay-control-metrics` (first set to `2027-02-15T00:00:00Z`); rotate before then, the same way. |
| **RELAY INFRASTRUCTURE INSTALLATION KEY** — operator-owned escrow, not seeded, not generated, never written by a Job (from `docs/runbooks/relay-researcher-installation.md` step I3) | `relay-infrastructure/installation-key.installation_pem`, the PKCS#8 Ed25519 private key of the first Relay researcher installation | **LOST, and nothing re-creates it; restore it only from a raft snapshot.** The running agent does not read OpenBao: its Secret `relay-infra-control/relay-infrastructure-agent-key` was created from this document by hand (no ESO) and keeps working. A NEW key is a new installation identity: it needs a fresh approval in Relay and the reconciliation path of that runbook ("Rollback and retirement"), never a silent replacement under the old installation. |
| **RELAY CANDIDATE CAMPAIGN KEYS** — operator-owned ceremony keys; not seeded, not generated, never written or read by a Job or ESO (ailab #1753 comment 134379; the R0 key ceremony) | `relay-candidate/{issuer,journal-reply,holder}.private_key` (the campaign's candidate-run issuer, journal reply and holder journal keys, PKCS#8 Ed25519) and `relay-candidate/runs/<run-id>/permit.private_key` (one run's session-permit key) | **LOST, and nothing re-creates them; restore them only from a raft snapshot.** They are written once, create-only (`bao kv put -cas=0`), by the operator's ceremony; no seeder may ever cover `relay-candidate/*`. The issuer has no runtime Secret fallback, and until the journal and holder Secrets exist (the journal ceremony; R1's guards) neither do the reply and holder keys, so the ceremony takes a raft snapshot before the first run is signed and records its id on #1753. After any restore, recompute each public key (raw 32 bytes, unpadded base64url, 43 characters) and compare it with the values recorded on #1753: `bao kv get -mount=af -field=private_key relay-candidate/issuer \| openssl pkey -pubout -outform DER \| tail -c 32 \| basenc --base64url \| tr -d '=\n'` (likewise for `journal-reply`, `holder` and `runs/<run-id>/permit`). A missing or different issuer, reply or holder key means the campaign identity is lost: the signed runs stay valid as evidence, but the campaign cannot continue under them; a new campaign needs new keys, a new R0 and the owner's review. Never regenerate under the old paths. A run's permit key reaches the composer (stdin) and that run's hub Secret `relay/relay-worker-candidate-key-<d16>` only by the operator's pipe, never through ESO, so a wipe re-renders nothing. The ceremony snapshot holds R0's permit only. The nightly snapshot (§ Raft snapshot, 00:30Z) holds a later run's permit from the next night on; until then it is in none unless the operator takes one by hand after writing it (`WHY=relay-candidate-<run-id>`), and a wipe in between loses it. A wipe does not touch that run's hub Secret (a plain Kubernetes Secret, unaffected by Pod restarts), so the run keeps working; re-escrow the permit from it, as the collector row does: pipe the Secret's `session-key.pem` into `bao kv put -cas=0 -mount=af relay-candidate/runs/<run-id>/permit private_key=-` and check that its public key equals the run's `sessionPermitPublicKey` on #1753. Only when both the OpenBao copy and the Secret are gone is the permit lost: the run is then ended (gate withdrawn) or re-permitted under a fresh key and a fresh signed run. A run's permit key is deleted (`bao kv metadata delete`) once its hub Secret is no longer mounted; metadata deletion does not erase it from older snapshots. |
| **TRANSIT** — key material, not KV; recoverable ONLY from a raft snapshot | `transit/keys/workbricks-c1-{jwks-root,release,audit}` (ecdsa-p256, `exportable=false`, `allow_plaintext_backup=false`) — the Workbricks cell c1's signing keys (`workbricks-c1-provision-job.yaml`); `transit/keys/relay-image-signing{,-standby}` (same settings) — the Relay release image signing keys (`relay-image-signing-provision-job.yaml`, `docs/runbooks/relay-image-signing.md`) | **A wipe without a snapshot restore replaces the keys, and that is not silent damage you can ignore.** The daily `openbao-workbricks-c1-provision` Job re-enables `transit/` and creates the three keys, the four policies and the four k8s-auth roles, so the cell can sign again at once, but with NEW keys: every key attestation, release manifest and audit checkpoint signed before is unverifiable against the new public keys. The keys are non-exportable by design, so the ONLY way to keep them is the raft snapshot (§ Raft snapshot): restore it before the Job runs. If the keys were lost anyway, tell the Workbricks operators (their `operator-requests.md`) before the cell next publishes, so they re-anchor the JWKS root and re-sign the release records. **The Relay image signing keys** are recreated by the daily `openbao-relay-image-signing-provision` Job (it needs the `transit/` mount above, so it succeeds on a retry after the Workbricks Job), and the new keys verify NOTHING: Relay pins both old public keys in its source, so images signed before keep verifying, but the operator cannot sign a new release until Relay ships a release that pins the new pair through its protected path (both keys were lost, so the standby cannot bridge it). Until then do not sign; tell the console owner and send the two new PEMs (`relay-image-signing.md`, Keys). |
| **TRANSIT** — as the row above | `transit/keys/sp-identity-dump` (aes256-gcm96, `exportable=false`, `allow_plaintext_backup=false`) — wraps the data keys of the nightly dumps of hosted SpecPulse's identity database (`sp-identity-dump-provision-job.yaml`, `docs/runbooks/specpulse-hosted.md`) | **Without a snapshot restore, the dumps made so far open only with the owner's escrow key** (`docs/runbooks/owner-escrow.md`). The daily `openbao-sp-identity-dump-provision` Job makes a NEW key with its policies and roles, once `transit/` is there again, and the next dump uses it with no change in Git. Until that dump, the weekly restore drill fails. **Rotating the key is fine; never raise its `min_decryption_version` and never trim it:** each dump needs the key version of its night. The Job then refuses with the value it found. A raised minimum is undone with `bao write transit/keys/sp-identity-dump/config min_decryption_version=1`; a trim cannot be undone, and the older dumps then open only with the escrow key. |
| **SYNC-OWNED** — a FOURTH precedence: not seeded, and not restored by any seeder | `dev-workers/<hostname>.helmtest_kubeconfig` (ADR 0021; `tep_kubeconfig` was one until ADR 0037), `dev-workers/<hostname>.platform_kubeconfig` (ADR 0028, same CronJob) and `dev-workers/<hostname>.platform_pg_{user,password,valid_until}` (ADR 0028, a SECOND CronJob: `openbao-platform-pg-sync` in ns `strive-ailab`, which needs the k8s-auth role `platform-pg-sync` from the same daily provision Job and re-creates the Postgres roles itself — so it self-heals from a wipe with no operator action, and a worker missing those fields simply renders no platform credentials) | **LOST until a successful sync, and the order matters.** These are cluster-derived (TokenRequest against the `helmtest-dw<N>` / `platform-dw<N>` ServiceAccounts) and deliberately absent from `devworker-seeds.sops.yaml` — a seeded copy would be re-applied daily by the seed-wins loop and revert every worker to a stale bearer token. Sequence: **(1)** vault + `af` mount + **both** k8s-auth roles and the policy they share — `k8stoken-sync` and `platform-pg-sync`, all three created by the daily `openbao-devworker-provision` Job; **(2)** run **both** syncs and confirm each one's own success line — `openbao-k8stoken-sync` prints `validated N/N fields` (2 fields x live slots, 8/8 for the current four) and `openbao-platform-pg-sync` prints `published N/N slots`; **(3)** re-mint every AppRole secret-id (the row above); **(4)** ONLY THEN restart the workers' agents. Restarting before (2) is not merely early — `error_on_missing_key` + `exit_on_retry_failure` make a missing field exit the agent, so it sits in a restart loop with `~/.git-credentials` unmaintained. **And note what a wipe does NOT change: the agent config on disk.** A worker that had platform access keeps its `platform` stanzas in `/etc/openbao-agent/agent.hcl` across the wipe — the ansible gate only decides what a *future* run writes — so the pg-sync is not optional cleanup here; until it has published, that worker's agent exits on the missing field and takes `~/.git-credentials` with it. If both syncs cannot be restored promptly, stop the agent or remove those stanzas rather than leaving it to restart-loop. |

### Privileged consumers to account for before a wipe

The bootstrap workloads listed in the ceremony below (`openbao-init`, `openbao-unsealer`,
`openbao-provision`) all run the orchestrator image and are covered by the repin in step 1. The
privileged consumers below do **not** ride that image. They are every workload in `kubernetes/` that reads the Secret
`openbao-breakglass-token`: the provision Jobs and one CronJob. The three bootstrap workloads do not use it, and a new
token needs nothing from them: their manifests do not name it, and their Roles (`unseal-rbac.yaml`) let them read only
other Secrets, each by name. `scripts/tests/test_sp_identity_dump_key.py` compares this list with the manifests, so add
or remove an entry together with its manifest. It cannot see a Role that may read all Secrets of the namespace without
naming this one. Two readers with one name need an entry each, as
**`name` (CronJob, openbao)**:

- **`openbao-devworker-provision`** (ns `openbao`, `kubernetes/apps/infrastructure/security/openbao/
  devworker-provision-job.yaml`, ADR 0020) — the daily dev-worker AppRole/KV converger. It runs the
  official `openbao/openbao` image with an inline script ConfigMap and consumes **two** cluster
  objects: Secret `openbao-devworker-seeds` (in git, SOPS — `devworker-seeds.sops.yaml`) and Secret
  **`openbao-breakglass-token`** (**not in git**; data key `root_token`). The secret reference is
  `optional: false`, so a missing breakglass Secret makes the Job go red rather than silently skip.
- **`openbao-estate-provision`** (same directory, `estate-provision-job.yaml`) — the daily
  `af/estate/*` escrow seeder. Identical shape and identical dependencies: the SOPS seeds Secret
  (`openbao-estate-seeds`) plus the breakglass token, `optional: false`.
- **`openbao-dsh-provision`** (same directory, `dsh-provision-job.yaml`) — owns policy `af-app-dsh`,
  creates the k8s-auth role `af-app-dsh` when it is absent (it refuses one that differs), and creates
  `af/dsh/credentials` once (canary only; the contents are operator-owned). Breakglass token,
  `optional: false`; no seeds Secret. **Before you delete this role by hand** in an incident, suspend the owning Flux
  Kustomization, not the Job: `flux suspend kustomization openbao -n flux-system --context admin@ai`. Flux recreates the
  Job about daily, and the Job recreates the role. Resume it (`flux resume kustomization openbao -n flux-system
  --context admin@ai`) once the role may exist again.
- **`openbao-chatgpt-provision`** (same directory, `chatgpt-provision-job.yaml`, ADR 0026) — owns
  policies `af-app-litellm` and `dsh-codex-publisher` and the k8s-auth role `af-app-litellm`, and
  creates `af/litellm/chatgpt` once (empty `CHATGPT_*` keys + canary; the contents are the
  reviewer-2 publisher's). Breakglass token, `optional: false`; no seeds Secret. These two are what
  step (1) of the PUBLISHER-OWNED row above depends on.
- **`openbao-sp-identity-dump-provision`** (same directory, `sp-identity-dump-provision-job.yaml`) — owns transit key
  `sp-identity-dump`, policies `sp-identity-dump-encrypt` and `sp-identity-dump-decrypt` and the two k8s-auth roles of
  the same names (the dumps of hosted SpecPulse's identity database). Breakglass token, `optional: false`; no seeds
  Secret. What a wipe does to its key is in the TRANSIT row above.
- **`openbao-raft-snapshot-provision`** (same directory, `raft-snapshot-provision-job.yaml`) — owns policy and k8s-auth
  role `openbao-snapshot`, with which the nightly CronJob saves a raft snapshot. Breakglass token, `optional: false`, as
  for the provision Jobs below.
- **`openbao-home-net-unifi-provision-r2`** (same directory, `home-net-unifi-provision-job.yaml`) — owns policies
  `home-net-unifi-read` and `home-net-unifi-guest-wifi` and k8s-auth role `home-net-unifi`: the workstation's read
  of `af/estate/unifi` and its read and update of `af/estate/unifi-guest-wifi` (the guest Wi-Fi passphrase's copy)
  through ServiceAccount `openbao-clients/home-net-unifi` (owner decisions 2026-12-26). No KV document, no token.
- **`openbao-relay-budget-provision`** (same directory, `relay-budget-provision-job.yaml`) — owns policies and k8s-auth
  roles `af-app-relay-budget` and `af-app-router-budget`, the readers of `af/relay-budget/*`. No KV document.
- **`openbao-relay-image-signing-provision`** (same directory, `relay-image-signing-provision-job.yaml`) — owns the two
  transit keys `relay-image-signing` and `relay-image-signing-standby`, and policy and token role `relay-image-signer`.
  It needs the `transit/` mount, which the Workbricks Job makes.
- **`openbao-relay-router-provision`** (same directory, `relay-router-provision-job.yaml`) — owns three policies, two
  k8s-auth roles and token role `relay-router-escrow` for the Relay Router connection. No KV document, no token.
- **`openbao-router-sessions-provision`** (same directory, `router-sessions-provision-job.yaml`) — owns policy and
  k8s-auth role `af-app-router-sessions`, the reader of `af/llm-router/{claude-sessions,management-keys}`. No KV
  document.
- **`openbao-loki-push-provision`** (same directory, `loki-push-provision-job.yaml`) — owns policy and
  k8s-auth role `af-app-loki-push`, and creates `af/loki-push/reviewer-1` and `af/loki-push/reviewer-2` once.
- **`openbao-strive-pg-harness-provision`** (same directory, `strive-pg-harness-provision-job.yaml`) — owns policy and
  k8s-auth role `af-app-strive-pg-harness`, and creates the five `af/strive/pg-*` login documents once, each with a
  generated password.
- **`openbao-tofu-controller-provision`** (`kubernetes/apps/tofu-controller-proof/openbao-provision-job.yaml`, ADR 0052) —
  owns policy and k8s-auth role `af-app-tofu-controller-state`, and creates `af/tofu-controller/state-encryption` once
  with a generated passphrase. Breakglass token, `optional: false`. It runs since its Flux unit was switched on
  (`docs/runbooks/tofu-controller.md`, step 3). After the first approved apply it never generates again: a wipe then
  loses the passphrase, and the last copy is the rendered Secret in `tofu-controller-proof`.
- **`openbao-relay-agent-iac-provision`** (`kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml`, ADR 0052) — owns
  the policies and k8s-auth roles of the Relay agent VM applier (`af-app-relay-agent-iac-sdn`, `af-app-relay-agent-iac-vm`,
  `af-app-relay-agent-vm-gate`), those with which the VM agent reads its provider token (`af-app-relay-vm-agent`), those of the
  host release's signer (`relay-agent-host-signer`) with its transit key, those of the signer of the agents' policy
  (`relay-agent-policy-signer`) with its transit key `relay-fleet-policy`, the policies `relay-agent-iac-bootstrap`
  and `relay-agent-release-key-read` (their two logins only for the hours of the bootstrap: `bootstrap_login.open_until`
  of `kubernetes/infra/relay-agent-identity/site.yaml` opens them, and the first run of the Job after that time takes
  them away), and the two state passphrases under `af/relay-agent-iac/`. Breakglass token, `optional: false`. It runs
  since its Flux unit was switched on (`docs/runbooks/relay-agent-applier.md`, "First install, in order", step 3). Once it
  has run, a wipe loses three things that it does not bring back:
  the two passphrases (it generates none once generation is closed; the last copies are the rendered Secrets
  `relay-agent-iac-state-encryption` in `relay-agent-sdn` and `relay-agent-vm`, and the raft snapshot), the two signing keys
  (they cannot be exported, so only a raft snapshot has them. Without one the Job makes new keys of the same names by itself, as
  soon as the mounts are there; the public half of each comes into Git later, with a reviewed pull request), and the
  Proxmox tokens (the owner bootstrap runs again). `docs/runbooks/relay-agent-applier.md`.
- **`openbao-workbricks-c1-provision`** (same directory, `workbricks-c1-provision-job.yaml`) — enables the `transit/`
  mount, and owns five transit keys and six policies with their k8s-auth roles for the Workbricks cell and its release
  namespace.
- **`openbao-snapshot-drill`** (same directory, `raft-snapshot.yaml`) — a CronJob that provisions nothing. It is
  **suspended**, and only the operator starts it ("The drill", below). It mounts the token as a file, to count
  what is in the live vault and in the copy it restores.
- **The breakglass token is scoped to the CURRENT vault state — a wipe kills it.** After a fresh
  `openbao-init` the old root token is meaningless, and there is no way to make a new one later:
  2.5.5 disables `generate-root`, `openbao-keys` carries only `cluster_id` + `unseal_key` (no root
  token), and the init Job revokes its own root token when it finishes. So the **only** moment a
  replacement breakglass token can be captured is during the re-bootstrap, while that fresh root
  token still exists — capture it then and rewrite the `openbao-breakglass-token` Secret, or the
  dev-worker subtree stops converging with no privileged path left to fix it.

**Do not revoke the breakglass token: this estate has no rotation procedure for it.** It is a root token without an end,
kept from the re-bootstrap of 2026-08-30. No runbook or script here describes how to replace one in a live vault, and
nothing was rehearsed. What a procedure has to respect:
- **A mistake cannot be undone.** With no valid root token only the wipe ceremony is left: `generate-root` is disabled
  (recorded for 2.5.5; the server is 2.6.2 now, and this was not checked again).
- **A token made with plain `bao token create` is a child of the old one and is revoked with it.** Only an orphan
  survives. Seen on a throwaway OpenBao 2.6.2, not on this vault: after the old root token was revoked, the child was
  dead, and a token made with `-orphan -policy=root` still worked. Do not rely on `-mode=orphan` at the revocation
  instead: one forgotten flag then loses both.
- **What dies with it:** every token that is its child. The token roles make none: `relay-image-signer`
  (`relay-image-signing-provision-job.yaml`) and `relay-router-escrow` (`relay-router-provision-job.yaml`) both set
  `orphan=true` and read it back, and step 5 of "Restoring OpenBao without its Secrets in Velero" mints the operator
  token with `-orphan`. Policies, k8s-auth roles, transit keys and KV documents are no tokens and stay. **Open
  check:** the repository cannot show tokens that somebody made by hand with the breakglass token.

**After the Secret holds another token** (today only a re-bootstrap makes one, the last point of the list above):
1. Run every provision Job above again: delete the finished ones, then
   `flux reconcile kustomization openbao -n flux-system --context admin@ai`, or without the flux CLI (also a write: it
   sets the annotation that asks Flux for a pass, and does not wait for it):

   ```sh
   kubectl --context admin@ai -n flux-system annotate --overwrite kustomization/openbao \
     reconcile.fluxcd.io/requestedAt="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
   ```

   Without either, each runs by itself within about 25 hours (`ttlSecondsAfterFinished` and Flux's hourly pass).
   All must complete. One with a bad token stops at its first call (`openbao unreachable/sealed or the breakglass token
   was rejected`, or a refused `bao token lookup`) and changes nothing.

   **The order matters only in an empty vault**, after a re-bootstrap. No Job waits for another. Each one stops at what is
   missing and is retried for some minutes (`backoffLimit: 6`), so Flux may make them all at once. What needs what:
   1. `openbao-provision` before all but the image signing Job: it makes the `af` mount and the `kubernetes` auth method.
      `openbao-dsh-provision` needs that `auth/kubernetes` mount for its first step, the role `af-app-dsh`.
   2. `openbao-estate-provision` before `openbao-workbricks-c1-provision`, whose last part copies a password from
      `af/estate/registry`.
   3. `openbao-workbricks-c1-provision` before `openbao-relay-image-signing-provision`,
      `openbao-sp-identity-dump-provision` and `openbao-relay-agent-iac-provision`: it makes the `transit/` mount, before
      that last part.

   A Job that used up its retries stays `Failed` for a day (`ttlSecondsAfterFinished`). Its log names what was missing.
   Once that is there, delete the Job and ask Flux for a pass again, as above.
2. Start the drill by hand. It must end with `RESULT: MATCH`. It needs no newer nightly snapshot: it takes its own from
   the live vault, after its pod has read the Secret, and uses no stored one.
3. Renew the owner's escrow bundle, which holds a copy (`docs/runbooks/owner-escrow.md`). A **stored** raft snapshot
   from before knows only the old token: after a restore of it, the new one is not valid.

Four operator scripts also read the Secret live, at each run, so they need no change but fail while it is wrong:
`scripts/relay-operator.py`, `scripts/relay-image-sign.py`, `scripts/relay-e2e-window.py` and
`scripts/openbao-revoke-slot-holder.sh`. `scripts/edge/gateway.py` no longer does (2026-12-26): it reads the UniFi key
with the scoped login `home-net-unifi` (`scripts/edge/unifi_key.py`), and falls back to the SOPS seeds.

## The bootstrap Jobs, and disaster notes

Moved here from the AgentForge activation runbook when AgentForge was retired (2026-10-31, ADR 0041). OpenBao's
bootstrap still runs `agentforge` CLI code from the orchestrator image pinned in the three manifests below.
Flux deploys OpenBao (TLS via `openbao-tls`), and these run on their own:
- **`openbao-init`** (`unseal-job.yaml`) initializes and unseals, writing `openbao-keys` (the unseal key and
  `cluster_id`) and `openbao-bootstrap-token` (root). It is idempotent and fail-closed: it never re-inits
  over a live vault, and a `cluster_id` disagreement or a partial death is a hard failure.
- **`openbao-unsealer`** (`unsealer.yaml`, a Deployment) re-unseals after any restart. It reads
  `openbao-keys` only.
- **`openbao-provision`** (`provision-job.yaml`) creates the `af` KV mount, the `kubernetes` auth backend
  (server-SA TokenReview, no static JWT), the base policies, the canary role and seed, and the operator
  seeds (`{}` now). It mints the durable, add-only operator reconcile token into the Secret
  **`openbao-operator-provisioner-token`** (policy `agentforge-operator-provisioner`; the identity every
  later run uses, and the one ceremony step 7 checks). It writes the `openbao-state` sentinel, then
  **revokes root and deletes `openbao-bootstrap-token`**. On that same root path it also mints `openbao-provisioner-token` for the
  retired provisioner; `retired-token-revoker.yaml` removes it (§ "After a re-bootstrap" below).

Verify with `just openbao-status`: the init and provision Jobs Succeeded, `openbao-state.provisioned=true`,
`openbao-bootstrap-token` gone, and the **`openbao-canary` ExternalSecret Ready=True** (the end-to-end
k8s-auth proof).

**Disaster notes:**
- `openbao-init` refuses to re-init if `openbao-keys` exists but the vault is uninitialized (a stale key or a
  lost PV). It fails loudly rather than minting a NEW vault that orphans every stored secret.
- Losing `openbao-keys` after init means an unrecoverable seal unless the key comes back: restore it from the
  escrow copy `kubernetes/infra/openbao-unseal.sops.yaml` (ceremony step 6), or restore the vault PV from a
  backup together with its matching key (Velero holds the PV, never the key: "Restoring OpenBao without its
  Secrets in Velero" below). There is no re-key path (OpenBao 2.5.5 answers 405 to `operator rekey`, as
  it does to `generate-root`; see "When to use" at the top); otherwise it is the wipe ceremony below.
- The unseal key and the root token (before its revocation) live only in the `openbao` namespace. The
  unsealer reads the unseal key only.
- **Accepted residual:** `openbao-keys` is an ordinary Kubernetes Secret. Secrets ARE encrypted at rest in
  etcd: checked read-only on talos-cp1 on 2026-12-04, kube-apiserver runs with
  `--encryption-provider-config=/system/secrets/kubernetes/kube-apiserver/encryptionconfig.yaml`, whose
  `secrets` providers are `secretbox` first and `identity` only as the read fallback, keyed by the machine
  config's `secretboxEncryptionSecret` (Talos generates and enables it; this note previously said otherwise).
  That protects a bare etcd snapshot. It does not protect a control-plane disk or machine-config read (the
  secretbox key is in the machine config, the Terraform state and the SOPS recovery bundle), and it does not
  protect API-level backups (next item).
- **Decided (owner, 2026-12-19): the unseal key and the privileged tokens are not in Velero.** Velero's daily
  and weekly schedules include the `openbao` namespace, and their resource tarballs are not Kopia-encrypted,
  so a copy of `openbao-keys` next to the vault's storage would let anyone with the bucket (or its Drive
  copy) unseal it. Five Secrets carry `velero.io/exclude-from-backup=true`, which Velero honours on each
  item's own labels: `openbao-keys`, `openbao-breakglass-token`, `openbao-operator-provisioner-token`,
  `openbao-bootstrap-token` and `openbao-boot` (the last two exist only during a first bootstrap). Their
  writers are the retired AgentForge image's code or a hand ceremony, so the label comes from the
  `openbao-backup-exclusion` CronJob (`backup-exclusion.yaml`, every 15 minutes, `patch` on those five names
  only), and `OpenBaoSecretNotExcludedFromBackup` pages when one of them stays unlabelled for 35 minutes
  (ADR 0010). `patch` is not label-only by itself: the ValidatingAdmissionPolicy
  `openbao-backup-exclusion-label-only` denies that ServiceAccount any change but the label, and the read
  that a patch's answer allows is an accepted residual (whoever can run a pod as it in `openbao` can already
  mount any Secret there). Recovery uses the escrows instead: next section.

## Restoring OpenBao without its Secrets in Velero

A Velero restore of the `openbao` namespace brings back the vault's storage (PVC `data-openbao-0`), the
`openbao-state` ConfigMap and every other object it includes, but none of the five labelled Secrets above. (An etcd
restore, `talosctl bootstrap --recover-from` in ADR 0010's DR order, is different: etcd still holds them.)

**While `openbao-keys` is missing** (AgentForge `provisioner/bootstrap.py`, the code the pinned image runs):
- `openbao-unsealer` waits. Every 15 seconds it logs `openbao-unseal: pass failed: keys Secret missing;
  cannot unseal`, without crashing or restarting, and it unseals on its first pass after the Secret exists.
- `openbao-init` is the danger. On the restored, initialised vault it fails (`vault initialized but keys
  Secret MISSING; cannot unseal (disaster)`). On an EMPTY data volume, because it ran before the restore, it
  initialises a NEW vault and writes a new `openbao-keys`, which orphans the restored data. With the
  escrowed `openbao-keys` in place first, it refuses instead (`stale keys Secret over an uninitialized
  vault`), and once the volume is back it checks the vault's `cluster_id` against the key's.
- The breakglass-auth Jobs fail until `openbao-breakglass-token` exists (`optional: false`), and
  `openbao-provision` needs `openbao-operator-provisioner-token`, its reconcile identity.

**The order:**
1. Keep Flux from running the Jobs: `flux suspend kustomization openbao -n flux-system --context admin@ai`.
   On a cluster rebuilt from nothing, the `openbao` Kustomization waits for `infrastructure`: suspend it as
   soon as it exists, before it first applies. Then create only its Namespace, so that step 2 has somewhere
   to write and no Job starts:
   `kubectl --context admin@ai apply -f kubernetes/apps/infrastructure/security/openbao/namespace.yaml`.
2. Recreate `openbao-keys`, labelled, before the restore, from the first source that works. Never print it:
   pipe it, as below.
   - **a. The SOPS escrow** `kubernetes/infra/openbao-unseal.sops.yaml` (ceremony step 6 keeps it current;
     both fields matched the live Secret on 2026-12-19; the owner is not needed):
     ```sh
     export SOPS_AGE_KEY_FILE="$(cd "$(git rev-parse --git-common-dir)/.." && pwd -P)/kubernetes/infra/_out/age.agekey"
     sops -d kubernetes/infra/openbao-unseal.sops.yaml \
       | kubectl --context admin@ai label --local -f - velero.io/exclude-from-backup=true -o yaml \
       | kubectl --context admin@ai create -f -
     ```
     To check, while the vault is still up, that it holds the live key. It prints MATCH, MISMATCH or ERROR
     per field and never a value. ERROR means one side could not be read or came back empty, which proves
     nothing either way:
     ```sh
     check() (
       set -o pipefail
       live=$(kubectl --context admin@ai -n openbao get secret openbao-keys -o jsonpath="{.data.$1}" | base64 -d) &&
         esc=$(sops -d --extract "[\"stringData\"][\"$1\"]" kubernetes/infra/openbao-unseal.sops.yaml) &&
         [ -n "$live" ] && [ -n "$esc" ] || { echo "$1 ERROR: could not read both sides"; exit 1; }
       [ "$live" = "$esc" ] && echo "$1 MATCH" || { echo "$1 MISMATCH"; exit 1; }
     )
     check unseal_key; check cluster_id
     ```
   - **b. The owner's escrow**, when the workstation and its age key are lost too. **The owner must be
     present**: only they hold its passphrase. In Google Drive, My Drive/ailab-escrow: read
     `RECOVERY-README.txt`, decrypt the tier-0 bundle with the owner's passphrase, and recreate
     `openbao-keys` from `cluster/secrets.json` as the README describes, with the label. The bundle also
     holds `openbao-breakglass-token`; the SOPS escrow does not.
3. Recreate `openbao-breakglass-token` (data key `root_token`) the same way, from (b). Without (b) there is
   no copy: the vault still unseals and serves, but the breakglass-auth Jobs stay red and step 5 waits for
   the owner.
4. Restore the namespace from Velero, **without its Jobs and CronJobs**. Velero would otherwise recreate them
   whatever Flux's suspension, and they would run before step 5. Flux recreates them in step 6. Pick the
   backup with `kubectl --context admin@ai -n velero get backups.velero.io`, then:
   ```sh
   kubectl --context admin@ai create -f - <<'EOF'
   apiVersion: velero.io/v1
   kind: Restore
   metadata:
     name: openbao-restore-YYYYMMDDHHMM
     namespace: velero
   spec:
     backupName: <the backup>
     includedNamespaces: [openbao]
     excludedResources: [jobs.batch, cronjobs.batch]
   EOF
   kubectl --context admin@ai -n velero get restores.velero.io openbao-restore-YYYYMMDDHHMM -o jsonpath='{.status.phase}'
   ```
   Wait for `Completed` (and the volume's `DataDownload`). The restored `openbao-unsealer` unseals within 15
   seconds; `bao status` in `openbao-0` shows `Sealed false`. If the unsealer logs `unseal did not clear
   sealed (wrong key?)`, the key belongs to another vault: stop, delete nothing, and find the matching key.
5. Re-mint `openbao-operator-provisioner-token` with the breakglass token, before any provisioning Job
   runs. **First check whether the restore brought it back.** A backup taken before the exclusion (the
   scheduled ones until their TTLs end, ADR 0010) still holds all five Secrets. Velero does not overwrite the
   ones steps 2 and 3 created (it skips existing objects), but it restores this one. If
   `kubectl --context admin@ai -n openbao get secret openbao-operator-provisioner-token` finds it, check it
   still works (ceremony step 7's `bao token lookup` with it), label it
   (`kubectl --context admin@ai -n openbao label secret openbao-operator-provisioner-token velero.io/exclude-from-backup=true`)
   and skip the mint. Only if it is absent, or no longer works (delete it first), mint a new one. These are
   the parameters `openbao-provision` uses on its root path (`bootstrap.py`: an orphan, renewable token with
   the default TTL, policy `agentforge-operator-provisioner`, data key `token`):
   ```sh
   ( set -o pipefail
   kubectl --context admin@ai -n openbao get secret openbao-breakglass-token -o jsonpath='{.data.root_token}' | base64 -d |
     MSYS_NO_PATHCONV=1 kubectl --context admin@ai -n openbao exec -i openbao-0 -c openbao -- sh -c '
       read -r T; export BAO_TOKEN="$T" BAO_ADDR=https://127.0.0.1:8200 BAO_SKIP_VERIFY=true
       bao token create -orphan -renewable=true -policy=agentforge-operator-provisioner -field=token' |
     python3 -c 'import json, sys; t = sys.stdin.read().strip(); t or sys.exit("no token was minted: nothing created"); print(json.dumps({
       "apiVersion": "v1", "kind": "Secret",
       "metadata": {"name": "openbao-operator-provisioner-token", "namespace": "openbao",
                    "labels": {"velero.io/exclude-from-backup": "true"}},
       "stringData": {"token": t}}))' |
     kubectl --context admin@ai create -f - )
   ```
   A failed mint creates nothing, and the command exits non-zero. The old token is still valid in the
   restored storage until its TTL ends; so is a token minted by an attempt whose last step failed. Once the
   new one works (ceremony step 7's `bao token lookup`), revoke those by accessor with the breakglass token.
6. `flux resume kustomization openbao -n flux-system --context admin@ai`. Flux recreates the Jobs and
   CronJobs the restore left out. `openbao-init` finds the vault unsealed and checks its `cluster_id` against
   the key's; a `cluster_id mismatch` means the key belongs to another vault (stop, delete nothing). Then
   verify as in "The bootstrap Jobs" above (`just openbao-status`), and that all five Secrets that exist are
   labelled:
   `kubectl --context admin@ai -n openbao get secrets -L velero.io/exclude-from-backup`.

### Checking what a Velero backup holds

To prove that a backup does (or does not) hold the five Secrets, read its resource list. Four traps, each seen on
2026-12-20:
- **Pick the Velero SERVER pod by name.** `kubectl exec deploy/velero` can land on a `node-agent` pod: the
  Deployment's selector also matches the DaemonSet's pods.
- **`velero backup describe --details` needs `--cacert <BSL CA>` or `--insecure-skip-tls-verify`.** Without either it
  cannot download the resource list from versitygw (a self-signed CA), and still exits 0, printing no list: an
  absent Secret and an unread list look the same. The BSL itself skips verification (`insecureSkipTLSVerify`), so the
  server pod has no CA file; from the workstation's own velero CLI, use `--cacert` with the `ca.pem` of
  `kubernetes/apps/backup/talos-backup/versitygw-ca.yaml`.
- **Strip presigned URLs before anything is logged or pasted.** The error text carries a presigned versitygw URL
  whose query holds the access key id.
- **Always keep a positive control**: a resource the backup must hold (`openbao/openbao-tls`). If the control is not
  listed, the check proved nothing.
```sh
B=<backup name>   # kubectl --context admin@ai -n velero get backups.velero.io --sort-by=.status.startTimestamp
P=$(kubectl --context admin@ai -n velero get pods -o name | grep '^pod/velero-')
[ "$(printf '%s\n' "$P" | grep -c .)" -eq 1 ] || echo "STOP: not exactly one Velero server pod: $P"
kubectl --context admin@ai -n velero exec "$P" -c velero -- /velero backup describe "$B" --details \
    --insecure-skip-tls-verify 2>&1 | grep -v -E 'X-Amz-|://[^ ]*[?]' > "$T/describe.txt"
grep -q -- '- openbao/openbao-tls$' "$T/describe.txt" && echo "control: PRESENT" || echo "control: ABSENT (check proves nothing)"
grep -E -- '- openbao/openbao-(keys|breakglass-token|operator-provisioner-token|bootstrap-token|boot)$' "$T/describe.txt" \
  && echo "HELD: root material in this backup" || echo "none of the five"
```
(`$T` is a private scratch directory.) A backup taken before the labeller (ADR 0010) shows the Secrets; one taken
after shows the control and none of the five, as `velero-daily-20261220020047` did.

## Raft snapshot

A wipe loses KV (above); a raft snapshot does not, and it is the ONLY copy of the transit keys and of every
operator-owned document. A snapshot is the whole vault, encrypted with the barrier key: it opens only together with
the unseal key of the vault that took it. Keep the two apart, and never commit either.

### Nightly (automatic, since 2026-12)

CronJob `openbao-snapshot` (`security/openbao/raft-snapshot.yaml`, ADR 0010 "OpenBao raft snapshots") runs at
00:30Z. It logs in as k8s-auth role `openbao-snapshot` (`read` on `sys/storage/raft/snapshot` only, a 5-minute batch
token; `raft-snapshot-provision-job.yaml`), checks the tar (exactly `meta.json`, `state.bin`, `SHA256SUMS`,
`SHA256SUMS.sealed`; the sums verify), encrypts it with sops to the owner's escrow recipient
(`scripts/escrow/recipient.txt`), and uploads two objects to bucket `openbao-snapshots` on versitygw:
- `openbao-<UTC>-<hex>.snap.sops`: a sops JSON envelope (`--input-type binary`) whose one recipient is the escrow's;
- `openbao-<UTC>-<hex>.snap.sops.sha256`: the sidecar, the plaintext's and the ciphertext's sha256 in `sha256sum -c`
  form, uploaded last (no sidecar, no complete snapshot).

**The uploader cannot read.** Its key (Secret `openbao-snapshots-uploader`) may PutObject and AbortMultipartUpload
only: no List, GET or HEAD. So it makes two PUTs (`rclone copyto --s3-no-check-bucket --s3-no-head --no-check-dest`),
succeeds when both return 2xx, logs both local digests, and never checks the destination or reads anything back. It
sets no tags (a PUT with tagging is refused). Both PUTs carry Content-MD5 and `If-None-Match: *`, and versitygw
enforces both (the operator's probes, 2026-12-20): bytes changed on the way get **400 BadDigest** and nothing is
stored; a name that already exists (a replay, a collision) gets **412 PreconditionFailed** and the first body stays.
Either fails the Job, so `OpenBaoSnapshotFailed` fires. The names are unique as well (the UTC second plus 8 random
hex). The bucket has no versioning (versitygw answers 501) and no object lock; object lock would need a new bucket
and is a possible later hardening, not something this relies on.

**Verification happens off-site, at 01:00Z.** CronJob `rclone-openbao` (`backup-offsite/rclone-openbao-cronjob.yaml`)
holds the read-only key (Secret `openbao-snapshots-reader`: ListBucket and GetObject). It lists the bucket, downloads
every complete pair not yet at `gdrive-crypt:openbao-snapshots`, checks the ciphertext's sha256 against the sidecar
BEFORE any Drive write (a mismatch is never copied), copies exactly the verified files (`copyto --immutable`, the
ciphertext first), checks them with `rclone cryptcheck --one-way`, and only then writes `<ciphertext>.verified` next
to them. A pair counts as off-site only while that marker and both its files are there with no repair or loss still
open (below), so a copy whose check failed is checked again by the Job's retry and by every later run until it passes. It fails when no complete pair is newer than 24h (at 01:00Z: tonight's
is missing), when the newest ciphertext still has no sidecar 30 minutes after its stamp, when a pair from the last
24h mismatches, and on any failed listing, copy or check. What only the admin key could remove is counted in its log
and left alone, so it cannot keep the verifier red: older orphans (a ciphertext without a sidecar, a sidecar without
a ciphertext), older mismatches, foreign names, and names stamped more than an hour ahead (they never stand in for
tonight's pair).
**Nothing deletes a snapshot, and they are not pruned yet.** Neither key can delete, and the verifier never deletes
off-site. At about 1 MB a night (0.4 GB a year) no pruning is scheduled. If it is ever wanted, it is an operator act
with the gateway admin key (`versitygw.env` on the NAS): delete whole pairs (ciphertext and sidecar) older than the
chosen retention, never the newest verified pair, then the same pairs from `gdrive-crypt:openbao-snapshots` through
the `rclone-offsite-config` remote, and record the retention in ADR 0010. The nightly snapshots never carry the
unseal key (ADR 0021 §5, tier 0).

| Alert | Fires when | Look at |
|---|---|---|
| `OpenBaoSnapshotStale` | the uploader has not succeeded in 26h, or never | `kubectl -n openbao get cronjob,jobs -l app.kubernetes.io/name=openbao-snapshot` |
| `OpenBaoSnapshotFailed` | an uploader run failed after its last success, or before its first | the failed Job's containers, in order: snapshot, encrypt, upload |
| `OpenBaoSnapshotVerifyFailed` | at once, when a verifier run failed after its last success, or before its first | the `rclone-openbao` Job's log: it names the object and the step |
| `OpenBaoSnapshotUnverified` | the verifier has not succeeded in 26h, or never | the verifier's Jobs, then `OpenBaoSnapshotStale` |

A `MISMATCH` line in the verifier's log means the bucket holds a ciphertext that is not the one its sidecar
describes. That pair is not copied and stays in the bucket: compare the digests in the uploader's log of that night
with the sidecar, and take a new snapshot by hand (below) rather than trusting the pair. It fails the verifier for
24h after its stamp, then is only logged. A `FAIL cryptcheck` that repeats night after night is a damaged Drive copy:
remove that ciphertext and sidecar from `gdrive-crypt:openbao-snapshots` with the `rclone-offsite-config` remote (the
bucket copy is intact and verified), and the next run copies and checks the pair again.

**A pair lost off-site after its verification.** While its pair is still in the bucket, a file missing off-site is a
repair: the log says `WARN lost off-site after verification`, and the run copies only what is missing under a
`<ciphertext>.repair-<id>` marker, cryptchecks the pair and closes the marker with `.repaired-<id>`. The summary
counts it as `repaired` only then; a repair whose check failed is checked again by every run. A verified pair the
bucket cannot repair is `LOST`: its files are gone off-site (or its repair is still open) and its pair left the
bucket, or, older than 24h, its bucket pair no longer matches its sidecar or its kept `.verified` attests other bytes.
Only the admin key could undo any of these, so a loss signals ONCE, never nightly and never silently:

- The first Job that finds it writes `<ciphertext>.lost-<Job name>` next to the pair in `gdrive-crypt:openbao-snapshots`
  and fails; its retry finds that name and fails too, even if it repaired the pair meanwhile, so the Job fails and
  `OpenBaoSnapshotVerifyFailed` fires. The marker is off-site because the reader key cannot write the bucket. Read it
  (`rclone cat` through the `rclone-offsite-config` remote): what was found and the hashes there were (the kept
  marker's line always, or, with the `.verified` gone too, the one the pair's last closed loss recorded; for a
  mismatch, the bucket's ciphertext digest and the sidecar's; a pair gone from the bucket has only the kept one).
- Every later Job logs `LOST (acknowledged)`, counts it in the summary (`lost N (acknowledged M)`) and passes, so a
  non-zero count stays visible in every log, even after the `.verified` is gone too.
- Only a Job the alert watches (`rclone-openbao-<digits>`, as the schedule and the commands below name them) writes a
  marker. A run under another name, or none, fails and writes nothing, so its unwatched failure cannot use up the
  signal. A marker that cannot be written leaves nothing, and the next Job signals again; a duplicated name off-site
  (Drive allows two files under one name) fails every run for that pair until `rclone dedupe` resolves it.
- The failed Job also leaves `OpenBaoSnapshotUnverified` to fire at 26h, about two hours later, although tonight's pair
  was verified (its log says so). After reading the marker, re-run the Job by hand (below): it counts the loss as
  acknowledged, succeeds and clears both alerts.

A lost pair is a lost restore point, not a lost vault, while newer verified pairs exist; if it was the newest, take a
snapshot by hand (below). To bring it back, put the pair's original bytes into the bucket with the admin key. The next
run checks them against the hash its losses recorded (when the `.verified` is gone too: every loss of the pair, closed
ones included, binds it; it then writes a new `.verified` first), repairs the pair, closing its open repairs too, writes `<ciphertext>.restored-<Job name>` before closing any repair, and the loss is closed,
so a later loss of the same pair signals again. Other bytes under its name stay lost, and fail every run while the
pair is less than 24h old. Nothing deletes a marker.

A run by hand, e.g. right after a risky write, then its verification. Name each with digits only, so the Failed
alerts read them:
```sh
kubectl --context admin@ai -n openbao create job --from=cronjob/openbao-snapshot "openbao-snapshot-$(date -u +%s)"
kubectl --context admin@ai -n openbao logs "job/openbao-snapshot-<that number>" --all-containers --prefix
kubectl --context admin@ai -n backup-offsite create job --from=cronjob/rclone-openbao "rclone-openbao-$(date -u +%s)"
kubectl --context admin@ai -n backup-offsite logs -f "job/rclone-openbao-<that number>"   # ends with RESULT: OK
```
The uploader's log names the object and both digests; neither log holds a token or a key. After the merge that adds
them, run both once, in this order, so the `absent()` arms of the Stale and Unverified alerts clear.

### By hand, before ANY server upgrade or risky change

Take one before a chart/image bump rolls `openbao-0` (the StatefulSet is `RollingUpdate` since 2026-09-27, so
MERGING the bump is the roll), and before anything else that touches `/openbao/data`. First taken 2026-09-27 on 2.5.5
before the 2.6.2 roll; it is ~0.7 MB. A nightly is up to a day old; this one is the state you are about to change.

```sh
WHY=pre-upgrade   # a word saying why this snapshot exists
OUT=kubernetes/infra/_out/openbao-raft-$(date -u +%Y%m%d)-$WHY.snap   # _out/ is gitignored
umask 077
kubectl --context admin@ai -n openbao get secret openbao-breakglass-token     -o jsonpath='{.data.root_token}' | base64 -d |
  MSYS_NO_PATHCONV=1 kubectl --context admin@ai -n openbao exec -i openbao-0 -c openbao -- sh -c '
    read -r T; export BAO_TOKEN="$T" BAO_ADDR=https://127.0.0.1:8200 BAO_SKIP_VERIFY=true
    bao operator raft snapshot save /tmp/s.snap >/dev/null 2>/tmp/s.err || { cat /tmp/s.err >&2; exit 1; }
    cat /tmp/s.snap; rm -f /tmp/s.snap /tmp/s.err' > "$OUT"
tar tzf "$OUT"   # expect meta.json, state.bin, SHA256SUMS, SHA256SUMS.sealed
```

The token goes pod-ward on stdin, never on a command line or stdout. This copy is NOT sops-encrypted (only the
barrier key protects it): it stays in the workstation's gitignored `_out/`, apart from `openbao-keys`.

### Restore

1. **The file.** A hand-taken `.snap` from `_out/` is ready. A nightly needs the owner: fetch
   `openbao-<UTC>-<hex>.snap.sops` and its `.sha256` (versitygw `openbao-snapshots` with the read-only key, or
   `gdrive-crypt:openbao-snapshots` through the `rclone-offsite-config` remote, where a `.verified` file marks each
   pair the verifier checked), check the ciphertext line with `sha256sum -c --ignore-missing`, then,
   with the owner present (only they hold the passphrase; `docs/runbooks/owner-escrow.md`), on a memory-backed
   directory:
   ```sh
   age -d -o "$T/escrow-identity.txt" escrow-identity.age          # the owner types the passphrase
   SOPS_AGE_KEY_FILE="$T/escrow-identity.txt" sops -d --input-type json --output-type binary \
     openbao-<UTC>-<hex>.snap.sops > openbao-<UTC>-<hex>.snap
   sha256sum -c --ignore-missing openbao-<UTC>-<hex>.snap.sops.sha256    # now the plaintext line too
   rm -f "$T/escrow-identity.txt"
   ```
2. **Same seal** (the vault was not re-initialised): `bao operator raft snapshot restore <file>` from inside
   `openbao-0` with the breakglass token (copy the file in with `kubectl cp` first).
3. **After a wipe re-initialised it**: `restore -force`. It bypasses exactly the seal consistency check. OpenBao
   then seals itself, and only the unseal key of the vault that TOOK the snapshot opens it (a later one is refused):
   the SOPS escrow `kubernetes/infra/openbao-unseal.sops.yaml` as of the snapshot (git history keeps older ones), or
   the tier-0 bundle. Put that key into `openbao-keys` (the unsealer reads it; "Restoring OpenBao without its Secrets
   in Velero", step 2), and use the snapshot-era breakglass token afterwards: the restored token store has it.
   Proven: `scripts/tests/test_openbao_raft_snapshot.py` does exactly this between two disposable 2.6.2 servers with
   different seals, and the drill below does it with the real data.
4. Rolling the IMAGE back after a newer server has written storage is not a proven rollback: restore the snapshot
   onto the version that took it instead.

### The drill (operator only)

CronJob `openbao-snapshot-drill` is suspended and never scheduled. Its pod is **root-equivalent**: it holds a full
snapshot, the unseal key and the breakglass token, the material `openbao-0` and the unsealer already hold in this
namespace. It has no Kubernetes identity, egress to DNS and `openbao-0:8200` only, and no ingress. It inventories the
live vault read-only (cluster_id; every `af/` path with its current version; every transit key's latest public key;
the Relay witness's sha256), snapshots it, restores it with `-force` into a throwaway server on 127.0.0.1 inside the
pod (raft on a memory volume), unseals that with the live key and inventories it again with the snapshot-era
breakglass token. It prints only MATCH or MISMATCH and counts: every live path at a version at least the live one,
the same transit keys and witness, the same cluster_id. Run it after a server upgrade, and at least once a quarter:
```sh
kubectl --context admin@ai -n openbao create job --from=cronjob/openbao-snapshot-drill "openbao-snapshot-drill-$(date -u +%Y%m%d%H%M)"
kubectl --context admin@ai -n openbao logs -f "job/openbao-snapshot-drill-<stamp>"   # ends with RESULT: MATCH
```
`RESULT: MISMATCH` with `unseal with the live key: MISMATCH` means `openbao-keys` does not open the vault's own
snapshot: stop and check the escrows before anything else. The ENCRYPTED leg is proven once by the owner, with the
escrow test-open (`owner-escrow.md`): decrypt one `.snap.sops` as in Restore step 1 and check that the plaintext's
sha256 equals the one the Job logged.

### After any restore: the Relay budget witness

A raft restore (or a `bao kv rollback` of the path) can put an OLDER `af/relay-budget/witness`
back. That is the owner-accepted failure mode: the stale witness matches no `ready=true` authority row,
so the ledger denies (an outage, never a grant). It must not be "fixed" by editing the ledger.
`docs/runbooks/relay-worker-budget-authority.md` § External witness is the contract. After **every**
restore, before anything reopens:

1. **Withdraw and stop.**
   - Set `ready=false` from the ledger's local socket: `UPDATE worker_budget.authority SET ready=false`.
   - Disable the Router plugin: `POST /admin/v1/plugins/worker-budget-authority {"enabled":false}`.
   - Stop Relay worker allocation.
   - Wait **at least 20 seconds** for cached authority to expire, and verify streams have drained.
2. **Compare three values**, all public identity evidence:
   - (a) `bao kv get -mount=af -field=witness relay-budget/witness`;
   - (b) `SELECT instance_id, recovery_epoch, witness_digest, ready FROM worker_budget.authority`;
   - (c) the latest entry of the operator's offline issuance record.
3. **Act on the result. Never write (b) to make the values agree.**
   - **(c) = (b), and (a) differs:** OpenBao rolled back. Rewrite (a) from (c) by hand, then follow
     "Changing the witness" in the runbook. The ESO refresh is hourly and the files are `subPath`
     mounts, so force-sync both ExternalSecrets (`relay/relay-worker-budget`,
     `llm-router/llm-router-worker-budget`) and roll both consumers. Verify the SHA-256 of BOTH
     mounted `witness.json` files against (c).
   - **(b) differs from (c):** the ledger's history is in question. Stop and escalate to the owner.
     Leave authority withdrawn: the ledger is never restored or rewritten to match.
   - **All three agree:** verify both mounted witnesses anyway. Running Pods may still hold a file
     from before the restore.
4. **Reopen** (`ready=true`, then the plugin) only after the owner reviews the comparison.

## Ceremony
1. **Repin FIRST** (or the gap you're fixing reproduces): the three bootstrap refs in
   `kubernetes/apps/infrastructure/security/openbao/{unseal-job,unsealer,provision-job}.yaml`
   must point at the orchestrator digest whose `bootstrap.py` contains the desired roles/policies.
   PR → approve → merge; reconcile the flux source (immutable-Job warnings are expected).
2. **Scale down + (optional) backup**: `kubectl -n openbao scale sts openbao --replicas=0` → wait
   pod gone. For a backup, mount PVC `data-openbao-0` in a throwaway busybox pod and tar `/data`
   — **extract with `exec ... -- sh -c 'cat file'` + local redirect, NEVER `kubectl cp` (MSYS path
   mangling produced a 0-byte "backup" once); verify the archive with `tar tzf` CHECKING ITS EXIT
   CODE, not a piped `head`'s.**
3. **Wipe + clear the bootstrap gates** (throwaway pod: `rm -rf /data/*`), then delete:
   Secrets `openbao-keys openbao-provisioner-token openbao-operator-provisioner-token
   openbao-canary`, ConfigMap `openbao-state`, Jobs `openbao-init openbao-provision`.
4. **Bring back**: scale sts to 1; annotate the `openbao` Flux Kustomization to reconcile → the
   Jobs recreate on the pinned image: `openbao-init` (fresh init = NEW unseal key + cluster_id,
   writes `openbao-keys`) then `openbao-provision` (mount, k8s-auth, ALL policies/roles, seeds,
   `cas_required` stamps, tokens). Wait both `succeeded=1` (provision may retry 1-2×).
5. **Re-seed the RESCUE-class paths: none are left.** That class was the five AgentForge broker `oauth`
   documents, retired with AgentForge on 2026-10-31 (ADR 0041). Go straight to the dev-worker and
   estate Jobs' rows in the table above, then retire the provisioner token the root path re-minted
   (§ "After a re-bootstrap" below; the revoker CronJob does it within 15 minutes).
6. **Re-escrow the NEW seal** in `kubernetes/infra/openbao-unseal.sops.yaml`. The file MUST stay a
   `kind: Secret` manifest with `stringData:` — the SOPS creation rules encrypt ONLY
   Secret-shaped keys; a flat yaml passes through **PLAINTEXT** while sops still adds
   metadata+mac (this caused a real 2026-07-24 leak → seal rotation). Before pushing, assert BOTH
   values start with `ENC[` AND the decrypt round-trip hash matches the live Secret.
7. **Verify**: role probe matrix (positive + negative per role), all ExternalSecrets `SecretSynced`,
   the `openbao-canary` ExternalSecret Ready, `openbao/openbao-operator-provisioner-token` recreated and
   usable (`bao token lookup` with it succeeds), and `openbao/openbao-provisioner-token` absent again.

## Adding a SEED path (making a static value self-heal)

This section is about the **operator** seed blob (`operator-seeds.sops.yaml` → `bootstrap.py`). The
`dev-workers/*` and `estate/*` subtrees have their own files and their own Jobs — add fields there
instead (`docs/runbooks/openbao-dev-workers.md` § "Adding a secret",
`docs/runbooks/openbao-estate-credentials.md` § "How it converges"). A path from either, added to
`seeds.json`, would be written by the wrong owner, on the wrong schedule, and under the **wrong
precedence**: those Jobs are seed-wins, this one is create-if-absent (contract above).

Only **non-CAS** paths qualify (see the hard constraint above), and a fragment here is purely a
**floor**: it is kept in step with the live values, never used to push a value into a live vault.
Never hand-edit ciphertext:

1. `export SOPS_AGE_KEY_FILE="$(cd "$(git rev-parse --git-common-dir)/.." && pwd -P)/kubernetes/infra/_out/age.agekey"`
   — the key lives in the **main** checkout (`_out/` is gitignored, so it is absent from a worktree).
2. Parse `stringData.seeds.json` → add the entries (preserve the existing ones) → re-serialize.
   **Two levels, two different serializations, and they are easy to swap:** the seeds BLOB is
   `json.dumps(obj, indent=2)` inside a `|` literal block scalar indented by 8; an individual VALUE
   that is itself JSON — `AF_BOT_TOKENS`, say — is a compact `json.dumps(v, separators=(',',':'))`
   **string** inside it. Getting this backwards reformats the whole document, which buries the one
   line that actually changed. **The `|` costs you a trailing newline**: a YAML parser hands back the
   scalar *with* one and `json.dumps` never emits one, so compare against
   `json.dumps(obj, indent=2) + "\n"` if you parsed with YAML, or against `json.dumps(obj, indent=2)`
   if you de-indented the block's lines yourself and dropped the trailing blank. Prove it instead of
   trusting this paragraph: re-serialize the blob *before* editing it and assert the result is
   byte-identical to what you parsed; only then add the key. An assertion that fails here is telling
   you your newline convention is wrong, not that the document is.
3. Re-encrypt. Prefer `sops edit` driven by a **programmatic `EDITOR`** — sops shlex-splits `$EDITOR`
   and appends the decrypted tmpfile as the **LAST** argument, after every argument you configured
   (use forward slashes; shlex eats Windows backslashes). With `EDITOR="python shim.py"` that lands
   at the shim's `sys.argv[1]`, but only because the shim took no arguments of its own — read it as
   `sys.argv[-1]` if yours does. A shim can then fetch the value from its live source itself, so the
   plaintext never
   reaches a shell argv, a terminal, or any file sops does not already manage and delete. The older
   route — write the plaintext manifest out, then `sops -e -i operator-seeds.sops.yaml` — works and
   applies the same rules (generic `.*\.sops\.ya?ml$` → `^(data|stringData)$` + the age recipient),
   but it puts the whole decrypted blob on disk to do it.
4. **Pre-push verification (SOPS shape trap — caused a real 2026-07-24 leak):** the creation rules encrypt
   ONLY Secret-shaped keys, so a flat YAML would pass through **PLAINTEXT** while sops still adds
   metadata+mac (a naive `grep -c 'ENC\['` and a decrypt round-trip both still look "fine"). Assert
   **every** value line is `ENC[...]` (`grep -E '^ +seeds\.json: ENC\['`); decrypt round-trip and
   `json.loads` the blob → assert the exact expected path set + cross-check each value's `sha256[:16]`
   against its live source Secret (**never print the value** — shas only); `git diff` must touch only the
   `.sops.yaml` (+ this doc) with no plaintext.

## If a pushed secret leaks anyway
Delete the branch → in the gitea pod
`cd /data/git/gitea-repositories/<org>/<repo>.git && git gc --prune=now` → verify
`git cat-file -e <sha>` fails → **rotate the exposed secret regardless** (for the seal: this
ceremony, steps 2–6).

## After a re-bootstrap: retire the AgentForge provisioner token again

The AgentForge provisioner was retired on 2026-10-31 (plans/2026-10-31-retire-agentforge-plan.md), but OpenBao's own
bootstrap still runs AgentForge code. On the root path of a first bootstrap it mints a long-lived scoped token
into the Secret `openbao/openbao-provisioner-token`. The daily provision run on a provisioned vault never does.
Nothing reads that token any more, and its policy can write tenant policies and k8s-auth roles. So after any
re-bootstrap it must be revoked and deleted. The `openbao-retired-token-revoker` CronJob (`security/openbao/retired-token-revoker.yaml`)
does that automatically every 15 minutes, and `OpenBaoRetiredProvisionerTokenPresent` fires if the Secret is still there after 45. By hand:
1. From a short-lived pod or shell that reads the token from the Secret without printing it, POST
   `v1/auth/token/revoke-self` with it. Any token may revoke itself: expect 204, then 403 from `lookup-self`.
2. `kubectl --context admin@ai -n openbao delete secret openbao-provisioner-token`.
Leave `openbao-operator-provisioner-token` alone: the provision run's operator reconcile uses it.
