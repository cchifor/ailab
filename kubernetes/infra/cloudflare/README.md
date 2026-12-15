# Cloudflare (Zero Trust) — IaC module

Manages the **edge DNS records** (in `chifor.me` and the other zones of the edge registry), the **`specpulse.ai`
zone settings** (`specpulse-zone.tf`) and (optionally)
**Zero Trust Access** apps/policies/service-tokens
for the lab, via the `cloudflare/cloudflare` v5 provider. A sibling root module to `../` (Talos) and
`../ai-lxc/` (retired 2026-12-08, ADR 0044), with its own local, gitignored state.

## Ownership boundary (important)

The cloudflared tunnel is **locally-managed**: its ingress/route table lives in git at
`kubernetes/apps/apps/edge/cloudflared.yaml` (Flux-reconciled). A tunnel is *either* locally- *or*
remotely-managed — you can't mix them. So:

| Concern | Owner |
|---|---|
| Tunnel object + credentials | cloudflared CLI + SOPS/Flux |
| Tunnel **ingress/routes** | git + Flux (`cloudflared.yaml`) |
| DNS CNAMEs → `*.cfargotunnel.com` | **this module** (`dns.tf`) |
| Access apps / policies / IdP / service tokens | **this module** (`access.tf`, opt-in) |

This module **must not** create `cloudflare_zero_trust_tunnel_cloudflared` or its `_config` — `tunnel_id`
is a plain variable used only to build CNAME targets.

## Usage

```bash
export CLOUDFLARE_API_TOKEN="<scoped DNS+Access token>"   # provider reads this automatically
cp terraform.tfvars.example terraform.tfvars              # fill account_id + zone_id (gitignored)
terraform init
terraform plan      # adopt-existing records are imported (imports.tf); only status is created
terraform apply
```

Token scopes (least privilege): `Access: Apps and Policies` (Account, Edit), `Access: Service Tokens`
(Account, Edit), `Access: Organizations, Identity Providers, and Groups` (Account, Edit — required by the
Authelia IdP in `access.tf`), `DNS` (Edit). **No** Cloudflare Tunnel scope.

> **The DNS scope is not limited to `chifor.me`.** The token in use has DNS edit on **every zone of the
> account** (read 2026-12-14), `specpulse.ai` included. What limits the zones this module writes is
> `local.edge_zone_ids` in `dns.tf` (zone name -> zone id) and the plan's guards, not the token.

> The Organizations/IdPs/Groups scope is easy to omit: **read** on it is enough to `plan` the identity
> provider, so a token missing it produces a clean plan and then fails at `apply`.

