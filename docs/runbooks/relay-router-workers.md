# Relay router credential workers

The opt-in `relay_router_renderer` role stages the independent renderer and a dedicated
OpenBao AppRole agent. It is not part of `site.yml` or `dev-workers.yml`; no host enables it
by default. It neither enrolls a Relay connector nor grants a router key. The hub and holder
must still validate the exact credential generation before a routed session opens.

This role depends on Relay's renderer through [PR #44](https://git.chifor.me/cchifor/relay/pulls/44),
including private CA support. Native harnesses, worker rollout and estate OpenBao trust remain
release gates. The existing holder still admits only protocol fixtures. Do not enable a real
Codex/Claude profile on the basis of this provisioning test.

## Inputs and scope

Set the following in reviewed per-host inventory or a separate staging vars file:

```yaml
relay_router_enabled: true
relay_router_manage_services: false # stage first; use only while these managed units are stopped
relay_router_user: c4
relay_router_tenant_id: TENANT_UUID
relay_router_host_id: EXISTING_APPROVED_CONNECTOR_UUID
relay_router_connector_state_file: /home/c4/.local/state/relay/INSTANCE/connector.json
# Controller-local artifacts from the reviewed release receipt. No global installs.
relay_router_renderer_source: /workspace/releases/RELEASE/relay-credential-renderer
relay_router_renderer_sha256: RENDERER_SHA256
relay_router_bao_source: /workspace/releases/RELEASE/bao
relay_router_bao_sha256: BAO_BINARY_SHA256
relay_router_bindings:
  - tenantId: TENANT_UUID
    hostId: EXISTING_APPROVED_CONNECTOR_UUID
    executionIdentity: c4
    connectionId: CONNECTION_UUID
    bindingId: BINDING_UUID
    origin: https://router.chifor.me # the connection's origin; llm-router.chifor.me does not resolve
    credentialFile: /home/c4/.local/state/relay/router-managed/BINDING_UUID/credential.json
    protocol: codex-responses
    selection: {kind: model, model: QUALIFIED_REAL_MODEL}
```

Use actual reviewed IDs and catalog model names. The complete `router` policy must match the
administrator-approved hub/holder profile, including the credential filename. The role rejects
cross-host/tenant/user policies, duplicate bindings, native route aliases and arbitrary file
destinations. Up to 32 bindings share one host-scoped reader identity; each gets its own renderer.
The role requires an already approved private connector state file, checks its owner and origin,
and never changes it or copies its token into a configuration file. Connector/holder/Node/bridge
artifact packaging is a separate milestone; these two binaries alone cannot start agent sessions.

Both executable sources are regular controller files and must match the supplied SHA-256 before
worker changes. Installed files are verified again under content-addressed directories in
`/opt/relay/router-worker`. The worker does not compile code or download mutable releases. Obtain
the renderer from a verified Relay release. For OpenBao, extract `bao` from the reviewed 2.5.5
upstream archive (archive SHA `2c5577707e97fc95c2086950f39880ead5e45b356c94388e5cb606f5a5c2b697`);
the Linux x86-64 binary used in qualification has SHA
`4e7e04cc5d13043b9d67850d875242a42fae5c5f01aaff226a6ebba77ccc27bb`.
Do not replace a missing release receipt with an arbitrary hash of an unknown download.

The default estate CA comes from the existing reviewed `openbao_agent/files/ailab-root-ca.crt`.
The role copies it as a 0600 file owned by the execution user; renderer trust is scoped to that
bundle. OpenBao's LAN name must already resolve through the worker's existing managed DNS/hosts
configuration. No global trust store, legacy `openbao-agent.service`, `cred` sink, host login or
last-good router-key cache is modified or used as a fallback.

## Provision the independent reader identity

The OpenBao operator must review/apply `reader-policy.hcl.j2` with the intended mount, prefix,
tenant and host. It permits only `read` under the exact KV v2 data prefix:

```hcl
path "secret/data/relay/router/TENANT_UUID/HOST_UUID/*" {
  capabilities = ["read"]
}
```

The estate's connection (`docs/runbooks/relay-router-connection.md`, connection
`babbf5ca-38ab-42b2-b7c7-f7d50a7d99e8`) escrows under mount `af` and prefix `relay-router/escrow`.
The role defaults (`secret`, `relay/router`) do not match it, and this estate has no `secret` mount:
a host binding on that connection sets `relay_router_bao_mount: af` and
`relay_router_bao_prefix: relay-router/escrow`, so its reader policy is
`af/data/relay-router/escrow/TENANT_UUID/HOST_UUID/*`.

