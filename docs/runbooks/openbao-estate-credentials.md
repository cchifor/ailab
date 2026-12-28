# Runbook: estate credentials in OpenBao (`af/estate/*`)

The operator-plane infrastructure credentials — Proxmox, QNAP, Cloudflare, the zot registry, Gitea
runner registration, the GitHub App key — escrowed in OpenBao under a **seed-wins** durability
contract: the same one the dev-worker subtree uses, and **not** the one the AgentForge `operator/*`
paths use (those are create-if-absent — the live vault wins there; canonical side-by-side in
`docs/runbooks/openbao-recovery.md` § "The seed-ownership contract").
Backfilled 2026-08-31 from the full credential audit; `strive-realm` added 2026-09-12.
The vault itself: `docs/runbooks/openbao-recovery.md`. The dev-worker consumption plane (which does
NOT read these paths): `docs/runbooks/openbao-dev-workers.md`.

## Scope — what is here, and what deliberately is not

`af/estate/*` exists for credentials whose only prior homes were **gitignored plaintext on the
operator workstation** (`.env`, `terraform.tfvars`) or an ansible SOPS file — i.e. the ones a lost
laptop, or an audit question, could not answer for. It is a durable escrow and the rotation source
of truth; the CONSUMERS still read their historical locations (see the multi-home table) until they
are individually migrated.

Deliberately **not** mirrored here:

- **Flux SOPS Secrets under `kubernetes/apps/**`** (gitea admin/oauth/db/metrics, litellm keys,
  cert-manager token, cloudflared creds, deploy keys, cloud-power, trident backend, …) — Flux+SOPS
  is their system of record, already encrypted in git; a second home would add rotation
  split-brains, not remove them.
- **`operator/*` and `tenants/*`** — AgentForge's paths, owned by its own provisioning
  (ADR 0019; `openbao-recovery.md` path classes).
- **The unseal key and the breakglass token** — they cannot live inside the vault they open.

> **The one named exception (2026-09-12): `keycloak_admin_password`.** It *is* a Flux+SOPS
> Secret — in the **platform** repo (`deploy/secrets/ailab/`), not this one — and it was
> escrowed anyway, on an explicit operator decision: break-glass reach into the `strive` realm
> without needing the platform repo's age key. It therefore has exactly the second home the first
> bullet above exists to prevent.
>
> **The failure mode is a stale escrow, not a reverted credential** — the obvious guess is the
> wrong one. Nothing reads `af/estate/*` back into Keycloak or into the platform Secret (see
> **Access** below: nothing grants `estate/strive-realm` specifically — the single estate
> grant that does exist is on `estate/litellm`), so the provision Job
> only ever writes the VAULT copy. Rotate the admin password in the platform SOPS file alone
> and Keycloak is correct, the live `keycloak-secrets` is correct, and this Job quietly keeps
> restoring the OLD password into `af/estate/strive-realm` every day. The break-glass copy is
> then wrong at precisely the moment it is reached for — and nothing anywhere goes red.
> Rotate both or neither. Nothing else on this page is a Flux+SOPS mirror.

## Layout

Mount `af` (KV v2), prefix `estate/`, one path per system:

