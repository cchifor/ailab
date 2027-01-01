# Runbook: dev-worker credentials from OpenBao (AppRole + `bao agent` + `cred`)

How the six dev-worker VMs get their secrets from OpenBao instead of from a hand-distributed SOPS
value, and the operator ceremonies that go with it: **activation**, **rotation**, **failure modes**,
**adding a secret / adding a worker**. Design + rejected alternatives: **ADR 0020**
(`docs/decisions/0020-dev-worker-openbao-credentials.md`). The VMs themselves:
`docs/runbooks/dev-workers.md`. The vault itself: `docs/runbooks/openbao-recovery.md`.

**Context for every command below:** `kubectl --context admin@ai` (the default context flip-flops —
always pass it explicitly), namespace `openbao`, repo root as CWD.

## What this is

Each worker gets its **own identity** in OpenBao (an AppRole with a read-only policy over its own KV
subtree) and a root-owned `bao agent` that keeps a **periodic** token renewed. The agent renders file-shaped
credentials (today: `~/.git-credentials`) and drops its token in a group-readable sink; the
`cred` helper reads that sink so an interactive Claude/Codex agent can fetch a secret **without ever
holding a vault token and without printing the value**. `cred exec … -- <cmd>` injects the value
straight into a child process environment — that is the form the managed agent-guide block tells the
agents to prefer.

Everything above the secret-id is declarative (Flux + Ansible). The **only** hand ceremony is minting
each worker's secret-id, and that is deliberate: a login credential exists in exactly two places —
`ansible/secrets/dev-worker.sops.yaml` and `/etc/openbao-agent/` on the worker — never in a k8s
Secret.

### Component map

| Component | Lives in | Does |
|---|---|---|
| Service `openbao-lan` | `kubernetes/apps/infrastructure/security/openbao/openbao-lan.yaml` | NodePort **30820** on the node IPs (.41/.42/.43) → OpenBao :8200. No endpoints while sealed (selector needs `openbao-active`). |
| SAN `openbao.lan.chifor.me` | `.../openbao/tls.yaml` | The name the workers dial. cert-manager re-issues on spec change; **the server only re-reads on pod restart**. |
| Job `openbao-devworker-provision` (+ ConfigMap `openbao-devworker-provision-script`) | `.../openbao/devworker-provision-job.yaml` | Daily: enable `approle`, upsert the policy and role of each of the 6 dev-worker slots (periodic 72h tokens, no CIDR binding — see below), of the 2 reviewers and of the operator VM `dev-operator` (these 3 with a 720h cap), seed-patch the KV from one `<name>.json` per path. |
| Secret `openbao-devworker-seeds` | `.../openbao/devworker-seeds.sops.yaml` | Seed values for `af/dev-workers/*`. **Seed wins over live KV** on every run — see the precedence warning below. |
| Secret `openbao-breakglass-token` | live cluster only — **not in git** | The Job's auth. Never-expiring root, left by the 2026-08-30 re-bootstrap. **Data key is `root_token`.** |
| `bao agent` + unit | `ansible/roles/dev_worker/templates/openbao-agent.hcl.j2`, `openbao-agent.service.j2` | AppRole auto-auth → periodic token → sink + template rendering. |
| sink `/run/openbao-agent/token` | tmpfs (systemd `RuntimeDirectory=`) | Group-readable (`openbao-agent`) token for `cred`. Gone on reboot; re-created on login. |
| `/usr/local/bin/cred` | `ansible/roles/dev_worker/files/cred` | `cred list` · `cred get <name> <field>` · `cred exec <name> <field> <VAR> -- <cmd>`. |
| managed agent-guide block | per user, `~/.claude/CLAUDE.md` (Claude Code) and, since 2026-10-10, `~/.codex/AGENTS.md` (Codex) | Tells the agents to use `cred`, to never print values, and which of the three Gitea tokens carries which scope (a scope 403 almost always means the wrong token). |
| CronJob `openbao-platform-pg-sync` (+ its script/CA ConfigMaps and bootstrap Job) | `kubernetes/apps/infrastructure/platform-access/pg-sync.yaml` | ADR 0028: maintains the per-slot read-only Postgres login on the platform's CNPG cluster and publishes `platform_pg_*` into this same KV subtree. Runs in ns `strive-ailab` (it mounts the CNPG superuser Secret) and logs in with the k8s-auth role `platform-pg-sync`, which shares this file's `k8stoken-sync` KV-write policy. |
| ClusterRole `dev-worker-platform-observer` + per-slot SAs | `kubernetes/apps/infrastructure/platform-access/rbac.yaml` | ADR 0028: the observe-only identities behind `platform_kubeconfig` (no secrets, no exec, no writes). |

> **Precedence: this subtree is seed-WINS, and that is no longer the estate-wide default.** The
> `openbao-devworker-provision` Job is a shell `bao kv patch` loop: a key present in
> `devworker-seeds.sops.yaml` **overwrites live KV on every daily run**, and a key absent from it
> survives. The **operator** seed (`operator-seeds.sops.yaml` → `_apply_operator_seeds`, `{}` since the
> AgentForge retirement) is the opposite — **create-if-absent**, live vault wins, divergence reported as drift. Same word
> "seed", different precedence; the canonical side-by-side is
> `docs/runbooks/openbao-recovery.md` § "The seed-ownership contract". **Consequence here is
> unchanged:** rotating a seeded value in the vault alone is silently reverted within a day (see
> *Rotation*). Any prose in this repo that calls the dev-worker contract "the same as
> `operator-seeds.sops.yaml`" predates the operator-side change — including the header comment
> inside `devworker-seeds.sops.yaml` itself, which cannot be corrected without re-encrypting the
> file.

**KV layout** (mount `af`, KV v2 — the same mount ADR 0019 uses):

- `af/dev-workers/codex-auth`: **RETIRED (2026-10-31).** It was the host projection of the estate's one shared
  codex login (field `auth_json`: access and id token, `refresh_token` blanked), published by the
  AgentForge `af-codex-refresh` CronJob. That CronJob and the broker document it rotated were removed
  with AgentForge (ADR 0041), and the document was deleted. No host rendered it after 2026-09-29.
  What is still dormant: `roles/openbao_agent/files/codex-auth.ctmpl` and the hosts' read grant
  (`CODEX_AUTH_GRANT` in `devworker-provision-job.yaml`); #1537 removes them. See § "The shared
  codex login".