Create one dedicated AppRole per tenant/host/execution identity with only this policy plus the
normal default self-token lifecycle policy. Use a renewable periodic token, bounded SecretID
lifetime and a documented rotation schedule. The automated fixture exercises a 10-second period;
production periods/lifetimes must follow the estate operator's reviewed availability policy.
The role uses the existing `auth/approle` mount. Never supply Relay's escrow writer, the router
management identity or the legacy host-wide reader AppRole. Bootstrap access remains outside the
model-facing tool interface. Scope/capabilities must be checked using the resulting reader token,
including negative reads across tenant/host, KV list/write/delete/destroy denials.

**This estate's reader for dev-worker-1 is being retired (2026-12-20)** with the Pi inference canary holder it
served ([relay-pi-canary-holder.md](relay-pi-canary-holder.md)). It is policy and AppRole role
`relay-router-reader-dev-worker-1`, read on
`af/data/relay-router/escrow/00000000-0000-4000-8000-000000000001/b3b1be1a-275c-4a2e-b515-428b39c43171/*` only, with
a 72h periodic service token (policy plus `default`) and SecretIDs bounded to 720h. Done in git: both are removed
from `kubernetes/apps/infrastructure/security/openbao/relay-router-provision-job.yaml`, and
`relay_router_credentials.dev-worker-1` from the SOPS file, so no later Job run re-creates them. Pending, by hand
after that change is applied (the holder retirement procedure, Phase 5 step 6): disabling and stopping
dev-worker-1's `relay-router-auth.service` (`systemctl --user disable --now`) and deleting its identity files, then
the OpenBao deletions in the order of the Retire item below. The holder retirement's records state the verified
result. A new reader starts from #1988 (commits 32095bba7 and cfd71f8b3), not from the Job as it is now: restore the
approle-mount precondition (present and of type approle, checked before any write), the reader's drift guard, policy
write and read-back, and the AppRole section, with that PR's unit and real-bao tests. Replace
`test_retired_dev_worker_1_reader_is_not_provisioned` (it forbids any reader or AppRole in the Job) in the same
change. The operator issues a SecretID after the Job has run:

- `role_id` from `auth/approle/role/<role>/role-id`, and the SecretID from
  `bao write -f -field=secret_id auth/approle/role/<role>/secret-id`. Both are piped
  straight into the SOPS file below, never into argv, a log or the transcript.
- Verify with a token from that login, using `bao token capabilities`, never by reading a value: its own host
  path is `read`; another host, another tenant, metadata, list and destroy are `deny`. Then revoke that
  verification token.
- Write the SecretID's expiry (issue time + 720h) into the canary's release record, and issue a replacement
  before it. A reboot or an auth-service restart after the expiry cannot log in again.
- Retire, in this order: (1) remove the policy and role from the Job and the pair from SOPS, merge, and confirm
  that Flux applied the ConfigMap and that no Job pod still runs the old script; (2) disable and stop the worker's
  `relay-router-auth.service` (`systemctl --user disable --now`, so a reboot cannot start it again), check that it
  is inactive, and delete its identity files and token sink; (3) in OpenBao, destroy every SecretID of the role,
  revoke every token whose `meta.role_name` is the role (by accessor), then delete the role and the policy;
  (4) verify all three are gone. Removing them from the Job alone deletes nothing, and deleting them in OpenBao
  first lets the next Job run re-create them.

Store the resulting identity in a separate SOPS file selected by `relay_router_secrets_file`:

```yaml
relay_router_credentials:
  dev-worker-N:
    role_id: DEDICATED_ROLE_ID
    secret_id: DEDICATED_SECRET_ID
```

The role writes owner-only identity files and redacts Ansible output/diffs. Do not pass secrets
in `-e` command-line arguments. The agent runs in the execution user's trust domain and renews a
0600 token in `/run/user/UID/relay-router-auth/token`, under a systemd-created 0700 directory.
R1–R3 retain the documented same-UID, passwordless-sudo trust boundary; this is not a sandbox
against another malicious process with that UID.

## Staging, activation and rollback