| Path | Fields | Where the value came from | Other live homes (rotation must touch ALL) |
|---|---|---|---|
| `af/estate/proxmox` | `root_password`, `api_token` | `.env` `NODE_ROOT_PASSWORD`; `pve_api_token` in `terraform.tfvars` | root password: `.env` + typed into the registry-lxc tfvars (root@pam gate; the ai-lxc module that used it was retired 2026-12-08, ADR 0044); api_token: **five** gitignored tfvars files (`tofu/`, `kubernetes/infra{,/agent-nodes,/dev-workers,/runners}`) |
| `af/estate/qnap` | `admin_user`, `admin_password` | `.env` `QNAP_SSH_USER` / `QNAP_ADMIN_PASSWORD` | `.env`; possibly the same account as Trident's `kubernetes/apps/qnap-storage/backend-secret.sops.yaml` — VERIFY before rotating, Trident breaks on the next PVC op otherwise |
| `af/estate/cloudflare` | `api_token` | `.env` `CLOUDFLARE_API_TOKEN` (verified identical to `cloudflare_dns_api_token` in `ansible/secrets/registry.sops.yaml`) | `.env` (tofu provider reads env only); `ansible/secrets/registry.sops.yaml` (certbot on the registry LXC); `kubernetes/apps/infrastructure/cert-manager/cloudflare-api-token.sops.yaml` (DNS-01) — **three consumers, one token** |
| `af/estate/registry` | `ci_password`, `oidc_client_secret`, `pull_password`, `trueswarm_ci_password`, `workbricks_ci_password` | `ansible/secrets/registry.sops.yaml` | same SOPS file (zot htpasswd + OIDC); the OIDC secret's pbkdf2 **hash** is separately committed in `kubernetes/apps/apps/auth/authelia-config.yaml`; `pull_password` (read-only user `pull`) is also projected to dev-workers as `af/dev-workers/common` `registry_pull_password` — rotate both; `trueswarm_ci_password` (zot user `trueswarm-ci`, push to `trueswarm/**` only) has a second home, the `cchifor/trueswarm` Gitea Actions secret `REGISTRY_PASSWORD` — rotate both; `workbricks_ci_password` (zot user `workbricks-ci`, push to `workbricks/**` only) likewise lives in the `cchifor/workbricks` Actions secret `REGISTRY_PASSWORD` — rotate both |
| `af/estate/gitea` | `runner_registration_token` | `ansible/secrets/gitea-runner.sops.yaml` | same SOPS file (5 VM act_runners); the KEDA pool uses its own `operator/ci/runner-registration` |
| `af/estate/github` | `app_private_key` | `ansible/secrets/github-runner.sops.yaml` | same SOPS file (`github_runner` role → runner VMs) |
| `af/estate/restic` | `nextcloud_password` | `~/work/keys/nextcloud-restic-password.txt` | that file only — it was in **no** SOPS file anywhere (ADR 0021 Step 0) |
| `af/estate/platform` | `hatchet_encryption_master_keyset`, `hatchet_jwt_public_keyset`, `hatchet_jwt_private_keyset`, `hatchet_client_token`, `sendgrid_key` | `~/work/keys/platform.env` | that file only. **NOT** the OpenAI/Anthropic keys in the same file — see the rejected list below |
| `af/estate/oauth` | `gcloud_client_id`, `gcloud_client_secret`, `github_client_id`, `github_client_secret` | `~/work/keys.txt` | that file only |
| `af/estate/strive-realm` | `keycloak_admin_user`, `keycloak_admin_password`, `e2e_worker_usernames`, `e2e_worker_password`, `load_persona_username`, `load_persona_password`, `ops_admin_username`, `ops_admin_password` | live cluster Secrets in ns `strive-ailab`: `keycloak-secrets/admin-password`, `e2e-secrets/worker-password`, `load-secrets/persona-password`, `ops-admin-secrets/persona-password` | **the load persona password: nowhere else at all; the e2e persona password: ONE more home, the SOPS-encrypted worker projection `strive_test_password` in `devworker-seeds.sops.yaml` → `af/dev-workers/common` (docs/runbooks/openbao-dev-workers.md) — rotate it there too** — `e2e-secrets` and `load-secrets` themselves are hand-created (no Flux labels, no owner, in no git repo); **`keycloak_admin_password` and `ops_admin_password`: a SECOND home each** — the platform repo's `deploy/secrets/ailab/keycloak-secrets.enc.yaml` and `deploy/secrets/ailab/ops-admin-secrets.enc.yaml` (Flux SOPS → the live Secrets), so rotation must touch that file AND this seed in the same change, or the escrow silently goes stale (the Job writes the vault only — it cannot revert the live credential). `ops_admin_*` (added 2026-09-22) is the dedicated App-upgrade administrator `ops-admin@localhost` (realm role `admin`, operator tenant) behind the platform repo's `scoped-app-upgrade.yml` lane; its password has a THIRD consumer home, the Gitea Actions secret `STRIVE_ADMIN_TEST_PASSWORD` on `cchifor/platform` (variable `STRIVE_ADMIN_TEST_USER`), set by hand through the Gitea API — rotate all three |
| `af/estate/cloudlab-win11` | `admin_user`, `admin_password`, `product_key`, `bitlocker_recovery_password`, `bitlocker_recovery_id` | password generated 2026-09-30; `product_key` (the Windows 11 Pro retail key installed on the VM) from the operator's `win.license` file, added the same day for the cloudlab Windows 11 Pro VM `constantin-win-01` (`192.168.0.38`, vmid 6201 on cloud3; `../cloudlab/kubernetes/infra/windows-vm`) — this seed is its ORIGIN, not a copy | **the live Windows account `c4`** (RDP login, local Administrators; the password is set to never expire). `cloudlab/scripts/windows-setup-iso.py` reads it from here at build time into the setup ISO, which is deleted after the install. Rotating = change it in the guest (`Set-LocalUser c4 -Password …`, over the key-only SSH path) AND here, same change — the Job writes only the vault, so a guest-only change leaves this copy stale. `product_key`: no other home in git; the guest holds it installed (`SoftwareLicensingService`). `bitlocker_recovery_*`: the C: RecoveryPassword protector (the VM is sealed to a Proxmox vTPM - a restore without `tpmstate0` or a firmware change asks for it at boot); written by `cloudlab/scripts/windows-bitlocker.py`, which escrows BEFORE enabling protection. A rebuild or protector rotation changes it: re-run that script AND update this seed in the same change, or seed-wins reverts the vault to the dead value |
| `af/estate/strive-fleet` | `apply_client_secret`, `plan_client_secret` | generated 2026-12-04 (32 random bytes, hex, in memory) for the platform's fleet App upgrade (platform `docs/specs/fleet-app-upgrade`, T09); this seed is their ORIGIN | **their argon2id hashes**, in the platform repo's `deploy/secrets/ailab/strive-gatekeeper/gatekeeper-secrets.enc.yaml` (`stringData.service-registry`, clients `svc-fleet-plan` / `svc-fleet-apply`). Rotating = a new secret here AND a new hash there AND `gatekeeper.serviceRegistry.checksum`, which is a Gatekeeper-rolling change (platform runbook `fleet-app-upgrade.md`, "Rollout, rotation and emergency disablement"). Owner-only on purpose: decision D1 keeps the apply secret off every worker, and the plan secret stays here too because no worker can reach Gatekeeper's `/auth/token` (its IngressRoute does not expose it; the worker grant excludes `strive-gatekeeper`). Consumer: the owner-op host only, injected into `FLEET_PLAN_CLIENT_SECRET` / `FLEET_APPLY_CLIENT_SECRET` of the platform's `scripts/ops/fleet-app-upgrade.py` through the ceremony below or `sops -d` of this seed. Each mint of the apply client fires `GatekeeperFleetApplyTokenMinted` (`strive-edge-rules.yaml`) |
| `af/estate/unifi` | `api_token` | hand-placed in the vault 2026-09-08 (a UniFi Network API key on the Cloud Key at `192.168.1.152`); seeded from 2026-10-27 so a vault wipe no longer loses it (ADR 0040) | **the UniFi controller itself** (the key is created and revoked in UniFi OS, Settings → Control Plane → Integrations). Read by `scripts/edge/gateway.py` (`just edge-gateway-plan/apply`): `UNIFI_API_KEY`, else this path through the scoped login `home-net-unifi` (policy `home-net-unifi-read`, owner decision 2026-12-26; "The UniFi key from the workstation" below), else `sops -d` of this seed file (offline, when OpenBao or the cluster is down). Never with the breakglass token. A second field added here would reach that login too (a grant is per path): `scripts/tests/test_openbao_home_net_unifi.py` holds this path to `api_token` alone. Rotating = create the new key in UniFi, update this seed, then revoke the old key — the Job writes only the vault |
| `af/estate/unifi-guest-wifi` | `ssid`, `network`, `vlan`, `passphrase` | written 2026-12-25 by the home-network session when it made the guest SSID (before the scoped login existed; the SSID itself is in the document); the field names are as that write made them, and `unifi_key.py put-guest-wifi` prints the live names before it writes | **the UniFi controller itself**: the guest WLAN's passphrase lives there, and this is the copy to hand out. NOT seeded (no SOPS file, not in the estate Job's MATRIX): a vault wipe loses the copy, never the controller's value. Kept current by `python scripts/edge/unifi_key.py put-guest-wifi` through the scoped login `home-net-unifi` (policy `home-net-unifi-guest-wifi`, `read` and `update` on this path alone; owner decision 2026-12-26; "The UniFi key from the workstation" below). Never with the breakglass token. Rotating = set the new passphrase on the controller, then `put-guest-wifi`. After a vault wipe (no snapshot restored) the copy is gone and `put-guest-wifi` cannot create it: the owner re-creates it once with their own login, the four fields with the controller's current passphrase, and `put-guest-wifi` keeps it current from then on. A soft-deleted current version is not gone: the owner restores it with their own login, `bao kv undelete -mount=af -versions=N estate/unifi-guest-wifi`, and does not re-create it |
| `af/estate/llm-router-sessions` | `session_key` | generated 2026-12-18 inside OpenBao (`sys/tools/random`, 32 bytes as 64 hex digits), never on a disk or in a transcript; this seed is its ESCROW (owner decision 2026-12-18), the first write was the live path ([llm-router-session-key.md](llm-router-session-key.md)) | `af/llm-router/claude-sessions` field `session_key`, projected by ESO into Secret `llm-router/llm-router-sessions` key `session-key` for the router (ailab #2437). The estate Job restores only `af/estate/*`: after a wipe, copy it back to the live path (same page). Rotation must change both and re-encrypt the seed in one change |

**Verified-and-REJECTED candidates (2026-09-10, ADR 0021).** Every `*.sops.yaml` in the repo (57
files) was decrypted and value-hashed before anything was seeded. Three candidates that *looked*
workstation-only turned out not to be, and escrowing them would have created the rotation
split-brain this page exists to prevent:

| Candidate | Why it is NOT here |
|---|---|
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` (`platform.env`) | **Byte-identical** to `kubernetes/apps/apps/ai/litellm-cloud-keys.sops.yaml`. Flux+SOPS is their system of record. |
| rclone crypt password + salt (`rclone-crypt-escrow.txt`) | The **same secret** that `kubernetes/apps/backup/backup-offsite/rclone-config.sops.yaml` already holds in `rclone obscure` form. Obscure is reversible AES-CTR, not a hash — verified by implementing `reveal`. The plaintext file stays as an **offline** DR artifact. |
| talos-backup age key | **Tier C, not Tier B.** It decrypts etcd snapshots, and etcd holds every k8s Secret — including `openbao-breakglass-token` and `openbao-estate-seeds`. Escrowing it puts, inside the online boundary, a key that decrypts historical copies of that boundary's own root token. General rule: *a credential that decrypts a backup of the boundary is classified by what the backup contains, not by what the credential is for.* |

> **⚠ The workstation copy `~/work/keys/talos-backup-age.key` is ORPHANED.** Its public key is
> `age1te3n4lf…`, but `kubernetes/apps/backup/talos-backup/cronjob.yaml` encrypts to
> `age13ruz38k…` — the key in `kubernetes/infra/_out/talos-backup-age.key`. The workstation copy
> **decrypts nothing**, so it is not a DR artifact and must not be treated as one. Before deleting
> it, establish whether any *retained* snapshot predates a key change and was encrypted to it.

**Access:** **four** policies grant anything under `estate/*`. Each is deliberately narrow, and the first
three are on one path each:
- `af-app-dsh` has `read` on `af/data/estate/litellm` (+ its metadata) and nothing else
  (`dsh-provision-job.yaml`, where that grant is pinned into the BASELINE/DESIRED strings so a
  policy rewrite cannot silently drop it).
- `home-net-unifi-read` has `read` on `af/data/estate/unifi` and nothing else, not even its
  metadata (`home-net-unifi-provision-job.yaml`, pinned the same way; owner decision 2026-12-26).
  Its only login is the workstation's, k8s-auth role `home-net-unifi`: see "The UniFi key from
  the workstation" below.
- `home-net-unifi-guest-wifi` has `read` and `update` on `af/data/estate/unifi-guest-wifi` (four
  fields, the guest Wi-Fi passphrase's copy) and nothing else: no create, patch, delete, list or
  metadata (same Job, pinned the same way; owner decision 2026-12-26). It is the only grant under
  `estate/*` that writes, and the same login as the line above carries it.
- `dev-operator` has `read` on `af/data/estate/proxmox` and `af/data/estate/cloudflare` (no metadata),
  plus its own `af/data/operator-hosts/dev-operator` (`devworker-provision-job.yaml`; owner decision
  2026-12-28: the operator VM holds the full admin set). Its only login is the operator VM's own AppRole.
  The VM's bao agent renders the tofu modules' Proxmox token and the Cloudflare token from here, so a
  rotation of these two paths reaches it with no other copy to update. `read` on `estate/proxmox` also
  covers `root_password`. That widens nothing the VM does not already hold: its kubeconfig is
  cluster-admin and its age key decrypts this seed file. It is a grant, not a projection, for that reason
  ([openbao-dev-workers.md, "The operator VM (dev-operator)"](openbao-dev-workers.md#the-operator-vm-dev-operator)).

Everything else here is root-tokens-only: no dev-worker AppRole and no ESO SecretStore has a
grant, and the `cred` helper is denied by design. Widening further is a deliberate decision, not
a default. Since 2026-09-19 a second ESO SecretStore exists (`litellm-store` in ns `ai`, policy
`af-app-litellm`, `chatgpt-provision-job.yaml`, ADR 0026), and it reads exactly one NON-estate
path, `af/litellm/chatgpt` — `estate/*` itself still has only the four grants this paragraph names.

> *Corrected 2026-09-12 — this paragraph previously read "no policy grants `estate/*` to
> anything", which had been false since before `dsh-provision-job.yaml` landed. It was quoted
> back at me by an agent reasoning about its own 403, so the stale absolute was actively
> misleading someone.*

> **Before widening `estate/*` for a workload, project instead.** Two reasons. First, a KV grant
> is **per path, not per field**: `read` on `af/estate/strive-realm` hands over all eight fields,
> including the master-realm admin password, when the caller wanted one persona password.
> `estate/litellm` was a clean single-path grant only because it has a single field. Second,
> there is already a sanctioned mechanism: seed the value the consumer actually needs into
> `af/dev-workers/common` or `af/dev-workers/<host>`, which every worker policy already covers,
> so no policy changes at all. `af/dev-workers/codex-auth` is the precedent — a host PROJECTION
> of an estate-class credential — and `af/dev-workers/common.strive_test_{user,password}`
> (the e2e persona, added 2026-09-12 on `dev-worker-3`, moved to `common` 2026-09-25) is the
> second. Projection also keeps the blast radius of a
> compromised worker to the projected field rather than the whole estate path.

> **The vault policy is not the whole boundary, and the difference matters (ADR 0021).** Flux
> decrypts `estate-seeds.sops.yaml` into a **live `openbao-estate-seeds` Secret in ns `openbao`**, so
> anyone who can read Secrets in that namespace — or schedule a workload that mounts one — holds
> every value on this page regardless of what the vault policy says. The real boundary is the
> **union** of (a) the vault policy, (b) Secret-read RBAC in `openbao`, and (c) the root-capable
> vault logins: the never-expiring breakglass token, and the undocumented `auth/userpass` `root`
> user this page already flags below. Treat the vault policy — even stated correctly, as it now is above — as one of
> three locks, not as the lock.
>
> **Testing the denial correctly.** `cred get estate/platform openai_api_key` proves nothing: `cred`
> prefixes every lookup with `dev-workers/`, so that probes `af/dev-workers/estate/platform` and
> fails as *not found* rather than *forbidden*. Ask for the real path with the sink token, and
> distinguish 403 from 404:
>
> ```bash
> BAO_ADDR=https://openbao.lan.chifor.me:30820 BAO_TOKEN="$(cat /run/openbao-agent/token)" \
>   bao kv get -mount=af -format=json estate/platform >/dev/null
> echo "exit=$?"   # non-zero, and stderr must say permission denied — NOT "no value found"
> ```

## How it converges

The daily **`openbao-estate-provision`** Job (`kubernetes/apps/infrastructure/security/openbao/estate-provision-job.yaml`)
authenticates with the breakglass token and `bao kv patch`es each `af/estate/<name>` from the
`<name>.json` keys of Secret `openbao-estate-seeds` (`estate-seeds.sops.yaml`, SOPS in git).

**Seed wins** — literally, on every run, because this Job is a shell `bao kv patch` loop. (Do not
generalise from the AgentForge `operator/*` seed, which is create-if-absent and lets the live vault
win; `docs/runbooks/openbao-recovery.md` § "The seed-ownership contract" has the three seeders
side by side. The header comment inside `estate-seeds.sops.yaml` still claims parity with all of
them and cannot be corrected without re-encrypting that file.) A key present in the seed overwrites
live KV on every run; a key absent from the seed survives. So:

- **Rotating a credential** = change it at the real system, update **every** home in the table
  above, and re-encrypt `estate-seeds.sops.yaml` in the same change — otherwise the vault silently
  reverts to the old value within a day and the table's other homes drift.
- **Adding a field/path** = `sops` edit the seeds file (add a field to a `<name>.json`, or a new
  `<name>.json` for a new `af/estate/<name>`) AND add the pair to the provision script's
  completeness matrix in `estate-provision-job.yaml` — the Job fails closed on any matrix entry a
  seed did not restore, so the two must move together. Merge; to make it converge immediately:
  `kubectl --context admin@ai -n openbao delete job openbao-estate-provision` then reconcile the
  `openbao` Kustomization.
- **After a wipe**: nothing to do for the seeded paths — the Job re-seeds every path in its
  matrix (path class in `openbao-recovery.md`); there are no logins against these paths, so nothing
  needs re-minting. The unseeded ones are lost: `estate/unifi-guest-wifi` among them, which comes
  back only as its table row says.

Editing the seeds safely (never through the terminal): from the **main checkout**, current on main —
a stale `.sops.yaml` is how the 2026-08-31 plaintext near-miss happened —

```bash
export SOPS_AGE_KEY_FILE="$(pwd)/kubernetes/infra/_out/age.agekey"
sops --config .sops.yaml edit kubernetes/apps/infrastructure/security/openbao/estate-seeds.sops.yaml
```

## Reading a value (operator ceremony)

Same TLS setup as the dev-worker mint ceremony (`openbao-dev-workers.md` §Activation (e)): the
`openbao` Service port-forward + `BAO_TLS_SERVER_NAME=openbao.openbao.svc`, or the LAN NodePort
`https://openbao.lan.chifor.me:30820` from a host that trusts ailab-root-ca. Authenticate with the
breakglass token **inline, never exported, never echoed**:

```bash
BAO_TOKEN="$(kubectl --context admin@ai -n openbao get secret openbao-breakglass-token \
  -o jsonpath='{.data.root_token}' | base64 -d)" \
  bao kv get -mount=af -field=api_token estate/proxmox | <consumer>
```

Pipe the field straight into its consumer; `wc -c` it if you only need to confirm it exists.
**Not for `estate/unifi`:** that path has its own scoped login, next section.

## The UniFi key from the workstation (scoped login)

Owner decision 2026-12-26. The workstation session that manages the home network reads the UniFi
controller API key (`af/estate/unifi`, field `api_token`) with a login of its own, and **no longer
with the breakglass token**. What it holds:

| Piece | What it is | Life |
|---|---|---|
| ServiceAccount `openbao-clients/home-net-unifi` (`openbao-clients.yaml`) | the identity; no RBAC, nothing runs in the namespace | until removed from git |
| its token, minted by `kubectl --context admin@ai create token` for the audience `openbao-home-net-unifi` | the login credential; useless for any other OpenBao role and for the Kubernetes API | **10 minutes** (the API's minimum) |
| the login's OpenBao token | a **batch** token: not renewable, no child tokens, no `default` policy; its policies are `home-net-unifi-read` and `home-net-unifi-guest-wifi`, no other | **15 minutes** (`token_ttl` = `token_max_ttl`) |

`home-net-unifi-read` is `read` on `af/data/estate/unifi`. Nothing else: no metadata, no list, no
write, no other path, no `sys/`, not even a lookup of its own token. `home-net-unifi-guest-wifi`
(owner decision 2026-12-26) is `read` and `update` on `af/data/estate/unifi-guest-wifi`, the copy
of the guest Wi-Fi passphrase: it rewrites that one document and cannot create it or any other,
patch or list, or call the delete, destroy, undelete or metadata endpoints. What it does not stop:
each update adds a version and KV v2 keeps only `max_versions` of them (OpenBao's documented
default of 10, as nothing here sets it),
so updates push the oldest out; and `read` reaches every version still kept, so earlier guest
passphrases too, besides the current one the UniFi key reads from the controller anyway. Both
policies and the k8s-auth
role `home-net-unifi` are owned by `home-net-unifi-provision-job.yaml` (Flux, daily); nobody writes
them by hand. A policy change lands when that Job next runs (it re-runs once a day, when the
finished Job is reaped), so `check` fails until then. A change that must land at its merge bumps
the Job's name suffix (`-r2` for the guest policy): a Job of a new name runs as soon as Flux
applies it.

**The login, stdin only.** Each credential passes on a pipe or stays in memory, never on a command
line, in a file or in the transcript; print names and lengths, never a value:

```bash
python scripts/edge/unifi_key.py check            # after a merge or a change: names, lengths, HTTP statuses
just edge-gateway-plan                            # gateway.py logs in on its own (UNIFI_API_KEY still wins)
python scripts/edge/unifi_key.py run -- CMD ...   # any other tool: UNIFI_API_KEY in CMD's environment only
python scripts/edge/unifi_key.py put-guest-wifi --dry-run   # the guest document's field names, nothing written
<passphrase on stdin> | python scripts/edge/unifi_key.py put-guest-wifi   # or no pipe: a prompt that does not echo
```

**`put-guest-wifi`** keeps the guest passphrase's copy current after the passphrase changes on the
controller. It reads `af/estate/unifi-guest-wifi` and prints its version and field NAMES; it writes
the one field whose name holds `passphrase`, `password` or `psk` (another count refuses: name it
with `--field NAME`, which must already exist and picks only among passphrase-like fields, so the
secret never lands in a field such as `ssid`), writes every other field back as it read it, as a
**check-and-set on the version it read** (a writer in between makes OpenBao refuse it), then reads
the document back and compares: version one higher, the passphrase field the new value, every other
field unchanged. It prints booleans, never a value; the passphrase comes from stdin (one line, 8 to
63 printable ASCII characters) or a prompt, never from argv; a prompt that cannot turn echo off
is refused before it reads. The same value again writes nothing. A 404 on the read is told apart:
a document gone after a wipe the owner re-creates once; a soft-deleted current version the owner
restores with `bao kv undelete -mount=af -versions=N estate/unifi-guest-wifi`; a destroyed one the
owner writes again.

The same login by hand, on a host with the `bao` CLI (the name is not in the LAN DNS, so the
address is an IP and the TLS name is set; `jwt=-` reads the token from stdin):

```bash
export BAO_ADDR=https://192.168.0.41:30820 BAO_TLS_SERVER_NAME=openbao.lan.chifor.me \
  BAO_CACERT=ansible/roles/openbao_agent/files/ailab-root-ca.crt
BAO_TOKEN="$(kubectl --context admin@ai -n openbao-clients create token home-net-unifi \
    --duration=10m --audience=openbao-home-net-unifi \
  | bao write -field=token auth/kubernetes/login role=home-net-unifi jwt=-)" \
  bao kv get -mount=af -field=api_token estate/unifi | <consumer>
```

Apart from the login itself, `check` changes nothing in the vault. It expects: policies
`[home-net-unifi-guest-wifi, home-net-unifi-read]`, a batch token, not renewable, 900 s, identity
`home-net-unifi@openbao-clients`. If the login's token is not a batch token with those two policies
alone, the check stops there and nothing more is sent: such a token might be able to write more or
to mint children. The token that login minted is not revoked (that would be one more call) and
stays valid until its TTL ends: tell the owner. Then: `af/estate/unifi` readable with the fields
`[api_token]`, the key a string that is not empty once stripped, as `fetch()` takes it (its length
is shown); `af/estate/unifi-guest-wifi` readable (its field names shown, and the field
`put-guest-wifi` would write; its update is not tried, since that would change it; a 404, a read
the policy allowed since a refused one answers 403, is a document gone after a wipe, or one whose
current version is soft-deleted or destroyed, and each is reported as such); 403
for `estate/proxmox`, `estate/wifi`, the metadata of both, a list, a write to `estate/unifi`,
`sys/policy`, `sys/auth`, `sys/mounts`, the role, `lookup-self` and `token/create`. The write and
the token creation cannot change anything, even where a drifted policy allows them
(`test-home-net-unifi-provision.sh` shows both against a real server): the write is a
check-and-set at `cas=9007199254740991`, a version no document reaches, which OpenBao refuses
(400) whether the document exists or not; and a batch token may not create tokens (400,
`batch tokens cannot create more tokens`). Last, a refused login for a token minted without the
audience. Any other answer: stop using the login and tell the owner. A field other than
`api_token` under `estate/unifi` means the grant reads more than the key.

A CA file that is missing or does not load, a NodePort that does not answer with a verified
certificate, or a broken HTTP exchange is a failed login, never a weaker TLS check: `check`
reports it, and `gateway.py` goes on to the SOPS estate seeds (the offline fallback, `sops -d`).

**How to cut it off**, fastest first; each is a git change, merged by PR:
1. Remove the ServiceAccount from `openbao-clients.yaml`. Flux prunes it within the hour (or at a
   reconcile of the `openbao` Kustomization), and from then on no token minted for it passes
   TokenReview, the 10-minute ones already minted included. A login token already issued lives on
   until its 15 minutes are up: batch tokens cannot be revoked.
2. To retire the role and policies too, change the Job's script to delete the role, then both
   policies, and keep it for a run (the workbricks-c1 retirement shape). Deleting the Job's file
   alone undoes nothing in the vault.

The session still holds the cluster-admin kubeconfig, so the breakglass Secret stays within its
reach: what changed is the use, and the kube-apiserver audit log shows each `create token` and
each Secret read.

## Workstation cleanup ceremony (ADR 0021 Phase 5)

**Deliberately not automated.** Every step here deletes or revokes key material, and several depend
on a judgement no playbook can make. Run it **after** confirming the new paths are live in the vault
(`estate provision complete` in the Job log, and the pass-1/pass-2 matrix green).

**Escrow does not remove the original.** Every source file listed in the table above still exists on
the workstation after seeding, so it still needs a mode and still counts as a credential home.

### 1. Tighten what stays

```bash
chmod 700 ~/work/keys
chmod 600 ~/work/keys/* ~/work/keys.txt \
          ~/.kube/config ~/.kube/ailab.config \
          ~/.git-credentials ~/.gitea_tok ~/.cc_gitea_issue_token \
          ~/work/home/ProxmoxApiToken.md
chmod 600 ~/work/home/ailab/.env
find ~/work/home/ailab -name '*.tfvars' -exec chmod 600 {} +
```

All of the above were **0644** as of 2026-09-10.

### 2. Delete the redundant copies — each with its own precondition

| File | Precondition — do NOT skip | Then |
|---|---|---|
| `~/work/keys/kubeconfig.txt` | Confirm it is still byte-identical to `~/.kube/ailab.config` (`sha256sum` both). It is a **cluster-admin** credential. | Delete. Recovery is `talosctl kubeconfig`, not this file. |
| `~/work/keys/age.agekey` | Confirm a recoverable **offline** copy of the SOPS age key exists (removable media / password manager). `kubernetes/infra/_out/age.agekey` is on the *same disk* and gitignored — `.gitignore` is not access control, and a same-disk copy is not a backup. | Delete the `~/work/keys` copy only. |
| `~/work/keys/talos-backup-age.key` | **Orphaned — see the warning above.** First establish whether any retained snapshot was encrypted to `age1te3n4lf…`. Separately, verify an offline copy of the *live* key (`kubernetes/infra/_out/talos-backup-age.key`, public `age13ruz38k…`) exists. | Delete only once both are answered. |
| `~/.gitea_cred_tmp`, `~/.cutover_cookie`, `~/.cutover_sess_secret`, `~/.cutover_dump_name` | Grep the estate for each name; these look like 2026-08 cutover scratch. | Delete individually. |

### 3. Reconcile the two Gitea tokens

`~/.gitea_tok` and `~/.cc_gitea_issue_token` hold **different** values (sha256 `bdeea7df…` vs
`3b19e2e6…`). Different is not redundant. In Gitea, identify each token's owner and scopes, and
compare both against the shared `dev_worker_gitea_token`. Update every consumer **before** revoking
anything.

### 4. Rotate what the audit exposed

The reconciliation in ADR 0021 Step 0 had to read `~/work/keys.txt`, and its Google
(`GOCSPX-…`) and GitHub OAuth client secrets were printed to a terminal in the process. They were
already sitting at mode 0644 in plaintext, but treat both as **exposed and due for rotation** — in
the provider console, then in `estate-seeds.sops.yaml` in the same change (seed-wins: rotating one
without the other is reverted within a day).

### 5. Delete `SSO_PASSWORD` from `.env`

Confirm with a repo-wide grep that it still has zero consumers, then remove it rather than escrowing
it.

## Known gaps / follow-ups

- Consumers still read `.env`/tfvars/ansible-SOPS; migrating them (e.g. tofu reading the Proxmox
  token via the vault provider, scripts via a helper) is the second half of this work.
- The Proxmox api_token exists in five tfvars copies; collapsing those to one sourced location
  would shrink the rotation surface from six edits to two.
- The pve/cloud GPU cluster (cloud1–3, 192.168.0.20–.22) has no credential here — it is outside the
  estate's IaC entirely (no tofu root, no ansible group); onboarding it is its own task.
- `.env` `SSO_PASSWORD` has zero consumers in the repo and is not in `.env.example` — confirm and
  delete rather than escrow.
- `auth/userpass` on the vault carries a `root` user (observed 2026-08-31, origin undocumented —
  presumably a 2026-08-30 re-bootstrap artifact). Confirm it is intentional and document or remove
  it; an undocumented login path to the vault defeats the breakglass accounting.