- `af/dev-workers/common` — shared across all six. **Identity (2026-10-06):** its three Gitea tokens
  are `dev-worker-bot` tokens (non-admin, org team `automation`), no longer `chifor`'s — the owner
  identity must never be seeded here (s2s plan D1). Fields: `gitea_pat`, `gitea_repo_pat`,
  `gitea_package_pat`, `strive_test_user`, `strive_test_password`, `proxmox_ssh_key`, `litellm_diag_key`,
  `litellm_diag_base`, `litellm_diag_models`, `llm_router_eval_key`, `ci_s3_endpoint`,
  `ci_s3_bucket`, `ci_s3_access_key`, `ci_s3_secret_key`.

  **Gitea tokens: shared now, per slot next** (`plans/2026-10-11-worker-identities-plan.md`). Since
  2026-10-11 every slot also has its own non-admin Gitea account `dev-worker-N-bot` (team
  `automation` only) and three tokens with the SAME field names and scopes in its own document,
  `af/dev-workers/dev-worker-N`, seeded from the `dev-worker-N.json` key of
  `devworker-seeds.sops.yaml` (#1248). Until a slot is cut over (plan Phase 4) nothing renders or names
  its own tokens: `~/.git-credentials`, the pinned username and the agent-guide block still use the
  shared `common` tokens below, and `cred get common gitea_pat` keeps returning `dev-worker-bot`'s
  token. The shared fields leave `common.json` in Phase 5, through `MOVED_FIELDS`, once every slot is
  cut over and drained.

  | Field | Scopes | `af/dev-workers/common` (`dev-worker-bot`, until Phase 5) | `af/dev-workers/dev-worker-N` (`dev-worker-N-bot`) |
  | --- | --- | --- | --- |
  | `gitea_pat` | `write:repository,write:issue,read:organization,read:user` | `dev-workers-20261006` | `dw<N>-git-20261011` |
  | `gitea_repo_pat` | `write:organization,write:repository,read:user` | `dev-workers-repo-create-20261006` | `dw<N>-repo-20261011` |
  | `gitea_package_pat` | `write:package,read:repository,read:user` | `dev-workers-package-20261006` | `dw<N>-pkg-20261011` |

  Of the four workers, only the slot's own AppRole can read its document (each policy grants `read`
  on its own `af/data/dev-workers/<host>`, never on a sibling's), so an agent reaches its own copy
  with `cred exec <hostname> gitea_pat …`. No policy changed for this. The `-20261011` names are the
  first enrolment's; every later ceremony names its tokens `dw<N>-<kind>-<UTC YYYYMMDDHHMMSS>`, and both
  forms are valid. Minting, seeding and rotating them per slot:
  [`s2s-identity.md`](s2s-identity.md) § "Enrol a worker identity".

  `strive_test_user` / `strive_test_password` (moved here 2026-09-25 from
  `af/dev-workers/dev-worker-3`, where they were added 2026-09-12, so every live worker can run the
  platform's live Playwright lane, not just one). A HOST PROJECTION of the `strive` realm's seeded
  **e2e persona** login (`e2e-w0@localhost`), the credential the platform repo's live suites take as
  `STRIVE_TEST_USER` / `STRIVE_TEST_PASSWORD` — see `live-ailab-e2e.yml`, whose precheck names
  `e2e-secrets/worker-password` as the value. Reach it with
  `cred exec common strive_test_password STRIVE_TEST_PASSWORD -- <cmd>` (and
  `cred get common strive_test_user`, which is not a secret).
  **This is deliberately NOT the Keycloak admin login.** That one is master-realm admin (all of
  `master`/`app`/`strive`), and it is unusable from a worker anyway: the edge 404s
  `/realms/master/*` and `/admin/*`, so it cannot even authenticate from here. A request for
  "the strive realm admin login" is nearly always this persona instead.
  The escrow copy stays root-only at `af/estate/strive-realm`. Rotation = the live Secret
  `strive-ailab/e2e-secrets` (and the Keycloak user) + `af/estate/strive-realm` + `common.json`
  here, in one change. The old `dev-worker-3.strive_test_*` copy is gone: the provision Job's
  `MOVED_FIELDS` step deletes those two keys from `af/dev-workers/dev-worker-3` on every run (a KV
  merge patch with `null`, which leaves the sync-owned fields alone), because seed-wins never removes
  a key a seed stops carrying.

  `gitea_repo_pat` (added 2026-09-24) is a second `dev-worker-bot` Gitea PAT (it was `chifor`'s until
  the identity split on 2026-10-06), token name `dev-workers-repo-create-20261006`, scopes
  **`write:organization,write:repository,read:user`**. With it an agent can create repositories in
  org `cchifor` (`POST /api/v1/orgs/cchifor/repos`; the `automation` team may create org repos). It
  deliberately has no `write:user` scope, so it cannot create repos in a personal namespace (`POST
  /user/repos` → 403). Reach it with `cred exec common gitea_repo_pat GITEA_TOKEN -- <cmd>`.
  It is not rendered into `~/.git-credentials`; that file stays on `gitea_pat`. Rotation works like
  `gitea_pat`: mint a replacement in-pod (`gitea admin user generate-access-token --username
  dev-worker-bot ...`), re-seed, then revoke the old token. Gitea's token API
  (`DELETE /api/v1/users/dev-worker-bot/tokens/{name}`) accepts BASIC auth only, never a token, and
  the bot has no usable password, so either call it as the site admin with the break-glass
  `gitea_admin` basic auth, or delete the token's `access_token` row (what was done on 2026-10-06).
  Both are immediate: Gitea re-reads a cached token's row on every use.

  `gitea_package_pat` (added 2026-10-05) is a third `dev-worker-bot` Gitea PAT (`chifor`'s until
  2026-10-06), token name `dev-workers-package-20261006`, scopes
  **`write:package,read:repository,read:user`**, for publishing to the private `cchifor` package
  owner: generic packages under `/api/packages/cchifor/…` and container images at
  `git.chifor.me/cchifor/…` (`docker login git.chifor.me -u dev-worker-bot`). The repository read
  is what cchifor/forge's `scripts/publish-release.py` needs to check repository/owner visibility
  and download release attachments before it publishes (`FORGE_RELEASE_TOKEN`). It has no org scope;
  its `read:user` only lets `GET /api/v1/user` confirm the identity (`dev-worker-bot`). Reach it with
  `cred exec common gitea_package_pat FORGE_RELEASE_TOKEN -- <cmd>`. Not rendered into any file.
  Rotation works like `gitea_repo_pat`.
  **Shared on purpose, and that is a recorded blast-radius decision:** one compromised worker can
  publish or re-tag packages and images under `cchifor`. It sits in `common` because the publishing
  agent is not pinned to a worker, and because every worker already holds `gitea_pat`
  (`write:repository` on every `cchifor` repo, release attachments included), so a compromised worker
  could already tamper with what gets published. Consumers pin manifest digests, not tags. If
  publishing settles on one worker, move the field to that worker's `af/dev-workers/<hostname>` path
  (seed `<hostname>.json`, drop it from `common.json`, and add it to `MOVED_FIELDS` so the shared copy
  is stripped from live KV).
  **Being superseded (2026-10-11):** every slot now holds its own `gitea_package_pat` as
  `dev-worker-N-bot`, so the reason for sharing it (no worker owns publishing) no longer forces one
  token on all four. The shared copy stays until the worker-identities plan's Phase 5 strips it.

  `litellm_diag_*` (added 2026-09-22) is the fleet's **LiteLLM diagnostic credential**: a per-org
  VIRTUAL key on the `litellm-local` gateway (LAN NodePort 30400 on a control plane; `litellm_diag_base`
  holds the URL), org `dev-workers-diag` in `kubernetes/apps/apps/ai/litellm-vkeys.yaml`,
  whitelisted to exactly the models in `litellm_diag_models` (`qwen3.8-27b-vllm-cloud`, the route the
  production platform calls on the main gateway, mirrored verbatim onto litellm-local for this
  purpose; `qwen3.8-27b-ailab` was dropped 2026-12-07 when that route was retired, ADR 0044), `max_budget` 5
  synthetic credit units per 30 days — the whitelisted route carries the synthetic `0.000001`/token cost, so that
  is ~5M tokens, 30 rpm.
  The mirror of the vLLM route is enforced by `scripts/check-litellm-mirrored-routes.py`; the
  gateway-level settings (main-gateway fallback/retries/drop_params) are deliberately NOT mirrored
  and are listed on the route in `litellm-local.yaml`. Reach it with
  `cred exec common litellm_diag_key OPENAI_API_KEY -- <cmd>` and
  `cred get common litellm_diag_base`. **It is deliberately NOT a master key**: the main gateway's
  master key unlocks the paid cloud models and has no per-key budget, and litellm-local's master key is
  the `/key/*` admin credential; neither is ever projected to a worker. Same value in two homes —
  `VKEY_DEV_WORKERS_DIAG` in `litellm-vkeys-secret.sops.yaml` (what LiteLLM stores) and `common.json`
  here (what `cred` serves) — so rotation = new value in both files, re-run the vkeys seeding Job, let
  the provision Job converge (or force it, *Rotation* step 4).

  `llm_router_eval_key` (added 2026-10-23) is the **one generic router key for platform App evals**:
  `key_1cb2bb744e27` `strive-platform-eval` on `https://router.chifor.me/v1`, routes `gpt-6-luna`
  and `qwen3.8-27b` only, expiring 2027-01-20. Reach it with
  `cred exec common llm_router_eval_key LLM_ROUTER_API_KEY -- <cmd>`. It sits in `common` because
  evals are not pinned to one worker. The route list and the key's capacity bound what a compromised
  worker could spend. **It is not `strive-platform-production`**, which shares production's quota and
  is never projected to a worker. Like `litellm_diag_key` it has a second home: the
  `cchifor/platform` Actions secret `LLM_ROUTER_API_KEY`, which the eval workflows read. A rotation
  changes both, and `llm-router.md` § "Platform eval key (2026-10-23)" has the order.

  **The trade-off of ONE key, recorded on purpose:** the same value serves all four workers AND
  platform CI. So a misbehaving or compromised worker can use up the key's capacity, and CI evals
  start failing with it. And revoking a leaked worker copy revokes CI's copy too, so CI breaks until
  the platform secret is rotated as well. The owner asked for one generic key (2026-10-22/23), and
  that cost is accepted. If it bites, issue a separate CI-only key and leave this field to the
  workers. That means a second router key, a platform secret swap, and no change here.

  `registry_{host,pull_user,pull_password}` (added 2026-09-25) is the **read-only zot pull
  identity** for `registry.chifor.me` (user `pull`, zot policy `read` on `**`, nothing else).
  Anonymous pull already has `read`, but zot answers Docker's `/v2/` ping with a basic-auth
  challenge, and a dockerd on the classic overlay2 image store then fails client-side with
  `no basic auth credentials` without ever sending the manifest GET. The dev_worker role logs every
  user's Docker in with it (`tasks/registry_login.yml`, `-t registry_login`): any other login for the
  registry (`ci` included) is logged out first, on every worker, before the vault is read, and a
  `pull` login holding an old password is refreshed, so a rotation propagates on the next run; by hand it is
  `cred get common registry_pull_password | docker login registry.chifor.me -u pull --password-stdin`
  (`cred get common registry_pull_user` is not a secret). It cannot push; the rw `ci` identity is
  never projected to a worker. Three homes, one change on rotation: `ansible/secrets/registry.sops.yaml`
  `registry_pull_password` (zot htpasswd, `just registry`), `af/estate/registry` `pull_password`
  (estate escrow), and `common.json` here.

  `ci_s3_{endpoint,bucket,access_key,secret_key}` (added 2026-11-03) is the **read-only identity of
  the platform's CI-artifact store**, the RustFS `ci-objectstore` (platform #621, NodePort `:30900`)
  where platform CI's `upload-s3-artifact` action puts terminal debug bundles: `docker-logs-*`,
  Playwright reports and the like, keyed `<run_id>-<run_attempt>/<name>.tar.gz` and expired after
  7 days. It exists because an agent debugging a CI failure had the job log (via `gitea_pat`) but no
  way to fetch the bundle its step summary pointed at. RustFS user `dev-workers-ci-reader` holds
  exactly the policy `gha-artifacts-ro`, which is `s3:ListBucket` + `s3:GetBucketLocation` on
  `gha-artifacts` and `s3:GetObject` on its objects, nothing else. The platform Job
  `ci-objectstore-reader-user` (`deploy/components/ci-objectstore/reader-user-job.yaml`) reconciles it
  about daily and only succeeds after proving, as the reader, that write, delete and the admin API
  are denied.
  **It is deliberately NOT the store's root pair** (`ci-objectstore-creds`). That pair is
  admin over the store AND the key CI uploads with, so a worker holding it could plant or replace a
  bundle that another agent later trusts as evidence, and revoking it would break CI uploads.
  Never project it to a worker.

  `mc` is not installed on the workers. Fetch the release platform CI pins, with the same digest, then
  hand the secret to `mc` as an env alias, never argv. Each step runs only if the one before it
  succeeded. A failed download or digest check never replaces an existing `mc`, because the file is
  verified as a temp file and only then moved into place. The key is handed over only after the
  INSTALLED binary re-verifies:
  ```sh
  V=RELEASE.2025-08-13T08-35-41Z
  MC_SHA=01f866e9c5f9b87c2b09116fa5d7c06695b106242d829a8bb32990c00312e891
  MC="$HOME/.local/bin/mc"
  # 1. install (skip if the existing binary already verifies)
  echo "$MC_SHA  $MC" | sha256sum -c - >/dev/null 2>&1 || {
    mkdir -p "$HOME/.local/bin" && tmp="$(mktemp "$HOME/.local/bin/.mc.XXXXXX")" &&
    { curl -fsSL -o "$tmp" "https://github.com/minio/mc/releases/download/$V/mc.linux-amd64.$V" &&
      echo "$MC_SHA  $tmp" | sha256sum -c - >/dev/null 2>&1 && chmod 0755 "$tmp" && mv -f "$tmp" "$MC" ||
      { rm -f "$tmp"; echo "mc install FAILED" >&2; false; }; }
  }
  # 2. use: the secret is handed over only if the installed binary verifies
  echo "$MC_SHA  $MC" | sha256sum -c - >/dev/null 2>&1 &&
  ep="$(cred get common ci_s3_endpoint)" && ak="$(cred get common ci_s3_access_key)" &&
  ep="$ep" ak="$ak" MC="$MC" cred exec common ci_s3_secret_key CI_S3_SK -- \
    sh -c 'MC_HOST_ci="http://${ak}:${CI_S3_SK}@${ep#http://}" exec "$MC" cp \
      "ci/gha-artifacts/<run_id>-<attempt>/<name>.tar.gz" .'
  ```
  Swap `cp … .` for `ls ci/gha-artifacts/<run_id>-<attempt>/` to list one run's bundles. The endpoint
  is talos-cp1's NodePort. If `.41` is down, use `.42` or `.43`; the API VIP `.40` does not serve
  NodePorts. Without `mc`, curl works too, with the key on stdin through `-K -` and never in argv
  (`printf` is a shell builtin):
  `printf 'user = "%s:%s"\n' "$ak" "$CI_S3_SK" | curl -sfK - --aws-sigv4 "aws:amz:us-east-1:s3" -o out.tar.gz "$ep/gha-artifacts/<key>"`
  (inside the same `cred exec … sh -c '…'`). Never add `-v`, because it prints the signed request.

  **Audience.** The four dev-worker policies grant `read` on `common`, and nothing can write it. The
  reviewer VMs read only `codex-auth`. Anything that can use a worker's sink token (root, and the
  worker user `cred` runs as) can therefore read this key. `cred` is a delivery helper, not a
  boundary.

  **Residual risk, accepted.** The bucket holds more than `docker compose logs` of CI stacks: it also
  holds Playwright results and reports, coverage, airlock e2e results, and **`live-ailab-e2e-traces`**.
  Those are Playwright traces of the LIVE platform, which can carry the e2e persona's session
  cookies and bearer tokens (short-lived) and the password it types. That password is already in
  `common` as `strive_test_password`. Everything that has been uploaded and not yet swept is readable:
  the daily sweep deletes objects older than 7 days, so objects can reach ~8 days, or more if a sweep
  fails. The key itself never expires. Transport is plain HTTP on the mgmt LAN: SigV4 authenticates
  requests but gives no confidentiality. That is the same LAN-trust model the runners already upload
  under, with the store's ROOT key.

  **Two homes.** Platform `deploy/secrets/ailab/ci-objectstore-reader-creds.enc.yaml` is
  authoritative (it is what RustFS holds), and `common.json` here is the copy `cred` serves. Rotation,
  emergency revocation (`mc admin user disable`, which the reconcile Job never undoes), the Job's
  self-disable on a privilege violation, and teardown are in platform `deploy/secrets/ailab/SECRETS.md`
  § "The CI-artifact reader". The order: platform first; wait for the Job's `reader-user: OK`; then
  this seed; then force the provision Job (*Rotation* step 4).

  **A compromised worker.** First revoke that worker's AppRole secret-id and tokens. Only then
  rotate, because the replacement lands in `common`, which every worker reads. The shared key gives
  no per-worker attribution or revocation, the same trade-off recorded for `proxmox_ssh_key` below.

  `proxmox_ssh_key` is an Ed25519 PRIVATE key (comment `agent@dev-workers`) whose public half is in
  `/root/.ssh/authorized_keys` on cloud1/cloud2/cloud3. It exists because an agent had no way to
  reach a Proxmox host: `scripts/node-ssh.py` tries key auth and falls back to `NODE_ROOT_PASSWORD`
  from a gitignored `.env`, and that password lives at `af/estate/proxmox`, which NO dev-worker
  policy can read — deliberately (see `openbao-estate-credentials.md` § Access).

  A key rather than that password, on purpose: revoking it is one line out of `authorized_keys` on
  three hosts, where revoking the shared root password means rotating every home in the estate
  table — `.env` plus five gitignored tfvars files plus the values typed into the root@pam gate.
  It is still root on the hypervisors; it is the **cost of revocation** that differs, not the privilege.

  **It is shared, and that is the limit of the above.** It sits in `common`, so all six dev-worker
  AppRoles read the same key: compromise of any **one** worker yields root on all three hypervisors,
  every worker presents the same identity so `auth.log` cannot attribute an action to one of them,
  and the single `authorized_keys` line that revokes it revokes it **for all six at once**. Cheap to
  revoke is not the same as selectively revocable, and the first version of this note elided that.
  Where that bites is incident response: a suspect worker, no attribution, and only an all-or-nothing
  lever — pull the line and all six lose SSH, or leave it and the suspect keeps root while you scope
  the incident. Per-worker keys at `af/dev-workers/<hostname>`, a shape this layout already supports,
  would buy both the attribution and that lever.

  Not done — and the reason is narrower than "it would be a lot of work", because it would not be.
  The ceremony is identical for six keys and for one (edit the seed, let the daily provision Job
  converge — **Rotation** below), and secret-ids are already rotated per worker, so the estate does
  per-worker credential operations elsewhere. What actually decides it is lifecycle: the six workers
  are built and destroyed as one plane, so there is no per-worker lifetime for a per-worker key to
  track. Revisit when that stops holding — a worker that outlives its cohort, or an incident needing
  one revoked and five kept, is the signal, and the second of those is a matter of when, not if.

  NOT installed on the ailab Proxmox nodes (192.168.0.2/.3/.4). Those accept no operator key either
  — `authorized_keys` there holds only inter-node RSA keys — so anything reaching them still uses
  the password fallback. Extending this key to them is a separate decision.
- `af/dev-workers/<inventory_hostname>` — per-worker. Fields: `helmtest_kubeconfig` (ADR 0021),
  the `platform_*` fields (ADR 0028), and a stale `tep_kubeconfig` (no longer written or rendered
  since the test-env pool was retired, ADR 0037; its token's ServiceAccount is deleted).
  `gitea_pat`, `gitea_repo_pat` and `gitea_package_pat` (since 2026-10-11, the ADR 0020 per-worker
  PAT follow-up) are this slot's own `dev-worker-N-bot` tokens, SEEDED from `dev-worker-N.json` and
  not yet consumed (see the token table under `common` above). `llm_router_codex_key` (since 2026-10-09) is this worker's
  router.chifor.me API key, which its Codex sends through `/usr/local/bin/codex-router-key` (`cred
  get <hostname> llm_router_codex_key`; `dev-workers.md` § "Codex through the router"). It is
  **SEEDED**: `dev-worker-N.json` in `devworker-seeds.sops.yaml` (seed-wins), unlike the two
  sync-owned fields below. Since 2026-11-28, `dev-worker-4` also holds `relay_viewer_user` and `relay_viewer_password`,
  also seeded: the read-only Relay viewer login for Playwright checks of production. See
  `keycloak.md` § "The viewer automation account", and rotate it with `scripts/relay-viewer-provision.py`.
  Since 2026-12-10 it also holds `relay_tester_user` and `relay_tester_password`, also seeded: the e2e
  tester login, which has a Relay role (operator) only inside a validation window. See
  `relay-e2e-window.md`; rotate it with the `shim` of `scripts/relay-e2e-window.py`.

  The kubeconfig fields are **SYNC-OWNED, and that is a FOURTH precedence in this repo — not the seed-wins
  contract the rest of this page describes.** They are written by the `openbao-k8stoken-sync`
  CronJob (`kubernetes/apps/infrastructure/security/openbao/k8stoken-sync.yaml`), which mints a
  bound token per worker via the Kubernetes TokenRequest API and publishes a complete rendered
  kubeconfig. They are deliberately **absent from `devworker-seeds.sops.yaml`**: a seeded copy would
  be re-applied by the daily seed-wins loop and revert every worker to a stale bearer token.

  > **Consequence, stated plainly: a vault wipe LOSES these fields until a successful sync.**
  > They are cluster-derived, so no operator action re-creates them — but "no action needed" is not
  > the same as "instant". The recovery ordering is in `openbao-recovery.md` § the *sync-owned* path
  > class, and it matters: the workers' agents exit on a missing field, so they must be restarted
  > **after** the sync completes, not before.

  They are readable with `cred get <hostname> helmtest_kubeconfig` — the per-worker policy already
  granted `read` on this subtree, so ADR 0021 needed no policy change. The agents consume them as
  rendered files (`~/.helmtest/kubeconfig`, `~/.platform/kubeconfig`), not via `cred`.

  **Since ADR 0028 the same per-worker path also carries four SYNC-OWNED platform-access fields**,
  and they are the same precedence class as the two above (cluster-derived, deliberately unseeded, a
  wipe loses them until a successful sync):
  `platform_kubeconfig` — written by the SAME `openbao-k8stoken-sync` CronJob (a third target class
  per slot: SA `platform-access/platform-dw<N>`, context namespace `strive-ailab`), rendered to
  `~/.platform/kubeconfig`; and `platform_pg_user` / `platform_pg_password` /
  `platform_pg_valid_until` — written by a SECOND sync, `openbao-platform-pg-sync` (ns
  `strive-ailab`, daily 03:47 UTC), the read-only Postgres login `dw<N>_platform_ro` on the
  platform's CNPG cluster, rendered to `~/.platform/pgpass`. Both are consumed through
  `/usr/local/bin/platform`, not `cred`. A worker with none of them is normal (new slot, or the syncs
  have not run): the agent simply emits no platform stanzas. Full contract, rollout and the
  retire-a-slot checklist: `docs/runbooks/dev-worker-platform-access.md`.

**Worker → IP → role** (the provision script's list must mirror this and
`kubernetes/infra/dev-workers/variables.tf`):

| Worker | IP | vmid | role + policy |
|---|---|---|---|
| dev-worker-1 | 192.168.3.8 (Lab VLAN 3 since 2026-12-30, C1) | 4201 | `dev-worker-1` |
| dev-worker-2 | 192.168.3.9 (Lab VLAN 3 since 2026-12-30, C1) | 4202 | `dev-worker-2` |
| dev-worker-3 | 192.168.3.10 (Lab VLAN 3 since 2026-12-30, C1) | 4204 | `dev-worker-3` |
| dev-worker-4 | 192.168.3.11 (Lab VLAN 3 since 2026-12-30, C1) | 4205 | `dev-worker-4` |
| dev-worker-5 | 192.168.3.45 (Lab VLAN 3 since 2026-12-30, C1) | 4207 | `dev-worker-5` (2026-12-27 as dev-worker-7; renamed 2026-12-28) |
| dev-worker-6 | 192.168.3.46 (Lab VLAN 3 since 2026-12-30, C1) | 4208 | `dev-worker-6` (2026-12-27 as dev-worker-8; renamed 2026-12-28) |

Slot ≠ vmid since the 2026-09-23 re-slot (`plans/2026-09-21-retire-dev-workers-3-6-plan.md`):
vmid 4204 (ex-dev-worker-4) holds slot 3 and vmid 4205 (ex-dev-worker-5) holds slot 4. Role names
follow the SLOT, so both re-slotted machines got a freshly minted SecretID against their destination
role and the previous holders' SecretID accessors and issued tokens were revoked at the gate — by
role name in the token metadata, never by the `auth/approle/login` path prefix.
`dev-worker-6` (192.168.0.13, 4206) was retired 2026-09-21 and slot `dev-worker-5` on 2026-09-23:
a retired slot's role, policy, SecretID accessors, issued tokens and KV subtree are revoked
declaratively by the provision Job's `RETIRED_SLOTS` step (`devworker-provision-job.yaml`), which
re-runs daily and converges to "absent" — see the retirement plan for the gate and the negative test.

> **The IP column is documentation, not a control.** The roles carry **no** `token_bound_cidrs` /
> `secret_id_bound_cidrs`: Cilium's default SNAT LB mode plus `externalTrafficPolicy: Cluster` means
> OpenBao sees the ingress node, not .8–.13, so a CIDR binding would reject every login (full
> reasoning in `openbao-lan.yaml` and ADR 0020 §Decision 1). **Consequence: a secret-id works from
> anywhere on the LAN that can reach :30820, not only from its worker.** Treat each one as a live
> credential — destroy the old accessor when you re-mint, and when a worker is rebuilt.

## Activation ceremony

Run in order. Steps (a)–(d) are cluster-side and safe to do without touching a worker; the workers
change nothing until (f) flips `dev_worker_enable_openbao`.

**Operator prerequisites:** `kubectl` with the `admin@ai` context (`docs/runbooks/00-access-prereqs.md`),
`sops` + the age key at `kubernetes/infra/_out/age.agekey` (gitignored — it exists only in the main
checkout, not in a worktree), `python3` with `PyYAML`, `openssl`, and the **`bao` CLI** on the
workstation for step (e).

### (a) Merge → Flux applies

Merge the PR. The `openbao` Kustomization (`clusters/ai/openbao.yaml`, `wait: false`) picks up
`openbao-lan.yaml`, `devworker-seeds.sops.yaml`, and `devworker-provision-job.yaml`.

```bash
kubectl --context admin@ai -n flux-system annotate kustomization openbao \
  reconcile.fluxcd.io/requestedAt="$(date +%s)" --overwrite
kubectl --context admin@ai -n openbao get svc openbao-lan \
  -o jsonpath='{.spec.ports[0].nodePort}{"\n"}'      # expect 30820
```

### (b) Re-issue the TLS cert for the new SAN, then restart the server

Adding `openbao.lan.chifor.me` to `dnsNames` is a spec change, so **cert-manager re-issues on its
own — do NOT delete the `openbao-tls` Secret**. But the OpenBao listener only re-reads its cert file
on process start, so the pod must be restarted before the new SAN is actually served.

```bash
# 1. wait for the re-issued cert
kubectl --context admin@ai -n openbao get certificate openbao-tls \
  -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}{" "}{.status.notBefore}{"\n"}'

# 2. restart the server (the unsealer Deployment re-unseals it automatically — watch it come Ready).
#    NOT `rollout status`: the chart's StatefulSet uses the OnDelete update strategy, which that
#    command refuses. Ready implies unsealed — the readiness probe fails on a sealed vault.
kubectl --context admin@ai -n openbao delete pod openbao-0
kubectl --context admin@ai -n openbao wait --for=condition=Ready pod/openbao-0 --timeout=5m

# 3. prove the SAN is actually served on the NodePort
openssl s_client -connect 192.168.2.41:30820 -servername openbao.lan.chifor.me </dev/null 2>/dev/null \
  | openssl x509 -noout -ext subjectAltName
#    must list DNS:openbao.lan.chifor.me alongside the existing svc names
```

If step 3 shows the old SAN set, the pod restarted before cert-manager finished — repeat 1→2→3.

### (c) Fill the seed with the live Gitea PAT

**The initial PR (#431) already shipped this step done** — `devworker-seeds.sops.yaml` landed
SOPS-encrypted with the live PAT, so on first activation just confirm
`sops filestatus` says `{"encrypted": true}` and move on to (d).

**Re-seeding** (the seed file was reset, or a token in it is lost) has no second copy to copy from:
`dev_worker_gitea_token` in `ansible/secrets/dev-worker.sops.yaml` was removed on 2026-10-11 with the
SOPS git-credential path, and the seed is now the only stored copy of the dev-worker Gitea tokens.
Mint a replacement in the Gitea pod instead, write it into the seed with `sops edit` and an `EDITOR`
patch script that receives the value on an inherited pipe — never through the terminal or a shell
argument — as in the per-slot enrolment ceremony (`plans/2026-10-11-worker-identities-plan.md`,
Phase 2 step 4), and revoke the token it replaces (*Rotation*).

**Timing trap:** the provision Job is a run-once-per-day converger. If it already `succeeded` before
your seed change merged, the new value sits unapplied until the daily reap/re-apply — force it
instead (same as *Rotation* step 4):

```bash
kubectl --context admin@ai -n openbao delete job openbao-devworker-provision
flux --context admin@ai reconcile kustomization openbao -n flux-system
```

Before committing the seed change:

```bash
export SOPS_AGE_KEY_FILE="$(pwd)/kubernetes/infra/_out/age.agekey"   # main checkout; _out/ is gitignored
SEEDS=kubernetes/apps/infrastructure/security/openbao/devworker-seeds.sops.yaml
sops filestatus "$SEEDS"                       # must be {"encrypted": true}
grep -E '^\s+common\.json: ENC\[' "$SEEDS"     # the value lines must be ciphertext
git diff --stat -- "$SEEDS"                    # only this file
```

Then commit + merge. **This subtree's seed is authoritative** (`bao kv patch`, seed-wins — not the
operator seed's create-if-absent floor; see the precedence note under *What this is*): whatever is in
this file overwrites live KV on the next daily run, so rotating the PAT in the vault alone is
silently reverted (see *Rotation*).

### (d) Verify the provision Job

```bash
kubectl --context admin@ai -n openbao get job openbao-devworker-provision \
  -o jsonpath='{.status.succeeded}{"\n"}'                       # expect 1
kubectl --context admin@ai -n openbao logs job/openbao-devworker-provision | tail -5
#    last line: devworker provision complete
```

A red Job with `CreateContainerConfigError` almost always means the `openbao-breakglass-token`
Secret is missing or its data key is not `root_token` — the reference is `optional: false` on
purpose, so this fails loudly instead of skipping.

### (e) Mint each worker's secret-id (the one hand ceremony)

Run from the operator workstation (Git Bash or WSL both work). Two shells.

> The minted secret-ids are **not** machine-bound (see the note under the worker table). Keep them in
> 0600 files, move them into SOPS in the same session, and delete the temp files afterwards — the
> steps below do exactly that.

**Shell 1 — the tunnel** (leave it running):

```bash
kubectl --context admin@ai -n openbao port-forward svc/openbao 8200:8200
```

**Shell 2 — set up TLS + the mint directory.** The port-forward makes the server answer on
`127.0.0.1`, which is not on the cert, so pin the SNI name to a real SAN (`BAO_TLS_SERVER_NAME`)
instead of reaching for `BAO_SKIP_VERIFY` — the CA is public and available:

```bash
umask 077
MINT="$HOME/.openbao-mint"; mkdir -p "$MINT"

# ca.crt is the PUBLIC ailab-root-ca certificate — safe to write to disk.
kubectl --context admin@ai -n openbao get secret openbao-tls -o jsonpath='{.data.ca\.crt}' \
  | base64 -d > "$MINT/ailab-root-ca.crt"

export BAO_ADDR="https://127.0.0.1:8200"
export BAO_CACERT="$MINT/ailab-root-ca.crt"
export BAO_TLS_SERVER_NAME="openbao.openbao.svc"   # a SAN on openbao-tls; 127.0.0.1 is not
```

The breakglass token is passed **inline on each command** (env prefix, never `export`ed, never
echoed, never in argv). Confirm it works first:

```bash
BAO_TOKEN="$(kubectl --context admin@ai -n openbao get secret openbao-breakglass-token \
  -o jsonpath='{.data.root_token}' | base64 -d)" \
  bao token lookup -format=json \
  | python3 -c 'import json,sys; d=json.load(sys.stdin)["data"]; print("policies:", d["policies"], "ttl:", d["ttl"])'
#    expect policies including "root" and ttl 0 (never expires)
```

Mint role-id + secret-id for all six, straight into 0600 files (for the two **reviewer** VMs the
loop is `for h in reviewer-1 reviewer-2` and the pair lands in `ansible/secrets/reviewbot.sops.yaml`
under `reviewbot_openbao_credentials.<hostname>.{role_id,secret_id}`; then set
`pr_reviewer_enable_openbao: true` in the codex persona's host_vars).

> **Reviewer file — re-encrypt, do not `sops edit`.** `reviewbot.sops.yaml` already exists, and an
> encrypted file carries its own `sops.encrypted_regex` in its metadata (PATs + webhook secrets
> only); `sops edit` keeps THAT regex, so a key added that way lands in **plaintext** even though
> `.sops.yaml` now lists `reviewbot_openbao_credentials`. Decrypt, append, and encrypt afresh so the
> creation rule is consulted:
>
> ```bash
> sops -d ansible/secrets/reviewbot.sops.yaml > "$MINT/reviewbot.plain.yaml"      # 0600 via umask
> # append the reviewbot_openbao_credentials block (same python shape as below, paths reviewer-1/2)
> # --filename-override: creation rules match the file's PATH, and the temp file's path matches no
> # rule; the override makes sops pick the reviewbot rule. Encrypt into a temp file and swap it in
> # only after it verifies — `sops -e ... > <the real file>` would truncate the original first.
> sops --filename-override ansible/secrets/reviewbot.sops.yaml -e "$MINT/reviewbot.plain.yaml" > "$MINT/reviewbot.enc.yaml"
> sops -d "$MINT/reviewbot.enc.yaml" | python3 -c 'import sys,yaml; c=yaml.safe_load(sys.stdin)["reviewbot_openbao_credentials"]; print(sorted(c), sorted(next(iter(c.values()))))'
> grep -c 'role_id: ENC\[' "$MINT/reviewbot.enc.yaml"      # 2 — the leaves are ciphertext
> mv "$MINT/reviewbot.enc.yaml" ansible/secrets/reviewbot.sops.yaml
> rm -f "$MINT/reviewbot.plain.yaml"
> git diff -- ansible/secrets/reviewbot.sops.yaml     # ONLY ENC[...] lines may appear
> ```
>
> A fresh encrypt draws a new data key, so EVERY leaf's ciphertext changes and a reviewer cannot tell
> from the diff that the existing values survived. Compare the decrypted values of main's copy and
> the new file key by key (names only, nothing is written to disk) and paste the result into the PR
> DESCRIPTION (the review bots read the description, not later comments).
> Every existing key must read `MATCH`, and only the new block may read `ADDED`:
>
> ```bash
> python3 - <<'EOF'
> import subprocess, yaml
> dec = lambda b: yaml.safe_load(subprocess.run(["sops", "decrypt", "--input-type", "yaml", "--output-type", "yaml",
>                                                "/dev/stdin"], input=b, check=True, capture_output=True).stdout)
> old = dec(subprocess.run(["git", "show", "gitea/main:ansible/secrets/reviewbot.sops.yaml"],  # your forge remote
>                          check=True, capture_output=True).stdout)
> new = dec(open("ansible/secrets/reviewbot.sops.yaml", "rb").read())
> for k in sorted(set(old) | set(new)):
>     print(k, "ADDED" if k not in old else "REMOVED" if k not in new else "MATCH" if old[k] == new[k] else "CHANGED")
> EOF
> ```

```bash
for n in 1 2 3 4 5 6; do
  h="dev-worker-$n"
  BAO_TOKEN="$(kubectl --context admin@ai -n openbao get secret openbao-breakglass-token \
    -o jsonpath='{.data.root_token}' | base64 -d)" \
    bao read -field=role_id "auth/approle/role/$h/role-id" > "$MINT/$h.role-id"
  BAO_TOKEN="$(kubectl --context admin@ai -n openbao get secret openbao-breakglass-token \
    -o jsonpath='{.data.root_token}' | base64 -d)" \
    bao write -f -field=secret_id "auth/approle/role/$h/secret-id" > "$MINT/$h.secret-id"
done
wc -c "$MINT"/*.role-id "$MINT"/*.secret-id     # LENGTHS only — never `cat` these files
```

Fold them into the SOPS secrets file (again: no value through the terminal):

```bash
export SOPS_AGE_KEY_FILE="$(pwd)/kubernetes/infra/_out/age.agekey"
python3 - <<'PY'
import os, pathlib, subprocess, yaml
# APPEND rather than round-trip the parsed document: a yaml.safe_dump rewrite would silently drop
# every comment in the file (it documents which toggle each secret belongs to).
p = pathlib.Path("ansible/secrets/dev-worker.sops.yaml")
src = subprocess.run(["sops", "-d", str(p)],
                     capture_output=True, text=True, check=True).stdout
assert "dev_worker_openbao_credentials" not in src, "key already present — edit in place instead"
mint = pathlib.Path(os.environ["HOME"]) / ".openbao-mint"
block = {"dev_worker_openbao_credentials": {
    f"dev-worker-{n}": {
        "role_id":   (mint / f"dev-worker-{n}.role-id").read_text().strip(),
        "secret_id": (mint / f"dev-worker-{n}.secret-id").read_text().strip(),
    } for n in range(1, 7)}}
p.write_text(src.rstrip("\n") + "\n\n"
             + "# OpenBao AppRole logins per worker (ADR 0020). Minted by the ceremony in\n"
             + "# docs/runbooks/openbao-dev-workers.md; they exist ONLY here and on the worker.\n"
             + yaml.safe_dump(block, default_flow_style=False, sort_keys=False))
print("appended", len(block["dev_worker_openbao_credentials"]), "worker entries")   # count only
PY

sops -e -i ansible/secrets/dev-worker.sops.yaml
sops filestatus ansible/secrets/dev-worker.sops.yaml     # {"encrypted":true}
sops -d ansible/secrets/dev-worker.sops.yaml \
  | python3 -c 'import sys,yaml; c=yaml.safe_load(sys.stdin)["dev_worker_openbao_credentials"]; print(sorted(c), sorted(next(iter(c.values()))))'
#    expect the 6 hostnames and the 2 field names — values never printed
rm -f "$MINT"/*.role-id "$MINT"/*.secret-id
```

The `.sops.yaml` `dev-worker` creation rule encrypts `dev_worker_openbao_.*`, and a matching branch
key encrypts the whole subtree below it — so every `role_id`/`secret_id` is ciphertext. **Check the
diff before committing:** `git diff -- ansible/secrets/dev-worker.sops.yaml` must show only added
`ENC[...]` lines, with no plaintext value anywhere.

Re-minting a **single** worker later hits the `assert` above (the key now exists). Edit that one
entry in place instead — `EDITOR=... sops edit ansible/secrets/dev-worker.sops.yaml` — pasting the
new value from its 0600 mint file.

### (f) Enable the role path

In `ansible/group_vars/dev_workers.yml`, flip:

```yaml
dev_worker_enable_openbao: true
```

Then run the playbook. `just dev-workers` is the Windows-side entry point (it sets
`SOPS_AGE_KEY_FILE` for you). **From WSL, invoke `ansible-playbook` directly and set `ANSIBLE_CONFIG`
explicitly** — `/mnt/c` is world-writable, so an implicit `ansible.cfg` is silently ignored, which
drops the inventory and "deploys" to zero hosts (the same trap called out in the ci-runners and herdr
notes in `docs/runbooks/dev-workers.md`):

```bash
just dev-workers          # all six, full role
# targeted (one host, just this feature):
cd ansible && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" SOPS_AGE_KEY_FILE=../kubernetes/infra/_out/age.agekey \
  ansible-playbook dev-workers.yml -l dev-worker-1 -t openbao
```

Roll it out **one host first** (`-l dev-worker-1`), verify with (g), then the rest — the failure mode
if a secret-id is wrong is a worker whose `~/.git-credentials` stops being maintained.

Run it twice — the second run should report near-zero `changed` (the role's idempotency contract).

### (g) Verify on a worker

```bash
ssh c4@192.168.3.8

systemctl status openbao-agent                 # active (running), no restart loop
sudo journalctl -u openbao-agent -n 30         # "authentication successful" / "renewed auth token"
ls -l /run/openbao-agent/token                 # root:openbao-agent, group-readable
id c4 | tr ' ' '\n' | grep openbao-agent       # c4 must be in the group (log out/in after first run)

cred list                                      # names visible to this worker
cred get common gitea_pat | wc -c              # LENGTH only — never print the value
ls -l ~/.git-credentials                       # 0600, owned by the user, rendered by the agent
git config --file ~/.gitconfig --get-all credential.helper  # exactly /usr/local/bin/git-credential-store-readonly
git ls-remote https://git.chifor.me/cchifor/ailab.git HEAD >/dev/null && echo "forge auth ok"
```

`cred get … | wc -c` is the standard smoke test: it proves the whole chain (sink token → LAN NodePort
→ TLS → AppRole policy → KV read) without a value reaching the terminal.

## kubeconfig cutover (ADR 0021) — one host at a time

Hands a worker's `~/.helmtest/kubeconfig` to `bao agent` (every live worker cut over in 2026-09;
until ADR 0037 retired the test-env pool this also moved `~/.tep/kubeconfig` off the ansible+SOPS
writer — the tep steps below are history). **This is the step that can brick every worker**, so it is gated and
serial rather than a fleet run.

Why it is dangerous: `error_on_missing_key = true` plus `template_config.exit_on_retry_failure =
true` mean a template stanza pointing at a KV field that is not populated yet **exits the whole
agent** — and `~/.git-credentials` stops being maintained on every host that received the config.

**Prerequisite — the sync has published all twelve fields:**

```bash
kubectl --context admin@ai -n openbao create job --from=cronjob/openbao-k8stoken-sync sync-$(date +%s)
kubectl --context admin@ai -n openbao get job -l app.kubernetes.io/name=openbao-k8stoken-sync
kubectl --context admin@ai -n openbao logs job/<name> | grep 'validated 12/12 fields'
```

**Then, per host, in order — dev-worker-1 first:**

```bash
cd ansible && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" SOPS_AGE_KEY_FILE=../kubernetes/infra/_out/age.agekey \
  ansible-playbook dev-workers.yml -l dev-worker-1 -t openbao \
  -e dev_worker_openbao_kubeconfig_cutover=true
```

The role does the gating itself — you do not have to run a checklist:

1. Reads **both** fields on that host, under **that host's own AppRole**, and requires each to parse
   as a kubeconfig pointing at `dev_worker_tep_server` with >72h of token life. It captures `cred`'s
   own exit status, not the pipeline's (`cred get … | python3` reports python's).
2. Writes `/etc/openbao-agent/renders-kubeconfigs` — the durable marker that both emits the agent
   stanzas and makes `tep.yml` stand its SOPS writer down. One state, two consumers, so the two
   writers can never both own the file.
3. Flushes handlers so the restart happens *before* verification (otherwise the check inspects the
   old, still-healthy process and passes regardless), then requires: the running process newer than
   `agent.hcl`, `NRestarts` unchanged across a 20s settle, `~/.git-credentials` still rendered, both
   kubeconfigs at 0600 owned by the user, and each one **actually authenticating**.
4. On any failure: restores the previous `agent.hcl`, removes the marker if this run wrote it,
   restarts, and fails the play. **Stop the rollout there.**

Verify by hand before moving to the next host, then repeat for `-l dev-worker-2` … `-6`.

```bash
ssh c4@192.168.3.8
helm --kubeconfig ~/.helmtest/kubeconfig upgrade --install smoke \
  ~/ailab/kubernetes/apps/infrastructure/helmtest/hack/smoke-chart \
  -f ~/ailab/kubernetes/apps/infrastructure/helmtest/hack/values-restricted.yaml --wait --history-max 3
helm --kubeconfig ~/.helmtest/kubeconfig test smoke --logs   # must RUN and PASS
helm --kubeconfig ~/.helmtest/kubeconfig uninstall smoke
```

**Rollback for one host:** `rm /etc/openbao-agent/renders-kubeconfigs`, restore `agent.hcl` from its
`.bak`, `systemctl restart openbao-agent`, then re-run the role without the cutover flag.

**The legacy tep tokens are gone** with the whole `testpool` tree (ADR 0037, 2026-10-10; the plan's
execution log has the details). No worker ever reached this cutover (no `renders-kubeconfigs`
marker on any of them), so the steps above describe the helmtest half only. With the SOPS writer
gone, `dev_worker_enable_openbao: false` provisions no kubeconfig at all — the flag is a
staged-rollout switch, not a supported steady state (ADR 0021).

## Gitea identity cut-over (per slot)

Moves ONE slot from the shared `dev-worker-bot` to its own `dev-worker-N-bot`
(`plans/2026-10-11-worker-identities-plan.md`, Phase 4). `dev_worker_gitea_identity_cutover: true`
in `ansible/host_vars/dev-worker-N.yml` switches three things together: the login and document behind
`~/.git-credentials` (`af/dev-workers/common` → the slot's own `af/dev-workers/dev-worker-N`, fields
`gitea_pat`/`gitea_repo_pat`/`gitea_package_pat`), the pinned
`credential.https://git.chifor.me.username`, and `cred … common …` → `cred … dev-worker-N …` in the
agents' instructions. With the gate false all three render exactly as before. Commit identity
(`dev-worker-N-bot <dev-worker-N-bot@noreply.git.chifor.me>`) is already per slot and does not depend
on it. Canary first, one slot per day, never in `group_vars`.

**1. Pre-flight, on the slot.** The role repeats the vault half itself and stops before rendering
anything if it fails; the `/user` call is yours (it needs the forge, a converge does not). Every
`/user` call below sends the token as a header read from STDIN (`-H @-`, from the `printf` builtin),
never in argv or on the terminal, with a browser User-Agent: Cloudflare answers 403 `error code:
1010` to curl's own on git.chifor.me/api, which reads like a bad token.

```bash
ssh c4@<slot-ip>
hostname -s                                                    # dev-worker-N
for f in gitea_pat gitea_repo_pat gitea_package_pat; do        # lengths only, never values
  printf '%s %s\n' "$f" "$(cred get dev-worker-N "$f" | wc -c)"; done
cred exec dev-worker-N gitea_pat T -- sh -c 'printf "Authorization: token %s\n" "$T" |
  curl -sS -A Mozilla/5.0 -H @- https://git.chifor.me/api/v1/user' |
  python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["login"], d["is_admin"])'
# expect: dev-worker-N-bot False
```

**2. Drain the slot.** The bao agent renders the new line before `pin_gitea_username.yml` re-pins,
and git finds no credential in between. No agent job or interactive session may run during the
converge: check `who`, `pgrep -a -u c4 'claude|codex'` and
`systemctl list-units 'claude-job@*' --state=running`, and hold new work until step 4 passes.

**3. Flip the gate (a reviewed PR to `host_vars/dev-worker-N.yml`) and converge that slot only:**

```bash
cd ansible && ANSIBLE_CONFIG="$(pwd)/ansible.cfg" SOPS_AGE_KEY_FILE=../kubernetes/infra/_out/age.agekey \
  ansible-playbook dev-workers.yml -l dev-worker-N -t openbao
```

The role: pre-flights (`hostname -s` is the inventory name; the three fields readable under the
slot's own AppRole, non-empty, not the shared token), then switches as one guarded unit
(`tasks/openbao_switch.yml`): lays down the template, removes a `~/.git-credentials` that names the
other login, restarts the agent, requires the rendered line to name `dev-worker-N-bot`, pins it and
records every file it manages (`agent.hcl`, the credential and kubeconfig/platform templates) as
its last verified version (`<file>.last-good`). Any failure in there — the restart included — puts
ALL of them back to their last verified versions, removes a line naming another login, re-pins that
login, restarts, and checks the result: the play then fails with `ROLLED BACK AND VERIFIED` (the slot is on
`dev-worker-bot` again) or `THE ROLLBACK DID NOT VERIFY` (no working forge credential — fix by hand
before anything else). **Stop the rollout either way.** A converge that was interrupted is completed
by the next one: a missing credential forces the render. If the next one's pre-flight fails instead
(the slot's token became unreadable meanwhile), it rolls the unfinished switch back to the last
verified login before failing, and says so. The agent is only ever restarted by that guarded task —
no handler restarts it — so a failed restart, whatever needed it, is rolled back the same way.

**A fresh or rebuilt slot whose `host_vars` already set the gate** (the end state of every slot) has
no agent sink token yet, so `cred` cannot read the vault on its first converge. The pre-flight then
checks only the hostname and DEFERS the field checks, and the switch seeds the shared login as the
slot's rollback target. The field checks run inside the guarded switch, after the agent has started
and the render is verified. A missing field, or a field that is the shared token, therefore rolls
the fresh slot back to `dev-worker-bot` like any other failed switch. No operator gate-flipping is
needed.

**4. Verify on the slot** (then the canary checks in the plan's Phase 4 step 5). The acceptance is
the RENDERED credential authenticating as the right account — not the vault's copy, which step 1
already checked:

```bash
sed -n 's#^https://\([^:/@]*\):.*#\1#p' ~/.git-credentials       # dev-worker-N-bot (login only)
git config --global credential.https://git.chifor.me.username     # dev-worker-N-bot
# the token rendered into ~/.git-credentials, held in memory and sent on stdin; prints login + is_admin
tok="$(sed -n 's#^https://[^:]*:\([^@]*\)@git\.chifor\.me$#\1#p' ~/.git-credentials)"
printf 'Authorization: token %s\n' "$tok" | curl -sS -A Mozilla/5.0 -H @- https://git.chifor.me/api/v1/user |
  python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["login"], d["is_admin"])'; unset tok
# expect: dev-worker-N-bot False
git ls-remote https://git.chifor.me/cchifor/ailab HEAD >/dev/null && echo ls-remote-ok
```

Sessions started before the converge keep the old instructions (`cred … common …`, which still
works until Phase 5) until they restart.

**Rollback:** set the gate back to `false` (or drop the line), drain, run the same converge. One run
removes the `dev-worker-N-bot` line, re-renders `dev-worker-bot` from `common`, re-pins it and restores
the `common` instructions; verify with step 4 — the rendered credential's `/user` must now print
`dev-worker-bot False`. It needs `common`'s shared tokens, so it is available only until Phase 5
revokes them.

## GitHub login (per host)

`gh`, and `git` on `https://github.com`, logged in as the owner's own GitHub account `cchifor` on the
hosts the owner names. Today that is `dev-worker-6` only.

- **The token is the owner's.** It is the `cchifor` login, with broad scopes: whatever the owner's
  GitHub account can do, an agent on that host can do too, the `github.com/cchifor/*` mirrors included.
  So it goes only to a host the owner names, by one line in that host's `ansible/host_vars/<slot>.yml`
  (`dev_worker_github_token_from_openbao: true`), never in `group_vars`. `test-github-login.sh` pins
  the list, so adding a host also changes that test.
- **Where it lives.** Field `github_token` of the slot's own document `af/dev-workers/<slot>`, seeded
  from the `<slot>.json` key of `devworker-seeds.sops.yaml` (dev-worker-6: #2947). Only that slot's
  AppRole policy reads it. On the slot, `cred get <slot> github_token | wc -c` (length only).
- **What the converge does.** `-t openbao` (the command in (f), `-l <slot>`) probes the field under the
  slot's own AppRole, without printing it. A value that is not `[A-Za-z0-9_]` stops the play. If the
  field is readable, the agent gets a `template` stanza that renders each user's
  `~/.config/gh/hosts.yml` (0600, in a 0700 `~/.config/gh`), gh's multi-account layout naming
  `dev_worker_github_user`, the token JSON-quoted. git gets `credential.https://github.com.helper` as the
  pair that `gh auth setup-git` writes: an empty reset, then `!/usr/bin/gh auth git-credential`.
  git.chifor.me keeps the read-only store and its pinned username. If the field is not there (yet, or
  any more), nothing renders, a `hosts.yml` the agent rendered before is removed, and the converge says
  so; run it again once the seed has landed. The health check requires each file (0600, the user's,
  naming the account). One that is missing (`gh auth logout`) or rewritten (another account or mode)
  makes the converge remove it and restart the agent, which renders it again. Turning a host on replaces
  a gh login made there by hand.
- **Verify** (on the slot): `gh auth status 2>&1 | grep -i 'logged in'` names `cchifor`, and
  `printf 'protocol=https\nhost=github.com\n\n' | git credential fill | sed -n 's/^username=//p'`
  prints `cchifor` (the username only, never the password line).
- **Rotation.** Write the new token to the vault AND re-encrypt it into the seed (`<slot>.json` in
  `devworker-seeds.sops.yaml`) in the same change. A vault-only write is reverted by the next daily
  provision run (seed wins), and a seed-only change reaches the host only when the Job next runs. The
  agent re-renders `hosts.yml` when the value changes, with no converge. OVERWRITE the field, never
  delete it and add it again: while the stanza is live, a missing field stops the agent
  (`error_on_missing_key`), and it takes `~/.git-credentials` with it until the next converge drops the
  stanza. Then revoke the old token on GitHub.
- **Switch a host off, in this order.** (1) Drop its host_vars line and converge it. The stanza goes, and
  so does every `hosts.yml` the agent rendered: while the switch's record
  `/etc/openbao-agent/github-hosts.rendered` exists, each user's file whatever gh has made of it since;
  without the record, only a file whose first line is the role's marker (`dev_worker_github_hosts_marker`).
  Then the record goes. A gh login made by hand after that is left alone, and so is git's github.com pair,
  which holds no secret. (2) Only then delete the field from the vault, for the reason under Rotation.
  Dropping it from the seed does not delete it from live KV (seed-wins never removes a key, see the
  precedence note above): add `<slot> github_token` to `MOVED_FIELDS` in `devworker-provision-job.yaml`
  in the same change that drops it from the seed (its JSON merge patch nulls the key on every run).
  (3) Revoke the token if no host needs it.

## Host-owned codex logins (dev workers, since 2026-09-29)

> **Since 2026-10-09 the dev workers' Codex runs on the LLM router**, not on these logins
> (`dev-workers.md` § "Codex through the router"). The host logins stay on disk as the `chatgpt`
> profile (`codex -p chatgpt`), and everything below still applies to them.

**The dev workers no longer render the shared login below.** `dev_worker_codex_host_owned_login`
(role default `true`) drops the codex `template {}` from each worker's `agent.hcl`, so the bao agent
never touches `~/.codex/auth.json` and each host keeps the login the operator made on it. The shared
login itself is gone (retired with AgentForge on 2026-10-31; § "The shared codex login"); reviewer-2 holds
its own seat login.

**Why:** seat a (the shared login) was revoked server-side on 2026-09-21 and again on 2026-09-29
(~09:49Z, `token_revoked`), which took every worker down at once; a `codex login` made on a worker
was overwritten by the agent within minutes, so no host could be fixed by hand. Operator decision,
"for now". A per-host access-token projection from the reviewer seats (no refresh token on any host)
is designed on branch `feat/dw2-codex-seat-b` (`plans/2026-09-29-dev-worker-2-codex-seat-b-plan.md`)
and is the likely successor.

**State on 2026-09-29:**

| host | account | notes |
|---|---|---|
| dev-worker-1 | operator's choice at login | device login started 19:11 |
| dev-worker-2 | `realjaysage@gmail.com` (seat b's account) | verified `codex exec` 17:16 |
| dev-worker-3 | `constantin.chifor@strive.us` (seat c's account) | login held only in the running app-server daemon's memory; the file on disk was the revoked seat-a projection. A daemon restart or reboot needs a fresh login. |
| dev-worker-4 | `constantin.chifor@strive.us` (seat c's account) | verified `codex exec` 17:17 |

A host login on a reviewer seat's ACCOUNT is its own device-auth session with its own refresh token —
not a copy of the reviewer's — so the two refresh independently. They do share the account's usage
window with the reviewbot rotation (and, for seat b, dsh).

**Logging a worker in** (as the worker user, `c4`):

```bash
codex login --device-auth            # prints the URL + one-time code; sign in with the account
codex app-server daemon restart      # REQUIRED: codex >= 0.158's managed daemon pins the account it
                                     # started with ("Skipping auth reload due to account id mismatch")
codex login status && codex exec --skip-git-repo-check -s read-only "Reply with exactly PONG"
```

Two traps, both hit on 2026-09-29: `codex login` DELETES the existing `auth.json` when it starts, so
never start one "just to get a code" on a host whose login works; and a TUI opened before the daemon
restart stays attached to the old daemon — restart the TUI too.

**Rollout of the change itself:** `ansible-playbook dev-workers.yml -t openbao` rewrites `agent.hcl`
without the codex stanza and restarts the agent; it does not touch an existing `auth.json`. The four
workers were unhooked by hand the same day (backups `/etc/openbao-agent/agent.hcl.pre-codex-manual.*`),
so the converge only replaces a hand-edited file with the same content.

**What catches a stale login:** a worker whose `~/.codex/auth.json` is still the old rendered
projection (`refresh_token` empty) keeps working only while the app-server daemon holds a login in
memory — dev-worker-3's state above. The converge fails on it (`Refuse a stale rendered codex
projection`, deliberately outside the verify block so the rollback cannot re-render the shared
login), and `validate-codex-host.sh` FAILs with `expected=host-owned`. The validator takes the
expectation from the host's own `agent.hcl`: a template for the user's `auth.json` means
`projection`, none means `host-owned`.

**There is no shared login to go back to** (retired 2026-10-31). Do NOT set
`dev_worker_codex_host_owned_login: false`: the agent would render a template for a KV document that no
longer exists, and `exit_on_retry_failure` would stop the agent (and with it `~/.git-credentials`).

## The shared codex login (RETIRED 2026-10-31)

Every dev worker and reviewer-2 once ran codex on ONE ChatGPT login:
- the full OAuth document lived at `af/operator/broker/openai/codex-pro/oauth`, for the AgentForge
  `openai/codex-pro` broker;
- the `af-codex-refresh` CronJob (ns `agentforge-broker`) rotated it and published a refresh-token-free
  projection to `af/dev-workers/codex-auth`;
- each host's bao agent rendered that projection as `~/.codex/auth.json`.

OpenAI revoked that login (seat a) on 2026-09-29. The dev workers moved to host-owned logins the same
day (§ "Host-owned codex logins") and to the router on 10-09. The refresher was suspended on 10-11.
With the AgentForge retirement (ADR 0041), the CronJob, the broker, both KV documents and the
`af-codex-refresher` identity were removed. Today:
- the dev workers use host-owned logins or the router;
- reviewer-2 holds its own seat login (`pr_reviewer_enable_openbao: false`);
- **nothing rotates a shared login, and no shared login exists.**

**The lesson that outlives it:** OpenAI refresh tokens are single-use and rotate on every refresh. Two
copies of one login that both refresh revoke the entire family, which is exactly what happened on
2026-09-03. A design that shares one login across hosts must give the hosts the access token only, never
the refresh token, and must keep exactly one refresher. `scripts/validate-codex-fleet.sh` still reports
which login each host's CLI used (`host-owned(refresh-token)` is the expected state).

## Rotation

**A seeded KV value (e.g. the Gitea PAT).** Change the seed, not live KV — the daily Job reverts a live edit:

1. Mint the new PAT in Gitea.
2. Update `devworker-seeds.sops.yaml` — the only stored copy (the second one,
   `dev_worker_gitea_token` in `ansible/secrets/dev-worker.sops.yaml`, was removed on 2026-10-11 with
   the SOPS git-credential path).
3. Merge. The next `openbao-devworker-provision` run patches KV; each worker's `bao agent` re-renders
   `~/.git-credentials` when the template's source value changes.
4. To make it immediate rather than within a day: delete the Job and let Flux recreate it
   (`kubectl --context admin@ai -n openbao delete job openbao-devworker-provision`, then annotate the
   `openbao` Kustomization to reconcile).

**A worker's secret-id.** Re-run the mint for that one host, then re-run the playbook for it. To
invalidate the old one (do this whenever a worker is rebuilt or a secret-id may have leaked):

```bash
# list the accessors on the role (accessors are safe to print — they are not credentials)
BAO_TOKEN="$(kubectl --context admin@ai -n openbao get secret openbao-breakglass-token \
  -o jsonpath='{.data.root_token}' | base64 -d)" \
  bao list auth/approle/role/dev-worker-1/secret-id

# destroy the stale one by accessor
BAO_TOKEN="$(kubectl --context admin@ai -n openbao get secret openbao-breakglass-token \
  -o jsonpath='{.data.root_token}' | base64 -d)" \
  bao write auth/approle/role/dev-worker-1/secret-id-accessor/destroy \
    secret_id_accessor=<accessor>
```

Order matters: mint + deploy the new one **first**, then destroy the old — the agent only re-logs in
on restart or token loss, so destroying first leaves that worker fine until its next reboot and then
broken.

**A role or policy** (capabilities, `token_period`, adding a bound-CIDR once source IPs survive the
hop — ADR 0020 follow-up). Edit the provision script in
`devworker-provision-job.yaml`, merge; the Job converges within a day, or force it as in Rotation
step 4. When it takes effect differs by what changed: a **policy body** edit (the path/capability
lines) applies **immediately** — tokens carry the policy by *name* and it is evaluated on every
request, so no agent restart is needed. A **role** change (`token_period`, the `token_policies`
*list*) is stamped into tokens at issuance — a running agent keeps renewing its existing token, so
restart `openbao-agent` on the workers to force a fresh login that picks it up.

## Reviewer token cap (explicit max TTL, re-auth check)

The `reviewer-1` and `reviewer-2` AppRoles issue periodic 72h tokens with
`token_explicit_max_ttl=720h` (the KMS rule: no credential lives forever). In OpenBao
`token_max_ttl` does not cap a periodic token; only `token_explicit_max_ttl` does. When the
token reaches the cap it can no longer be renewed, and the bao agent re-authenticates with
its durable secret-id (`remove_secret_id_file_after_reading = false`, as in the pr_reviewer
agent config), writes the new token to its sink and keeps rendering. Verified 2026-12-19
with agent 2.5.5 against server 2.6.6 using a 20s period and a 60s cap: four successive
tokens in about 200 seconds, each issued by a fresh `authenticating`, and the template
rendered throughout. The dev-worker roles keep periodic tokens without a cap (ADR 0020).

**Rollout (mandatory, once, right after the Job applies).** A policy change also applies to tokens
that already exist, so an uncapped reviewer token issued before the cap would gain the new grant and
stay renewable forever. Retire every such token:

1. Confirm the roles: `bao read -format=json auth/approle/role/reviewer-1 | jq '.data | {token_period, token_explicit_max_ttl, token_policies}'`
   (and `reviewer-2`): expect `259200`, `2592000` and the host's own policy.
2. Revoke any reviewer token without the cap. Accessor lookups never return the token itself:

   ```bash
   bao list -format=json auth/token/accessors | jq -r '.[]' | while read -r a; do
     bao token lookup -accessor -format=json "$a" 2>/dev/null \
       | jq -r --arg a "$a" 'select((.data.meta.role_name // "") | test("^reviewer-[12]$"))
                              | select(.data.explicit_max_ttl == 0) | $a'
   done | while read -r a; do bao token revoke -accessor "$a" && echo "revoked uncapped reviewer token $a"; done
   ```

   Re-run it: it must print nothing. (On 2026-12-19 no reviewer agent had ever run, and the
   operator's mint-time test logins were already revoked, so the expected result was none.)
3. On any reviewer host whose agent was already running, `sudo systemctl restart openbao-agent`
   so it logs in under the cap, then run the host check below. A host that gets the agent only
   later (the `pr_reviewer_packaged_secrets_from_openbao` converge) logs in under the cap from the
   start; check that its `/etc/openbao-agent/secret-id` is present after that converge, since every
   re-authentication at the cap needs it.

**Check on a reviewer host** after the Job applies (and once after the first 30 days).
It prints lifetimes only, never the token:

```bash
sudo sh -c 'BAO_ADDR=https://openbao.lan.chifor.me:30820 BAO_CACERT=/usr/local/share/ca-certificates/ailab-root-ca.crt \
  BAO_TOKEN="$(cat /run/openbao-agent/token)" /usr/local/bin/bao token lookup -format=json' \
  | jq '.data | {period, explicit_max_ttl, ttl, creation_time}'
# expect period 259200 and explicit_max_ttl 2592000 (a token issued before the change shows 0
# until the agent next authenticates — restart openbao-agent to pick up the cap at once)
sudo test -s /etc/openbao-agent/secret-id && echo "secret-id present"   # needed for every re-auth
sudo journalctl -u openbao-agent --since -31d | grep -E 'agent.auth.handler: (authenticating|authentication successful)'
# after the cap there is a fresh "authenticating" + "authentication successful" pair, no errors
```

If re-authentication fails (`invalid role or secret ID`), the secret-id was destroyed or the
vault was wiped: re-mint it with (e) and re-run the playbook for that host.

## The operator VM (dev-operator)

The operator VM (`dev-operator`, inventory group `operators`, [dev-workers.md, "The operator
VM"](dev-workers.md#the-operator-vm-dev-operator)) has its own AppRole, `dev-operator`, with the reviewers'
shape: a periodic 72h token, an explicit 720h cap, and a durable secret-id. `devworker-provision-job.yaml`
writes the role and the policy, outside the dev-worker slot list. The policy is ONE `read` grant, on the
data path of the operator's own document. It has no list, no metadata, nothing under `af/dev-workers/` and
nothing under `af/estate/`. Like every AppRole on this page it has no CIDR binding: OpenBao sees the node's
SNAT address, not the VM's ("The IP column is documentation, not a control", above), so the secret-id is a
live credential from anywhere on the LAN that reaches :30820.

The document holds exactly the eight fields the VM renders, and nothing else. A grant is per path, so any
other field written into it reaches the VM too:

| Field of `af/operator-hosts/dev-operator` | Written from (on the workstation) | Rendered to (in `/var/lib/ailab-admin`, 0640 `root:c4`) |
|---|---|---|
| `gitea_pat` | a new `workstation-bot` token, minted for the VM (step 2) | `git-credentials` (as `https://workstation-bot:<token>@git.chifor.me`; `~/.git-credentials` links to it) |
| `kubeconfig` | `kubernetes/infra/_out/kubeconfig` (context `admin@ai`) | `kubeconfig` |
| `talosconfig` | `kubernetes/infra/_out/talosconfig` | `talosconfig` |
| `sops_age_key` | `kubernetes/infra/_out/age.agekey` (the identity `.sops.yaml` encrypts to) | `age.agekey` |
| `pve_ssh_private_key` | `~/.ssh/id_ed25519`, the file `pve_ssh_key_path` names in the workstation's `terraform.tfvars` (the key the bpg provider and `node-ssh.py` use for root on the Proxmox hosts) | `pve-ssh-key` (`~/.ssh/id_ed25519` links to it when the VM has no key of its own) |
| `pve_api_token` | a COPY of `af/estate/proxmox` field `api_token` (the value of `pve_api_token` in the workstation's `terraform.tfvars`) | `pve-credentials.auto.tfvars` (`pve_api_token`, `pve_ssh_key_path`) |
| `cloudflare_api_token` | a COPY of `af/estate/cloudflare` field `api_token` (the workstation's `.env` `CLOUDFLARE_API_TOKEN`) | `cloudflare-api-token` |
| `llm_router_codex_key` | the VM's own LLM-router key, made for it with `POST /admin/v1/keys` (step 2b; the dev workers' field name) | `llm-router-key` (`/usr/local/bin/codex-router-key` prints it for codex's `llm-router` provider) |

The two tokens are copies, not grants: `af/estate/proxmox` also holds `root_password`, and a grant on it
would hand that over too. So the policy grants only what is rendered, and **rotating the Proxmox API token
or the Cloudflare token now also means updating this copy** (the estate runbook's table lists it as one of
their homes; "Rotation" below). `af/operator-hosts/dev-operator` is written by hand and is no seed: a vault
wipe loses it (the estate Job restores only `af/estate/*`), so it is written again by step 3. The router key
has no other copy (the router shows a key's value once): after a wipe, step 2b makes a new one and the old one
is revoked.

**The router key (owner, 2026-12-29: "op1 like the dev workers must use the llm router key for models access,
not direct logins").** `key_ba5dcb3ab9e6`, prefix `lrk_Gc9y`, name `dev-operator codex per-key (ailab operator VM,
192.168.0.13)`, routes `pool-codex`, `qwen-27b`, `pool-claude`, default route `pool-codex`, expires 2027-12-29.
These are dev-worker-6's routes (`key_ce5256c63024`: `dw-6`, `qwen-27b`, `pool-claude`, default `dw-6`) with
dev-worker-6's own pointer replaced by its target, `pool-codex`: sharing `dw-6` would move or break this VM
whenever dev-worker-6's pointer is repointed or retired, and a pointer of its own is a router configuration change.
Nothing on the VM uses `qwen-27b` or `pool-claude` today (local-model agents are off there, and Claude Code cannot
use `pool-claude` yet, [dev-workers.md](dev-workers.md#the-operator-vm-dev-operator)). The key holds them because it
follows the dev workers' keys, so a client that starts to work needs no key change.
`PATCH /admin/v1/keys/key_ba5dcb3ab9e6` with `routes` and `defaultRoute` narrows it to `pool-codex`, or moves it to a
pointer of its own, later and in place. It was
made on 2026-12-29 at 17:55Z from the VM itself, by one script that read the router's administrator token and the
breakglass token with the VM's kubeconfig, created and revealed the key, and wrote the value with
`bao kv patch -mount=af operator-hosts/dev-operator llm_router_codex_key=-` from its stdin (no newline): the value
was in no file, no argv and no output, and the read-back compared it in memory (equal, the other seven fields
unchanged, document version 2).

**Where the files land.** The agent renders into ONE fixed directory outside every home,
`/var/lib/ailab-admin`. `templates/openbao-agent.hcl.j2` names each destination literally, so no host
variable can move them. Nothing is rendered into a home directory. A render there could be sent elsewhere
later: a symlink swapped in for the directory or a parent, or a `git init` that puts the admin set where a
commit picks it up.
- The directory is `root:c4`, mode `2750`, and every parent (`/var/lib`, `/var`, `/`) is root-owned and
  writable by root alone. c4 can read in it but cannot create, rename, replace or delete anything there, and
  cannot move it.
- Each file is `0640`, owner `root` (the agent), group `c4` (from the directory's setgid bit, so the agent runs
  no `chown` or any other command as root on a path). The role checks that group `c4` has no other member and
  is no other user's primary group, so the files are c4's alone.
- Why `0640 root:c4` rather than `0600 c4:c4`: c4 then cannot change, chmod or remove a credential either;
  only the agent writes it. OpenSSH accepts the key: it checks a key's mode only when the user owns the file.
- The consequence: a tool that writes back into its config (`kubectl config use-context`, `talosctl config
  endpoint`) gets "permission denied". Use flags (`--context`, `-n`) or a copy of your own.
- The home holds links only: `~/.git-credentials` (read by the read-only helper the role installs),
  `~/.ssh/id_ed25519` (when the VM has none of its own) and each checkout's gitignored
  `kubernetes/infra/_out/{kubeconfig,talosconfig,age.agekey}` and `zz-pve-credentials.auto.tfvars`. Git
  stores a link as its target path, never the content.

Before it touches the agent, the role (`ansible/roles/dev_operator/tasks/admin_paths.yml`) refuses:
- any other directory, and a `.`, `..` or empty path component;
- a symlink as the directory or as a destination, a directory c4 owns, and a parent that c4 owns or a group
  can write;
- a git work tree around the directory (a `.git` directory or file);
- a group `c4` with another member;
- a group `openbao-agent` with a member other than c4, or that is the primary group of any user but the
  `openbao-agent` system user. That group reads the agent's token (`/run/openbao-agent/token`), and the
  token reads all seven values. c4 (the sink reader) and that system user are the role's own needs.

Its verification after every start checks the directory (`root:c4 2750`) and each file (`0640 root:c4`).
Every file task in `admin_links.yml` and `openbao.yml` that touches these paths or the links has
`follow: false`. `admin_links.yml` does not write through a `~/.bashrc` that is a link; it reports it and
leaves it.

**What this holds against.** c4 has passwordless sudo and is in the docker group, so c4 is root-equivalent
and no file mode holds against c4 itself: the guarantee is against ordinary tools and processes running as
c4 without root (git, kubectl, talosctl, editors), which cannot write a rendered secret anywhere else or
replace the directory or a file, and not against c4 using sudo or docker.

**Enrolment (once, from the workstation, which holds the admin set today).** The tunnel and Shell 2's TLS
setup are those of (e), including its `umask 077` and `$MINT`. Values go from file to file and are never
printed.

1. After the merge, check that the Job ran with the new script (`ailab.io/provision-script-rev`):
   `kubectl --context admin@ai -n openbao logs job/openbao-devworker-provision | tail -1` shows
   `devworker provision complete`, and `bao policy read dev-operator` (breakglass token inline) is the one
   `path "af/data/operator-hosts/dev-operator"` line.
2. Mint a new `workstation-bot` token for the VM, with the same four scopes as the workstation's token (the
   `workstation-bot` row of `owner-credentials.md` names it): `write:repository`, `write:issue`,
   `read:organization`, `read:user`. It goes into the 0600 file `"$MINT/gitea-pat"`. A token of its own can be
   revoked without touching the workstation's.

   **2b. The VM's LLM-router key.** Make it the way the dev workers' keys are made (dev-workers.md, "Rotate a
   worker's key", step 1): `POST /admin/v1/keys` with the name, routes and default route recorded above and
   `expiresInDays: 365`, then one `POST /admin/v1/keys/reveal/<revealId>`, the value going into the 0600 file
   `"$MINT/llm-router-key"` (no newline) and nowhere else. Do not print the `POST` reply: to an administrator's
   bearer token it can carry the value too. A key it replaces is revoked only by the cut-over under "The router
   key" below.
3. Write the operator's document, the eight fields of the table and no other (`@file` reads the file and
   keeps the value off argv). The two tokens are copied from their estate paths through 0600 files:

   ```bash
   O="$(pwd)/kubernetes/infra/_out"     # the MAIN checkout's _out
   (
     umask 077
     export BAO_TOKEN="$(kubectl --context admin@ai -n openbao get secret openbao-breakglass-token \
       -o jsonpath='{.data.root_token}' | base64 -d)"
     bao kv get -mount=af -field=api_token estate/proxmox >"$MINT/pve-api-token"
     bao kv get -mount=af -field=api_token estate/cloudflare >"$MINT/cloudflare-api-token"
     bao kv put -mount=af operator-hosts/dev-operator gitea_pat=@"$MINT/gitea-pat" \
       kubeconfig=@"$O/kubeconfig" talosconfig=@"$O/talosconfig" sops_age_key=@"$O/age.agekey" \
       pve_ssh_private_key=@"$HOME/.ssh/id_ed25519" \
       pve_api_token=@"$MINT/pve-api-token" cloudflare_api_token=@"$MINT/cloudflare-api-token" \
       llm_router_codex_key=@"$MINT/llm-router-key"
   )
   rm -f "$MINT/gitea-pat" "$MINT/pve-api-token" "$MINT/cloudflare-api-token" "$MINT/llm-router-key"
   ```

4. With the breakglass token exported as in step 3, check the document's field names (this prints names only; the list must be exactly the table's eight):
   `bao kv get -format=json -mount=af operator-hosts/dev-operator | python3 -c 'import json,sys; print(sorted(json.load(sys.stdin)["data"]["data"]))'`.
   The copies match their estate values when
   `cmp -s <(bao kv get -mount=af -field=api_token estate/proxmox) <(bao kv get -mount=af -field=pve_api_token operator-hosts/dev-operator) && echo same`
   prints `same` (likewise `estate/cloudflare` against `cloudflare_api_token`); `cmp -s` prints no value.
5. Mint the pair as in (e), with `h=dev-operator`, into `"$MINT/dev-operator.role-id"` and
   `"$MINT/dev-operator.secret-id"`.
6. Add it to `ansible/secrets/dev-worker.sops.yaml` as `dev_worker_openbao_credentials.dev-operator.{role_id,secret_id}`,
   with the editor (`sops edit`), pasting from the two mint files. The key `dev_worker_openbao_credentials`
   is already in the file, and the file's own `encrypted_regex` covers it. Before committing, check that both new
   leaves are ciphertext: `git diff -- ansible/secrets/dev-worker.sops.yaml` shows only `ENC[...]` values.
   Then `rm -f "$MINT"/dev-operator.*`. The role reads that one entry and nothing else from the file, and only
   in its `openbao` step.
7. `just dev-operator` (`--check --diff` previews later changes; on a fresh VM it stops early). The run
   renders and checks every file, or stops the agent and names the file, path or field that failed. Its
   output carries paths, field names and reasons only: every task that handles a value, the agent's token or
   a rendered file is `no_log`. On a re-run with a running agent, a field the new run would render must
   already be in the document: the run checks that with the running token first and stops, naming the path
   and field, before it changes the agent.

**Check on the VM:** `sudo systemctl is-active openbao-agent`,
`ls -ld /var/lib/ailab-admin` (`drwxr-s--- root c4`), `ls -l /var/lib/ailab-admin` (eight files, all `-rw-r----- root c4`), `ls -l ~/.git-credentials` (a link into it),
`kubectl get nodes`, `talosctl -e 192.168.2.41 -n 192.168.2.41 version --short`, `bash scripts/gitea-api.sh GET /user | jq -r .login`
(`workstation-bot`) and `sops -d ansible/secrets/dev-worker.sops.yaml >/dev/null && echo decrypts`.

**Rotation.** Write the changed field with `bao kv patch -mount=af operator-hosts/dev-operator <field>=@<file>`.
The agent renders it within its template refresh, with no playbook run. For a new workstation-bot token,
patch first, then revoke the old one. **The Proxmox API token and the Cloudflare token:** after the estate
runbook's rotation of `af/estate/proxmox` or `af/estate/cloudflare` (seed, vault and their other homes),
copy the new value here (breakglass token exported as in step 3), or the VM keeps rendering the old one:

```bash
( umask 077; bao kv get -mount=af -field=api_token estate/proxmox >"$MINT/pve-api-token" &&
  bao kv patch -mount=af operator-hosts/dev-operator pve_api_token=@"$MINT/pve-api-token" )
rm -f "$MINT/pve-api-token"
# Cloudflare: estate/cloudflare api_token -> cloudflare_api_token, the same way.
```

The `cmp -s` check of step 4 shows a copy that was missed.

**The router key.** To change what it reaches, `PATCH /admin/v1/keys/key_ba5dcb3ab9e6` (routes and default route, in
place: nothing changes here). A new key is needed in two cases:

- **The value leaked:** at once.
- **It is about to expire:** the key lives 365 days, and the current one expires on **2027-12-29**. Replace it **by
  2027-12-15**. `PATCH` cannot extend it (it changes routes and default route only, and refuses an expired key). From
  the expiry on, codex on the VM gets `401`. No alert watches this date: this line is its record.

To read the expiry and, below, the new key's use, call the router's admin API (the token stays off argv):

```bash
kubectl --context admin@ai -n llm-router port-forward svc/llm-router 8787:80 >/dev/null & PF=$!
ADMIN="$(kubectl --context admin@ai -n llm-router get secret llm-router-auth -o jsonpath='{.data.admin-token}' | base64 -d)"
api() { curl -sS --fail -K <(printf 'header = "Authorization: Bearer %s"\n' "$ADMIN") "http://127.0.0.1:8787$1" "${@:2}"; }
api /admin/v1/keys | jq -r '.keys[] | select(.name | startswith("dev-operator ")) |
  "\(.id) \(.prefix) active=\(.active) expires=\(.expiresAt / 1000 | floor | todate)"'
```

The cut-over. Revoke nothing until step 5 has shown the new key in use:

1. Make the new key as in enrolment step 2b and note its `id` and `prefix` (neither is secret). Then
   `bao kv patch -mount=af operator-hosts/dev-operator llm_router_codex_key=@"$MINT/llm-router-key"` (breakglass token
   exported as in step 3) and `rm -f "$MINT/llm-router-key"`.
2. On the VM, wait until the helper prints the new key: `codex-router-key | cut -c1-8; echo` must show the new
   `prefix`. The bao agent re-reads the document on its own interval (5 minutes by default), and until then the helper
   prints the old key, with which `codex exec` still answers.
3. On the VM, if an app-server daemon is running, it may still hold the old bearer: restart it
   (`codex app-server daemon restart`, after the attached-TUI check in dev-workers.md, "After any change to the
   provider settings").
4. On the VM, as c4: `codex exec --skip-git-repo-check -s read-only "Reply OK"`.
5. The router's own record must show that turn under the new key's id:
   `api "/admin/v1/keys/<new id>/usage?days=1" | jq '.usage | {requests, completed, lastAt: ((.lastAt // 0) / 1000 | floor | todate)}'`
   shows `requests` and `completed` of at least 1 and a `lastAt` at step 4's time
   (`GET /admin/v1/trajectories?principal=key:<new id>` lists the turn itself). If it shows none, stop: the old key
   stays.
6. Only now revoke the old one: `api /admin/v1/keys/<old id> -X DELETE` (revoking first would answer 401 until the VM
   renders the new value). Run step 4 once more, then `kill $PF; unset ADMIN`.
7. Record the new id, prefix and expiry, and the new replace-by date, here and in the key table of dev-workers.md.

## Failure modes

| Symptom | Cause | Action |
|---|---|---|
| `cred: /run/openbao-agent/token not readable` | The user is not in the `openbao-agent` group, or the agent is not running. | `id <user>`; log out/in after the first playbook run (group membership is per-session). Else `systemctl status openbao-agent`. |
| Agent logs `invalid role or secret ID` (400) | The secret-id was destroyed/rotated, or the vault was wiped (all secret-ids die with it), or `/etc/openbao-agent/secret-id` never got the real value. | Re-mint (e) for that host and re-run the playbook. Check the role still exists: `bao read auth/approle/role/dev-worker-N`. |
| Agent logs TLS/x509 errors | The server has not restarted since the SAN was added, or `ailab-root-ca.crt` is missing on the host. | Re-run activation (b); check `/usr/local/share/ca-certificates/ailab-root-ca.crt` + `update-ca-certificates`. |
| Agent logs `lookup openbao.lan.chifor.me ... no such host` (every ~4 min, sink token never written, `cred` dead) | The worker **rebooted**: the Proxmox cloud-init user-data has `manage_etc_hosts: true`, so cloud-init rewrites `/etc/hosts` from `/etc/cloud/templates/hosts.debian.tmpl` on every boot and drops the pinned block (2026-09-11: all six workers at once). | Re-run the playbook (`just dev-workers`) — since 2026-09-12 it pins the block in the template too, so it survives reboots. Hand fix on one box: append `192.168.2.42 openbao.lan.chifor.me`, `192.168.2.43 openbao.lan.chifor.me` and `192.168.2.41 openbao.lan.chifor.me`, one line each and in this order, to BOTH files, `systemctl restart openbao-agent`, `cred list`. |
| Connection refused / timeout to `openbao.lan.chifor.me:30820` | `/etc/hosts` block missing (see the row above), or all three nodes down, or the Service was removed. | `getent hosts openbao.lan.chifor.me`; `kubectl --context admin@ai -n openbao get svc openbao-lan`. |
| `openbao-lan` has **no endpoints** | The vault is **sealed** — the `openbao-active` label is absent, by design (a sealed vault is unreachable rather than answering 503s). | Unseal: check the unsealer Deployment (`docs/runbooks/openbao-recovery.md`). |
| Agent dies and stays dead | `exit_on_retry_failure = true` on template rendering — a missing KV path is fatal by design. | `journalctl -u openbao-agent`; usually `af/dev-workers/common` is missing its field → check the provision Job ran. A 404 on `af/data/dev-workers/codex-auth` means the host still renders the RETIRED shared codex login (deleted 2026-10-31, § "The shared codex login"): drop the `codex-auth` template from that host's agent config rather than recreating the document. |
| codex on a host says `401` / `token expired` | Its own login expired or was revoked. The shared login it may once have rendered is retired (§ "The shared codex login"). | Log in again on that host (host-owned, § "Host-owned codex logins"), or use the router. |
| Token silently expires | Should be impossible: the role issues **periodic** tokens, whose TTL resets on renewal (ADR 0020 — the antidote to the 2026-08-25 768h lockout). If it happens anyway, the role lost `token_period`. | `bao read auth/approle/role/<host>` and compare with the provision script. |
| Provision Job red, `CreateContainerConfigError` | `openbao-breakglass-token` missing, or its data key is not `root_token`. | `kubectl --context admin@ai -n openbao get secret openbao-breakglass-token -o jsonpath='{.data}'` piped through a key-name print — **never** `-o yaml`. |

**After an OpenBao wipe + re-bootstrap** (`docs/runbooks/openbao-recovery.md`): the daily Job
re-creates the `approle` mount, all six policies/roles, and re-seeds `af/dev-workers/*` from
`devworker-seeds.sops.yaml` — **but every secret-id is invalidated**, because AppRole state lives in
the storage that was wiped. Re-run the mint ceremony (e) for all six workers and re-run the playbook.
Until then the agents log `invalid role or secret ID` and `~/.git-credentials` goes stale (it is not
deleted, so git keeps working on the old PAT until that is rotated too).

## Adding a secret

1. Decide the scope: shared → `af/dev-workers/common`; single worker → `af/dev-workers/<hostname>`.
   No policy change is needed for either — the per-worker policy already covers both subtrees.
   How `cred` reaches each shape (it probes `dev-workers/<hostname>/<name>` first, then
   `dev-workers/<name>`): a shared field is `cred get common <field>`; a field seeded at
   `af/dev-workers/<hostname>` is `cred get <hostname> <field>` (the host-first probe misses and the
   second probe is exactly that path); a deeper ad-hoc write to `af/dev-workers/<hostname>/<name>`
   is `cred get <name> <field>` and shadows any shared secret of the same name on that host.
   Note `cred list` shows sibling workers' path **names** (the policy's metadata `list` is
   subtree-wide); their values stay denied — don't put anything secret in a path name.
2. Write it. Ad-hoc (does **not** survive a wipe):
   `bao kv patch -mount=af dev-workers/common <field>=@/path/to/file` with the breakglass token, using
   the port-forward setup from (e). Prefer `@file` over an inline `field=value` so the value never
   enters argv or shell history.
3. To make it durable, add the field to `devworker-seeds.sops.yaml` in the same change (step (c)'s
   script pattern) — otherwise a wipe loses it and the seed contract will not restore it. That file
   holds **one `stringData` key per KV path**: `common.json` → `af/dev-workers/common`, and a
   per-worker path is added by dropping in e.g. `dev-worker-3.json`. The provision script loops over
   `*.json`, so no script change is needed for a new path.
4. File-shaped consumers (something that needs a rendered file rather than a `cred` call) need a new
   `template` stanza in `ansible/roles/dev_worker/templates/openbao-agent.hcl.j2` plus a `.ctmpl`;
   everything else is reachable via `cred get` / `cred exec` with no role change.

## Adding a worker

1. tofu + ansible for the VM itself (`docs/runbooks/dev-workers.md`).
2. Add the hostname to the `for host in dev-worker-1 …` list in the provision script inside
   `devworker-provision-job.yaml` (one word), and the row to the table in this runbook. Merge; the
   Job creates the policy + role. The same change must add the slot to every other slot list, or CI
   fails: `docs/runbooks/dev-worker-platform-access.md` § "Retiring or adding a slot" is the
   checklist and `scripts/check-slot-enumerations.py` the gate. A retired slot number is reused only on
   the owner's word: on 2026-12-27 the new slots took 7 and 8, and on 2026-12-28 the owner had them
   renamed to 5 and 6 (7 and 8 went to `RETIRED_SLOTS`). Reusing a number takes it out of
   `RETIRED_SLOTS` in the same change, and only after the Job's log has said
   `retired dev-worker-N: converged` for it.
3. Mint its secret-id (ceremony (e), one host) and add it to `dev_worker_openbao_credentials`.
4. Run the playbook for that host.

The provision script's host list, `inventory/hosts.yml`, and the table above are three copies of the
same fact — change them together.