Use `ansible/relay-router-workers.yml --limit <reviewed-host>` with the SOPS and inventory inputs.
Stage with `relay_router_manage_services: false` on a host where the managed services are stopped;
the role first reads the user manager and refuses to write if any `relay-router-*.service`
is not inactive/dead, has a pending job, or service state cannot be read. It never changes
service state in staging mode. Stop services separately before staging. Rerunning unchanged staging is
idempotent. Inspect the reference-only configuration and host-scoped policy, verify unit syntax,
verify real AppRole scope/TLS and then enable service management in a reviewed inventory change.
The role verifies that user linger is already enabled; it never changes linger automatically.

The unit pair is `relay-router-auth.service` and one
`relay-router-render-BINDING_UUID.service` per binding. Renderers *want* the auth service but do
not require its health: absent/retired-file cleanup must still run during an OpenBao outage.
Each renderer may write only its binding directory. Auth can write only its runtime sink.
User-manager filesystem sandboxing requires working unprivileged user namespaces, including
the worker's AppArmor policy; offline syntax checks do not establish that runtime capability.

After activation, verify the exact-version render receipt, independent holder installation
receipt and first default-communication tools check. Exercise rotation, lost receipt retry,
remote revocation and cleanup. Do not equate an active systemd unit or a rendered file with a
ready holder binding. No services or real worker credentials were changed in this milestone.

When replacing artifacts/configuration, keep reconciliation running and disable new launches
until the change passes qualification. A managed apply restarts authentication only for its binary, identity, configuration, unit
or CA changes. Binding configuration/unit changes restart only that renderer; a shared renderer
binary or CA change restarts all renderers. The independent auth sink survives binding-only
updates; holders and unrelated worker credentials are untouched. Roll back by repinning
the previously verified artifact hashes/configuration and applying the role. Never restore an
old token file or force an old credential reference. Keep the previous artifact directory until
rollback validation is complete; remove obsolete directories afterward rather than archiving them.

The sorted union of previous and requested binding IDs is recorded before any per-binding
files or directories are created, so an interrupted install remains tracked for cleanup.
Inventory removal fails closed if a previously managed binding disappears. Revoke/drain it in
Relay, confirm the durable cleanup receipt and absence of its local credential, stop and disable
that binding's unit, remove its unit/configuration, reload the user manager, and remove only its
UUID from the private `bindings.json` ownership manifest. Then remove the inventory entry. Keep
the auth service while any binding remains. Full decommission also revokes its dedicated
AppRole/SecretIDs, stops auth and removes the now-unused identity files. Do not remove the
connector's identity or unrelated login material.

## Validation

`scripts/tests/integration/test_relay_router_workers.py` runs the real Ansible role against disposable local
paths. It checks disabled mode, wrong SHA rejection before installation, private ownership,
secret-free output/diffs, a zero-change rerun, offline systemd parsing, matching configuration,
invalid/cross-identity policies, shared/unapproved connector identities, interrupted-install
ownership, fail-closed staging and selective managed restarts. Service-manager commands use
strict local fixtures; no real service is changed. External integration scripts live under
`scripts/tests/integration/` and are invoked explicitly; the generic script unit suite does not
import them or silently skip missing Ansible/OpenBao dependencies.
`.gitea/workflows/relay-router-workers.yaml` runs that test without credentials, sudo or services.

`scripts/tests/integration/test_relay_router_openbao.py` runs real OpenBao 2.5.5 in TLS dev mode with ephemeral
AppRole credentials and the rendered policy/configuration. It verifies periodic renewal past
the initial TTL, cross-tenant/host and write/list/destroy denials, exact-version rendering even
with a newer KV version, rejection of deleted versions and cleanup without auth/CA availability.
Only the agent sink path is moved from systemd's runtime directory into the disposable fixture.

Run that integration with `BAO_BIN=/absolute/bao`, `RELAY_RENDERER_BIN=/absolute/relay-credential-renderer`
and `TMPDIR` under `/workspace`. It requires Jinja2 and never reads operator tokens, contacts the
estate endpoint or persists a dev root token in the user's token helper. All fixture processes
are terminated and files removed on success/failure. Its cross-repository renderer artifact is
not yet available in AILab CI; a release-pinned combined gate remains part of packaging work.

These checks qualify isolated configuration and protocol behavior, not live worker boot/restart,
AppArmor, deployment trust, operator-provisioned policies, native model traffic or fleet rollout.