> **`specpulse-zone.tf` needs these besides DNS**, every one of them. Without one the plan reads but the
> apply fails, so phase 4 applies and reads the zone back before anything is published
> (`docs/runbooks/specpulse-hosted.md`, phase 4, steps 2 and 3). The owner adds them on the token:
>
> - on `specpulse.ai`, `Bot Management` (`cloudflare_bot_management.specpulse`; the API's PUT accepts only
>   Bot Management Write, not Zone Settings);
> - on `specpulse.ai`, `Cache Rules` (`cloudflare_ruleset.specpulse_cache`, phase `http_request_cache_settings`);
> - on `specpulse.ai`, `Config Rules` (`cloudflare_ruleset.specpulse_config`, phase `http_config_settings`);
> - on `specpulse.ai`, `Zone WAF` (`cloudflare_ruleset.specpulse_ratelimit`, phase `http_ratelimit`).
>
> And one read: on `specpulse.ai`, `Zone Settings` `Read`. This module does not use it, but the runbook's
> `readback` does: it reads the security level (`/settings/security_level`), and phase 4's steps 3 and 5 compare it.
>
> The owner granted these four on 2026-12-14, with `Zone Settings` as well. Cloudflare's
> Cache Rules API page also lists, on the account, `Account Rulesets` and `Account Filter Lists` (read 2026-12-14).
> The token does not have them; phase 4's settings apply decides (`docs/runbooks/specpulse-hosted.md`, step 2). Name
> only what each zone needs: the token's reach into other zones' settings (chifor.me's answer too) is not relied on.
>
> The rule permissions are per phase: a token with Cache Rules and Zone WAF but not Config Rules applies
> two rulesets and fails on the third.

## specpulse.ai zone settings

`specpulse-zone.tf` (plans/2026-12-14-specpulse-hosted-signin.md, phase 4) sets what Cloudflare does to the hosted
SpecPulse traffic before cloudflared:
- **Bot Fight Mode and JavaScript detections are off**, zone-wide. The free plan cannot skip them per path. Their
  challenges and injected scripts break Google's redirect to the broker, Keycloak's form POST to `/auth/callback` and
  the pages' CSP.
- **The authentication paths** are all of `auth.specpulse.ai`, plus the app's `/auth/*`, `/login`, `/signup`,
  `/logout` and `/api/v1/commands/logout`. On them: no cache (a cache rule), and no challenge or content rewriting (a
  configuration rule that turns off Browser Integrity Check, Email Obfuscation, Automatic HTTPS Rewrites and Rocket
  Loader, with the lowest security level).
- **One rate limit, the free plan's.** `/auth/start` (both intents, sign-in and sign-up) allows 5 requests per 10 s
  per client IP and colo, then blocks for 10 s. The match is on the path only, because the free plan has no method or
  host predicate. The path exists on the app host alone.

Each ruleset is its zone's entrypoint for its phase, and declares one rule. If the zone already has an entrypoint in
that phase, do **not** import it to make the plan pass: adopting it would make the apply delete its other rules. Stop
for a reviewed migration first (its rules carried into the configuration, or removed on purpose by the owner). Phase
4, step 2 lists the zone's rulesets before the first apply; on 2026-12-14 the zone had four, all Cloudflare's own
(kind `managed`), and no zone entrypoint. The records also refuse to plan while the zone has an entrypoint the module
does not declare (`local.specpulse_zone_live`). Verify each rule
while both hosts are still `publish: false`, then again from outside after publication
(`docs/runbooks/specpulse-hosted.md`, phase 4).

**After the flip, the zone's settings gate every plan of this module.** Once `dns-records.json` has a record in
`specpulse.ai`, each plan reads the zone's settings from Cloudflare and checks them, by name
(`local.specpulse_live_checks`). Any drift there blocks plans that have nothing to do with it: a dashboard edit, a
changed or extra rule, a new entrypoint, Bot Fight Mode back on. Every untargeted plan then fails, `chifor.me`'s
records included, with `<record> is in zone specpulse.ai, whose settings are not live, failing: <check names>`. A
plan targeted at a `chifor.me` record still passes under drift, but it reads the zone too: each record's guard
refers to the check, so `-target` takes the zone's reads along. A read that fails fails it as well, with the
provider's error on `data.cloudflare_bot_management.specpulse_live` or a `cloudflare_ruleset(s)` read. Then fix
the read, not the plan: the token lost a read permission (restore the zone's `Bot Management`, `Cache Rules`,
`Config Rules` and `Zone WAF` permissions, `providers.tf`), or the API failed (plan again once it answers). With no
`specpulse.ai` record in `dns-records.json` (before the flip, and after its rollback), no plan reads the zone. To
see what failed, read the names in the error, then take the runbook's `readback` and compare it with phase 4, step
3's values. A plan that passes shows the checks and the live rules as the output `specpulse_zone_live`. To clear
the drift, run phase 4, step 2's targeted, saved settings plan again: its `tofu show` holds only the settings that
drifted. Apply it, then read back as in step 3. An entrypoint the module does not declare is not cleared that way: it is a STOP, for a reviewed
migration (above).

## DNS

`dns.tf` manages one record per host of the edge registry (ADR 0040): it creates exactly the records in
`kubernetes/edge/dns-records.json`, which `just edge-render` generates from `kubernetes/edge/hostnames.yaml`
after validating it. Add, remove or switch a host in the registry, never here; the plan refuses a stale or
hand-edited file. The output `edge_records` lists them.

Zones: a record lives in its host's `zone` (default `chifor.me`) and is named by the host's resolved name
(the record's `fqdn`); `local.edge_zone_ids` maps each zone to its Cloudflare zone id (`specpulse.ai` =
`d1529cf706dc047f91da5c71abe722f6`, not a secret). A host with `publish: false` has no record: the plan
refuses one, also in a `-target` plan. Direct-mode records point at `local.direct_target` (`chifor.me`,
the name the gateway's DDNS keeps on the WAN address) whatever the host's zone.

Some records serve no edge host, so they are declared outside the registry, each with its reason in its file:
`registry-dns.tf` (`registry.chifor.me`, the Zot LXC), `relay-probe-dns.tf` (`relay-private-probe.chifor.me`,
Relay's DNS-rebinding probe) and `specpulse-site-verification.tf`. That last one is the `specpulse.ai` apex TXT
record that Google Search Console verifies the domain property with. The owner made it in the dashboard
(2026-12-15), and `specpulse-site-verification-import.tf` adopted it. **Removing or changing it un-verifies the
property.**

Before P4 (2026-10-27) the resource was `cloudflare_dns_record.tunnel`, fed by `var.tunnel_hostnames`;
`moved.tf` carries the state across, forward only. Records first created outside Terraform were adopted by
import blocks, each deleted once adopted (the last, `relay-import.tf`, after P4's apply on 2026-10-27). The
site-verification TXT's import block is the exception, and it stays (`specpulse-site-verification-import.tf`):
once the record is in state the block is a no-op, and a state rebuilt from scratch adopts the live record again
instead of planning a second one. Read
`docs/runbooks/edge-ingress.md`, "DNS records and their state", before running an older checkout, a
targeted apply or a rollback against this state.

## Access (opt-in)

`access.tf.example` holds ready-to-activate Access scaffolding. Per the per-host policy, only
`status` (interactive Allow) and `api` (Service Token, non-interactive) are sensible candidates;
`sso` must never be gated, and `home`/`chat`/`grafana` stay with Authelia. See
`docs/runbooks/cloudflare-access-apps.md`.
