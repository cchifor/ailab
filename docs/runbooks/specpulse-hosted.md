# specpulse-hosted — hosted SpecPulse (Keycloak + its own CNPG cluster)

Plan: `plans/2026-12-14-specpulse-hosted-signin.md`. Manifests: `kubernetes/apps/specpulse-hosted/` (Flux
Kustomization `specpulse-hosted-identity`). Namespace `specpulse-hosted`, CNPG cluster `sp-identity-pg` (2 instances,
10 Gi data+WAL on `qnap-iscsi`, `max_slot_wal_keep_size: 1GB`). Context: `kubectl --context admin@ai -n specpulse-hosted`.

## Layers and rollout order

Flux Kustomizations, each `dependsOn` the previous with `wait: true`: `specpulse-hosted-identity` (namespace, policies,
CNPG, Keycloak) -> `specpulse-hosted-install` (the generated keys, Job `install-rN`; Flux waits for the Job to
complete) -> `specpulse-hosted-app` (Google Secret, PVCs, Service, Deployment `specpulse-hosted` with `web` and
`provision`). The only ingress is the edge proxy (phase 3, below): it reaches the app pod on 8000, and Keycloak's 8080
is admitted to the edge proxy, the install Job and the app pod. Beside that chain, three layers come after the identity
layer, and nothing waits for any of them: `specpulse-hosted-identity-dump` (the nightly dump, its volume and the restore
drill), `specpulse-hosted-registry-copy` (the nightly encrypted copy of the registry: "Nightly copy of the registry")
and `specpulse-hosted-data` (the PostgreSQL server for the workspace's data, and its dump: "PostgreSQL server for the
workspace data").
The retirement commit (below) is merged by hand AFTER the Job has succeeded AND the pre-retirement checks pass.

Secrets (never printed, never regenerated; names only): `specpulse-hosted-install` (`install`, identity layer),
`specpulse-hosted-keys` (`policy`, `clients`, `root`, `provision`, install layer), `specpulse-hosted-workspace`
(`workspace-a`, install layer, which is no credential: the id of the workspace that moves to PostgreSQL),
`specpulse-hosted-google` (`google_id`, `google_secret`, app layer). All four are prune-disabled. Replacing `root` breaks encrypted data and
sessions; replacing `clients` changes derived client secrets and realm ownership markers: rotation is its own reviewed
runbook.

`specpulse-hosted-metrics-mcp` (`keyring.json`, app layer, prune-disabled; 2026-12-23) is the Metrics MCP keyring,
projected into the `web` container only, at `/run/secrets/keyring.json` (`SPECPULSE_MCP_KEYS_FILE`). It is this deployment's own: never a copy of the standalone's
`specpulse-metrics-mcp`. It was generated in a throwaway in-memory pod and encrypted there, so no plaintext copy exists
outside the cluster. It is NOT in the backup records (`scripts/specpulse_backup` records the three with keys above
only), as SpecPulse `docs/mcp.md` requires ("keep the MCP root keys separate from database
backups"). Its `overrides` is empty. Its one epoch was created at 20:43Z, after that evening's clone refresh had
installed the copied workspace (#2639 run). That refresh copied no MCP keys, step-up attempts, audit rows or
publications from the source, only the workspace's own disabled `mcp_config` row, so no credential predates the
keyring.
- **`/mcp` is on the Internet.** `specpulse.ai` is published through the tunnel (`kubernetes/edge/hostnames.yaml`), so
  the endpoint is public and key-protected. The owner chose that on 2026-12-23. Each workspace still starts disabled,
  and only its admin turns MCP on and issues keys. Hosted issuance needs a recent broker sign-in.
- **After any restore or copy into a workspace**, set a fresh `overrides` entry keyed by that workspace's customer ID
  (a new random epoch, 1-32 letters, digits, `_` or `-`; never reuse one) BEFORE MCP traffic is allowed, and never
  bring back an old keyring. A key whose stored epoch is not the current one no longer verifies. The disaster-recovery
  procedure has this as its own step (step 8, "Disaster recovery"). The SOPS edit bumps `ailab.io/config-revision`, as
  below.
- **A clone refresh refuses an MCP-enabled workspace.** `scripts/specpulse-clone/clone.py` stops when the workspace's
  `mcp_config` is not one row with `enabled` 0 or `mcp_keys` has any row (`TARGET_EMPTY`). So once an admin turns MCP on
  or issues a key, the next refresh needs a reviewed tooling change first, with the `overrides` step above. Its comment
  "The hosted app mounts no keyring either" is outdated since #2645; that change corrects it. The file's digest is
  pinned in `run.sh`, so it was not edited here.
- **Emergency stop:** set `SPECPULSE_MCP_DISABLED` to `"1"`. The env change alters the pod template, so Flux rolls the
  pod. Set it back to `"0"` to recover.

**A policy or Google credential change needs a restart that a mounted-Secret update does not do** (the processes read
the files once at start). So the Deployment's pod template carries `ailab.io/config-revision` (a plain counter,
`app/deployment.yaml`): **bump it in the SAME commit** as any edit to `specpulse-hosted-keys` (policy),
`specpulse-hosted-google` or `specpulse-hosted-metrics-mcp`. Flux then rolls `web` and `provision` together even if nobody restarts anything by hand. A
manual `rollout restart` is only a stopgap: Flux reverts it to the template (one rollout becomes two).
`scripts/tests/test_specpulse_hosted_phase2.py` checks that the annotation exists; it cannot see that you bumped it.

## Phase 2 rollout checklist (run live, in this order)

All commands use `kubectl --context admin@ai -n specpulse-hosted` (written `K` below). Record the results in the PR.

1. **Fresh start, both containers at once** (first start on empty `control`: concurrent registry initialisation, WAL
   locks): `K get pods -w` until the app pod is 2/2 Ready; then
   `K get pod -l app.kubernetes.io/name=specpulse-hosted -o jsonpath='{range .items[*].status.containerStatuses[*]}{.name}={.restartCount}{"\n"}{end}'`
   shows `web=0` and `provision=0`; `K logs deploy/specpulse-hosted -c provision` and `-c web` contain no
   `Hosted service unavailable`. `K get job` shows the installer `Complete`.
2. **Forged forwarded headers from the app pod change nothing (plan D4).** The provision container has python and is
   admitted to `identity:8080`:

   ```sh
   K exec -i deploy/specpulse-hosted -c provision -- python - <<'PY'
   import json, urllib.request as u
   H = {"X-Forwarded-Host": "evil.example", "X-Forwarded-Proto": "http", "X-Forwarded-Port": "1",
        "X-Forwarded-For": "203.0.113.9", "Forwarded": "host=evil.example;proto=http"}
   for realm in ("master", "sp-login"):
       d = json.load(u.urlopen(u.Request(f"http://identity:8080/realms/{realm}/.well-known/openid-configuration", headers=H), timeout=10))
       print(realm, d["issuer"], d["authorization_endpoint"])
   PY
   ```

   Both lines show `https://auth.specpulse.ai/...` and nothing containing `evil.example`; the same output without the
   headers. (`sp-login` exists once the worker has started.) The redirect URIs are unchanged: pre-retirement check 2.
3. **Pre-retirement checks** (below), then merge the retirement commit, then the same checks again after Keycloak restarts.
4. **One controlled reschedule, data persists.** Write a unique, non-secret sentinel into both volumes first (the web
   container runs as uid 10001 and mounts both; the stack never lists `/control` or `/data` itself: the registry is
   the one file `/control/identity.db`, and workspaces are reached only by their validated `sp-<32 hex>` name under
   `/data/workspaces`, so a stray dotfile at either root is inert):

   ```sh
   ID=$(python -c "import uuid;print(uuid.uuid4())")
   K exec deploy/specpulse-hosted -c web -- sh -c "echo $ID > /control/.ailab-sentinel && echo $ID > /data/.ailab-sentinel"
   ```

   Then record
   `K exec deploy/specpulse-hosted -c provision -- python -c "import sqlite3;db=sqlite3.connect('file:/control/identity.db?mode=ro',uri=True);print(db.execute('select count(*) from customers').fetchone(), db.execute('select stage,count(*) from members group by stage').fetchall())"`;
   `K delete pod -l app.kubernetes.io/name=specpulse-hosted`; wait for 2/2 Ready (the RWO volumes reattach, Recreate);
   the same query prints the same result; restart counts are 0 again; `K get pvc` shows both `Bound`; both sentinels
   survived and match, then delete them:

   ```sh
   K exec deploy/specpulse-hosted -c web -- sh -c "cat /control/.ailab-sentinel /data/.ailab-sentinel"   # two lines, both $ID
   K exec deploy/specpulse-hosted -c web -- rm -f /control/.ailab-sentinel /data/.ailab-sentinel
   ```
5. **Owner-only modes after the remount.** Two parts. First the mount roots, which are the filesystem's and the
   fsGroup's, not the app's:

   ```sh
   K exec deploy/specpulse-hosted -c web -- stat -c '%a %u:%g %n' /data /control
   ```

   Expected: owner `0:10001`, the setgid bit set, group `rwx`, and "other" NOT writable (at most `r-x`), for both
   roots. The kubelet's `fsGroup` handling ORs `0660`, `0110` and setgid into the mode the filesystem was created
   with, so the exact value depends on the storage driver: on `qnap-iscsi` (ext4 root 0755) it is `2775 0:10001` for
   both roots (observed at the first rollout, 2026-12-14). A `2777` root, or any other owner or group, is a STOP.
   The mount roots are seen only by this pod's containers, all uid 10001; what must be owner-only is everything
   inside, which the audit below checks.
   `lost+found` on the volume, if present, is root-owned and ignored. Then everything the app created, audited by a
   command that prints ONLY violations, so empty output is the pass:

   ```sh
   K exec deploy/specpulse-hosted -c web -- find /data /control -mindepth 1 \
     \( -path /data/lost+found -o -path /control/lost+found \) -prune -o \
     \( \( -type d ! -perm 2700 ! -perm 0700 \) -o \( -type f ! -perm 0600 \) -o \( ! -type d ! -type f \) \
        -o ! -uid 10001 -o ! -gid 10001 \) -printf '%m %u:%g %y %p\n'
   ```

   Pass condition: every app-owned directory (`/data/home`, `/data/workspaces`, each workspace directory) is `2700` or
   `0700` and owned `10001:10001` (the setgid bit is inherited from the root and expected); every app-owned file
   (`identity.db`, `app.db`, `seats.toml`, the `api-key` file, credential files) is `0600` and owned `10001:10001`;
   anything else printed is a STOP. The closed policy admits no customer, so no `/data/workspaces/<realm>` exists yet:
   repeat both parts on the first real workspace of the phase 3 test before accepting it.

## Pre-retirement checks (before the retirement commit, and again after it)

Job success and pod readiness do not prove the bootstrap client is gone: the installer accepts a 401 for `sp-install`
and then checks the worker's grant. Verify each independently. None of these prints a credential.

1. **`sp-install` is absent (primary proof, no secret involved).** A read-only count on the CNPG primary over its local
   socket. Read the primary first, and look at the schema before trusting the query (Keycloak 26 creates lower-case
   `client(client_id, realm_id)` and `realm(id, name)` through Liquibase):

   ```sh
   P=$(K get cluster sp-identity-pg -o jsonpath='{.status.currentPrimary}')
   K exec $P -c postgres -- psql -U postgres -d identity -c '\d client' | grep -E 'client_id|realm_id'
   K exec $P -c postgres -- psql -U postgres -d identity -Atc "select count(*) from client c join realm r on r.id = c.realm_id where r.name = 'master' and c.client_id = 'sp-install';"
   K exec $P -c postgres -- psql -U postgres -d identity -Atc "select count(*) from client c join realm r on r.id = c.realm_id where r.name = 'master' and c.client_id = 'sp-provision';"
   ```

   Expected `0` for `sp-install` and `1` for `sp-provision`. Anything else: STOP, do not retire.
   Secondary check, **token rejection** (it also proves the credential no longer works): a one-off pod labelled as the
   installer (so it gets exactly the installer's policy: DNS and `identity:8080`) presents the install credential and
   prints only the HTTP status:

   ```sh
   IMG=$(K get deploy specpulse-hosted -o jsonpath='{.spec.template.spec.containers[?(@.name=="web")].image}')
   cat <<'YAML' | sed "s|IMAGE_FROM_LIVE|$IMG|" | K apply -f -
   apiVersion: v1
   kind: Pod
   metadata: {name: install-check, labels: {app.kubernetes.io/name: specpulse-install}}
   spec:
     restartPolicy: Never
     automountServiceAccountToken: false
     securityContext: {runAsNonRoot: true, runAsUser: 10001, runAsGroup: 10001, fsGroup: 10001, seccompProfile: {type: RuntimeDefault}}
     containers:
       - name: check
         image: IMAGE_FROM_LIVE
         command: ["python", "-c"]
         args:
           - |
             import urllib.request as u, urllib.parse as p, urllib.error as e
             s = open("/run/secrets/install").read().strip()
             d = p.urlencode({"grant_type": "client_credentials", "client_id": "sp-install", "client_secret": s}).encode()
             try:
                 print("status", u.urlopen("http://identity:8080/realms/master/protocol/openid-connect/token", d, timeout=10).status)
             except e.HTTPError as x:
                 print("status", x.code)
         securityContext: {allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}, readOnlyRootFilesystem: true, runAsNonRoot: true, runAsUser: 10001, runAsGroup: 10001, seccompProfile: {type: RuntimeDefault}}
         volumeMounts: [{name: s, mountPath: /run/secrets, readOnly: true}]
     volumes:
       - name: s
         projected: {defaultMode: 288, sources: [{secret: {name: specpulse-hosted-install, items: [{key: install, path: install}]}}]}
   YAML
   K wait --for=jsonpath='{.status.phase}'=Succeeded pod/install-check --timeout=120s; K logs install-check; K delete pod install-check
   ```

   Expected `status 401` (a `200` means `sp-install` still exists: STOP, do not retire). A 401 alone is not proof of
   absence (a client with another secret also answers 401): the SQL count above is.
2. **`sp-provision` exists and holds `create-realm`; `sp-login` has the broker, the app client and the exact callback:**

   ```sh
   K exec -i deploy/specpulse-hosted -c provision -- python - <<'PY'
   import base64, json, urllib.parse as p, urllib.request as u
   B = "http://identity:8080"
   s = open("/run/secrets/provision").read().strip()
   d = p.urlencode({"grant_type": "client_credentials", "client_id": "sp-provision", "client_secret": s}).encode()
   tok = json.load(u.urlopen(B + "/realms/master/protocol/openid-connect/token", d, timeout=10))["access_token"]
   claims = json.loads(base64.urlsafe_b64decode(tok.split(".")[1] + "=="))
   print("create-realm:", "create-realm" in claims.get("realm_access", {}).get("roles", []))
   def get(path):
       return json.load(u.urlopen(u.Request(B + "/admin/realms" + path, headers={"Authorization": "Bearer " + tok}), timeout=10))
   idp = get("/sp-login/identity-provider/instances/google")
   print("broker google enabled:", idp["enabled"], "clientId length:", len(idp["config"]["clientId"]))
   for c in get("/sp-login/clients"):
       if not c["clientId"].startswith(("account", "admin-cli", "broker", "realm-management", "security-admin-console")):
           print("client", c["clientId"], c["redirectUris"], c["redirectUris"] == ["https://specpulse.ai/auth/callback"])
   PY
   ```

   Expected: `create-realm: True`, the broker enabled with a clientId length of 72, and exactly one app client whose
   redirect list is `['https://specpulse.ai/auth/callback']` (`True`). Also confirm in the Google console that the one
   redirect URI is `https://auth.specpulse.ai/realms/sp-login/broker/google/endpoint`.
3. Merge the retirement commit; Keycloak restarts; repeat 1 and 2. `sp-install` must still answer `401` (it is not
   recreated), and `create-realm` and the `sp-login` output are unchanged.

## Phase 3: the edge for the LAN and cluster tiers (live verification, in this order)

Phase 3 serves `specpulse.ai` (to the app, 8000) and `auth.specpulse.ai` (to Keycloak, 8080) on the edge VIP
192.168.2.51. Only the LAN tier and the cluster tier reach them. Both hosts are `publish: false`, which means:
- no Cloudflare record;
- no tunnel route (the tunnel listener answers 404);
- the WAN gets 403 on the direct listener.

The routes are in `kubernetes/edge/hostnames.yaml` (`specpulse-ai`, `specpulse-ai-auth`):
- `specpulse.ai/healthz` gets 404 at the edge.
- `auth.specpulse.ai` forwards only the anchored sign-in allowlist in `sp-login` and `sp-<32 hex>`. Master, the admin
  and account consoles, and everything else get 404.

`K` is `kubectl --context admin@ai -n specpulse-hosted`. Record every result in the PR.

1. **Before the merge.** Run each plan from the operator's initialized main checkout (its `_out/`, state and
   gitignored tfvars exist only there), and record each output in the PR.
   - `just edge-dns-plan` shows no resource change: no `specpulse.ai` record, the chifor.me records at their old
     addresses.
   - The Talos machine configs are unchanged (`cluster_hosts` is not touched):
     - `tofu -chdir=kubernetes/infra plan` covers the three control planes;
     - `just agent-nodes-plan` covers the workers, and it loads `relay-workers.auto.tfvars`.

     Neither plan may change a machine configuration. `just plan` is not this check: it runs in `tofu/` (the Proxmox
     pool and storage).
   - The zone is delegated and active. `dig +short NS specpulse.ai @1.1.1.1` must list exactly the two Cloudflare name
     servers that the dashboard shows for the zone, and the dashboard must show the zone `Active`. If it does not, the
     DNS-01 challenge cannot be seen and the first issuance never completes.
   - There are two tokens, and they are not the same one:
     - The **issuer token** (`cert-manager/cloudflare-api-token`, the DNS-01 solver's) must have DNS edit on
       `specpulse.ai`. If it has not, the first issuance never completes and the two names stay unserved. Check its
       permissions in the dashboard; never print it.
     - The **module token** is the operator's, used by `just edge-dns-plan`. This phase writes nothing in
       `specpulse.ai`, so it needs nothing new (`kubernetes/infra/cloudflare/README.md`).

     Nothing else waits on the certificate: `edge-proxy` does not depend on `edge-certificates`, and its pods start
     without the Secret.
2. **Certificate.** After the merge, Flux applies `edge-certificates` and `edge-proxy` independently. Run
   `kubectl --context admin@ai -n edge rollout status ds/edge-proxy`, and check `*.chifor.me` at once:
   `just edge-smoke` passes for every chifor.me host. Then wait until `kubectl --context admin@ai -n edge get
   certificate specpulse-ai` shows `READY True`. Within about 6 minutes of that, the log of every pod's reloader shows
   `staged specpulse-ai` and then `activated the site of specpulse-ai`:
   `kubectl --context admin@ai -n edge logs <pod> -c cert-reloader`, for each pod of `ds/edge-proxy`.
   - Check the pair from the LAN for both names:
     `openssl s_client -connect 192.168.2.51:443 -servername specpulse.ai </dev/null 2>/dev/null | openssl x509 -noout -issuer -ext subjectAltName -enddate`.
     Expect Let's Encrypt as the issuer and both names in the SAN.
   - `-servername edge-canary.chifor.me` must still get `*.chifor.me`.
   - In Prometheus, `edge_cert_probe_success{sni=~"(auth[.])?specpulse[.]ai"}` must be 1 for both.
3. **LAN smoke.** Run the whole `just edge-smoke` from the workstation, and record its output. Every registry host
   must pass, chifor.me's included. The two new hosts' outcomes are:
   - `/` gets 303 to `/login`;
   - `/healthz` gets 404;
   - `auth /` gets 404;
   - the master discovery document gets 404;
   - `/admin/master/console/` gets 404;
   - the `sp-login` discovery document gets 200.
4. **LAN DNS.** `just edge-gateway-plan` must list exactly the two new CNAMEs to `edge-vip.lan`. Then run
   `just edge-gateway-apply --plan-hash <hash>` with that plan's hash, and only that one. Commit the resulting
   `kubernetes/edge/gateway-state.yaml`. Record the plan, its hash and the commit in the PR. Then check:
   - `nslookup -type=A specpulse.ai 192.168.0.1` answers the VIP, and so does `auth.specpulse.ai`;
   - `-type=AAAA` answers no data.
5. **From both pods (the cluster tier).**
   - **App pod.** It resolves both names to the VIP, validates the chain and hostname with the system trust store,
     and is refused the master and admin paths:
     ```sh
     K exec -i deploy/specpulse-hosted -c web -- python - <<'PY'
     import json, socket, urllib.error, urllib.request
     for n in ("specpulse.ai", "auth.specpulse.ai"):
         print(n, socket.gethostbyname(n))                                  # 192.168.2.51
     d = json.load(urllib.request.urlopen("https://auth.specpulse.ai/realms/sp-login/.well-known/openid-configuration"))
     print(d["issuer"], urllib.request.urlopen(d["jwks_uri"]).status)     # .../realms/sp-login 200
     for u in ("https://auth.specpulse.ai/realms/master/.well-known/openid-configuration",
               "https://auth.specpulse.ai/admin/master/console/", "https://specpulse.ai/healthz"):
         try: print(u, urllib.request.urlopen(u).status, "UNEXPECTED")
         except urllib.error.HTTPError as e: print(u, e.code)               # 404 each
     PY
     ```
   - **Keycloak pod.**
     - `K exec deploy/identity -c keycloak -- cat /etc/hosts` maps `auth.specpulse.ai` to the VIP.
     - `K exec deploy/identity -c keycloak -- bash -c 'echo > /dev/tcp/auth.specpulse.ai/443 && echo connected'`
       connects.
     - The edge refuses Keycloak its own master realm. The image has no curl, so use kcadm, a Java client with the
       JVM's trust store. Run
       `K exec -it deploy/identity -c keycloak -- /opt/keycloak/bin/kcadm.sh config credentials --config /tmp/p3.cfg --server https://auth.specpulse.ai --realm master --user nobody`
       and press Enter at the password prompt. The error must name HTTP 404, the edge's answer. A 401 would be
       Keycloak itself (the master token endpoint reached), and a PKIX or handshake error would be a TLS failure.
       Then run `K exec deploy/identity -c keycloak -- rm -f /tmp/p3.cfg`. The admin API and the consoles are the
       same route's 404s (step 6). Not yet run live.
     - Keycloak's JVM validates the chain and the hostname on the central broker's token exchange and JWKS fetch.
       The first customer-realm login in step 8 proves them. After that login,
       `K logs deploy/identity -c keycloak --since=1h | grep -iE 'pkix|sslhandshake'` must be empty.
   - **Audit.** `just edge-callers-audit` lists `specpulse-hosted/identity` and `specpulse-hosted/specpulse-hosted`
     as OK, with 0 blocked.
6. **Refusals through the VIP**, from the LAN. With `R="--resolve auth.specpulse.ai:443:192.168.2.51"`,
   `curl -s -o /dev/null -w '%{http_code}\n' $R <url>` gets 404 for each of these:
   - `https://auth.specpulse.ai/realms/master/.well-known/openid-configuration`;
   - `.../admin/master/console/`;
   - `.../realms/sp-login/account`;
   - `.../realms/sp-login/protocol/openid-connect/token/introspect`;
   - with `--path-as-is`, `.../realms/sp-login/../master/` and `.../realms/sp-login/%2e%2e/master/`.

   An outside source gets 403. Through the gateway's NAT loopback (source 192.168.0.1, excluded) run
   `curl -s -o /dev/null -w '%{http_code}\n' --resolve specpulse.ai:443:$(dig +short chifor.me @1.1.1.1) https://specpulse.ai/`.
   Run it again from a phone hotspot (a WAN source); both answer 403.
7. **The form POST callback**, before any real login. Send
   `curl -s -o /dev/null -w '%{http_code}\n' --resolve specpulse.ai:443:192.168.2.51 -X POST -d 'state=p3check&code=p3check&iss=https%3A%2F%2Fauth.specpulse.ai%2Frealms%2Fsp-login' https://specpulse.ai/auth/callback`.
   - The answer must be the app's own refusal of an unknown state, not the edge's 403 or 404.
   - `kubectl --context admin@ai -n edge logs -l app.kubernetes.io/name=edge-proxy -c caddy --since=10m --tail=-1 | grep -c p3check`
     must print 0.
   - The real form POST is the owner's sign-in, which follows the plan's phase 3 Verify list.
8. **Owner's test** (see "Pre-drill test sign-in, owner only" below). It goes through the real allowlist and covers
   two broker flows:
   - a **fresh** Google identity: `sp-login`, then first broker login, then a new customer realm, then the central
     broker into it;
   - a **returning** one: the same identity signs in again and lands in its existing realm, with no new realm.

   Record each flow's outcome, and anything the allowlist refused (a 404 in the edge log on `auth.specpulse.ai`). A
   missing path is a registry change with its tests, never a wider rule.

**Closing phase 3.** The PR records every item below, and phase 3 is not closed while any is missing:
- the three plans of step 1;
- the zone's delegation and the issuer token's permission;
- the full `just edge-smoke` output;
- the gateway plan, its hash, and the `gateway-state.yaml` commit;
- the pod checks of step 5;
- the refusals of steps 6 and 7;
- both broker flows of step 8, with the realm mapping check of the enrollment section.

**The global switches.** `force_tunnel` and `edge_default` are proven by `just edge-test` and are not flipped live for
this phase. The runtime fixture runs these hosts in three variants:
- as committed;
- with `edge_default: direct`;
- with `force_tunnel: true` over `edge_default: direct`.

In each variant the WAN and the gateway get 403, the tunnel listener gets 404, and the LAN and cluster tiers are
served. The renderer refuses `publish: false` on any host not pinned `edge: tunnel`, so a later switch cannot make
them public.

**The unpublished names are absent from the tunnel listener.**
- The live `:8080` site lists neither name in its known hosts: read the Caddyfile from the `edge-proxy-caddy-*`
  ConfigMap that `kubectl --context admin@ai -n edge get ds edge-proxy -o yaml` mounts. Below `http://:8080 {`, the
  `@unknown_host` line has no `specpulse.ai` entry.
- `kubernetes/apps/apps/edge/cloudflared.yaml` has no rule that carries either name past the proxy. Phase 4's prep
  routes both to the proxy's tunnel listener (`edge-proxy-tunnel:8080`), and that listener answers 404 for them while
  they are unpublished. CI's connector check (`render.connector_route_problems`) refuses any other route.
- Neither name has a Cloudflare record from the module: `just edge-dns-plan` shows none.

Phase 4 (`publish: true`, tunnel routes, zone settings) is a separate change (below).

### Pre-drill test sign-in, owner only

Owner decision, 2026-12-14: the owner may sign in on the LAN as soon as phase 3 is live, BEFORE the phase 2.5 restore
drill. Until the flip there are no other users.

**Where the policy lives.** The policy is `policy` (TOML) in the SOPS Secret `specpulse-hosted-keys`,
`kubernetes/apps/specpulse-hosted/install/specpulse-hosted-keys.sops.yaml`. It is not in the edge registry. Phase 3
shipped it closed (`personal_limit = 0`, no domains). Changing it is an operator commit: edit the file with `sops` and
never print it.

**The launch value.** Owner decision, 2026-12-14 ("Activate sign up as well"): personal sign-up opens with the launch.
Since #2371 the policy is `personal_limit = 25`, with no domains, a cap that can be raised later. It supersedes this
section's earlier flow, a test window of `personal_limit = 1`, then `2`, closed at `0`. The owner test below runs at
25, the owner's LAN test sign-in is the first enrollment, and sign-up stays open through the flip (Phase 4, step 4).
The test must finish before phase 4 publishes the names. Until then the edge itself admits only phase 3 sources, the
LAN and cluster tiers of `trusted_sources`. Any other source gets the edge's 403, whatever name it found (certificate
transparency logs the names). Phase 3 step 6 checks that 403 from the WAN address. So this is an access control at
the edge, not only the absent public DNS. Opening the policy is #2371's commit, so step 1 below only checks it. No
step raises the limit or closes it. The checks of step 2, and the revocation path, apply unchanged until the flip.

**Company domains.** Owner decision, 2026-12-14 18:40Z: open company sign-up, starting with the owner's own
Workspace domain. The owner's first test account was a kartra.com Google Workspace account. The app refuses a managed
account whose domain is not in `[domains]`, and `personal_limit` does not apply to it. So the policy now also holds
`"kartra.com" = "*"`:
- the first kartra.com account to sign up founds that workspace;
- later kartra.com accounts join it;
- the owner signs up first, on the LAN.

The owner chose `"*"` over a pinned founding address. Founding is therefore first-come, and only the phase 3 edge
(LAN and cluster sources only) guarantees that the owner comes first. **Precondition for phase 4:** the edge must not
be opened, by merging the flip or creating the public records, until both of these hold:
- the owner has founded the kartra.com workspace;
- the step 2 checks pass on it: exactly one founding member, the owner's address, linked to `google`.

The policy format takes only exact domains. "Any company domain" needs an app change in cchifor/specpulse. Until that
ships, each further company is one more `[domains]` entry, with the revision bump. Choose the value deliberately:
- `"*"`: the first account from that company to sign up founds the workspace and administers the colleagues who join
  later. That is a strong grant for a company that is not the owner's.
- A founding address (`"name@company.example"`): only that account can found the workspace; others join it after.

The step 2 checks apply to a company workspace as well: its realm, its users and the federated links.

**What "owner only" can mean.** The policy has no per-address allowlist for personal (unmanaged Google) accounts.
`personal_limit` admits the first N new identities in arrival order. A display name or an email suffix has no effect
(`docs/hosted.md` of cchifor/specpulse, step 4). A managed domain can pin a founding address, but only after the DNS
challenge and founder authorization of step 4, so it is not used here. Arrival order is therefore the only
restriction, and every phase 3 source competes for a slot: the LAN tier, including dev-workers and CI runners, and
the cluster tier.

**Accepted: a shared-source test window.** No setting can restrict a slot to the owner. The owner accepted that a
slot opened on the LAN can be taken by any eligible identity that arrives first from a phase 3 source (owner decision,
2026-12-14 13:49Z). Within that window, three things keep the test to the owner:
- the window lasts only until the flip, when sign-up is public anyway;
- it is announced to nobody, the names are on no public DNS, and the edge refuses every other source (above);
- the owner checks every enrollment that happens in it, and revokes any that is not theirs.

The window opened when #2371's policy reached the pods. It does not close: at the flip it becomes public sign-up.

1. **The production policy, opened by #2371.** #2371 set `personal_limit = 25`, with no `[domains]`, and bumped
   `ailab.io/config-revision` in `app/deployment.yaml` in the same SOPS commit. Phase 3 shipped the policy closed, so
   nobody could enroll before #2371 rolled out: until the owner's first sign-in, both lists are empty, `get users -r
   sp-login --fields id,username` (administration path below) and the `members` table (the stage query in
   "Monitoring: stalled provisioning"). Check that both containers of the running pod read the policy. Each command
   prints `25 ['kartra.com']` (`25 []` before #2373), and neither prints the file:

   ```sh
   K="kubectl --context admin@ai -n specpulse-hosted"
   $K get pod -l app.kubernetes.io/name=specpulse-hosted -o jsonpath='{range .items[*]}{.metadata.name} {.metadata.annotations.ailab\.io/config-revision}{"\n"}{end}'
   for c in web provision; do $K exec deploy/specpulse-hosted -c $c -- python -c \
     "import tomllib; p = tomllib.load(open('/run/secrets/policy', 'rb')); print(p.get('personal_limit'), sorted(p.get('domains', {})))"; done
   ```

   The pod list shows one pod, carrying the current revision (3, #2373's).
2. **Sign in, then check who holds the slot.** The owner signs in at once with the first test account. The number of
   realms or workspace directories says nothing about whose they are, so check the identity behind the realm:
   - In the app, the signed-in account page shows the owner's Google address and the workspace it opened.
   - In Keycloak, the new `sp-<hex>` realm's only user is linked to the owner's Google identity. This uses the
     administration path below:
     - `get users -r sp-<hex> --fields id,username,email` lists exactly one user, with the owner's email;
     - `get users/<id>/federated-identity -r sp-<hex>`, with that user's id, lists exactly one link, whose
       `identityProvider` is `central`.

     The user list does not show the links: a `federatedIdentities` field there comes back empty, so a check of it
     passes on nothing. Read them from the user's own `federated-identity` endpoint, or from the single-user GET
     (`get users/<id> -r <realm>`).
   - From the other side, in `sp-login`, check the owner's user in the same way:
     `get users/<id>/federated-identity -r sp-login` lists a `google` link whose `userName` is the owner's Google
     address. Also check that no other user was created in the window:
     `get users -r sp-login --fields id,username,email,createdTimestamp`.

   If any realm or `sp-login` user is not the owner's, STOP. Set `personal_limit = 0` (with the revision bump), then
   revoke it (below).
3. **The second test account.** No raise is needed. The owner signs in with it, and it is checked the same way.
4. **Before the flip,** repeat the `sp-login` user list: every user created since the policy opened is one of the
   owner's. The superseded flow's close step was also the plan's "lowering keeps existing customers" check. This
   flow does not run that check.

**Revoking an enrollment that is not the owner's.** Before the flip only. Until then only phase 3 sources can enroll,
and every enrollment that is not the owner's is one to take out. From the flip on, sign-up is public: an enrollment
that is not the owner's is a customer, and this procedure never applies to it. Closing the limit keeps an existing
enrollment: that customer can still sign in. To take one out:
1. Disable the account first, so it cannot sign in while you work. Do this for the `sp-login` user and for the customer
   realm's user, with kcadm in the pod (administration path below):
   - disable the user: `update users/<id> -r <realm> -s enabled=false`;
   - end the user's sessions: `create users/<id>/logout -r <realm>`, the admin API's `POST users/{id}/logout`.
2. Remove the customer and its workspace. Use the app's own deprovisioning if `docs/hosted.md` of cchifor/specpulse
   offers one. Otherwise this is test data before the first verified backup: delete the `sp-<hex>` realm
   (`delete realms/sp-<hex>`) and the `sp-login` user, with the app scaled to 0 ("Maintenance scale-down").
   Then remove the registry's row for that customer and `/data/workspaces/<realm>` as `docs/hosted.md`
   describes. If it describes neither, STOP and ask the owner.
3. Record what was removed, and why, in the PR. Not yet run live.

The owner's test accounts are the policy's first enrollments, and their memberships persist (plan, phase 3 Verify).
They count against the 25: after the test, the `members` table holds exactly the owner's rows, all `ready`, and
`sp-login` exactly the owner's users.

## Phase 4: public (the flip PR merges last, after every gate)

Phase 4 lands as two PRs. The preparation PR (#2374, branch `specpulse-hosted/phase4-public`) carries:
- the cloudflared routes for both names, to `edge-proxy-tunnel:8080`;
- `kubernetes/infra/cloudflare/specpulse-zone.tf`;
- the runtime fixture's flipped variant: the two names in the other publication state, so the suite runs the
  published state before the flip and the unpublished one (the rollback) after it.

It changes nothing reachable: both hosts stay `publish: false`. The flip PR (branch `specpulse-hosted/phase4-flip`,
on top of the preparation) holds one commit. It flips `publish: true` (`edge: tunnel` is unchanged) and regenerates
`dns-records.json` and the Caddyfile. It is opened only once the preparation has merged and steps 1 to 4 pass, and
merged at step 5. Its rollback is the revert of its merge commit (step 7).

**Cloudflare plans in this phase** (steps 2, 5 and 7) are targeted and saved. Run them in
`kubernetes/infra/cloudflare` of the operator's initialized main checkout, after `python scripts/edge/render.py
--check`, with the module's production inputs exported first: `docs/runbooks/edge-ingress.md`, "Applying" (the
`TF_VAR_*trueswarm*` inputs, the client secret never printed). Without them the defaults plan changes to the live
Trueswarm Access resources, and a records plan pulls the Access applications in (`depends_on`). Plan with the
step's `-target`s and `-out`, read `tofu show` of that file, and apply exactly that file, never a fresh `tofu
apply`. Stop if the saved plan holds any change the step does not name, unrelated ones included: find their cause
first.

A saved plan holds the module's inputs in plain text, the Trueswarm client secret among them. So the plans go in a
private directory that is removed when the shell exits, as in `scripts/trueswarm-admin-access.sh`, never in the
checkout. Never attach a plan, or `tofu show -json` of one, to a PR or an issue: quote its summary line and its
resource addresses. Run the phase's commands in one bash shell that starts with:

```sh
umask 077; plan_dir=$(mktemp -d); trap 'rm -rf "$plan_dir"' EXIT
cf() (  # cf <path>: one GET of the specpulse.ai zone's API, the token on stdin; fails on a non-2xx or success false
  set -eo pipefail
  printf 'Authorization: Bearer %s\n' "$CLOUDFLARE_API_TOKEN" |
    curl -sS --fail-with-body -H @- "https://api.cloudflare.com/client/v4/zones/d1529cf706dc047f91da5c71abe722f6$1" |
    jq -e 'if .success == true then . else error("Cloudflare: \(.errors)") end'
)
readback() (  # readback <file>: what the records' plan depends on, as Cloudflare has it now; fails if any read fails
  set -o pipefail
  cf /rulesets | jq -S '[.result[] | {id, kind, phase, name} + if .kind == "zone" then {version} else {} end]
    | sort_by(.phase, .name)' > "$1" || return 1
  ids=$(jq -r '.[] | select(.kind == "zone") | .id' "$1") || return 1
  for id in $ids; do
    cf "/rulesets/$id" | jq -S '.result | {id, phase, name, version,
      rules: [.rules[] | {enabled, action, expression, action_parameters, ratelimit}]}' >> "$1" || return 1
  done
  cf /bot_management | jq -S '.result | {fight_mode, enable_js}' >> "$1" || return 1
  cf /settings/security_level | jq -S '.result | {id, value}' >> "$1" || return 1
  for n in specpulse.ai auth.specpulse.ai; do
    cf "/dns_records?name=$n" | jq -S --arg n "$n" \
      '{name: $n, records: [.result[] | {id, type, content, proxied}]}' >> "$1" || return 1
  done
)
```

`cf` keeps the token out of every process's arguments (`printf` is a shell builtin, and curl reads the header from
stdin), and a read that fails is an error, never an empty list. Never run these with `set -x`. The zone id is
`specpulse.ai`'s in `dns.tf`, `local.edge_zone_ids`.

`readback` checks each read itself (`|| return 1`), and does not rely on `set -e`: bash ignores `set -e` inside a
function that runs as part of an `&&` chain, and step 5 runs it in one. So a read that fails in the middle stops it
with an error, and the chain after it does not run.

**The live readback.** `readback <file>` writes what the records' plan depends on, as Cloudflare has it now: the
zone's rulesets, each zone entrypoint with its version and rules, Bot Fight Mode and JS detections, the security
level, and both names' records. Cloudflare's own `managed` rulesets are listed without their version, which
Cloudflare changes on its own. Step 3 reads it against the reviewed values, as `settled.json`, the reviewed
baseline. Step 5 takes it again before the records' plan and right before that plan's apply, and each must be
identical to `settled.json`: the plan and the apply run only if it is.

**Nobody else writes to the zone during publication.** From step 2 to the end of step 6, `specpulse.ai` changes only
through this phase's saved plans: no dashboard edit, no other token, no other session. The owner agrees to this
before step 2. A readback proves the zone's state only while nothing else writes to it.

The zone settings and the records never share a plan. `dns.tf` refuses a `specpulse.ai` record unless the zone's
settings are already live: Bot Fight Mode and JS detections off, the zone's entrypoints exactly the three of
`specpulse-zone.tf`, and each holding exactly its one reviewed rule, enabled, with the reviewed action, expression
and parameters: the cache rule's bypass (`cache` false), each of the configuration rule's five settings, and the
rate limit's period, threshold, timeout and characteristics. And nothing else set that changes what a rule does:
no other parameter, such as an `ssl` override or a custom response on the rate limit's block
(`<rule>_params_reviewed_only`); no other rate-limit field, such as counting only the requests that reach the origin,
or a score (`ratelimit_fields_reviewed_only`); no counting expression other than the rule's own
(`ratelimit_counting_expression`); no credential check (`<rule>_no_credential_check`); and no rate limit on the
cache or the configuration rule (`<rule>_no_ratelimit`). Unset is null or empty, and, for the rate limit's optional
fields, also `false` or `0`: what a provider may return for a field the API leaves out. Out of scope, because none
of them changes what a rule does to a request: a rule's id, `ref`, description and categories, which are labels,
and `logging`, which only decides whether a match is logged. If a provider version returns some other value for a
field that is not set, the check fails closed: the refusal names it, and the step 5 plan stops. That is a STOP, for
a reviewed change to `specpulse-zone.tf` that admits the value, never a change to the zone. The module reads all
this from Cloudflare at plan time (`local.specpulse_zone_live`). So a plan that would create the records together
with the settings, or without them, fails, whatever it targets. Each check has a name (`local.specpulse_live_checks`), and the refusal lists the
ones that failed: `... whose settings are not live, failing: config_param_bic (...)`.
`scripts/tests/cloudflare_dns_guards.py` plans both. It also plans an empty entrypoint, and a disabled, changed or
extra rule. It plans the cache rule caching, the browser check on, and each extra parameter or field above. Each
expression is compared with its whitespace collapsed.

1. **The preparation PR merged, Flux reconciled, both names unpublished.** The operator's main checkout is at the
   merge commit, and neither name is published: `jq '[.records[] | select(.zone == "specpulse.ai")] | length'
   kubernetes/edge/dns-records.json` prints `0`, and `hostnames.yaml` has `publish: false` on both hosts. Flux rolls
   the connectors on the config-revision bump. `rollout status` alone can pass on the old Deployment before Flux has
   applied the merge, and a connector's readiness only proves the tunnel, not its routes. So, in order:
   - `flux --context admin@ai get kustomizations apps` shows the merge commit as its applied revision;
   - both connector pods carry the new `chifor.me/config-revision`, and the ConfigMap holds the new routes:

     ```sh
     K="kubectl --context admin@ai -n edge"
     $K get pods -l app.kubernetes.io/name=cloudflared -o jsonpath='{range .items[*]}{.metadata.name} {.metadata.annotations.chifor\.me/config-revision} {.status.phase}{"\n"}{end}'
     $K get configmap cloudflared-config -o jsonpath='{.data.config\.yaml}' | grep -A1 specpulse
     ```

     Two pods, both `Running` with the commit's revision; the two names route to
     `http://edge-proxy-tunnel.edge.svc.cluster.local:8080`;
   - then `$K rollout status deploy/cloudflared`. The tunnel listener still answers 404 for both names;
   - each connector LOADED the new routes. cloudflared reads its configuration only at start and does not log its
     ingress rules (checked on 2026.12.0, the pinned version), so the ConfigMap and the annotation do not prove what
     a connector runs. Each one serves the configuration it runs at `/config` on its metrics port:

     ```sh
     for p in $($K get pods -l app.kubernetes.io/name=cloudflared -o name); do
       $K port-forward "$p" 12000:2000 >/dev/null & pf=$!; sleep 2
       echo "$p $(curl -s http://127.0.0.1:12000/config | jq -c '[.config.ingress[] |
         select(.hostname == "specpulse.ai" or .hostname == "auth.specpulse.ai") | "\(.hostname) \(.service)"]')"
       kill "$pf"; wait "$pf" 2>/dev/null
     done
     ```

     Each of the two pods prints both names, each to `http://edge-proxy-tunnel.edge.svc.cluster.local:8080`. A pod
     that prints `[]`, or nothing, runs another configuration: STOP, and find why the revision bump did not replace
     it.
2. **Zone settings.** The owner gives the token every permission `specpulse-zone.tf` needs, each `Edit`:
   - on `specpulse.ai`, `Bot Management` (`cloudflare_bot_management.specpulse`; the API's PUT accepts only Bot
     Management Write, not Zone Settings);
   - on `specpulse.ai`, `Cache Rules` (`cloudflare_ruleset.specpulse_cache`, phase `http_request_cache_settings`);
   - on `specpulse.ai`, `Config Rules` (`cloudflare_ruleset.specpulse_config`, phase `http_config_settings`). It is
     separate from the other rule permissions and easy to omit;
   - on `specpulse.ai`, `Zone WAF` (`cloudflare_ruleset.specpulse_ratelimit`, phase `http_ratelimit`);
   - on `specpulse.ai`, `DNS`, for the flip's two records (step 5).

   And one read: on `specpulse.ai`, `Zone Settings` `Read`. The module does not use it, but `readback` (above) does:
   it reads the security level (`/settings/security_level`), which steps 3 and 5 compare. Without it every readback
   fails, so step 5's plan and apply never run.

   The owner granted the four rule and bot permissions on 2026-12-14, with `Zone Settings` as well. The coordinator
   read the zone with the token at about 17:1xZ: settings, bot management, the rulesets list and DNS answer 200.
   That proves read access. Write is proved only by this step's apply.

   Cloudflare's Cache Rules API page also lists, on the account, `Account Rulesets` and `Account Filter Lists` (read
   2026-12-14). The token does not have them. If the apply refuses `cloudflare_ruleset.specpulse_cache` for
   authorization, the owner adds them, and the recovery below plans what is left. A partial apply publishes
   nothing, because the records do not plan until all four resources are live.

   The token also reaches other zones' settings (chifor.me's answer 200). Nothing depends on that: on `chifor.me`
   the module needs only `DNS`. `kubernetes/infra/cloudflare/README.md` and `providers.tf` name the same list. Then
   the operator checks the zone with the module's token, through `cf` (above):

   ```sh
   for n in specpulse.ai auth.specpulse.ai; do cf "/dns_records?name=$n" | jq -r --arg n "$n" '"records \($n): \(.result | length)"'; done
   cf /rulesets | jq -r '.result[] | "\(.kind) \(.phase) \(.name)"'
   ```

   - neither name has a record yet: both `records` lines end in `0` (an existing apex record would collide with the
     flip's CNAME);
   - every rulesets line is `managed`, Cloudflare's own rulesets. A `zone` line, in any phase, is a STOP. Do not
     import it to make the plan pass: the module's rulesets declare one rule each, so adopting an entrypoint would
     delete its other rules. A reviewed migration comes first (its rules carried into the configuration, or removed
     on purpose by the owner). Read on 2026-12-14: four rulesets, all `managed` (`http_request_sanitize`, the
     Normalization Ruleset; `http_response_firewall_custom`, the Managed Response Firewall Default;
     `http_request_firewall_managed`, the Managed Free Ruleset; `ddos_l7`), and no zone entrypoint. So there is
     nothing to import, and the free plan's one rate-limiting rule is unused. The records refuse to plan while the
     zone has an entrypoint the module does not declare (below), so a later dashboard change also stops the flip.

   Then the settings, on their own:

   ```sh
   tofu plan '-target=cloudflare_bot_management.specpulse' '-target=cloudflare_ruleset.specpulse_cache' \
     '-target=cloudflare_ruleset.specpulse_config' '-target=cloudflare_ruleset.specpulse_ratelimit' \
     -out="$plan_dir/phase4-zone.tfplan" &&
     tofu show "$plan_dir/phase4-zone.tfplan"   # exactly these four creates: 4 to add, 0 to change, 0 to destroy
   ```

   Read the `tofu show`. Only if it holds exactly those four creates, apply that file:

   ```sh
   tofu apply "$plan_dir/phase4-zone.tfplan"
   ```

   **If this apply stops partway** (an authorization error on one ruleset, say), publication stays off: the records
   do not plan until all four resources are live and as reviewed. Recover on a path of its own, never by applying
   the same file again or by a fresh untargeted apply:
   - read both sides: `tofu state list | grep specpulse` and `readback "$plan_dir/partial.json"`;
   - reconcile each of the three entrypoints. Either Cloudflare has no `zone` entrypoint in its phase and state has
     no resource for it, or the entrypoint's id is the `id` that `tofu state show` gives for its resource and it
     holds exactly its reviewed rule (step 3's values). Anything else is a STOP, for the owner to decide: an
     entrypoint in Cloudflare that is not in state, one whose id is not state's, one whose rules are not the
     reviewed rule, or a resource marked tainted. Do not import it, and do not plan over it;
   - bot management is a setting, never absent. If `cloudflare_bot_management.specpulse` is in state, the readback
     shows `fight_mode` and `enable_js` false, or it is a STOP. If it is not, it is planned with the rest;
   - fix the cause (the owner adds the missing permission, say), then plan only what is not in state: those
     resources' `-target`s, `-out="$plan_dir/phase4-zone-rest.tfplan"`. Its `tofu show` holds exactly those creates
     and nothing else (`N to add, 0 to change, 0 to destroy`). Apply that file;
   - then step 3 reads all four back.
3. **Read the rules back while unpublished.** Without a record no request reaches them, so read them from the API:
   `readback "$plan_dir/settled.json"`, then read the file against the reviewed values:
   - `fight_mode` and `enable_js` are `false`, and the security level is not `under_attack`;
   - besides the four `managed` rulesets, exactly three `zone` entrypoints, named as in `specpulse-zone.tf`;
   - each holds exactly one rule, `"enabled": true`. The cache rule is `set_cache_settings` with `"cache": false`.
     The configuration rule is `set_config`, with Browser Integrity Check, email obfuscation, Automatic HTTPS
     Rewrites and Rocket Loader off, and the security level `essentially_off`. Both are on the authentication
     paths' expression. The rate limit is `block` on `(http.request.uri.path eq "/auth/start")`, 5 requests per 10
     s per `cf.colo.id` and `ip.src`, blocking for 10 s. Nothing else is set: no other `action_parameters` key (the
     block has none), no `exposed_credential_check`, no `ratelimit` on the cache or configuration rule, and in the
     rate limit no `requests_to_origin: true`, no score, and no `counting_expression` other than the rule's own;
   - neither name has a record.

   Then take stock of what else can challenge a request. The configuration rule turns off Browser Integrity Check
   and lowers the security level on the authentication paths. It does not exempt them from a rule whose own action
   is a challenge. STOP if one of these applies to the authentication paths:
   - Under Attack mode is on (the readback's security level);
   - a zone entrypoint besides the module's three (the readback): custom rules, a managed-rules
     deployment or override, another rate limit. The records refuse to plan while one exists;
   - a Page Rule, or an IP Access rule (Security > WAF > Tools), that challenges.

   Two of Cloudflare's rulesets run on a free zone without any zone entrypoint. Neither is exempted:
   - The **Managed Free Ruleset** (`http_request_firewall_managed`) is deployed on every free zone. Its rules match
     exploit payloads: Log4J in the URI and headers, Shellshock, and common WordPress exploits (Cloudflare's
     announcement, "WAF for everyone"). A sign-in request carries none of them. Cloudflare does not document each
     rule's action, so whether one challenges rather than blocks is not established here. A free zone can disable
     the ruleset or narrow its filter, but only through its own `http_request_firewall_managed` entrypoint. That
     would take over Cloudflare's deployment, and it would remove the exploit protection from Keycloak, the most
     exposed surface. It is not done.
   - **HTTP DDoS attack protection** (`ddos_l7`) is always on, and it can challenge while it detects an attack.
     Without Enterprise's Advanced DDoS Protection, a zone gets one override, which applies to all traffic and takes
     no expression (Cloudflare's HTTP DDoS managed ruleset page, read 2026-12-14). So the free plan cannot exempt
     the authentication paths, and the protection is not lowered zone-wide. The accepted residual: sign-in can fail
     while such an attack lasts.

   The evidence is step 6, from outside: no challenge on any authentication path, and Security > Events shows no
   event for the test requests. A challenge or a managed-rule event on an authentication path is a STOP before the
   flip, and a rollback (step 7) after it. The fix is then a reviewed change to the zone, never an unreviewed
   dashboard edit. For example, the managed ruleset scoped to skip the one rule that matched.
4. **Gates for the flip PR**, all of them:
   - the preparation PR merged, and steps 1 to 3 done on it;
   - phase 3 verified, and the owner's test done (above);
   - a hard precondition ("Company domains", above): the owner has founded the kartra.com workspace, and the step 2
     checks of the owner's test pass on it: exactly one founding member, the owner's address, linked to `google`.
     Until both hold, the flip PR is not opened. A kartra.com workspace founded by anyone else is a STOP;
   - no backup gate. Owner decision, 2026-12-14, in the operator session: "Public now". The flip does NOT wait for
     the phase 2.5 restore drill, nor for phase 2.5's backup schedule on the live data. The accepted risk: data
     created before the first verified backup can be lost;
   - the Google client out of Testing mode;
   - the stalled-provisioning alert ("Monitoring: stalled provisioning", below), deployed and verified. Its separate
     PR is merged, its rule is loaded where it is evaluated, and it has been seen to fire on a `Provisioning
     deferred` line and to resolve. A healthy web pod and a running worker can coexist with enrollments that never
     finish, so public sign-up does not open without it;
   - the production policy in `specpulse-hosted-keys`: `personal_limit = 25`, and in `[domains]` only `"kartra.com"
     = "*"`. The limit is #2371's SOPS commit, with the `ailab.io/config-revision` bump, merged right after phase 3
     went live, so the owner's LAN test sign-in was the first enrollment ("Pre-drill test sign-in", above). The
     domain is #2373's, with config-revision 3. It stays open through the flip, so sign-up opens with the launch. Owner decision, 2026-12-14: "Activate sign up as well". The cap can be raised
     later;
   - the zone settings applied and read back (step 3).

   Public sign-up never runs without the `/auth/start` rate limit. The zone settings are applied and read back
   before the flip, so this already holds.

   Then the flip PR is opened from `specpulse-hosted/phase4-flip`, rebased on main, and its CI and review pass.
5. **Flip, proxy first.** Merge the flip PR and wait until EVERY proxy pod runs the flipped config, before any
   record exists:
   - `flux --context admin@ai get kustomizations edge-proxy` shows the flip PR's merge commit as its applied
     revision;
   - every pod mounts the DaemonSet's current Caddyfile ConfigMap (its name carries the content hash) and is Ready:

     ```sh
     $K get ds edge-proxy -o jsonpath='{.spec.template.spec.volumes[?(@.name=="caddyfile")].configMap.name}{"\n"}'
     $K get pods -l app.kubernetes.io/name=edge-proxy -o jsonpath='{range .items[*]}{.metadata.name} {.spec.volumes[?(@.name=="caddyfile")].configMap.name} {.status.containerStatuses[?(@.name=="caddy")].ready}{"\n"}{end}'
     $K rollout status ds/edge-proxy
     ```

     Every pod names the DaemonSet's ConfigMap, and is `true`.

   The tunnel listener now serves both names. Before planning, update the operator's main checkout to the flip PR's
   merge commit (`git pull --ff-only`, then `git log -1` names it), and run `python scripts/edge/render.py --check`
   there. Only the flip's `dns-records.json` has the two names, so `cloudflare_dns_record.edge["specpulse-ai"]`
   exists in no older checkout, and a plan there targets nothing.

   Then the two records: the readback, the plan, the readback again and
   the apply, in one sitting and within minutes, while nobody else writes to the zone (above). The plan needs step 3's
   `settled.json` in `$plan_dir`. If this shell no longer has it (the directory goes with the shell), take it again
   with `readback "$plan_dir/settled.json"` and read it against step 3's values first. The plan:

   ```sh
   readback "$plan_dir/dns-plan.json" && cmp "$plan_dir/settled.json" "$plan_dir/dns-plan.json" &&
     tofu plan '-target=cloudflare_dns_record.edge["specpulse-ai"]' '-target=cloudflare_dns_record.edge["specpulse-ai-auth"]' \
       -out="$plan_dir/phase4-dns.tfplan" &&
     tofu show "$plan_dir/phase4-dns.tfplan"   # exactly two creates, both proxied CNAMEs to the tunnel: 2 to add, 0 to change, 0 to destroy
   ```

   Read the `tofu show`. Only if it holds exactly those two creates, the apply:

   ```sh
   readback "$plan_dir/dns-apply.json" && cmp "$plan_dir/settled.json" "$plan_dir/dns-apply.json" &&
     tofu apply "$plan_dir/phase4-dns.tfplan"
   ```

   Each command runs only if the one before it succeeded. A read that fails, a zone that differs from `settled.json`,
   or a missing `settled.json` (`cmp` fails on it too) stops the sequence before the plan, and before the apply. So
   the records are planned and applied only on the zone exactly as step 3 reviewed it. If `cmp` reports a
   difference, or the apply does not follow the plan within minutes, discard the plan (`rm
   "$plan_dir/phase4-dns.tfplan"`), find what changed, and start again from the first readback. A plan refused with
   "whose settings are not live" means step 2 is not done, or has been undone: its error names the failing checks.
   Go back to step 2. The exception is a check that `settled.json` contradicts: the zone holds the reviewed values,
   but the provider returns some other value for a field that is not set. That is a STOP, for a reviewed change (the
   zone paragraph above). A read the token is not allowed fails the plan, and never passes it. If the apply stops partway
   (one record created), roll back with step 7, which removes exactly the records that exist.
6. **From outside the LAN** (a phone hotspot):
   - `curl -sI https://specpulse.ai/` answers 303 to `/login`, on a Cloudflare certificate;
   - `/healthz` gets 404;
   - on `auth.specpulse.ai`, `/realms/master/.well-known/openid-configuration` and `/admin/master/console/` get 404,
     and the `sp-login` discovery document gets 200 with issuer `https://auth.specpulse.ai/realms/sp-login`;
   - on `auth.specpulse.ai`, the account console and the management endpoints are refused too: `/realms/sp-login/account`,
     `/admin/`, `/metrics`, `/health` and `/q/metrics` get 404;
   - **no cache, with positive evidence.** Three identical GETs of each authentication URL, on both hosts:

     ```sh
     nocache() {  # nocache <url> <type>: three GETs; each must be a 200 of that type, with a body, not cached or challenged
       for i in 1 2 3; do
         curl -s -o /dev/null -w '{"code":"%{http_code}","size":%{size_download},"type":"%{content_type}","h":%{header_json}}' "$1" |
           jq -r --arg u "$1" --arg t "$2" '(.h["cf-cache-status"][0] // "none" | ascii_upcase) as $c | [
             if .code == "200" then empty else "status \(.code)" end,
             if (.type | startswith($t)) then empty else "type \(.type)" end,
             if .size > 0 then empty else "no body" end,
             if $c == "DYNAMIC" or $c == "BYPASS" then empty else "cf-cache-status \($c)" end,
             if .h.age then "age \(.h.age[0])" else empty end,
             if .h["cf-mitigated"] then "cf-mitigated \(.h["cf-mitigated"][0])" else empty end
           ] | (if length == 0 then "ok  " else "FAIL" end) + " \($u) \(join(", "))"'
       done
     }
     css=$(curl -s https://auth.specpulse.ai/realms/sp-login/protocol/openid-connect/auth | grep -o '/resources/[^"]*\.css' | head -1)
     nocache https://specpulse.ai/login text/html
     nocache https://specpulse.ai/signup text/html
     nocache https://auth.specpulse.ai/realms/sp-login/.well-known/openid-configuration application/json
     nocache https://auth.specpulse.ai/realms/sp-login/protocol/openid-connect/certs application/json
     nocache "https://auth.specpulse.ai${css:?no theme stylesheet found: a STOP}" text/css
     ```

     The bare authorization endpoint renders Keycloak's themed error page, which links the theme's stylesheet (on the
     LAN on 2026-12-14: `200`, `text/css`, about 1.5 MB). The stylesheet matters most: Cloudflare caches `.css` by
     default, so only the cache rule keeps it out. So an empty `css` is a STOP, not a skipped check.

     Every line must be `ok`: status `200`, the content type named, a body, `cf-cache-status` `DYNAMIC` or `BYPASS`,
     no `Age` header and no `cf-mitigated`. A `FAIL` names what was wrong. Any other cache status means the response
     was eligible for the cache: `MISS` on the first GET, or `HIT`, `EXPIRED`, `STALE`, `REVALIDATED` or `UPDATING`
     on a repeat. That is a STOP. The checks need curl 7.84 or later (`%{header_json}`, `%header{}`). Security >
     Events then shows no event (no challenge, no managed rule) for these requests;
   - **no challenge on any hop of a sign-in, scripted.** A start with a fresh client for each intent, followed hop by
     hop to Google's authorization URL, which it does not request; then the callback from a fresh client, with a
     made-up state:

     ```sh
     hop() {  # hop <url> [curl options]: one request of the client in $d, printed without its query string and
              # never a cookie; sets $code and $next (its Location). Fails on a challenge
       u=$1; shift
       r=$(curl -s -b "$d/jar" -c "$d/jar" -o "$d/body" "$@" \
         -w '{"code":"%{http_code}","next":"%{redirect_url}","h":%{header_json}}' "$u")
       code=$(printf '%s' "$r" | jq -r .code); next=$(printf '%s' "$r" | jq -r .next)
       printf '%s' "$r" | jq -r --arg u "${u%%\?*}" '[.code, $u, "cf-mitigated=\(.h["cf-mitigated"][0] // "-")",
         "cf-ray=\(.h["cf-ray"][0] // "-")", "server=\(.h.server[0] // "-")"] | join(" ")'
       if printf '%s' "$r" | jq -e '.h["cf-mitigated"]' >/dev/null; then echo "STOP: a challenge"; return 1; fi
     }
     hops() (  # hops <intent>: one sign-in start with a fresh client, then every hop to Google's authorization URL
       d=$(mktemp -d); trap 'rm -rf "$d"' EXIT
       hop https://specpulse.ai/login || exit 1
       sed -n 's/.*name="csrf_token" value="\([^"]*\)".*/\1/p' "$d/body" | tr -d '\n' > "$d/csrf"
       hop https://specpulse.ai/auth/start --data-urlencode "csrf_token@$d/csrf" -d "intent=$1" || exit 1
       grep -q 'url=/auth/go' "$d/body" || { echo "STOP: the start was not accepted"; exit 1; }
       hop https://specpulse.ai/auth/go || exit 1
       for i in 1 2 3 4 5 6; do
         case "$next" in
           https://accounts.google.com/*) echo "Google's authorization URL reached, not requested"; exit 0;;
           https://specpulse.ai/* | https://auth.specpulse.ai/*) hop "$next" || exit 1;;
           *) break;;
         esac
       done
       echo "STOP: no redirect to Google (last: $code ${next%%\?*})"; exit 1
     )
     callback() (  # a form POST to /auth/callback from a fresh client, with a made-up state: the app's own 403
       d=$(mktemp -d); trap 'rm -rf "$d"' EXIT
       hop https://specpulse.ai/auth/callback -d state=made-up -d code=made-up -d iss=made-up || exit 1
       if [ "$code" = 403 ] && grep -q 'role="alert"' "$d/body"; then echo "the app's own 403"
       else echo "STOP: not the app's own 403"; exit 1; fi
     )
     hops signin && hops signup && callback   # stops at the first STOP
     ```

     Each hop prints its status, its URL without the query string, and its `cf-mitigated`, `cf-ray` and `server`
     headers. No query string, cookie or token is printed, and each client's files are removed. For each intent:
     `/login` 200, `/auth/start` 200, `/auth/go` 303, then Keycloak's redirects on `auth.specpulse.ai` (302 or 303),
     and "Google's authorization URL reached". The callback prints the app's own 403. A `cf-mitigated` on any hop,
     or any other STOP, is a STOP of the phase before the flip and a rollback (step 7) after it; Security > Events
     names the rule. The only refusals from Cloudflare this step expects are the rate limit's intentional `429`s
     below. The two starts here count in the rate limit's window, so wait 30 s before the bursts;
   - **the rate limit, each intent from a fresh window, and what still works while an address is blocked.** Two
     clients take part: the phone, and a LAN machine forced through Cloudflare, which arrives from the home's public
     address. Each defines these two functions first:

     ```sh
     ts() { date -u +%H:%M:%S.%3N; }   # UTC, to the millisecond (GNU date); both clocks NTP-synchronized
     start() {  # start <intent> [curl options]: one sign-in start; prints the POST's status, cf-ray and cf-mitigated
       intent=$1; shift; jar=$(mktemp)
       curl -s "$@" -c "$jar" https://specpulse.ai/login |
         sed -n 's/.*name="csrf_token" value="\([^"]*\)".*/\1/p' | tr -d '\n' > "$jar.csrf"
       curl -s "$@" -b "$jar" -o /dev/null -w '%{http_code} %header{cf-ray} %header{cf-mitigated}\n' \
         --data-urlencode "csrf_token@$jar.csrf" -d "intent=$intent" https://specpulse.ai/auth/start
       rm -f "$jar" "$jar.csrf"
     }
     ```

     Each start is a real one: a GET of `/login` for a fresh session and its CSRF token, then the POST (the app
     clears the session on every accepted start). It creates no account. The CSRF token reaches curl from a file
     (`csrf_token@<file>`), never in its arguments. Each line ends in the response's `cf-ray`, whose suffix is the
     Cloudflare colo that answered, and a `cf-mitigated` value if Cloudflare challenged instead: a challenge is a STOP.

     The LAN machine starts its loop first, and keeps it running through the phone's first burst. One start every
     2.5 s or more stays under its own address's limit:

     ```sh
     ip=$(dig +short specpulse.ai @1.1.1.1 | head -1)
     for i in $(seq 16); do echo "$(ts) lan $i $(start signin --resolve "specpulse.ai:443:${ip:?no address}")"; sleep 2.5; done
     ```

     Then, within a few seconds, the phone runs the two bursts. Each burst stops at Cloudflare's first `429`, and the
     same shell then checks, while that address is blocked, what must still work. Then one more start shows the block
     still held after them:

     ```sh
     blocked() {  # blocked <intent>: right after the 429, /login and the callback, then the block again
       b=$(mktemp)
       echo "$(ts) blocked /login $(curl -s -o /dev/null -w '%{http_code} %header{cf-ray} %header{cf-mitigated}' https://specpulse.ai/login)"
       r=$(curl -s -o "$b" -d '' -w '%{http_code} %header{cf-ray} %header{cf-mitigated}' https://specpulse.ai/auth/callback)
       if grep -q 'role="alert"' "$b"; then echo "$(ts) blocked /auth/callback $r the app's own page"
       else echo "$(ts) blocked /auth/callback $r STOP: not the app's own page"; fi
       rm -f "$b"; sleep 5   # the block lasts 10 s from the 429: this start falls late inside it
       echo "$(ts) still blocked $(start "$1")"
     }
     burst() {  # burst <intent>: starts until the first 429 (at most seven), then blocked
       for i in 1 2 3 4 5 6 7; do
         r=$(start "$1"); echo "$(ts) $1 $i $r"
         case $r in 429*) blocked "$1"; return;; esac
       done
       echo "STOP: no 429 in seven starts"; return 1
     }
     burst signin; sleep 30; burst signup   # 30 s: the period and the block, with margin; the next burst starts fresh
     ```

     Read the phone's lines, for each burst:
     - the first five starts print `200`, the app's own "continuing" page (an accepted start), and the 6th or 7th
       prints Cloudflare's `429`. A burst whose first start is not `200` proves nothing: the window was not fresh, or
       the start is broken. Wait and run it again, and never count it as a pass;
     - while blocked, `/login` prints `200`, and the callback (a POST with no fields) `403` with "the app's own page",
       not `429`. The block covers `/auth/start` alone, so a sign-in already under way can finish;
     - `still blocked` prints `429`. So the `/login` and callback lines fall inside the block. A `200` there means the
       block ended sooner than expected: run the burst again.

     Then the LAN machine's lines against the phone's first burst, by time: at least one `lan` line prints `200` with
     a time at least 1 s after the phone's first `429` and at least 1 s before its `still blocked` line (the margin
     covers the two clocks). The check passes as "a blocked client does not block another client". A `lan` line
     with `429` means the loop went faster than its own address's limit: run both again. Record the colo of both
     clients, the suffix of each `cf-ray`: the phone's `429` and the LAN's `200`. The rate limit counts per colo and
     address, so if the two colos differ, say so in the evidence: the colos alone also kept the two counters apart.
     Cloudflare picks the colo, and the check does not require the same one;
   - the edge access log shows the phone's address as the client of the phone's requests;
   - **a new enrollment and a returning sign-in, through Cloudflare** (the phone, not the LAN). Sign-up is public
     from the flip on: other customers may enroll in the same minutes, and their arrivals are evidence of nothing.
     So every check here is scoped to the controlled test account, its identity, its realm and its membership,
     never to a count of users, realms or rows:
     - sign up with an owner-controlled Google account that has not enrolled yet, `$A` below. The flow is Google,
       the broker, the form POST to `/auth/callback`, and the new workspace opens. Then, with the administration
       path below:
       - in `sp-login`, `get users -r sp-login -q email=$A -q exact=true --fields id,username,email` lists exactly
         one user, and `get users/<id>/federated-identity -r sp-login`, with its id, lists one `google` link whose
         `userName` is `$A`;
       - its membership, read in the pod like the stage query of "Monitoring: stalled provisioning", with `ID` set
         to that user's id: exactly one row, `ready`, whose `customer` is a `sp-<hex>` realm:

         ```sh
         kubectl --context admin@ai -n specpulse-hosted exec deploy/specpulse-hosted -c provision -- python -c \
           "import sqlite3,sys;print(sqlite3.connect('file:/control/identity.db?mode=ro',uri=True).execute('select customer,stage from members where broker_sub=?',(sys.argv[1],)).fetchall())" "$ID"
         ```

       - in that realm, `get users -r <customer> --fields id,username,email` lists exactly one user, with `$A`, and
         its `federated-identity` lists one `central` link.

       It is the owner's, one of the 25, and it stays;
     - sign out, then sign in with the owner's first test account. It opens the workspace it opened before the flip.
       Its address still has exactly one `sp-login` user (the same query), and that user exactly one `members` row
       (the same query, `ID` set to its id): the same `customer`, `ready`;
   - `specpulse.chifor.me` is unchanged (LAN only).
7. **Rollback**, the same whether both records exist, one, or none (a step 5 apply that stopped partway). Close the
   routes first, then remove exactly the records that exist:
   - revert the flip PR's merge commit on main, on a branch of its own (`git revert -m 1 <it>`; `git revert <it>` if
     the PR was squashed), and merge the revert. The tunnel routes close only once the revert has rolled out, not at
     the merge: `flux --context admin@ai get kustomizations edge-proxy` shows the revert commit as its applied
     revision, and every proxy pod mounts the DaemonSet's current Caddyfile ConfigMap and is Ready (the commands of
     step 5);
   - through Cloudflare, each name that has a record answers 404, because the tunnel listener refuses both names
     again: `curl -s -o /dev/null -w '%{http_code}\n'` of `https://specpulse.ai/`, and of the `sp-login` discovery
     URL on `auth.specpulse.ai`;
   - update the operator's main checkout to the revert's merge commit before any plan: `git fetch`, then `git
     checkout <the revert's merge commit>` (`git log -1` names it). There, `python scripts/edge/render.py --check`
     passes, and `jq '[.records[] | select(.zone == "specpulse.ai")] | length' kubernetes/edge/dns-records.json`
     prints `0`: neither name has a record in the artifact any more. Only that checkout's targeted plan destroys the
     records. In the flip's checkout the same targets plan no change. With no `specpulse.ai` record, no plan there
     reads the zone's settings, so the destroy plan does not depend on those reads ("After step 6", below). Once the
     rollback is done, `git checkout main` and `git pull --ff-only` put the checkout back on main;
   - take stock, state against Cloudflare: `tofu state list | grep 'cloudflare_dns_record.edge\["specpulse-ai'`, and
     `readback "$plan_dir/rollback.json"`, whose last two documents are the two names' records. A record in
     Cloudflare with no resource in state, or one whose id is not the `id` of `tofu state show`, is a STOP: the
     module did not make it, and the owner decides;
   - plan the destroy of exactly the records in state, one `-target` each (`cloudflare_dns_record.edge["specpulse-ai"]`,
     `cloudflare_dns_record.edge["specpulse-ai-auth"]`), with `-out="$plan_dir/phase4-rollback.tfplan"`. Its `tofu
     show` holds exactly that many destroys and nothing else (`0 to add, 0 to change, N to destroy`). Review it,
     then apply that file. With no record in state there is nothing to plan;
   - then each name on its own, `specpulse.ai` and `auth.specpulse.ai`, from a WAN source (a phone hotspot):
     `dig +short <name> @1.1.1.1` answers nothing once its record is gone (allow the record's TTL, 5 minutes), and
     `curl -s -o /dev/null -w '%{http_code}\n' --resolve <name>:443:$(dig +short chifor.me @1.1.1.1) https://<name>/`
     still gets 403, as in phase 3.

   The zone settings can stay.

   Sign-up stays open on the LAN and cluster listeners after the revert: the admission policy is separate. To go back
   to the restricted phase 3, also close it: `personal_limit = 0`, with no `[domains]`, one SOPS commit with the
   `ailab.io/config-revision` bump, then the policy check of "Pre-drill test sign-in", step 1, which now prints
   `0 []`. Existing customers can still sign in. After the flip they are customers, not test data: removing one is
   the owner's decision, never "Revoking an enrollment that is not the owner's", which applies only before the flip.

**After step 6: the zone's settings gate every plan of the module.** From the flip on, `dns-records.json` has
records in `specpulse.ai`, so every plan of `kubernetes/infra/cloudflare` reads the zone's settings from
Cloudflare and checks them (`local.specpulse_live_checks`). Any drift in the zone blocks plans that have nothing to
do with it: a dashboard edit, a changed or extra rule, a new entrypoint, Bot Fight Mode back on. Every untargeted
plan of the module then fails, `chifor.me`'s records included, until the drift is undone. A plan targeted at a
`chifor.me` record still passes under drift, but it reads the zone too. Each record's guard refers to the check, so
`-target` takes the zone's reads along, and a read that fails fails that plan as well. Its error is then the
provider's, on `data.cloudflare_bot_management.specpulse_live` or a `cloudflare_ruleset(s)` read, not the refusal.
Fix the read, not the plan: restore the token's `specpulse.ai` permissions for Bot Management, Cache Rules, Config
Rules and Zone WAF (step 2's list, `providers.tf`), or plan again once the API answers. Step 7's destroy plan does not depend on those reads. It runs from the revert's
checkout, which has no `specpulse.ai` record, so no plan there reads the zone's settings. `cloudflare_dns_guards.py`
plans both cases: `published-read-fails-other-record` and `unpublished-read-fails-other-record`. To see what failed:
- the error names the failing checks: `<record> is in zone specpulse.ai, whose settings are not live, failing:
  <check names> (...)`. A name is the entrypoint and what was compared: `entrypoints_exact`, `bot_fight_mode_off`,
  `ratelimit_enabled`, `ratelimit_expression`, `config_param_bic`, and so on;
- `readback "$plan_dir/now.json"` (the preamble above) shows what Cloudflare has, against step 3's values;
- a plan that passes shows the checks, the failing ones and the live rules as the output `specpulse_zone_live`.

To clear drift in what `specpulse-zone.tf` sets, run step 2's targeted, saved settings plan again. Its `tofu show`
must hold only the drifted settings, changed back to the reviewed values. Apply that file, then read back as in step
3. An entrypoint the module does not declare is not cleared that way. It is a STOP, as in step 2: the owner decides,
then a reviewed migration.

## Empty-database bootstrap (rebuild from current Git)

Current Git no longer carries `KC_BOOTSTRAP_ADMIN_*` (the retirement commit removed it), and Keycloak creates its
bootstrap client only on the FIRST start against an empty database: a start without the variables initialises `master`
with no `sp-install`, and adding the variables afterwards does nothing.

**This is for an empty identity database only.** If the `control` or `customers` volumes still hold data, the registry
maps customers to realms that the empty database does not have: that is a restore of the matched set (phase 2.5), not
this procedure. Do not point retained volumes at a freshly initialised Keycloak.

**First-start gate.** The reverted manifest must already be what Flux reconciles BEFORE Keycloak can first start on the
empty database:

1. Open and merge the PR that reverts the retirement commit (one commit, only `keycloak.yaml`: it restores
   `KC_BOOTSTRAP_ADMIN_*` and `KC_LOG_LEVEL=info`). Confirm Flux has it:
   `kubectl --context admin@ai -n flux-system get kustomization specpulse-hosted-identity -o jsonpath='{.status.lastAppliedRevision}'`
   names the merge commit, and `K get deploy identity -o yaml | grep KC_BOOTSTRAP_ADMIN_CLIENT_ID` finds it. While
   rebuilding, keep Keycloak at zero replicas in Git (below) until this is true and the database is empty.
2. Only then let Keycloak start (replicas back to 1), and watch the first start: `K logs deploy/identity` shows the
   migration and no error.
3. Bump the Job: rename `install-r1` to `install-r2` in `kubernetes/apps/specpulse-hosted/install/job.yaml` (reviewed
   commit; the force annotation replaces an edited immutable Job, so never edit `install-r1` in place). The keys and
   the install credential are the ORIGINAL ones: an interrupted install is retried with them only.
4. `K get job` until `install-r2` is `Complete`.
5. If the app pod was scaled down for the rebuild or the reset, restore it to 1 replica by a commit (resume order in
   "Maintenance scale-down"), wait for 2/2 Ready, and wait for the worker to create `sp-login`
   (`K exec $P -c postgres -- psql -U postgres -d identity -Atc "select count(*) from realm where name='sp-login'"`
   becomes `1`; the worker needs the app pod up). Only then run the pre-retirement checks; then re-apply the retirement
   commit.

**Already initialised without `sp-install`** (Keycloak started from retired Git on the empty database; check 1 cannot
run because no install client exists, and the Job fails on 401): confirm the database holds nothing of value
(`K exec <primary> -c postgres -- psql -U postgres -d identity -c "select name from realm"` lists only `master`, no
`sp-` realm), then reset it. Scale Keycloak to 0 in Git (see "Maintenance scale-down"), then:

```sh
K exec <primary> -c postgres -- psql -U postgres -d identity -c "DROP SCHEMA public CASCADE; CREATE SCHEMA public AUTHORIZATION identity;"
```

and continue at step 1 above (the revert must be in Git before Keycloak is scaled back up; after the replacement Job
completes, steps 4 and 5 apply: the app returns to 1 replica by a commit and `sp-login` must exist before any check). If a real realm exists,
stop: that is a recovery decision for the owner, not a reset.

## The `customers` claim grows to 80Gi (2026-12-26)

The claim grows from 60Gi to 80Gi before the move of the one workspace to PostgreSQL. 49.9 of 58.9 GiB were used
(85%). The move keeps a checked copy of the 3.93 GB workspace file on this volume, beside the old file, and a
refresh's `check` must still fit afterwards (`pvc.yaml`). A claim never shrinks. Trident grows the volume online.

### After the merge

Read these; nothing is done by hand, and no pod is restarted for it. **The move does not start until the first two
hold**: the claim grows to make room for it, and on the old size the move's copy leaves a refresh's `check` no room.

- The PVC's `status.capacity` shows 80Gi (`kubectl -n specpulse-hosted get pvc customers -o yaml`).
- `kubelet_volume_stats_capacity_bytes{namespace="specpulse-hosted",persistentvolumeclaim="customers"}` has grown
  from the 58.9 GiB of the 60Gi claim to about 78.5 GiB. It is the size of the filesystem, so it never equals 80Gi;
  78.5 is an estimate from the overhead at 60Gi, and `pvc.yaml` takes the measured figure once it is known.
- While a `FileSystemResizePending` condition stands, both still show the old size. The filesystem normally grows
  online within minutes, with the pod running. A condition that is still there after that is not waited out: a
  scale to 0 only unmounts the volume, and nothing finishes the resize until the next pod mounts the claim. Read
  the claim's events and the logs of the `trident-node` pod on the node that has the volume.

## Updating the image

The hosted app and the standalone specpulse.chifor.me (`docs/runbooks/specpulse.md`) run the same
`registry.chifor.me/specpulse/specpulse` build, from specpulse `main`.
- **Before the roll, while the old digest still runs:** take a restore point of every workspace database. The first
  open after the roll migrates it, and there is no way back without this copy. `<label>` is the date and the new
  digest prefix, e.g. `20261214-d1c8efb8`:

  Use the SQLite online backup API. In the 0028 image SQLite 3.40.1 fails on
  `VACUUM INTO` because `token_spend.amount` is a generated column. Check that the
  workspace writers and provisioning are idle and the data volume has room for all copies.
  Substitute the label and the **old** last migration (for example `0028_model_accounts`).
  Output uses positions in sorted workspace-directory order to keep identities private.
  Compare the count with the known workspace inventory. If a copy fails, halt the release.

  **After a failed run:** the script compares every migration name before it creates anything, and a run that fails
  later removes the directory it made. Fix the cause it names, then run it again with the same label. Two cases can
  leave a directory that you must not use: the run says that its copies could NOT be removed, or it ends with neither
  its last line nor a message (a dropped connection). Then use a fresh label with a numeric retry suffix, for example
  `20261218-ca70b60e-2`, and delete the leftover directory once the new copies are verified. Never reuse a directory.
  The workspace copy and the identity copy (next bullet) of one attempt share a label: when one of them needs a fresh
  label, take both again under it.

  ```sh
  K exec -i deploy/specpulse-hosted -c web -- python -I - '<label>' '<old-last-migration>' <<'PY'
  from contextlib import closing
  import os, pathlib, re, shutil, sqlite3, sys

  label, expected = sys.argv[1:]
  if not re.fullmatch(r"[0-9]{8}-[0-9a-f]{8}(-[0-9]+)?", label):
      raise SystemExit("Check the backup label")


  def read(path):
      return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True))


  def last(db):
      return db.execute("SELECT max(name) FROM schema_migrations").fetchone()[0]


  workspaces = sorted(pathlib.Path("/data/workspaces").glob("sp-*"))
  if not workspaces:
      raise SystemExit("No workspaces found. Check the mount and inventory before upgrading.")
  for i, ws in enumerate(workspaces, 1):
      src = ws / "app.db"
      if ws.is_symlink() or src.is_symlink() or not src.is_file():
          raise SystemExit(f"Check workspace database {i}. Nothing was created")
      with read(src) as db:
          if last(db) != expected:
              raise SystemExit(f"Workspace {i} has an unexpected migration. Nothing was created")
  os.umask(0o077)
  out = pathlib.Path("/data/.pre-roll-" + label)
  try:
      out.mkdir(mode=0o700)
  except FileExistsError:
      raise SystemExit("This label has a directory already, which was left as it is. Use a fresh label") from None
  try:
      out.chmod(0o700)
      for i, ws in enumerate(workspaces, 1):
          dst = out / (ws.name + ".db")
          with read(ws / "app.db") as db, closing(sqlite3.connect(dst)) as copy:
              db.backup(copy, pages=512)
          with read(dst) as copy:
              migration = last(copy)
              if migration != expected:
                  raise SystemExit(f"Workspace {i} has an unexpected migration")
              if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                  raise SystemExit(f"Workspace {i} failed integrity check")
              print(i, "ok", migration)
  except BaseException as error:
      shutil.rmtree(out, ignore_errors=True)
      cause = error if isinstance(error, SystemExit) else type(error).__name__
      raise SystemExit(f"{cause}. This run's copies {'could NOT be' if out.exists() else 'were'} removed") from None
  print("Verified workspace copies", len(workspaces))
  PY
  ```

  Each workspace must print `ok` and the old build's last migration, and the last line must be
  `Verified workspace copies` with their count, or don't roll. The copy is a dotfile directory
  at the data root, which the app never lists. Restore one workspace with web stopped ("Maintenance scale-down"):
  copy it over that workspace's `app.db` and delete its `app.db-wal` and `app.db-shm`. Delete the directory once the
  next roll is verified. After the phase 2.5 drill passes, the encrypted backup is the durable restore point;
  this copy is only for the roll.
- **When the roll carries an identity migration** (a new file under `src/specpulse/migrations/identity/` in the
  application), the procedure above is not enough: it copies the workspace databases only. `web` and `provision` both
  migrate `/control/identity.db` as they start, before anyone opens a page. Take this second restore point as well,
  with the same label and under the same rules. Substitute the **old** last identity migration (for example
  `0001_identity`):

  ```sh
  K exec -i deploy/specpulse-hosted -c web -- python -I - '<label>' '<old-last-identity-migration>' <<'PY'
  from contextlib import closing
  import os, pathlib, re, shutil, sqlite3, sys

  label, expected = sys.argv[1:]
  if not re.fullmatch(r"[0-9]{8}-[0-9a-f]{8}(-[0-9]+)?", label):
      raise SystemExit("Check the backup label")


  def read(path):
      return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True))


  def last(db):
      return db.execute("SELECT max(name) FROM schema_migrations").fetchone()[0]


  src = pathlib.Path("/control/identity.db")
  if src.is_symlink() or not src.is_file():
      raise SystemExit("Check the identity database. Nothing was created")
  with read(src) as db:
      if last(db) != expected:
          raise SystemExit("The identity database has an unexpected migration. Nothing was created")
  if shutil.disk_usage("/control").free < 4 * src.stat().st_size:
      raise SystemExit("Not enough room on the control volume. Nothing was created")
  os.umask(0o077)
  out = pathlib.Path("/control/.pre-roll-" + label)
  try:
      out.mkdir(mode=0o700)
  except FileExistsError:
      raise SystemExit("This label has a directory already, which was left as it is. Use a fresh label") from None
  try:
      out.chmod(0o700)
      dst = out / "identity.db"
      with read(src) as db, closing(sqlite3.connect(dst)) as copy:
          db.backup(copy, pages=512)
      with read(dst) as copy:
          migration = last(copy)
          if migration != expected:
              raise SystemExit("The identity copy has an unexpected migration")
          if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
              raise SystemExit("The identity copy failed its integrity check")
          if copy.execute("PRAGMA foreign_key_check").fetchall():
              raise SystemExit("The identity copy failed its foreign key check")
          members = copy.execute("SELECT count(*) FROM members").fetchone()[0]
  except BaseException as error:
      shutil.rmtree(out, ignore_errors=True)
      cause = error if isinstance(error, SystemExit) else type(error).__name__
      raise SystemExit(f"{cause}. This run's copy {'could NOT be' if out.exists() else 'was'} removed") from None
  print("identity ok", migration, "members", members)
  PY
  ```

  It must print `identity ok` and the old build's last identity migration, or don't roll. It checks the name before it
  creates anything, and "After a failed run" above holds here too. `web` has `/control` mounted
  writable, and the copy stays on that volume in an owner-only dot directory. The app opens only the one file
  `/control/identity.db` there. The copy holds members and encrypted sign-in tickets: never take it off the volume.
  Restore it only with the app stopped ("Maintenance scale-down"): copy it over `/control/identity.db`, delete
  `identity.db-wal` and `identity.db-shm`, and delete every row of `tickets`, so that no sign-in from before the copy
  comes back and everyone signs in again. Delete the directory once the next roll is verified.
- **Pins:** change the digest in `app/deployment.yaml`, in all three places: `prepare`, `web` and `provision`. Update
  `IMAGE` in `scripts/tests/test_specpulse_hosted_phase2.py` to match, and the digest in
  `registry-copy/kustomization.yaml` in the same commit: the nightly copy of the registry reads it with the site's own
  image, and `scripts/tests/test_specpulse_hosted_registry_copy.py` fails while the two differ.
- **Never the install Job.** `install/job.yaml` keeps the digest it ran with. It carries the force annotation, so a
  template edit replaces it, and a replaced Job re-runs the one-time installer against a database that no longer has
  `sp-install`. A deliberate re-run is a new Job name ("Empty-database bootstrap").
- **Migrations:** each workspace's `app.db` migrates on its first open after the roll (`provision_storage`). A newer
  build never runs on an older schema; going back to an older digest after a workspace has migrated needs that
  workspace restored from before the roll.
- **Check after the roll:** 2/2 Ready, 0 restarts, `/login` 200 from the LAN, and each workspace's `schema_migrations`
  ends at the build's last migration after its next open.
  - Since 2026-12-20, the pod must STAY 2/2 Ready for at least 2 minutes, with `provision`'s restart count still 0.
    `provision` has no probe: it is Ready as soon as it starts, and a startup failure shows only as a restart seconds
    later ("Incident 2026-12-20").
  - The in-pod data checks on `web` cannot see that failure.

2026-12-14: moved from `1a3ff73e` (specpulse `00da414`, migrations to 0020) to `d1c8efb8` (`365ede0`, to 0022). That is
the standalone's build, so its data can be cloned into the kartra.com workspace without a schema change.
The restore point was taken at 20:31Z, before the merge: `/data/.pre-roll-20261214-d1c8efb8`, one workspace, `ok` at
`0020_validation_call_outcome`.

2026-12-15: moved from `d1c8efb8` to `8f9983e2` (specpulse `be42f89`, #116 to #120, publish run 191266, migrations to
0025), the same build as the standalone's at the same time. 0023 to 0025 are additive: new tables, and new columns
with defaults. 0023 creates a setup row only for a new hosted workspace, so the kartra.com workspace keeps its
configuration. Before the merge, with no run or job in progress, the restore point
`/data/.pre-roll-20261215-8f9983e2` was taken: one workspace, `ok` at `0022_validation_sources`. Going back to
`d1c8efb8` needs that workspace restored from it.

2026-12-15, 19:47Z (#2411, merge `992245d5`): moved from `8f9983e2` to `76773348` (specpulse `fa49a87`, #122, publish
run 192774). It is the standalone's build in the same PR.
- No migration: the schema stays at 0025, so no restore point was taken. Going back is a re-pin of `8f9983e2`.
- New in this build:
  - The `web` binds its port, then writes the root mark (`/tmp/specpulse-root-mark`, on the `tmp-web` emptyDir),
    then serves. If it can neither write the mark nor remove an earlier one, it does not serve.
  - `secret-set` and `secret-check` refuse a mounted root that does not match the mark.
  - A failed request prints `Request failed <Type> <route>` on the web's stderr.
- Checked after the roll. The times say which event each one records:
  - `specpulse-hosted-app` began reconciling `992245d5` at 19:48:49Z (its `Progressing` transition).
  - The new pod's `startTime` was 19:49:20Z: 2/2 Ready, 0 restarts, both containers on `76773348`.
  - The Kustomization turned Ready at 19:49:30Z, after its health check saw that pod.
  - `secret-check` printed `github_token 310274 readable` and exited 0. That also shows that the mark exists and
    matches.
  - Anonymous `/` answered 303 to `/login`, and the sign-in page 200.
  - The edge logged no 5xx on specpulse.ai or auth.specpulse.ai.
  - The web's stderr had no line, so no `Request failed` and no `Root mark unavailable`.
- The standalone's roll ran in parallel:
  - its `apps` Kustomization began at 19:48:17Z;
  - its new pod's `startTime` was 19:48:22Z;
  - after the `backup` init container, its app container started at 19:50:42Z.

  In that Recreate gap, 7 requests got a 502 at the edge, the first at 19:49:00Z and the last at 19:50:26Z.
- One unplanned exec, before the roll: at about 18:45Z, a guard bug in an operator's check script ran `python -m
  specpulse.hosted secret-check <realm>` in the `be42f89` `web` container. That build exits 2 for any command but
  `web`, `provision` and `install`, before it reads anything, so nothing was read or changed.

2026-12-18 (owner: "release the latest specpulse version (the one that runs in specpulse.chifor.me) to
specpulse.ai"): moved from `76773348` to `85cf3cb1` (specpulse `51db230b`, #123 to #140, publish run 196708), the
standalone's build since its 0028 upgrade that day.
- Migrations 0026 to 0028 run on each workspace's next open:
  - 0026 `page_access`, empty.
  - 0027 the monthly API budget. It starts inactive and records the past billed calls.
  - 0028 model accounts and the token ledger. The ceiling starts at no limit. The legacy seat is kept: the
    kartra.com workspace's judgement seat is `router`, so the `router` method stays enabled and its seats file is
    still used. That workspace has no `workspace_connections` row, so no account is imported.
- `src/specpulse/hosted` and `compose.hosted.yaml` are unchanged between the two builds, so the env and the Secrets stay as
  they are. `SP_ROUTER_ORIGIN` stays unset here: setting it would offer router route discovery to every workspace
  admin of the public app. That would be a separate decision.
- The restore point is taken before the merge, as above: `/data/.pre-roll-20261218-85cf3cb1`. Going back to
  `76773348` needs the workspace restored from it, plus reconciling any usage recorded since (0028's note in specpulse
  `docs/hosted.md`).

2026-12-20 (owner: "merge the new data from specpulse.chifor.me to specpulse.ai"; the data needs the same schema on both
sides): moved from `cfe62ea9` (specpulse `76908a29`, #148, the hosted login) to `73d75774` (specpulse `d779d66b`, #152,
publish run 199860). That is the standalone's build since its roll at 16:23Z the same day (#2541), and it contains
`76908a29`.
- Migrations 0029 and 0030 run on each workspace's next open. Both are additive: the Quality tables and two views.
  0029 also inserts `page_access ('quality', 'off')`, so the Quality page stays off until a workspace admin turns it on.
- `src/specpulse/hosted` and `compose.hosted.yaml` are unchanged between the two builds, so the env and the Secrets
  stay as they are.
- From #150 on, a scheduled occurrence verifies evidence without model calls by default. The kartra.com workspace's
  schedule is off (paused 2026-12-18), so nothing changes for it.
- The restore point is taken before the merge, as above: `/data/.pre-roll-20261220-73d75774`, ending at
  `0028_model_accounts`. Going back to `cfe62ea9` needs the workspace restored from it.
- The roll was the app's first start since the Keycloak 26.8.3 upgrade that afternoon. `provision` could not start,
  and the site returned 503 from 17:39:44Z to 17:56Z. The image was not the cause. See "Incident 2026-12-20" under
  "Keycloak administration".
- The in-pod data checks on `web` at 17:45Z passed, during the outage, so they cannot see it:
  - the workspace on 0030 (both migrations applied at 17:40:21Z), integrity ok;
  - 29 runs, with the Quality tables empty and `page_access` `quality` off;
  - `github_token` readable;
  - `probe router: passed`.
- The readiness checks found the outage: `provision` had 6 restarts by 17:45:49Z, and `/login` returned 503 on the
  LAN and publicly.

2026-12-20, evening (operator's go for the kartra.com refresh, which needs one image on both sides): moved from
`73d75774` to `16e7e3c0` (specpulse `1abd7ac5`, #155, publish run 200209). That is the standalone's build since its
roll at 20:55Z the same day (#2561). It adds three specpulse PRs: #153 (router discovery), #154 (the provision worker's
start check) and #155 (the Quality pages).
- No migration: the schema stays at 0030. `compose.hosted.yaml` changes only in a comment, and in
  `src/specpulse/hosted` only `__main__.py` and `provision.py` change (both #154). So the env and the Secrets stay as
  they are.
- From #154 on, `provision` refuses to start unless its own token carries `create-realm` and an admin read answers 200
  (`Denied` or `AdminApiAudienceMissing` otherwise; see "Incident 2026-12-20: provision could not start after the
  Keycloak 26.8.3 upgrade" under "Keycloak administration"). In `__main__.py`, #154 changes one call on the worker's
  start path, `admin.authenticate()` to `admin.authenticate(require_grant=True)`, and adds a comment. Checked before
  the merge, at 21:38Z: `16e7e3c0`'s own `provision.py`, run in the `provision` container with its credential, passed
  that exact call (`create-realm` true, `kc-admin-api` in the scope, `/admin/serverinfo` 200). The first start of the
  new image is still the full test, so the roll is watched and a re-pin is ready.
- The restore point is taken before the merge, as above: `/data/.pre-roll-20261220-16e7e3c0`, `ok` at
  `0030_repository_quality`.
- Going back to `73d75774` is a re-pin, because nothing `16e7e3c0` writes is new to the older build: no migration, and
  no new table or settings field. The re-pin PR also reverts `IMAGE` in `scripts/tests/test_specpulse_hosted_phase2.py`,
  or its CI fails. The restore point covers a data problem.

2026-12-23 (owner: "Release the latest version, including the database changes (new runs and features) of
specpulse.chifor.me to specpulse.ai"): moved from `16e7e3c0` (specpulse `1abd7ac5`, #155) to `80bb608e` (specpulse
`682200b2`, #157 to #183, publish run 206621). That is the standalone's build since its roll at 15:08Z the same day
(ailab #2635). The data refresh that follows needs one image on both sides.
- Migrations 0031 to 0035 run on each workspace's next open. All are additive:
  - 0031 `quality_receipts` and `quality_poll`;
  - 0032 `quality_defaults`, one row (`risk` when the workspace has runs);
  - 0033 Metrics MCP: `mcp_config` (one row, `enabled` 0), `mcp_keys`, `mcp_step_up`, `mcp_audit` and
    `metric_publications`, with three triggers on `settings` that disable MCP when the repository sources change;
  - 0034 MCP viewer access: two columns on `mcp_keys`, one on `mcp_config`, and triggers on `users`, `mcp_config` and
    `mcp_keys` that end personal keys. Its one `UPDATE` widens the grants only of an untouched, disabled policy;
  - 0035 the index `test_results_file` on `test_results(set_id, file, n)`.
- `compose.hosted.yaml` is unchanged. In `src/specpulse/hosted`, only `gateway.py` changes:
  - it installs the server plugins (Metrics MCP, at `/mcp`) on the hosted app;
  - it keeps the broker's `auth_time`, which MCP's administrative actions require to be under five minutes old.
- **Metrics MCP stays unavailable on specpulse.ai.** No keyring is mounted (`SPECPULSE_MCP_KEYS_FILE` is unset), and
  specpulse `docs/mcp.md` says a missing keyring at startup leaves MCP unavailable. Each workspace's `mcp_config` also
  starts disabled. Offering MCP on the public app means a keyring Secret, the env and a workspace admin's switch: a
  separate decision.
  - **Superseded the same evening** by ailab #2645. The owner decided to enable it, so the keyring and env now exist (see
    "Secrets" at the top). The checks below were the state between the two PRs. Without a keyring `lifespan` returns
    before building the server, so it logs nothing and `/mcp` answers 404. The line `Metrics MCP unavailable` means
    something else: a keyring is installed but the server failed to build.
  - **Checked after the roll:**
    - `POST /mcp` from the LAN does not answer 2xx;
    - each workspace's `mcp_config` has `enabled` 0 and `mcp_keys` is empty.
  - **After #2645's roll, check instead:**
    - the pod carries `ailab.io/config-revision` 4, and the web log has no `Metrics MCP unavailable` line;
    - `POST /mcp` with no credential, through the edge (`https://specpulse.ai` resolved to the VIP .51), answers 401,
      not 404, as the standalone does. Sent straight to the pod, without the edge's headers, it answers 403;
    - Settings -> Metrics MCP no longer shows "Server setup required".
- The restore point was taken before the merge, as above: `/data/.pre-roll-20261223-80bb608e`, `ok` at
  `0030_repository_quality` (15:58:33Z; 3,112,517,632 B, sha256 `948b7053…`). The hosted app was idle: no run,
  request, lease or open Quality job, and all 13 members `ready`.
- **Going back to `16e7e3c0`** needs EVERY workspace restored from the restore point, because the migrations run on
  each one's next open. Today that is one workspace, kartra.com.
- **`customers` grows from 40Gi to 60Gi** in the same PR, for the refresh's free-space check (`pvc.yaml`). A rollback
  does not undo it: a claim never shrinks, so `pvc.yaml` stays at its current size in any re-pin PR and is
  never lowered (80Gi since 2026-12-26: "The `customers` claim grows to 80Gi").

2026-12-24: moves from `80bb608e` (specpulse `682200b2`, publish run 206621) to `534a11a7` (specpulse `f3175eb3`, #181,
#184, #186 to #188, #190, #194, #195 and #198, publish run 208102). That is the standalone's build once its second
roll (ailab #2650) is verified: the hosted site takes both of the standalone's rolls in one, so it restarts once.
**Do not merge the hosted roll before that.** Use `no-automerge` to hold it. The merge restarts the site
(Recreate): visitors see 503 until the new pod is Ready.
- SQLite stays the only store. The build rewrites statements so that they will mean the same on PostgreSQL (application
  issue #168) and fixes the run-deadline message (#181). `compose.hosted.yaml` is unchanged, so the env and the Secrets
  stay as they are. In `src/specpulse/hosted`, only the database statements and imports change.
- The second roll's two changes carry no migration and touch nothing under `src/specpulse/hosted`. #195 changes the
  Quality page only (the Feature sets table sorts and ends with a Score column, Quality over time starts with six
  pinned sets). #198 adds totals of floating-point amounts in Python where they are stored or compared with a
  budget. It rewrites no stored figure; a run's spend and the cost the seats report can differ from the former
  aggregates in their last bits from the next run on, and pages show amounts to the cent
  (`docs/runbooks/specpulse.md`, "Deploy the Quality page changes").
- **Two migrations. Neither is additive: each one rebuilds tables.** It copies the rows into a new table, drops the old
  one and renames the new one, in one transaction with its record. An interrupted one leaves the old state, and the
  same image retries it at the next start.
  - `0002_member_ids`, on `/control/identity.db`: `members` gets a stored `id` with the value of its row number.
    `web` and `provision` both open the database as they start. A lock file lets one of them migrate, and the other one
    finds it done.
  - `0036_row_ids`, on each workspace's `app.db`: `run_feature_sets` and `run_stages` get the same kind of `id`. The
    rows are the same and the former composite keys stay unique.
- **No visitor is needed for 0036.** About five seconds after its start, the scheduler of `web` opens every workspace
  that has a `ready` member of an admitted domain, one after the other, and migrates it. Any other workspace migrates
  when a member first opens it.
- **What users see meanwhile.** Readiness and the sign-in page do not wait for 0036. Signed-in pages do, and so does the
  last step of a sign-in: one lock covers all customers (`Workspaces` in `hosted/runtime.py`), so while one workspace
  migrates, every customer's signed-in requests wait. Today there is one workspace. The requests are delayed, not
  refused, unless the edge or the browser gives up first. With about 40 of them waiting, the web's worker threads are
  used up, and the sign-in page and `/healthz` wait too.
- **How long 0036 takes.** It reads and writes only its two tables, so the size of the rest of the file does not count.
  Measured with the real images on synthetic data, on a dev worker's disk that was busy at the time:

  | Synthetic workspace | Rows in `run_stages` + `run_feature_sets` | 0036 | Written |
  |---|---|---|---|
  | 40 runs (about today's size) | 520 + 1,600 | under 0.5 s | 5 MB |
  | 1,000 runs, in a 4.4 GB file (upper bound) | 13,000 + 100,000 | 34 to 36 s | 456 MB |
  | the same rows, on a memory disk | 13,000 + 100,000 | 2 to 8 s | 456 MB |

  The upper bound assumes 13 stages and 100 feature sets in every run, and 16 KiB of detail in every stage. The time is
  the disk's, so expect a second or so for the current workspace. The `customers` volume was not measured.
- **No probe stops 0036.** `web` has no liveness probe (`app/deployment.yaml`), so a `/healthz` that waits cannot get a
  started container killed. Two other probes read `/healthz`:

  | Probe of `web` | Period | Timeout | Failures | Budget (period x failures) | When it is used up |
  |---|---|---|---|---|---|
  | startup | 5 s | 3 s | 36 | 180 s | the container is killed and starts again |
  | readiness | 15 s | 5 s | 5 | 75 s | visitors see 503 until one check passes; the container runs on |

  The upper bound of 36 s fits inside both. The startup probe ends with its first success, normally before 0036 starts.
  If it had not succeeded by then, 36 s would still fit inside its 180 s. `provision` has no probe.
- **If `web` restarts during 0036 all the same** (its memory limit or the node, for example), restore nothing. The
  unfinished transaction is rolled back: the roll check below shows the workspace at `0035_manifest_files` with
  `run_id` as the first column. The next start tries again by itself after about five seconds.
  - Read the cause: the container's `Last State`, and the log of the run before:

    ```sh
    K describe pod -l app.kubernetes.io/name=specpulse-hosted
    K logs deploy/specpulse-hosted -c web --previous
    ```

  - Run the roll check a minute after the restart. If the workspace is at `0036_row_ids`, note the restart and its cause
    in the PR, count the two minutes below from that restart, and go on with the restart count at 1.
  - If the workspace is still at 0035, or `web` restarts a second time, do not let it loop: re-pin the old digest
    ("Going back" below). The old build runs on a workspace at 0035 or at 0036.

**Before the merge**, in this order, with the label `20261224-534a11a7` (use the real date):

1. Both of the standalone's rolls are verified (`docs/runbooks/specpulse.md`, "Deploy the first roll of the
   PostgreSQL preparation" and "Deploy the Quality page changes"), and the standalone runs `534a11a7`.
2. Run the roll check below and keep its output. Go on only if every `open work` line says `none`, the `stages` line
   counts no member as `reserved` or `linked`, and the volume lines show room: for the copies on `/data`, all the
   workspace databases once more plus 1 GiB. Expect about 4 GB for the kartra.com workspace: the refresh of 2026-12-23
   installed a copy of the standalone's larger file.
3. Take both restore points of this section under one label: the workspace databases, ending at `0035_manifest_files`,
   and the identity database, ending at `0001_identity`. This release needs both.
4. Run the roll check again, then the comparison below with the label of step 3 and the word `whole` after it. Go on
   only if all of this holds:
   - every `open work` line says `none` again, and no member is `reserved` or `linked`;
   - every line except the two `volume` lines equals the line of step 2: migrations, counts, digests and stages;
   - the comparison says `new 0`, `missing 0` and `changed 0` for every table, `RESULT no damage` and `WHOLE equal`. A
     `volatile:` line may be there (see the comparison).

   This shows that both restore points equal the live data at step 4, settings and accounts included. It does not cover
   what is written between step 4 and the start of the new pod. A restore still loses that, so the merge follows at
   once.
5. If anything in step 4 differs, do not merge. Something was written while the copies were made, so they are not a
   restore point for this roll: never restore from them. Repeat from step 2 with a fresh label (`-2`, then `-3`) for
   **both** copies. If `WHOLE differs` names `mcp_keys` each time, a Metrics MCP client is at work, and each use of a
   key is recorded there: have its owner pause it first. If any other table differs on every attempt with nobody
   acting, stop and do not merge: something writes it that this entry does not know. Name the table to the
   developers. The older pair stays until a newer pair has passed step 4. Then delete the older pair, both
   directories by their exact label:

   ```sh
   K exec deploy/specpulse-hosted -c web -- rm -r -- '/data/.pre-roll-<older-label>' '/control/.pre-roll-<older-label>'
   ```

   If step 2 shows no room for one more pair, delete the older pair first. The old build still runs on its own data, so
   nothing depends on that pair.
6. **Note in the PR** the output of step 4 and the label that passed it. Merge at once. If the merge waits, do step 5 as
   if something had differed.

**The roll check.** It only reads, and it runs before and after the roll. Workspaces are positions in sorted directory
order, as in the restore point. It prints no name, no identity and no path.

```sh
K exec -i deploy/specpulse-hosted -c web -- python -I - <<'PY'
from contextlib import closing
import hashlib, pathlib, shutil, sqlite3

OPEN = {
    "runs": "runs WHERE status='running'",
    "leases": "run_lease",
    "run requests": "run_requests WHERE state IN ('pending','started')",
    "validation requests": "validation_requests WHERE state IN ('pending','started')",
    "insight requests": "insight_requests WHERE state IN ('pending','started')",
    "test review requests": "test_review_requests WHERE state IN ('pending','started')",
    "schedule fires": "schedule_fires WHERE state='started'",
    "jobs": "jobs WHERE state IN ('queued','deferred','reserved','sent','received')",
    "validation calls": "validation_calls WHERE settled=0",
    "agent calls": "agent_calls WHERE state IN ('prepared','sent')",
    "token reservations": "token_spend WHERE state='held'",
    "quality jobs": "quality_jobs WHERE state IN ('queued','running') OR (state='failed' AND attempts<3)",
}


def read(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.execute("BEGIN")
    return closing(db)


def last(db):
    return db.execute("SELECT max(name) FROM schema_migrations").fetchone()[0]


def table(db, name, columns):
    first = db.execute(f"PRAGMA table_info({name})").fetchone()[1]
    rows = db.execute(f"SELECT rowid, {columns} FROM {name} ORDER BY rowid").fetchall()
    digest = hashlib.sha256(repr(rows).encode()).hexdigest()[:16]
    print(" ", name, first, len(rows), rows[-1][0] if rows else None, digest)


identity = pathlib.Path("/control/identity.db")
workspaces = [ws / "app.db" for ws in sorted(pathlib.Path("/data/workspaces").glob("sp-*"))]
for volume, files in (("/control", [identity]), ("/data", workspaces)):
    size = sum(f.stat().st_size for f in files if f.is_file())
    print("volume", volume, "free MiB", shutil.disk_usage(volume).free >> 20, "databases MiB", size >> 20)
with read(identity) as db:
    print("identity", last(db))
    table(db, "members", "subject")
    print("  stages", db.execute("SELECT stage, count(*) FROM members GROUP BY stage ORDER BY stage").fetchall())
for i, path in enumerate(workspaces, 1):
    with read(path) as db:
        print("workspace", i, last(db))
        table(db, "run_feature_sets", "run_id, key")
        table(db, "run_stages", "run_id, stage")
        counts = {name: db.execute("SELECT count(*) FROM " + rows).fetchone()[0] for name, rows in OPEN.items()}
        print("  open work", {name: n for name, n in counts.items() if n} or "none")
PY
```

Each table's line gives its first column, the row count, the largest row number, and a digest of every row's number and
key in the order of the row numbers. For `members` the key is the subject. After the migration the row number *is* the
stored `id`, so the same statement reads both states, and an equal digest shows that no row was lost, added or
renumbered.

**Is a run in progress in any workspace.** The roll check above opens each workspace's `app.db` file. A workspace
that moved to PostgreSQL ("PostgreSQL server for the workspace data", below) has no such file: where its directory
is still there, the roll check ends with an error at it and prints nothing for it or for the workspaces after it,
and where the directory is gone the roll check passes it over without a word. Its `open work`
lines, the waiting requests and the other counts among them, therefore **cover workspaces on their file only**, and
none of them says that a site with a workspace on PostgreSQL is idle. Whether a run is in progress is read with this
command instead, wherever an entry asks for it before a roll. It only reads, and it reads both kinds of workspace,
each through the application's own read-only opener and at the place the application itself would open:

```sh
K exec -i deploy/specpulse-hosted -c web -- python -I - <<'PY'
import logging, sys
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

logging.disable(logging.CRITICAL)  # no library line, so nothing that names a server or a workspace
ROOT = Path("/data/workspaces")
SQL = ("SELECT (SELECT count(*) FROM runs WHERE status = 'running'),"
       " (SELECT count(*) FROM run_lease),"
       " (SELECT count(*) FROM run_lease WHERE heartbeat_at >= ?),"
       " (SELECT count(*) FROM run_lease l WHERE NOT EXISTS"
       " (SELECT 1 FROM runs r WHERE r.id = l.run_id AND r.status = 'running'))")


def unknown(reason):
    print("UNKNOWN", reason)
    sys.exit(2)


try:
    from specpulse import store
    from specpulse.hosted import runtime
    from specpulse.pipeline import lease

    if not ROOT.is_dir():
        unknown("the workspaces directory is not there")
    realms = sorted({path.name for path in ROOT.iterdir() if path.name.startswith("sp-")} | set(runtime.servers()))
    since = lease._stamp(datetime.now(UTC) - timedelta(seconds=lease.STALE_AFTER_S))  # as the scheduler decides
except SystemExit:
    raise
except BaseException as exc:  # noqa: BLE001 - the answer is UNKNOWN, whatever it was
    unknown("setup " + type(exc).__name__)

kinds, failed, totals = Counter(), Counter(), [0, 0, 0, 0]
for realm in realms:
    try:
        found = runtime.database(ROOT, realm)  # the application's own target: the map, or the workspace's file
        store.refuse_fence(found)
        if store.missing_file(found):
            kinds["without database"] += 1
            continue
        with closing(store.connect_read_only(found, connect_timeout=10, auth_wait=0, statement_timeout=30,
                                             wait_limit=60)) as db:
            row = tuple(db.execute(SQL, (since,)).fetchone())
        if len(row) != 4 or not all(type(n) is int and n >= 0 for n in row):
            raise TypeError
        totals = [a + b for a, b in zip(totals, row)]
        kinds["file" if found.server is None else "postgresql"] += 1
    except BaseException as exc:  # noqa: BLE001 - one workspace that is not read makes the answer UNKNOWN
        failed[type(exc).__name__] += 1

read = kinds["postgresql"] + kinds["file"]
print(f"workspaces {len(realms)}: read {read} ({kinds['postgresql']} postgresql, {kinds['file']} file),"
      f" no database yet {kinds['without database']}, not read {sum(failed.values())}")
print("rows: running", totals[0], "leases", totals[1], "live leases", totals[2], "leases without a running run", totals[3])
if failed:
    unknown(f"{sum(failed.values())} of {len(realms)} workspaces not read ("
            + ", ".join(f"{name} x{n}" for name, n in sorted(failed.items())) + ")")
runs = totals[0] + totals[3]
print(f"RUNS {runs}" if runs else "NORUN")
sys.exit(1 if runs else 0)
PY
```

It prints three lines, counts only: no workspace name, path, host, role or message of an error, and logging is off
for the same reason. The first two lines are sums over all workspaces:

```text
workspaces 4: read 3 (2 postgresql, 1 file), no database yet 1, not read 0
rows: running 0 leases 0 live leases 0 leases without a running run 0
NORUN
```

The last line is the answer, and `kubectl exec` passes the exit code on:

| Last line | Exit code | Meaning |
|---|---|---|
| `NORUN` | 0 | Every workspace was read, and none has a run in progress. |
| `RUNS <n>` | 1 | Every workspace was read, and `n` runs are in progress over all of them. Do not roll. |
| `UNKNOWN <reason>` | 2 | Something could not be read. **It is never `NORUN`, whatever the other lines say: do not roll.** The reason is a count and the class names of the errors. |

- **In progress** is what the application itself counts as work in flight: a row of `runs` with the status
  `running`, and a row of `run_lease` that names no such run (somebody holds the workspace's one lease). The four
  counts of a workspace come from one statement.
- **`RUNS` with `live leases 0`** is a run whose process has not written its heartbeat for 120 seconds. It may be
  slow, or it may have died: a run that died keeps its row as `running` until the next run starts. Read again after
  two minutes. A run that is alive shows a live lease again; one that still shows none is stranded, and a roll
  while it is counted is the operator's decision with the developers, not `NORUN`.
- **Requests that wait** (`run_requests`, `schedule_fires` and the like) are not runs in progress, and this command
  does not count them. For a workspace on its file the roll check's `open work` line still shows them; for a
  workspace on PostgreSQL nothing in this runbook reads them.
- **What it touches:** for a workspace on its file, SQLite notes the reader in the lock file `app.db-shm`, as with
  every read-only check here. Nothing else is written, on either kind.
- **A workspaces directory that cannot be listed** is `UNKNOWN setup PermissionError`, never `NORUN`. The names
  are read with `iterdir()`, which raises when the directory cannot be read; they are the names that begin with
  `sp-`, files and directories alike. A workspace's own directory that cannot be opened is one workspace "not
  read", so `UNKNOWN` as well.
- **It depends on internals of the build that is deployed**, and before a roll that is the build the roll
  replaces, not the one it brings. It calls `runtime.servers()` and `runtime.database()`
  (`src/specpulse/hosted/runtime.py`), `store.refuse_fence`, `store.missing_file` and `store.connect_read_only`
  with its four keyword arguments (`src/specpulse/store/`), and `lease._stamp` and `lease.STALE_AFTER_S`
  (`src/specpulse/pipeline/lease.py`). **Verify it again for each pin:** in the application's repository,
  `git diff --stat <deployed commit> <new commit> -- src/specpulse/hosted/runtime.py src/specpulse/store
  src/specpulse/pipeline/lease.py` must print nothing. If it prints a file, the program is read against that
  change and tested on both builds before an entry points here. A name that is missing or different in the
  deployed build shows as `UNKNOWN setup <class>`, or as every workspace "not read", never as `NORUN`.
- **How it was verified for the roll from `a08c8596` to `6c503e1b`** (2027-01-02). That diff prints nothing: the
  three modules are the same in both builds. Importing `runtime` also loads the web application, where files
  under `src/specpulse/web/` differ between the two; the program calls nothing in them. The program was run on a
  checkout of each commit, in throwaway containers, against a PostgreSQL 17 server and file workspaces, with the
  same output on both: no run gives `NORUN`; a run in a workspace on PostgreSQL, and one in a workspace on its
  file, each give `RUNS 1`; a workspace whose database is another generation's gives `UNKNOWN`; the workspaces
  directory with mode 000 or 111, read as a user who is not root, gives `UNKNOWN setup PermissionError` with exit
  code 2, also while a run is in progress in a file workspace. Before that, on `6c503e1b` alone and with the
  names still read by `glob`: a stale and a missing lease, a lease without a run, and ten ways of a workspace
  that cannot be read, each of which gave `UNKNOWN`.
- **On the site itself** it was read once, on the deployed build (`a08c8596`), on 2027-01-02 at 08:45 UTC: one
  workspace read, on PostgreSQL, no rows, `NORUN`, exit code 0. That was the program as it stood before the
  names were read with `iterdir()`; the program above is read on the site again before the merge. Not exercised
  in the local test: `kubectl exec` itself, the image, TLS to the data server, the real role and its connection
  limit. Any of these failing gives `UNKNOWN`, which is then told to the developers with its reason.

**The comparison with the restore point.** It only reads. It takes the label of the pair, and looks up every row of the
copies, by its number, in the live databases: in `members`, and in each workspace's `run_feature_sets` and `run_stages`.
It compares every column except the new `id`, so it works before and after the migrations. It prints counts, row
numbers, table and column names, and digests, never a value. Workspaces are positions in the sorted names of the live
directories and the copies together.

**Before the merge, add the word `whole`**: the first line then ends in `'<label>' whole <<'PY'`. The script also reads
every table of every copy and of its live database, all rows and columns, and compares them by content. Both databases
must have the same last migration. Once one has migrated, the script answers `REFUSED`, because this part cannot tell
the migration's own changes from others. Never use it after the merge, when each setting saved is a difference by
design.

- **For a roll without an identity migration** only the workspace databases are copied. Add the word `workspaces` then:
  `'<label>' whole workspaces <<'PY'` before the merge, `'<label>' workspaces <<'PY'` after it. The identity database is
  not compared. Without the word, a label with no identity copy is refused, so a forgotten copy is noticed.
- The last lines are `WHOLE equal`, or `WHOLE differs` with the names of the tables, and then `RESULT`. The exit code is
  0 only if both are good. A row that is written again with the same content is no difference.
- The full-text index is compared through the tables that hold its content. `sqlite_sequence` is compared like any other
  table. `sqlite_stat1` and its like are left out: they hold the query planner's statistics, no data.
- Two tables change with nobody acting. The script prints a `volatile:` line when one differs, and the gate stays open:

  | Table | Who writes it | What a restore does to it |
  |---|---|---|
  | `tickets` (identity) | an open page renews its sign-in; a new ticket deletes expired ones | all go: sign in again |
  | `quality_poll` (workspace) | the scheduler: when to look next for a run's CI results | it looks again, early |

  If such a look finds new CI results, they are stored in other tables, and then `WHOLE differs` rightly.
- **It takes minutes and prints nothing until the end.** A synthetic workspace of 1.4 GB (2.3 million rows) took 38 and
  48 s with nothing in the file cache, on a dev worker's busy disk. Expect three to five minutes for the 4 GB of the
  kartra.com workspace; the `customers` volume was not measured. The site stays up: the script only reads, on one CPU of
  the two that `web` may use, so pages can be slower meanwhile.

```sh
K exec -i deploy/specpulse-hosted -c web -- python -I - '<label>' <<'PY'
from contextlib import closing
import hashlib, pathlib, re, sqlite3, sys

label, words = sys.argv[1], set(sys.argv[2:])
if words - {"whole", "workspaces"}:
    raise SystemExit("After the label come `whole`, `workspaces`, both or nothing")
whole, only = "whole" in words, "workspaces" in words
if not re.fullmatch(r"[0-9]{8}-[0-9a-f]{8}(-[0-9]+)?", label):
    raise SystemExit("Check the backup label")
identity = pathlib.Path("/control/.pre-roll-" + label) / "identity.db"
copies = {path.stem: path for path in pathlib.Path("/data/.pre-roll-" + label).glob("sp-*.db")}
live = {ws.name: ws / "app.db" for ws in pathlib.Path("/data/workspaces").glob("sp-*")}
if only and identity.exists():
    raise SystemExit("This label has an identity copy: leave out `workspaces`")
if not copies or not (only or identity.is_file()):
    raise SystemExit("This label does not have the restore points. `workspaces` is for one without an identity copy")
damage, unclear, differs = [], [], []
# Tables that the old build writes with nobody acting. They are compared and printed, and do not fail the gate.
# Keep this list short: a table needs a reason from the application's code.
VOLATILE = {
    "tickets",  # identity: an open page renews its sign-in ticket, and issuing a ticket deletes the expired ones
    "quality_poll",  # workspace: the time of the next automatic check of a run's CI results, up to every 10 minutes
}


def read(path, mode):
    db = sqlite3.connect(path.as_uri() + "?" + mode, uri=True)
    db.execute("BEGIN")
    return closing(db)


def last(db):
    return db.execute("SELECT max(name) FROM schema_migrations").fetchone()[0]


def columns(db, table):
    return [row[1] for row in db.execute(f"PRAGMA table_info({table})") if row[1] != "id"]


def span(ids):
    return f"{len(ids)} (rows {ids[0]} to {ids[-1]})" if ids else "0"


def compare(copy, db, table):
    names = columns(copy, table)
    if not names or set(names) - set(columns(db, table)):
        print(" ", table, "does not have the columns of the copy")
        damage.append(table)
        return
    query = f"SELECT rowid, {', '.join(names)} FROM {table} ORDER BY rowid"
    saved, now = copy.execute(query), db.execute(query)
    digests = hashlib.sha256(), hashlib.sha256()
    new, missing, changed, where, count = [], [], [], set(), 0
    top = copy.execute(f"SELECT max(rowid) FROM {table}").fetchone()[0] or 0
    runs = {run for run, in copy.execute("SELECT id FROM runs")} if "run_id" in names else set()
    misplaced = 0
    old, row = saved.fetchone(), now.fetchone()
    while old or row:
        if not old or (row and row[0] < old[0]):
            new.append(row[0])
            misplaced += row[0] <= top or (bool(runs) and row[1 + names.index("run_id")] in runs)
            row = now.fetchone()
            continue
        count += 1
        digests[0].update(repr(old).encode())
        if not row or old[0] < row[0]:
            missing.append(old[0])
        else:
            digests[1].update(repr(row).encode())
            if repr(old) != repr(row):
                changed.append(old[0])
                where.update(name for name, a, b in zip(names, old[1:], row[1:]) if repr(a) != repr(b))
            row = now.fetchone()
        old = saved.fetchone()
    print(" ", table, "copied", count, "digest in the copy", digests[0].hexdigest()[:16],
          "live", digests[1].hexdigest()[:16])
    print("    new", span(new), "missing", span(missing), "changed", span(changed), *sorted(where),
          "out of place", misplaced)
    if missing or changed:
        damage.append(table)
    if misplaced:
        unclear.append(table)


def tables(db):
    # Real tables and the shadow tables that hold a virtual table's content. sqlite_sequence counts as data: it keeps
    # used ids from coming back. sqlite_stat* is left out: only the query planner's statistics, rebuilt by a run.
    rows = db.execute("SELECT name, wr FROM pragma_table_list WHERE schema='main' AND type IN ('table','shadow')")
    return {name: wr for name, wr in rows if not name.startswith(("sqlite_stat", "sqlite_schema", "sqlite_temp"))}


def digest(db, query):
    count, total = 0, hashlib.sha256()
    for row in db.execute(query):
        count += 1
        total.update(repr(row).encode())
    return count, total.hexdigest()[:16]


def compare_whole(copy, db, where):
    queries = {"the schema": "SELECT type, name, tbl_name, sql FROM sqlite_schema "
                             "WHERE name NOT LIKE 'sqlite_stat%' ORDER BY type, name"}
    saved, now = tables(copy), tables(db)
    for table in sorted(saved.keys() & now.keys()):
        if saved[table]:  # WITHOUT ROWID: in the order of its primary key
            keys = [(row[5], row[1]) for row in copy.execute(f'PRAGMA table_info("{table}")') if row[5]]
            order = ", ".join(f'"{name}"' for _, name in sorted(keys))
            queries[table] = f'SELECT * FROM "{table}" ORDER BY {order}'
        else:
            queries[table] = f'SELECT rowid, * FROM "{table}" ORDER BY rowid'
    rows, total = 0, hashlib.sha256()
    for table, query in queries.items():
        old, new = digest(copy, query), digest(db, query)
        rows += old[0]
        total.update(repr((table, old)).encode())
        if old != new:
            kind = "volatile:" if table in VOLATILE else "whole:"
            print(" ", kind, table, "differs, rows", old[0], "->", new[0], "digest", old[1], "->", new[1])
            if table not in VOLATILE:
                differs.append(f"{where} {table}")
    print("  whole: read", len(queries) - 1, "tables and the schema,", rows, "rows, digest of the copy",
          total.hexdigest()[:16])


# immutable=1 reads the file of the copy alone, as a restore would, and creates nothing beside it.
if only:
    print("identity not compared")
else:
    with read(identity, "mode=ro&immutable=1") as copy, read(pathlib.Path("/control/identity.db"), "mode=ro") as db:
        print("identity", last(copy), "->", last(db))
        if whole and last(copy) != last(db):
            raise SystemExit("REFUSED: the live identity database has migrated. `whole` is for before the merge only")
        compare(copy, db, "members")
        if whole:
            compare_whole(copy, db, "identity")
for i, name in enumerate(sorted(copies.keys() | live.keys()), 1):
    if name not in copies:
        print("workspace", i, "is new since the copy")
        differs.append(f"workspace {i} (no copy)")
    elif name not in live or not live[name].is_file():
        print("workspace", i, "has a copy and no live database")
        damage.append(name)
        differs.append(f"workspace {i} (no live database)")
    else:
        with read(copies[name], "mode=ro&immutable=1") as copy, read(live[name], "mode=ro") as db:
            print("workspace", i, last(copy), "->", last(db))
            if whole and last(copy) != last(db):
                raise SystemExit(f"REFUSED: live workspace {i} has migrated. `whole` is for before the merge only")
            compare(copy, db, "run_feature_sets")
            compare(copy, db, "run_stages")
            if whole:
                compare_whole(copy, db, f"workspace {i}")
if whole:
    print(f"WHOLE differs: {len(differs)} table(s): {', '.join(differs)}" if differs else "WHOLE equal")
if damage:
    print("RESULT damage: something the copies hold is missing or changed")
    raise SystemExit(1)
if unclear:
    print("RESULT unclear: every copied row is there, unchanged, but new rows are out of place")
    raise SystemExit(1)
print("RESULT no damage: every copied row is there, unchanged")
raise SystemExit(1 if whole and differs else 0)
PY
```

**After the merge:**

- The pod is on the new digest in all three containers, and it stays 2/2 Ready with 0 restarts for at least 2 minutes:

  ```sh
  K get pod -l app.kubernetes.io/name=specpulse-hosted -o jsonpath='{range .items[*].status.initContainerStatuses[*]}{.name} {.imageID} {.restartCount}{"\n"}{end}{range .items[*].status.containerStatuses[*]}{.name} {.imageID} {.restartCount}{"\n"}{end}'
  ```

- Run the roll check again and compare it with the noted output:

  | Line | Before | After |
  |---|---|---|
  | `identity` | `0001_identity` | `0002_member_ids` |
  | `members` | first column `subject` | first column `id`, the same three values |
  | `workspace <n>` | `0035_manifest_files` | `0036_row_ids` |
  | `run_feature_sets`, `run_stages` | first column `run_id` | first column `id`, the same three values |

  - A workspace still at 0035 a minute after the start has not been opened. If it has a `ready` member, read the web log
    for `Workspace tick failed`. Otherwise it migrates when a member opens it: check it again then.
  - A count, a last row number or a digest that differs is **not yet damage**. The site takes requests from the moment
    it is Ready, and each sign-up and each run adds rows, so these values then differ by design. Do the next step.
- **Before any restore, tell new writes from damage.** Run the comparison with the label noted in the PR, on the running
  site. Run it when the roll check matches too: the digests of the roll check cover the keys only, the comparison covers
  every column.

  | Comparison | Meaning | What to do |
  |---|---|---|
  | `RESULT no damage`, every `new` is 0 | nothing was added to these tables since the copy | go on |
  | `RESULT no damage`, a `new` above 0, or a workspace `is new since the copy` | writes since the copy | note, go on |
  | `RESULT unclear` | a new row stands where a new sign-up or run does not put one | restore nothing, ask the owner |
  | `RESULT damage` | a row of the copy is missing or changed, or its table or database is gone | see below |
  | no `RESULT` line | the comparison was not made | restore nothing, find the cause, run it again |

  - Leave out the word `whole` here: it is for before the merge only.
  - *New rows* get numbers above the last one of the copy, and belong to runs that the copy does not have. The
    comparison checks both and counts the rows that break either rule as `out of place`. Note both outputs in the PR.
  - *`RESULT damage`:* the lines above it name the database, the table, the rows and the changed columns. With step 4
    passed, no run was open and every enrollment was finished, so the application itself does not change or delete these
    rows. Two acts by hand do: clearing a workspace's run history, and changing a member's `stage`. Rule both out with
    the owner. Only then is a restore authorised, and only of the database named ("Going back" below).
- `/login` answers 200 from the LAN. Sign in through the edge, then open the dashboard, **Runs** and the newest run's
  detail: its stages must stand in the order they ran.
- The web log has no `Request failed`, `Workspace tick failed` or `Root mark unavailable` line, and `provision`'s has no
  `Provisioning deferred` line.
- `POST /mcp` with no credential, through the edge, still answers 401.

**Going back to `80bb608e`:**

- **A re-pin alone is enough for a fault in the new build.** Put the old digest back in the three places, and in `IMAGE`
  in `scripts/tests/test_specpulse_hosted_phase2.py`. Leave both migrations in place. The old image was run on migrated
  copies of both databases: it starts, applies nothing, and reads and writes them. It reads a member's columns by name,
  it adds a member with a column list, and SQLite fills the `id`. The same holds for the two workspace tables. No row
  written since the roll is lost. Make the idle check first: this is a restart too.
- **The restore points are for damaged data only, and only after the comparison above printed `RESULT damage`** and the
  two acts by hand are ruled out. A digest that differs in the roll check is not enough. If the new pod does not stay
  up, re-pin first and run the comparison on the old build: it reads both states. A restore undoes everything since the
  copy: runs, settings and accounts in a workspace, and in the identity database every sign-up, the `new` rows of the
  comparison included. Restore only the database that is damaged, from the label noted in the PR, with the app at 0, as
  this section says for each. The pod for it is `scripts/specpulse-clone/helper.yaml`, which mounts both volumes and
  runs `80bb608e`.
  - Pin the image to run next BEFORE the app starts again: `534a11a7` migrates the restored copy once more, and
    `80bb608e` leaves it as it was.
  - After a workspace restore, give the workspace a fresh Metrics MCP `overrides` entry before MCP traffic is allowed
    ("Secrets" at the top): a key revoked since the copy would work again.
  - After an identity restore, compare the number of workspace directories with the number of customers. A customer who
    signed up since the copy has a workspace and a realm that no member points to: stop and decide.
- **A copy taken after the migration** (0036, 0002) opens in either image here. The hosted site has no staged restore:
  `/data/restore.db` and its history check belong to the standalone's chart. That check is why the standalone's old
  image refuses a 0036 backup. Never upload a hosted copy there with the old image pinned.
- The offline backup ("Offline backup and restore drill") records the image it ran with, and restores with that image.
- `scripts/specpulse-clone/` still names `80bb608e`. Its pod check refuses the new image, which is right: a data refresh
  after this roll needs its own reviewed change there first.

2026-12-24, the next roll: moves from `534a11a7` (specpulse `f3175eb3`, publish run 208102) to `84756564` (specpulse
`9f8441f8`, #197 and #206, publish run 208399). It is the standalone's build since ailab #2652
(`docs/runbooks/specpulse.md`, "Deploy the switch that stops new work"). Use `no-automerge` to hold it. The merge
restarts the site (Recreate): visitors see 503 until the new pod is Ready.
- **The rollback rule: before any image rollback, no workspace may be stopped.** This build brings a switch that stops
  new work in one workspace. Two triggers in the workspace's database enforce it under every image, and `534a11a7` has
  no command that turns it back. Follow "Going back to `534a11a7`" below **before** the PR that restores the digest is
  merged.
- #197 adds the `specpulse work` commands (`stop`, `drain`, `status`, `resume`, `interrupt`, `repair`; the application's
  `docs/operations.md`, section 16). **Nothing turns the switch in this roll**: the migration seeds it as not stopped.
- #206 redacts a text before it is cut to its length. It changes no schema.
- **One migration, `0037_work_state`, on each workspace's `app.db`.** It creates the table `work_state` with one row,
  and two triggers on `run_lease`. It rebuilds no table and rewrites no row, so the size of the file does not matter: it
  took 16 ms on a synthetic workspace of 1.4 GB, and the file did not grow. There is no identity migration.
- **When a workspace gets it:** as 0036 before it. About five seconds after its start, the scheduler of `web` opens
  every workspace with a `ready` member of an admitted domain, one after the other. A run that is due in one of them
  runs first and delays the next, unless a member opens that one. A workspace without such a member stays at 0036 until
  a member first opens it. It has no switch until then, so it cannot be stopped.
- `compose.hosted.yaml` is unchanged, so the env and the Secrets stay as they are. The standalone's `github-token` init
  container, which this build changes, has no counterpart here: the only init container is `prepare`, which makes a
  directory. A workspace's token is written by `secret-set` or in Settings ("While a workspace is stopped" below).

**Before the merge.** The six steps of the entry above apply, with the label `20261224-84756564` (use the real date) and
these changes. The roll check, the comparison and the scripts of "Updating the image" are used as they stand there.

1. The standalone runs `84756564` and its roll is verified.
2. Every workspace must be at `0036_row_ids` and the identity database at `0002_member_ids`. The first column of
   `members`, `run_feature_sets` and `run_stages` is `id` already.
3. Take the restore point of the workspace databases only, ending at `0036_row_ids`. The identity copy is for a roll
   that carries an identity migration, and this one does not.
4. Run the comparison with **both words**, `whole` and `workspaces`: the first line ends in
   `'<label>' whole workspaces <<'PY'`. It then prints `identity not compared`, and `WHOLE equal` speaks for the
   workspaces. Without `workspaces` it stops, because the label has no identity copy.
5. If anything differs, the fresh label is for the workspace copy alone. Delete the older copy with:

   ```sh
   K exec deploy/specpulse-hosted -c web -- sh -c 'rm -r -- "/data/.pre-roll-<older-label>"'
   ```

6. As above.

**After the merge:**

- The pod check of the entry above, on `84756564`: 2/2 Ready with 0 restarts for at least 2 minutes.
- Run the roll check again. Each `workspace` line now reads `0037_work_state`. Nothing else changes: `identity` stays at
  `0002_member_ids`, and every first column, count, last number and digest is the noted one. A workspace that no
  `ready` member has opened may still read `0036_row_ids`. For new rows and for any other difference, the rules of the
  entry above hold. The comparison, with the word `workspaces` and without `whole`, tells new rows from damage; with
  `whole` it now answers `REFUSED`.
- **Ask the switch of every workspace.** It only reads, and prints no path and no name. Each workspace has its position
  in sorted directory order, as in the roll check, and a mark: the first 12 hex digits of the SHA-256 of its directory's
  name. The mark is not the name, and the name cannot be read back from it. It stays the same when workspaces are added:

  ```sh
  K exec -i deploy/specpulse-hosted -c web -- python -I - <<'PY'
  from contextlib import closing
  import hashlib, pathlib, sqlite3, subprocess

  try:
      with closing(sqlite3.connect("file:/control/identity.db?mode=ro", uri=True)) as db:
          ready = {row[0] for row in db.execute("SELECT customer FROM members WHERE stage='ready'")}
  except sqlite3.Error:
      ready = None
  working, waiting, wrong = 0, 0, []
  for i, ws in enumerate(sorted(pathlib.Path("/data/workspaces").glob("sp-*")), 1):
      mark, path = hashlib.sha256(ws.name.encode()).hexdigest()[:12], ws / "app.db"
      try:
          with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
              last = db.execute("SELECT max(name) FROM schema_migrations").fetchone()[0]
      except sqlite3.Error as error:
          print("workspace", i, "mark", mark, "cannot be read:", type(error).__name__)
          wrong.append(f"workspace {i} cannot be read")
          continue
      print("workspace", i, "mark", mark, last)
      if last == "0036_row_ids":
          member = "unknown" if ready is None else "yes" if ws.name in ready else "no"
          print("  not migrated yet, ready member:", member)
          waiting += 1
          continue
      if last not in ("0037_work_state", "0038_release_policy"):
          wrong.append(f"workspace {i} newest migration {last}")
          continue
      try:
          done = subprocess.run(["specpulse", "work", "status", "--db", str(path)],
                                capture_output=True, text=True, timeout=120)
      except (OSError, subprocess.TimeoutExpired) as error:
          print("  work status failed:", type(error).__name__)
          wrong.append(f"workspace {i} work status failed")
          continue
      lines = done.stdout.replace(ws.name, mark).splitlines()
      errors = done.stderr.replace(ws.name, mark).splitlines()
      for line in [*lines, *errors, f"exit {done.returncode}"]:
          print(" ", line)
      seen = []
      if done.returncode not in (0, 1) or errors:
          seen.append(f"work status failed (exit {done.returncode})")
      elif lines[:1] != ["not stopped"]:
          seen.append("stopped" if lines and lines[0].startswith("stopped") else "unexpected first line")
      if seen in ([], ["stopped"]) and "triggers: intact" not in lines:
          seen.append("triggers not intact")
      if seen:
          wrong.append(f"workspace {i} " + ", ".join(seen))
      else:
          working += 1
  if not working + waiting + len(wrong):
      wrong.append("no workspace found")
  if wrong:
      print("SWITCH NOT all working:", "; ".join(wrong))
      raise SystemExit(1)
  print(f"SWITCH all working: {working} at 0037 or 0038, {waiting} not migrated yet")
  PY
  ```

  **The verdict is the last line and the script's own exit status.** `SWITCH all working: <n> at 0037 or 0038, <m> not
  migrated yet`, exit 0, is the only pass. `SWITCH NOT all working`, exit 1, names each other workspace and what was
  seen. No `SWITCH` line at all means that the check was not made: that is not a pass either.
  - A workspace at 0037 or 0038 passes only if `work status` ran, its first line is `not stopped`, and
    `triggers: intact` follows. `not drained` and the indented `exit 1`, the status of `work status` itself, are the
    ordinary state of a workspace that works: its 0 means stopped and idle. A run in progress shows as a `lease:` with
    its owner and a `running:` line.
  - A workspace still at 0036 prints `not migrated yet` and is counted apart. It has no switch, so it cannot be stopped.
    With `ready member: no`, leave it: it migrates when a member opens it.
- **When these checks count.** The scheduler opens the workspaces one after the other, and a run that is due in one
  delays the next. The web log has no line for the end of this first pass. In the rehearsal it began five seconds after
  the start and took about two seconds per small workspace with no run due. So the pass is over only when the switch
  check shows no `ready member: yes`, and the roll check shows no run in progress. Before that, a workspace at 0036 is
  no fault, and a 0 from the `grep -c` below proves nothing. Run both again then, and take those results. If a workspace
  stays at `ready member: yes` with no run in progress, read the web log for `Workspace tick failed`. A member of a
  domain that is no longer admitted also leaves it there.
- From Git Bash on Windows, a path given directly to `kubectl exec` is rewritten on the way (MSYS), for example
  `--db /data/specpulse.db`, and `work status` then answers "the database does not exist" with exit 2; wrapped, as
  `-- sh -c 'specpulse work status --db /data/specpulse.db'`, it arrives unchanged. The commands of this entry have
  their paths inside such a wrapped command or inside the script.
- The checks of `/login`, the pages, the logs and `/mcp` are those of the entry above. No page may say that work is
  stopped, and the web log must have no `Workspace tick skipped` line, so this must print 0 once the first pass is over:

  ```sh
  K logs deploy/specpulse-hosted -c web | grep -c 'Workspace tick skipped'
  ```

**While a workspace is stopped** (nobody stops one in this roll):

- The site stays up, but no run, check or Quality job starts in that workspace. A page that would queue one answers
  "Work is stopped for maintenance". The other workspaces work on. The web log says nothing about it: ask the switch.
- `secret-set` writes nothing, prints `error: work is stopped (specpulse work resume)` and exits 3. A secret that is
  already stored stays. Run the command again after the resume.

**If the web log has a `Workspace tick skipped` line** (it names the realm and says that it needs
`specpulse work repair`), a trigger is missing or changed in that workspace's database, and the switch would stop
nothing. So no run starts there, and `secret-set` exits 2. The line comes once per start of `web`; the other workspaces
work on. The switch check shows `triggers: NOT intact` under that workspace. The repair needs every process that writes
the database stopped:

1. Bring the app to 0 by its own commit ("Maintenance scale-down"), and check that its pod is gone.
2. Apply the helper pod (below).
3. Run the switch check **in the helper pod**, and take the mark of the workspace that shows `triggers: NOT intact`
   there. Do not use a mark or a position from before the stop.
4. Repair that workspace, with its mark for `<mark>`:

   ```sh
   K exec -i specpulse-clone-helper -- python -I - '<mark>' <<'PY'
   import hashlib, pathlib, subprocess, sys

   mark = sys.argv[1]
   hits = [ws for ws in pathlib.Path("/data/workspaces").glob("sp-*")
           if hashlib.sha256(ws.name.encode()).hexdigest()[:12] == mark]
   if len(hits) != 1:
       raise SystemExit(f"REFUSED: {len(hits)} workspaces have this mark; nothing was changed")
   command = ["specpulse", "work", "repair", "--processes-stopped", "--db", str(hits[0] / "app.db")]
   raise SystemExit(subprocess.run(command).returncode)
   PY
   ```

   It must print `created again:` with the names of the triggers, and exit 0. `REFUSED` means that not exactly one
   workspace has the mark, and that nothing was written. `both triggers were intact already` means that the mark was of
   another workspace, or that the repair ran before. It does no harm: the triggers are the same as before. The repair
   changes nothing else, the switch included.
5. Run the switch check in the helper pod again. Go on only on `SWITCH all working`.
6. Delete the helper pod (below). Then bring the app back to 1 by its own commit, and do the checks after the merge.

Find out what removed the triggers: nothing in the application does.

**The helper pod on this build's digest.** The repair and one way back below need it. It mounts the app's volumes, so
use it only with the app at 0. `scripts/specpulse-clone/helper.yaml` names an older image, which has no
`specpulse work`. From the repository's root:

```sh
D=sha256:847565644080a89a651fd3f22e8c8e1c5619d5db4425e7ecd6f52fa6b8998220
Y=$(sed "s|@sha256:[0-9a-f]*|@$D|" scripts/specpulse-clone/helper.yaml)
images=$(printf '%s\n' "$Y" | grep -cE '^ *(- )?image:')
pinned=$(printf '%s\n' "$Y" | grep -cE "^ *(- )?image: .*@$D")
digests=$(printf '%s\n' "$Y" | grep -o 'sha256:[0-9a-f]*' | sort -u)
if [ "$images" -lt 1 ] || [ "$pinned" != "$images" ] || [ "$digests" != "$D" ]; then
  echo "STOP: helper.yaml does not take this digest; nothing was applied"
elif ! printf '%s\n' "$Y" | K apply -f - ||
  ! K wait --for=condition=Ready pod/specpulse-clone-helper --timeout=300s; then
  echo "STOP: the helper pod is not ready"
elif [ "$(K get pod specpulse-clone-helper -o jsonpath='{.spec.containers[*].image}')" != \
  "registry.chifor.me/specpulse/specpulse@$D" ]; then
  echo "STOP: the helper pod runs another image"
else
  echo "HELPER ready on this build"
fi
```

Go on only on `HELPER ready on this build`. To run a script of this entry in the helper pod, put
`specpulse-clone-helper` in place of `deploy/specpulse-hosted -c web` in its first line. **Delete the pod before the app
starts again**, and wait until it is gone:

```sh
K delete pod specpulse-clone-helper --wait=true --timeout=300s
K get pod specpulse-clone-helper
```

The second command must answer `NotFound`.

**Going back to `534a11a7`:**

This list is for a new pod that runs. If it does not stay up, use the next list instead.

1. **On the running new pod**, ask the switch of every workspace (above).
2. Resume each workspace that the verdict calls `stopped`, with its mark for `<mark>`. Never choose it by its
   position: a workspace added since the check moves the positions, and the mark stays.

   ```sh
   K exec -i deploy/specpulse-hosted -c web -- python -I - '<mark>' <<'PY'
   import hashlib, pathlib, subprocess, sys

   mark = sys.argv[1]
   hits = [ws for ws in pathlib.Path("/data/workspaces").glob("sp-*")
           if hashlib.sha256(ws.name.encode()).hexdigest()[:12] == mark]
   if len(hits) != 1:
       raise SystemExit(f"REFUSED: {len(hits)} workspaces have this mark; nothing was changed")
   command = ["specpulse", "work", "resume", "--db", str(hits[0] / "app.db")]
   raise SystemExit(subprocess.run(command).returncode)
   PY
   ```

   It must print `work is resumed`, and exit 0. `REFUSED` means that not exactly one workspace has the mark, and that
   nothing was written. A scheduled run that was missed meanwhile is recorded as skipped and does not start.
3. Ask the switch again. **Go on only on `SWITCH all working`, exit 0.** Anything else stops the rollback: a workspace
   that could not be asked may be stopped. For `triggers not intact`, do the repair above first.
4. Make the idle check of the roll check. Then merge the PR that puts the old digest back in the three places, and in
   `IMAGE` in `scripts/tests/test_specpulse_hosted_phase2.py`. Leave 0037 in place.
5. Do the checks after the roll back (below).

**Going back when the new pod does not stay up:**

1. Bring the app to 0 with a commit that changes only `replicas: 1` to `replicas: 0` in `app/deployment.yaml`
   ("Maintenance scale-down", with its marker if visitors shall see the maintenance page). Do not use `kubectl scale`:
   Flux puts the replicas of Git back at its next reconcile, every 10 minutes, and the app would start beside the
   helper pod. With the commit merged, Flux keeps the app at 0 however long the next PR is open. Flux may still be
   waiting for the failed roll, for up to 20 minutes (the Kustomization's `timeout`).
2. Check that `specpulse-hosted-app` applied that commit, and that the app's pod is gone. This must print nothing:

   ```sh
   K get pod -l app.kubernetes.io/name=specpulse-hosted -o name
   ```

3. Apply the helper pod (above). Go on only on `HELPER ready on this build`.
4. Run the switch check in the helper pod.
5. Resume each workspace that its verdict calls `stopped`, in the helper pod, with the mark printed there. For
   `triggers not intact`, run the repair there too.
6. Run the switch check in the helper pod again. **Go on only on `SWITCH all working`, exit 0.**
7. Run the roll check in the helper pod and keep its output. All of it runs there, and so does the comparison: they read
   only the two volumes. With the app at 0 nothing is in progress: an `open work` line shows what the failed pod left,
   and is no reason to wait. The pod check, the web log, `/login`, the pages and `/mcp` need `web`: they come last.
8. Delete the helper pod and wait until it is gone (above).
9. Merge the PR that puts the old digest back, as in step 4 of the list above. The app stays at 0. Check that Flux
   applied it.
10. Bring the app back with a second commit that changes only `replicas: 0` to `replicas: 1`. Nothing else does it.
    Then do the checks after the roll back, and remove the marker if it was set.

**The checks after the roll back:** the pod check of the entry above, on `534a11a7`; the roll check, in which each
workspace keeps its migration; `/login`, the pages and `/mcp`; and a web log without `Workspace tick failed` and without
`IntegrityError`. The switch check does not run on `534a11a7`, which has no `specpulse work`.

- **On a workspace at 0037 that is not stopped**, `534a11a7` starts, applies nothing, takes the lease and writes its
  runs. It never reads `work_state`. No row written since the roll is lost.
- **On a workspace that is stopped**, `534a11a7` starts too, and `/healthz` answers 200, but no run starts there. A run
  that is due or requested is tried at every tick and stays undone. It leaves only
  `ERROR:specpulse.scheduler_process:scheduler: IntegrityError` in the web log, every few seconds, without the
  workspace. `specpulse work` is an unknown command there, and `secret-set` does not see the switch and stores. The cure
  is to pin `84756564` again, to resume as above and only then to go back. Never change the row or drop the triggers by
  hand.
- **The restore points** are for damaged data only, by the rules of the entry above. The hosted site has no staged
  restore, so no image compares migration histories here: `534a11a7` runs on a restored copy at 0036 or at 0037, and
  `84756564` applies 0037 to a copy at 0036, not stopped. A copy keeps the switch as it was when it was taken: after
  restoring one at 0037, ask the switch. The standalone's chart does compare: there `534a11a7` refuses a
  history that names `0037_work_state`. Never upload a hosted copy there with the old image pinned.
- `scripts/specpulse-clone/` still names `80bb608e`, as the entry above says.

2026-12-24, the third roll of the day (use the real date): moves from `84756564` (specpulse `9f8441f8`, publish run
208399) to `2aecf021` (specpulse `e7f24f84`, #205, #209, #210, #212 and #215; #185 is documents only). It is the
standalone's build since its own roll of this release (`docs/runbooks/specpulse.md`, "Deploy the migrations' own init
container"). Use `no-automerge` to hold it. The merge changes the digest in the Deployment's pod template, so it
restarts the site (Recreate): visitors see 503 until the new pod is Ready. On 2026-12-18, also without a migration, that
was 33 seconds ("2026-12-18 release verification"). A node that does not have the image yet must pull it first, with the
old pod already stopped, so it can take some minutes. The operator gives the users ten minutes' notice.
- **No migration**, neither for the workspaces (`0037_work_state`) nor for the identity database (`0002_member_ids`).
  There is no new setting, dependency, environment variable or Secret, and `compose.hosted.yaml` is unchanged.
- **#215 is the change that matters here.** Turning on Metrics MCP, saving its limits, and issuing or rotating a key
  need a sign-in of the last five minutes. For a change that goes through a review page, and for **Save settings**, an
  administrator with an older sign-in is now offered **Sign in again** instead of a bare refusal. It signs the session
  out, starts the ordinary Google sign-in (`POST /auth/again`) and returns to the page. **Generate key** in Access has
  no such offer: with an older sign-in it is refused as before. Each refusal writes one line to the web's stderr,
  `Metrics MCP refused: <check>`. It names the check and nothing of the request.
- **#209 does not reach this site, and it needs no init container for migrations.** #209 changes the standalone's chart.
  This Deployment is written by hand and runs `python -m specpulse.hosted`, which #209 does not touch:
  - `web` and `provision` each migrate `/control/identity.db` as they start. A lock file lets one of them do it.
  - Each workspace's `app.db` migrates when it is first opened, by the scheduler or by a member, after `web` serves. The
    startup probe normally has succeeded by then, and `web` has no liveness probe. New workspaces appear while the site
    runs, so a step before the start could not replace this.
  - `specpulse migrate` applies the workspace migrations to one named file. It does not know the identity database.
- #205 (`serve --role`, `specpulse worker`) is for `specpulse serve`, which this site does not run. #210 writes the code
  index in fewer calls, with the same rows in the same order. #212 gives two time limits a name and keeps their values.

**The restore points that lie on the volumes.** List them before the merge and note the output in the PR. It only reads,
and prints each directory with its size, never what is in it:

```sh
K exec -i deploy/specpulse-hosted -c web -- python -I - <<'PY'
import pathlib

total = 0
for root in ("/data/", "/control/"):
    for copy in sorted(pathlib.Path(root).glob(".pre-roll-*")):
        size = sum(file.stat().st_size for file in copy.rglob("*") if file.is_file())
        total += size
        print(copy, "MiB", size >> 20)
print("restore points in all, MiB", total >> 20)
PY
```

**Delete none of them without the owner's decision** (since then there is one: "Delete the old restore points"). The operator reported five older ones on `/data`, about 12 GB. The
PR lists them by name, as an open point for the owner. The rule above, "Delete the directory once the next roll is
verified", waits for that decision too. Only a failed copy of this same roll may go (step 5).

**Before the merge.** The six steps of the entry for `534a11a7` apply ("moves from `80bb608e`", above), with the label
`20261224-2aecf021` (use the real date) and these changes. The roll check, the comparison, the switch check and the
scripts of "Updating the image" are used as they stand there.

1. The standalone runs `2aecf021` and its roll is verified. List the restore points (above).
2. Every workspace must be at `0037_work_state` and the identity database at `0002_member_ids`. A workspace still at
   `0036_row_ids` has not been opened since the last roll, and the copy of step 3 refuses it: a member must open it
   first. Run the switch check of the entry above as well, and go on only on `SWITCH all working`.
3. Have the operator give the ten minutes' notice, and **let the ten minutes pass**: step 6 merges at once after the
   comparison, and the copy and the comparison can take less than that. Then take the restore point of the workspace
   databases only, ending at `0037_work_state`. This release has no identity migration.
4. Run the comparison with **both words**: the first line ends in `'<label>' whole workspaces <<'PY'`. Go on only on
   `RESULT no damage` and `WHOLE equal`.
5. If anything differs, take a fresh label for the workspace copy. Delete the older copy **of this roll only**, by its
   exact label, never one that the listing showed before step 3:

   ```sh
   K exec deploy/specpulse-hosted -c web -- sh -c 'rm -r -- "/data/.pre-roll-<older-label-of-this-roll>"'
   ```

6. As there: note the output of step 4 and the label in the PR, and merge at once.

**After the merge:**

- The pod check of the entry for `534a11a7`, on `2aecf021`: 2/2 Ready with 0 restarts for at least 2 minutes.
- Run the roll check again. **Nothing changes in this roll**: every migration, first column, count, last number and
  digest is the noted one. For new rows and for any other difference, the rules of that entry hold. The comparison,
  with the word `workspaces` and without `whole`, tells new rows from damage. `whole` does not answer `REFUSED` this
  time, because nothing migrated, but it is still for before the merge only: each setting saved since is a difference by
  design.
- Run the switch check again. Only `SWITCH all working` passes.
- The checks of `/login`, the pages, the logs and `/mcp` are those of the two entries above, the
  `Workspace tick skipped` count included.
- **The fresh sign-in of #215: the owner's step.** No command stands in for it. It needs a person who administers a
  workspace, in a browser, with a sign-in more than five minutes old. It needs no secret and changes nothing. The
  operator notes the time, asks the owner for steps 1 and 2, and reads the log of step 3:
  1. The operator notes the time first, in UTC, for step 3: `date -u +%Y-%m-%dT%H:%M:%SZ`. Then the owner opens
     **Settings**, **Plugins**, **Configure** at Metrics MCP. If MCP is enabled there, change one number under
     **Workspace limits** (it is not saved) and choose **Review limits**. If it is disabled, choose
     **Review and enable**, which only opens a page.
  2. The page must say **Sign in again**, and that nothing was changed. Choose **Cancel**. If the page says **Review
     changes** instead, the sign-in is not five minutes old yet: do not confirm. Choose **Cancel**, wait, and begin
     again.
  3. The operator reads the log of the container `web` in the pod of `deploy/specpulse-hosted`. The container
     `provision` never writes this line:

     ```sh
     K logs deploy/specpulse-hosted -c web --since-time='<the time noted in step 1>' | grep 'Metrics MCP refused'
     ```

     It must print `Metrics MCP refused: fresh_login` once for each time the page said **Sign in again** since the
     noted time. A try that reached **Review changes** was not refused and has no line. More lines than that are
     other administrators' refusals in the same minutes, and no fault. Another word after the colon names another
     check, which the application's `docs/mcp.md` explains ("Access and lifecycle"). No line at all, with the page
     shown, is a fault.
  4. If the owner wishes, choose **Sign in again** in place of **Cancel**: after the Google sign-in the browser
     must return to Metrics MCP in Settings. That changes the session only.

**Going back to `84756564`:**

- **A re-pin is enough, also when the new pod does not stay up.** Put the old digest back in the three places, and in
  `IMAGE` in `scripts/tests/test_specpulse_hosted_phase2.py`. Make the idle check of the roll check first if the pod
  runs: this is a restart too. If the pod does not stay up, Flux may still be waiting for the failed roll, for up to 20
  minutes (the Kustomization's `timeout`).
- **No workspace needs a resume first**, unlike in the entry above. `84756564` has the `specpulse work` commands too. A
  stopped workspace stays stopped under it, and it can resume it. So neither the helper pod nor the way over 0 replicas
  is needed.
- Both images have the same migrations, and this build stores nothing in a workspace that the older one cannot read. A
  sign-in that is under way carries one more field in its short-lived ticket, which `84756564` ignores: the browser then
  lands on the dashboard. **Sign in again** is gone after the re-pin. An administrator signs out and in instead.
- Then do the checks after the merge, on `84756564`, without the one for #215.
- **The restore point** is for damaged data only, by the rules of the entry for `534a11a7`. Either image runs on a copy
  at 0037. A copy keeps the switch as it was when it was taken: after a restore, ask the switch.
- `scripts/specpulse-clone/` still names `80bb608e`, as the entries above say.

2026-12-25 (use the real date): moves from `2aecf021` (specpulse `e7f24f84`, publish run 209596) to `b437c5ec`
(specpulse `993cb0d5`, publish run 210798). In between are #208, #219, #207, #196, #222, #199, #200, #201 and #202,
which change the application, and #213, #214, #221, #192, #203 and #223, which change documents, tests and CI. It is the
standalone's build since ailab #2666, which reached it in three rolls (`docs/runbooks/specpulse.md`, the sections about
#208, #207 and #199). This site takes them in one. Use `no-automerge` to hold the pull request. The operator merges it,
after ten minutes' notice to the users.

The merge restarts the site (Recreate): visitors see 503 until the new pod is Ready. On 2026-12-18 that was 33 seconds
("2026-12-18 release verification"). A node that does not have the image yet must pull it first, with the old pod
already stopped, so it can take some minutes. Expect the stop alone to take about 30 seconds. In a local run `provision`
did not react to the stop signal under either build, and the new pod starts only when Kubernetes has ended it after its
30 seconds.

- **One migration, `0038_release_policy`, on each workspace's `app.db`.** It creates the table `release_policy_file`
  with one row, `unknown`. It rebuilds no table and rewrites no row, so the size of the file does not matter: it took
  25 ms on a synthetic workspace of 1.3 GB, and the file grew by 4 KiB. **There is no identity migration**: the identity
  database stays at `0002_member_ids`.
- **When a workspace gets it:** as 0036 and 0037 before it. About five seconds after its start, the scheduler of `web`
  opens every workspace with a `ready` member of an admitted domain, one after the other. A run that is due in one of
  them runs first and delays the next, unless a member opens that one. A workspace without such a member stays at 0037
  until a member first opens it. That is no fault.
- **What a member sees meanwhile:** nothing but a request that waits that moment. The entry for `534a11a7` explains the
  lock ("What users see meanwhile"). An interrupted migration leaves the old state, and the next open tries again.
- There is no new setting, dependency, environment variable or Secret. `compose.hosted.yaml` gains one line,
  `stop_grace_period: 30s` for `web`. This Deployment sets no `terminationGracePeriodSeconds`, and the default of
  Kubernetes is the same 30 seconds.

**What each change means for this site:**

- **#208, the copy of the release policy file: only the empty table reaches this site.** The threads that fill it belong
  to `specpulse serve` and `specpulse worker`, which this site does not run. The row stays `unknown` in every workspace,
  and that is right here: the pages and the scheduler read the file beside the workspace's `app.db`
  (`app.db.release.json`), as before, if there is one.
- **#219 with #222, the Security column of Quality.** A feature set gets a percentage from the security scan reports
  that the analysed repository's own CI publishes, if the scan covers at least half of the set's code files. Only an
  artifact with `security-scan` in its name counts (also with `_`, a space or nothing in place of the hyphen). A set
  that has a complete policy result keeps that figure. Any other set shows a dash that says why. A workspace whose
  Quality page is off gets nothing.
  - **Nothing is calculated again at the start.** The pass that recalculates stored Security figures looks for figures
    that an older scoring rule made from a scan. `2aecf021` made none.
  - **Three things read a report:**
    - An analysis, at its end, for itself only: if it could read the CI inventory, and the report is published by then.
    - A Validation refresh (**Refresh CI results** on the Validation page, or a validation that reads CI again), for the
      newest analysis only.
    - The idle check, as follows.
  - A report belongs to the analysed commit. Where the workflow that publishes it skipped that commit, because only
    paths that it ignores changed, the report of the nearest earlier commit that it built is read.
  - **The idle check runs only in a workspace whose schedule is on**, on a scheduler pass that has nothing else to do.
    On means that the stored schedule is valid and not empty. The repository connection must be ready, work not stopped
    and the Quality page on. Each pass visits one analysis, among the newest one of each commit, for 32 commits at most.
    **It visits only an analysis that**
    - finished between one hour and 31 days ago, and is one of today's code, not one made as of a past date;
    - stored its Quality inputs at its end, with a CI inventory, and has no Quality report of its own from CI;
    - has its Quality figures calculated: the job is `done`.
  - **Any other analysis is not visited**, and most of these reasons are final. If it found no report at its own end,
    it then shows `report none` for good and gets no next visit, with the schedule on or off. Only a Validation refresh
    brings its report, and only while it is the newest analysis of the workspace. For an older one nothing does. The
    next analysis looks for the report of its own commit.
  - `2aecf021` has already set the next visit of each analysis that it visited, at most six hours ahead, so an idle
    workspace is through within about six hours.
  - **A report found is stored, and queues one calculation of that analysis's Quality figures.** It runs on a pass that
    has nothing else to do, **also where the schedule is off**, one per pass. The Quality page must be on and work not
    stopped. It makes no request to GitHub, and the repository connection need not be ready.
  - **In a workspace whose schedule is off, the column stays at its dashes** ("Not scanned: no security scan report was
    found for this revision"). A new analysis fills its own, if its report is published before it ends. For a report
    that comes later, a Validation refresh is needed. The kartra.com workspace's schedule was paused on 2026-12-18. The
    Security check below prints what it is now.
  - **What it asks of GitHub:** reads of CI runs and artifacts, with the workspace's stored token, over the HTTPS access
    the CI results already use. The limits hold for one try, and tries repeat: one end of an analysis, one refresh or
    one visit. In one try it downloads at most two artifacts of at most 32 MiB, and refuses a larger one unread. It
    lists the artifacts of at most four CI runs of a commit, follows at most two workflows to an earlier commit, and
    starts no request for the report after 20 seconds. After 32 refused artifacts an analysis is not tried again.
  - **What it stores:** the path of each scanned file with its counts by severity, the path of each dependency list with
    its number of packages and its counts, up to three file types, and the commit, CI run, artifact and creation time of
    the report. Of a refused artifact it stores the number and a fixed reason. It never stores the text or the rule of a
    finding, code, the name of a package or the number of an advisory. It calls no model and starts no analysis.
- **#207, the deadline of a stop. `web` uses it**, with the fixed 20 seconds. At the stop signal it takes no new
  requests, its scheduler starts nothing more, and it has 20 seconds to answer the requests in flight and end. Then it
  is cut: it ends within 3 seconds more, with exit 1 and one line on stderr. With up to 5 seconds in which a busy
  database holds the signal back that makes 28, inside the 30 above. Do not set a `terminationGracePeriodSeconds` under
  30 here.
  - `provision` has no such deadline. It works on as it did, until Kubernetes ends it.
  - **The pod that this roll stops still runs `2aecf021`**, without the deadline. The first stop with it is that of the
    next roll, or of the way back.
  - `web` also counts its requests in flight, all workspaces together, at `/healthz/requests`. It answers a client in
    its own container, and 404 to any other.
- **#196, #199 and #200 write casts, LIKE, reads of stored JSON and optional bounds as typed helpers**, which the store
  turns into SQLite's own expressions before a statement runs. `web`, its analyses and `provision` all use that store.
  No result is meant to change. A statement that misuses a helper fails only when it runs, so the pages below are opened
  before the log is read.
- **#201 edits stored JSON in Python** where SQLite did it, with the same bytes. **#202 writes a validation's
  checkpoints where the answer is written**, in the same transaction, and no longer by a temporary trigger. Both run
  here: #202 in a validation, #201 in every analysis and validation. #201 also runs:
  - when the Validation page shows a test result (about 40 ms for a detail of 0.7 MB, measured for the standalone), and
    when an administrator archives a validation draft there;
  - in the idle release check, which runs only in a workspace whose schedule is on and that has a release policy file;
  - when an administrator saves the Quality settings with **Recalculate existing iterations** on and the weighting
    differs from the one that an analysis was calculated with.
- **#192, #203 and #223 do not reach the site.** They are tests and CI. #203 also adds a module that only reads,
  `store/audit.py`, and nothing in the application calls it. The PostgreSQL driver of #192 is a test dependency.

**Before the merge.** The six steps of the entry for `534a11a7` apply ("moves from `80bb608e`", above), with the label
`20261225-b437c5ec` (use the real date) and these changes. The roll check, the comparison, the switch check, the listing
of the restore points and the scripts of "Updating the image" are used as they stand there.

1. The standalone ran `b437c5ec` from 07:14Z 2026-12-25, and its roll is verified (the owner's signed-in check at
   12:20Z, the operator's count at 12:22Z). It may run a later build by the time of this roll: that changes nothing
   here. **List the restore points** that lie on the volumes, with
   the command of the entry for `2aecf021` ("The restore points that lie on the volumes"), and note the output in the
   PR. Take their number and size from this output, not from an earlier entry: five, about 12 GB, were reported on
   `/data` before the roll of `2aecf021`, and that roll's own copy may lie there too. **The owner has decided that the
   older ones stay: delete none.** The PR lists them with their sizes, as a record and not as a question. Only a failed
   copy of this same roll may go (step 5).
2. Run the roll check. Every workspace must be at `0037_work_state` and the identity database at `0002_member_ids`. A
   workspace still at `0036_row_ids` must be opened by a member first, because the copy of step 3 refuses it. **Note
   its two `volume` lines in the PR**: each volume's free space and the size of its databases. **Stop here if the free
   space of a volume is under twice the size of its databases**, and tell the operator. Run the switch check as well,
   and go on only on `SWITCH all working`. Run the Security check below once, for its first lines, and note in the PR
   **how many workspaces have a schedule on**: the number only, no position and no name.
3. Have the operator give the ten minutes' notice, and **let the ten minutes pass**. Then take **both** restore points
   of "Updating the image" while `2aecf021` still runs, under one label: the workspace databases, ending at
   `0037_work_state`, and the identity database, ending at `0002_member_ids`. This release migrates only the first. The
   identity copy is needed all the same: `web` and `provision` both write that database in the window, and a restore of
   the workspaces alone could leave the two out of step. After the copies, note in the PR the size of each (the listing
   of step 1 again) and each volume's free space (the `volume` lines of the roll check again).
4. Run the comparison with the word `whole` **alone**: the first line ends in `'<label>' whole <<'PY'`. With
   `workspaces` it would stop, because this label has an identity copy. Go on only on `RESULT no damage` and
   `WHOLE equal`. A `volatile:` line may be there.
5. If anything differs, do not merge. The site writes on while the copies are taken, so a fresh pair can differ too.
   Take **both** copies again under a fresh label (`-2` at its end), and **go back to step 4 with that label**. If this
   second comparison differs as well, stop: nothing is merged. Tell the operator, with the output of both comparisons.
   Once the newer pair has passed step 4, delete the older pair **of this roll only**, by its exact label, never one
   that the listing of step 1 showed:

   ```sh
   K exec deploy/specpulse-hosted -c web -- sh -c 'rm -r -- "/data/.pre-roll-<older-label-of-this-roll>" "/control/.pre-roll-<older-label-of-this-roll>"'
   ```

6. Only after `RESULT no damage` and `WHOLE equal` for exactly the label that you now note in the PR: note it with that
   output, and merge at once.

**After the merge:**

- The pod check of the entry for `534a11a7`, on `b437c5ec`: 2/2 Ready with 0 restarts for at least 2 minutes.
- Run the roll check again. Each `workspace` line now reads `0038_release_policy`. Nothing else changes: `identity`
  stays at `0002_member_ids`, and every first column, count, last number and digest is the noted one. A workspace
  without a `ready` member may still read `0037_work_state`. For new rows and for any other difference, the rules of
  that entry hold. The comparison, with the label alone, tells new rows from damage. With `whole` it now answers
  `REFUSED`.
- **If a workspace still reads 0037, ask whether the scheduler has to open it.** The roll check does not say so, and the
  switch check and the questions of the scheduler below treat 0037 and 0038 alike. None of them shows a try that failed:
  it is rolled back and leaves 0037. This check only reads, and prints no name and no domain:

  ```sh
  K exec -i deploy/specpulse-hosted -c web -- python -I - <<'PY'
  from contextlib import closing
  import pathlib, sqlite3, tomllib

  policy = tomllib.loads(pathlib.Path("/run/secrets/policy").read_text(encoding="utf-8"))
  with closing(sqlite3.connect("file:/control/identity.db?mode=ro", uri=True)) as db:
      opens = {customer for customer, domain in db.execute(
          "SELECT customer, domain FROM members JOIN customers ON customer = customers.id WHERE stage = 'ready'")
          if domain is None or domain in policy.get("domains", {})}
  for i, ws in enumerate(sorted(pathlib.Path("/data/workspaces").glob("sp-*")), 1):
      with closing(sqlite3.connect((ws / "app.db").as_uri() + "?mode=ro", uri=True)) as db:
          last = db.execute("SELECT max(name) FROM schema_migrations").fetchone()[0]
      print("workspace", i, last, "opened by the scheduler:", "yes" if ws.name in opens else "no")
  PY
  ```

  - **`no` at 0037 is normal.** The workspace has no `ready` member whose domain is admitted, so neither the scheduler
    nor a member opens it. Once it has one, the next pass migrates it, or that member's first visit.
  - **`yes` at 0037 is normal only while the first pass is under way.** The scheduler migrates each such workspace when
    it first comes to it, whether its schedule is on or off. It waits for a run that it has started in another
    workspace: the roll check then shows `runs` or `leases` in the `open work` of that other one. (In the workspace
    at 0037 itself they are left from the stopped pod.) Run both checks again when that run has ended.
  - **`yes` at 0037 five minutes after the start, with no such run, is a stalled migration.** So is one behind a run
    that does not end. These three alone decide it: the answer `yes`, the migration still at 0037, and the time. **The
    web log decides nothing here, with lines or without.**
  - The log can only add the kind of error. A workspace is opened and migrated before its tick, and a failure there is
    printed, not logged: `Workspace tick failed <Type>`, once in every pass, without the workspace's name.
    `Workspace polling deferred <Type>` means that the pass opened none, and `Request failed <Type>` can be a member's
    attempt to open one. A pass that hangs, or that has not come to the workspace, prints nothing, and so does an error
    inside a tick (below, under the count of the log): never read an empty log as a migration that is not stalled.
  - Tell the operator and the owner of #208, with the output of both checks and those lines, or that there are none.
    Do not run the migration by hand, and write nothing in the pod. **The way back stays open**: the
    re-pin under "Going back to `2aecf021`" below. That build runs on a workspace at 0037 and on one at 0038, and needs
    no restore.
- Run the switch check again. Only `SWITCH all working` passes.
- **Count the requests in flight.** It only reads:

  ```sh
  K exec -i deploy/specpulse-hosted -c web -- python -I - <<'PY'
  import urllib.request

  print(urllib.request.urlopen("http://127.0.0.1:8000/healthz/requests", timeout=5).read().decode())
  PY
  curl -s -o /dev/null -w '%{http_code}\n' https://specpulse.ai/healthz/requests
  ```

  The first prints `{"in_flight":0,"streams":0}` on an idle site, and a page that loads at that moment counts as 1. The
  second must print `404`. **It checks the rule of the edge, not the application**: the edge answers every `/healthz`
  path of this site itself, before the application (`kubernetes/edge/hostnames.yaml`, the route `^/healthz(/.*)?$` of
  this site). `web` has a refusal of its own behind that rule, which this line does not test. A `200` means that both
  failed and that the count is open to the outside: tell the owner of the edge rule and the owner of #207. Do not run
  `specpulse work drain` as a check: it stops the work of a workspace and leaves it stopped.
- **The pages.** `/login` answers 200 from the LAN, and `POST /mcp` with no credential, through the edge, still answers
  401. Then a member signs in and opens the pages that the changes touch: the dashboard, **Runs** with the newest run's
  detail, **Validation** with its test inventory, and **Quality** with its history. An administrator also opens
  **Settings**, **Plugins**, **Configure** at Metrics MCP. Each must load without an error page.
- **Only then read the log**, because a statement fails only when it runs:

  ```sh
  logs=$(K logs deploy/specpulse-hosted -c web) && printf '%s\n' "$logs" | awk '
    /Request failed/ {r++} /StatementError/ {s++} /Traceback/ {t++} /Workspace tick (failed|skipped)/ {w++}
    /Workspace polling deferred/ {p++} /Root mark unavailable/ {m++} /^ERROR:/ {e++}
    /Quality collection deferred for run/ {d++} /Quality pending for run/ {q++}
    END {
      print "Request failed", r+0, "StatementError", s+0, "Traceback", t+0, "Workspace tick", w+0,
        "Workspace polling", p+0, "Root mark", m+0, "ERROR", e+0
      print "to read, no part of the pass: Quality collection deferred", d+0, "Quality pending", q+0
    }'
  ```

  The first line must be
  `Request failed 0 StatementError 0 Traceback 0 Workspace tick 0 Workspace polling 0 Root mark 0 ERROR 0`.
  When the log cannot be read, it prints kubectl's error and no counts: that is no result.
  - **This log does not show an error inside a workspace's tick.** The scheduler's own logging is off in `web`, and a
    tick that fails returns a word instead of a line. All counts can be 0 while no run starts in a workspace. The next
    check asks for that. What `web` prints itself is in this log whatever the logging: `Workspace tick failed` (a
    workspace could not be opened or migrated, which comes before its tick, or an error left the tick), `Workspace
    tick skipped` and `Workspace polling deferred`. An analysis, a validation and the work of an idle pass run in a
    process of their own. **Logging is on there, and its lines are in this log.**
  - `Workspace polling` counts `Workspace polling deferred`: the scheduler could not read the identity database and
    served no workspace in that pass. `Root mark` counts `Root mark unavailable`, as in the entry for `534a11a7`.
  - **This log never shows a status 500 as such**: the hosted `web` writes no access log. A request that ends in an
    error that no page handles itself answers 500 and writes `Request failed <Type> <route>` instead, and that line is
    counted here. The route is a template and names no workspace.
  - **An error that the application handles itself has no line here**, a `StatementError` included. These places of this
    release handle one and write no line on any site, whether logging is on or off:
    - The reading of the CI results for Quality during an analysis. The analysis succeeds, and the Quality page shows
      no evidence from CI, as for a commit that has none.
    - The search for a security scan report. A request to GitHub or a git command that fails, or the end of the 20
      seconds, gives no result, and nothing is stored. The Security check below then says `report none`. Where the copy
      of the repository cannot be opened, only the CI runs of the commit itself are searched. A report that cannot be
      read is no silence: it is stored as `unreadable`, with a reason.
    - Any other fault of that search, at the end of an analysis, in the idle check and on a Validation refresh. What was
      read before it is kept, and the Security column stays as it was. The idle check then comes back after ten minutes,
      not after six hours: the Security check below shows that as the `next visit`. An error of the database is
      different: in the idle check it writes an `ERROR:` line.
    - The Quality part of a Validation refresh. Any error in its reading drops all of it, without a word. If the storing
      fails, it is undone, and the validation ends with the warning `quality_refresh` in its own log.
    - The collecting of an analysis's Quality inputs at its end, for instance when the database fails. A fault of the
      search for a scan report does not come this far. The analysis succeeds, and its Quality figures are calculated all
      the same, but without stored inputs, so the idle check never visits it. The line
      `Quality collection unavailable (<Type>)` goes only to that run's own log, which the run's detail under **Runs**
      lists. The Security check below shows `idle check no: no inputs stored`.
    - The release check. No check runs, and a release report on the Validation page says `Fresh deployment evidence is
      unavailable or incomplete.` Without a release policy file there is no check, and that is no fault.
  - `ERROR:` lines come from the work of an analysis or of an idle pass, which runs in a process of its own. The
    decision to start it is made in `web`, which writes no such line. Read the line: it names the kind of error, or the
    table and key of a wrong seat, never a value.
  - **The second line may be above 0 on a healthy site.** Both lines name the run and the kind of error.
    `Quality collection deferred for run` is written each time the calculation of an analysis's Quality figures fails,
    or takes too long without getting further, also when a later try succeeds. A try that runs out of time after it
    stored new facts is queued again without a line and without a counted try. `Quality pending for run` is written
    when that happens at the end of an analysis: the analysis stands, and a later pass calculates the figures, also
    where the schedule is off.
    A try in an idle pass that fails writes an `ERROR:` line as well, unless it took too long, and then the first line
    is no pass. The Security check below shows how the calculation ended.
  - `provision`'s log has no `Provisioning deferred` line, as in the entry for `534a11a7`.
- **Ask the questions of the scheduler**, because the log does not show when one fails. In a pass that has nothing else
  to do, `web` asks a workspace's database whether a Quality calculation waits and, where the schedule is on, whether
  the idle check has an analysis to visit. This check asks both of every workspace, also where the schedule or the
  Quality page is off and `web` does not go on to ask. It does not say whether a pass has nothing else to do. It only
  reads:

  ```sh
  K exec -i deploy/specpulse-hosted -c web -- python -I - <<'PY'
  from contextlib import closing
  from datetime import UTC, datetime
  import pathlib

  from specpulse.quality import jobs, late
  from specpulse.store import DbError, StatementError, connect_read_only

  answered, failed = 0, []
  for i, ws in enumerate(sorted(pathlib.Path("/data/workspaces").glob("sp-*")), 1):
      try:
          with closing(connect_read_only(ws / "app.db")) as db:
              now = datetime.now(UTC)
              jobs.due(db, now)
              jobs._next(db, now)
              late._stale(db, now)
              late._target(db, now)
      except Exception as error:
          known = isinstance(error, (DbError, StatementError))
          text = " ".join(str(error).split(" with text ")[0].split())[:160] if known else ""
          print("workspace", i, "failed:", type(error).__name__, text)
          failed.append(f"workspace {i}")
          continue
      print("workspace", i, "answered")
      answered += 1
  if not answered and not failed:
      failed.append("no workspace found")
  if failed:
      print("QUESTIONS NOT all answered:", ", ".join(failed))
      raise SystemExit(1)
  print("QUESTIONS all answered:", answered)
  PY
  ```

  **The verdict is the last line and the script's own exit status.** `QUESTIONS all answered: <n>`, exit 0, is the only
  pass, and `<n>` must be the number of workspaces in the roll check. `QUESTIONS NOT all answered`, exit 1, names each
  other workspace by its position, or says that there is none. No `QUESTIONS` line means that the check was not made.
  - A workspace that fails does not hide the next. Its line has the type of the error and, for an error of the database
    or of a refused statement, at most 160 characters of its text. That text names a table or a construct of the
    statement, no stored value. `database is locked` is no fault of the build: run the check again.
  - **Run it on `b437c5ec` only.** It uses names inside the application that belong to this build. On another image a
    traceback or a failed line says nothing about the site.
  - It reads a workspace at 0037 and one at 0038 alike.
  - It opens each database read-only, applies no migration and changes neither `app.db` nor the content of `app.db-wal`.
    SQLite notes the reader in its lock file `app.db-shm`. Where no connection was open, it leaves an empty `app.db-wal`
    and an `app.db-shm`, which the next connection of `web` uses, and removes when it closes as the last one.
  - **It does not cover the rest of a pass**: the step that picks a due run, which writes, and the release check. For
    that step the evidence is a scheduled run that starts on time, in a workspace whose schedule is on: **Runs** shows
    its start. Where no schedule is on, an analysis that is requested by hand and starts shows the same step, without
    the reading of the schedule. **Requesting it is the owner's step**, in the owner's own workspace, as part of the
    validation after the roll: it writes to a workspace. Nobody else requests one.
- **The Security check.** It only reads, and it runs before and after the roll. For each workspace, by its position, it
  prints the schedule, who sees the Quality page and the state of the policy copy, and then its newest eight analyses
  that have Quality inputs or a Quality calculation. `idle check` says whether the idle check visits that analysis and
  asks GitHub for it, or why not. It prints states, counts and times, nothing of a report. It informs and has no
  verdict:

  ```sh
  K exec -i deploy/specpulse-hosted -c web -- python -I - <<'PY'
  from contextlib import closing
  import json, pathlib, sqlite3

  read = unread = 0
  for i, ws in enumerate(sorted(pathlib.Path("/data/workspaces").glob("sp-*")), 1):
      try:
          with closing(sqlite3.connect((ws / "app.db").as_uri() + "?mode=ro", uri=True)) as db:
              last = db.execute("SELECT max(name) FROM schema_migrations").fetchone()[0]
              cron = db.execute("SELECT cron FROM scheduler_state WHERE id = 1").fetchone()
              page = db.execute("SELECT mode FROM page_access WHERE page = 'quality'").fetchone()
              now = db.execute("SELECT json FROM settings WHERE class = 'sources'").fetchone()
              now = json.loads(now[0]) if now else {}
              copy = ("none",)
              if last >= "0038":
                  copy = db.execute("SELECT state FROM release_policy_file WHERE id = 1").fetchone()
              print("workspace", i, "schedule", "on" if cron and cron[0] else "off", "Quality page",
                    page[0] if page else "off", "policy copy", copy[0])
              seen = set()
              for run, finished, past, days, manifest, first, newest, figures, job, tries, rebuilt, visit in db.execute(
                      "SELECT r.id, r.finished_at, r.as_of, julianday('now') - julianday(r.finished_at),"
                      " r.manifest_json, q.provenance,"
                      " (SELECT inputs FROM quality_receipts WHERE run_id = r.id ORDER BY id DESC LIMIT 1),"
                      " (SELECT provenance FROM quality_collections WHERE id = j.published), j.state, j.attempts,"
                      " j.reconstructed, (SELECT next_at FROM quality_poll WHERE run_id = r.id)"
                      " FROM runs r LEFT JOIN quality_runs q ON q.run_id = r.id"
                      " LEFT JOIN quality_jobs j ON j.run_id = r.id"
                      " WHERE q.run_id IS NOT NULL OR j.run_id IS NOT NULL ORDER BY r.id DESC LIMIT 8"):
                  scan = (json.loads(newest or first or "{}").get("observations") or {}).get("scans") or {}
                  rule = (json.loads(figures or "{}").get("scan") or {}).get("rule", "none")
                  manifest, inputs = json.loads(manifest), json.loads(first or "{}")
                  then = (manifest.get("settings") or {}).get("sources") or {}
                  head = manifest.get("impl_head")
                  why = ("as of a past date" if past else
                         "no inputs stored" if first is None or rebuilt else
                         "has a report of its own from CI" if inputs.get("profile") is not None else
                         "no CI inventory" if not isinstance(inputs.get("ci"), dict) else
                         "over 31 days old" if days is None or days > 31 else
                         "newer analysis of the same code" if head in seen else
                         "job not done" if job != "done" else
                         "ended under an hour ago" if days < 1 / 24 else "")
                  if not why:
                      seen.add(head)
                      why = ("repository settings changed" if any(
                                 key in now and now[key] != then.get(key)
                                 for key in ("impl_repo_url", "spec_repo_url", "impl_branch")) else
                             "Quality page off" if not page or page[0] not in ("admins", "viewers") else
                             "schedule off" if not cron or not cron[0] else "")
                  print(" ", run, (finished or "")[:16], "| report", scan.get("state", "none"), scan.get("files", ""),
                        scan.get("reason", ""), "| figures by", rule, "| job", job or "none", tries or 0,
                        "| next visit", (visit or "none")[:16], "| idle check", f"no: {why}" if why else "yes")
      except Exception as error:
          print("workspace", i, "cannot be read:", type(error).__name__)
          unread += 1
          continue
      read += 1
  print("workspaces read:", read, "could not be read:", unread, "" if read or unread else "NO WORKSPACE FOUND")
  raise SystemExit(1 if unread or not read else 0)
  PY
  ```

  - **Read the last line first.** The two numbers together must be the number of workspaces in the roll check, and the
    second must be 0. A workspace that `cannot be read` does not hide the next, and what stands above its line is not
    all of it. With one of these, or with `NO WORKSPACE FOUND`, the script exits 1. No last line means that the check
    was not made. Exit 0 says only that every workspace was read.
  - **`schedule on` is the schedule that the scheduler recorded last.** It stays when the repository connection is no
    longer ready, and it is also `on` for a stored schedule that is not valid. In both cases the idle check does not
    run. `schedule off` stands also for a workspace that is not connected yet: nothing is recorded there.
  - `policy copy` is `none` before the migration and `unknown` after it, and stays so.
  - `report read` with a number of files, and `figures by scan-2`: done. The page shows a percentage for each set that
    the scan covers at least by half.
  - `job` is the calculation of that analysis's Quality figures: its state, then how many tries in a row failed.
  - `report read` with `figures by none`: the report is stored, and the figures do not use it yet. The `job` says why:
    - `none`, `queued` or `running`: it waits or runs. A pass that has nothing else to do takes it, with the schedule on
      or off: minutes on an idle site, if the Quality page is `admins` or `viewers`. An interrupted `running` is taken
      again too.
    - `failed` with 1 or 2: it is tried again by itself, 30 seconds after the first failure and 60 after the second. Run
      the check again after some minutes.
    - `failed` with 3: **it stays so.** No idle pass tries it again, and waiting does not help. Find the run's
      `Quality collection deferred for run <run>` lines in the web log, and give the kind of error in them to the owner
      of #219. That log begins with the pod: a calculation that failed before the last restart has no lines there.
      For that one an administrator retries first, as follows, and the new tries write the lines. When the cause is
      known, or to get the lines, an administrator opens the Quality plugin under **Settings**, **Plugins**,
      chooses **Retry failed collections** and **saves**: the button alone does nothing. That queues every failed
      calculation of the workspace for three more tries. The save is refused while work is stopped. New inputs for that
      analysis queue it again as well. The page keeps the figures it had, and says nothing of the failure beside them.
    - `done`: the figures were calculated without the stored report. **This build alone does not do that. It follows a
      time back on `2aecf021`**, which calculates a queued job and ignores the report. No idle pass repairs it. A
      Validation refresh does for the newest analysis, if it stores something new. Tell the owner of #219.
  - `report unreadable`: a report was found and refused, with the reason. The page says so. `figures by scan-2` stands
    here too, and means no percentage. The idle check goes on to try other artifacts of the commit, and one that it can
    read replaces this state.
  - `report none`: no report is stored. By itself it is no fault of the roll. Read the end of the line first.
  - **`idle check no`: the idle check does not look for this analysis's report, for the reason given.**
    - `job not done` and `ended under an hour ago` pass by themselves. With `failed` and 3 tries the first one stays.
    - `schedule off` and `Quality page off` last as long as the setting.
    - All others are final: `as of a past date`, `no inputs stored`, `has a report of its own from CI`,
      `no CI inventory`, `over 31 days old`, `newer analysis of the same code` and `repository settings changed`.
      Where the schedule is on, the last one is visited every ten minutes all the same, without a request to GitHub, so
      its `next visit` stays near.
    - **A Validation refresh reads the report** of the workspace's newest analysis, whatever the reason, except with a
      report of its own from CI, with changed repository settings or with the Quality page off.
  - **`idle check yes` with `report none`: the `next visit` says how the last visit ended.** Compare it over several
    runs of this check, some minutes apart:
    - `none`: not visited yet. A pass visits one analysis, so this lasts minutes on an idle site. If it stays, the last
      point of this list applies.
    - Up to six hours ahead: the last visit finished, on this build or on `2aecf021`. An analysis that `2aecf021`
      visited gets its first search for a report only then. **It does not prove that the commit has no report**: a
      request that fails while the report is searched counts as finished too. The next visit tries again.
    - Never more than ten minutes ahead: each visit is interrupted. The causes are requests that wait each time, GitHub
      out of reach or refusing the token, a commit with more than 24 completed workflows, a CI run with more than 500
      artifacts, or a fault in the search, which leaves no line. Tell the owner of #219.
    - In the past, and it stays the same: no visit takes place. Other work holds the workspace, work is stopped (the
      switch check), the repository connection is not ready, or the stored schedule is not valid. It is no fault of
      #219.
- **After the first analysis on the new build has ended**, count the log again and run the Security check again. The
  writes of #201 and #202 run mainly with an analysis or a validation. The analysis must have ended as analyses of that
  workspace end. **Where the Quality page is `admins` or `viewers`, the new analysis must be the first line of its
  workspace in the Security check.** If it is missing, run the check again after some minutes: its Quality calculation
  has not begun. If it says `idle check no: no inputs stored`, its Quality inputs could not be collected: the run's own
  log has `Quality collection unavailable` with the kind of error. Tell the owner of #219. `ended under an hour ago`,
  `job not done` and `schedule off` are right here.

**At the next stop of this build** (the next roll, or the way back) start `K logs -f deploy/specpulse-hosted -c web`
before the merge, in a terminal of its own, and keep it until it ends. No line is a clean stop. Either of these is a
cut: note it in that PR. It is no failed roll, and the next start recovers the run that was cut:

```text
specpulse: the server did not stop within 20 s and was cut with N request(s) in flight
specpulse: the process did not end within 20 s and was cut after the server had stopped with no request in flight
```

**Going back to `2aecf021`:**

- **A re-pin is enough, also when the new pod does not stay up. It needs no restore point.** Put the old digest back in
  the three places, and in `IMAGE` in `scripts/tests/test_specpulse_hosted_phase2.py`. Keep the runbook's switch check
  as it is now: it reads both states. Make the idle check of the roll check first if the pod runs: this is a restart
  too. If the pod does not stay up, Flux may still be waiting for the failed roll, for up to 20 minutes (the
  Kustomization's `timeout`).
- **What `2aecf021` does with a workspace at 0038:** it applies the migrations of its own that the database does not
  have, and ignores a name it does not know. There is no check that refuses a newer database. It never reads
  `release_policy_file`. It was run on a synthetic workspace at 0038: it started, applied nothing, left the row as it
  was and opened the workspace. Leave 0038 in place: `b437c5ec` finds it done when it is pinned again.
- **No row written since the roll is lost.** What #201 and #202 write is the text the older build would have written,
  and it reads both.
- **No workspace needs a resume first**, as in the entry for `2aecf021`: both builds have the `specpulse work` commands.
- **The Security column.** `2aecf021` never fails on a stored scan report and never uses it. Figures that `b437c5ec`
  published stay until that analysis is calculated again from changed inputs, and Security is then empty as before. A
  change of the weighting keeps them. The Quality page and its API show them as before (every request answered 200,
  nothing logged); the page of `2aecf021` leaves out the number of scanned files, and the help of its column
  describes a policy result. One figure can come back: where the newest analysis of an iteration has a scan that
  covers less than half of a set's files, `b437c5ec` shows no Security for the set, and `2aecf021` shows the mean of
  the iteration's older figures again, also in the score. The stored figures do not change, and under `b437c5ec` the
  column is empty again. Two things do not come back by themselves under `b437c5ec`:
  - **A report that is stored but not yet calculated** (`report read`, `figures by none`, `job queued`). `2aecf021`
    calculates it without the report, and the Security check then says `figures by none` with `job done`, as above.
  - **A report of an analysis that got a Validation refresh under `2aecf021`.** That refresh stores new inputs, mostly
    without the report. `b437c5ec` then looks for it at GitHub again, by the rules of the idle check and as long as CI
    keeps the artifact.
- One command refuses under `2aecf021` on a workspace at 0038: `specpulse history clear` exits 2 and changes nothing,
  with `error: table release_policy_file is not classified for the history clear`. It works again under `b437c5ec`.
- Then do the checks after the merge, on `2aecf021`, without the count of requests, the questions of the scheduler and
  the Security check. The roll check still reads `0038_release_policy`.
- **The restore points are for damaged data only**, by the rules of the entry for `534a11a7`: after `RESULT damage`,
  with the app at 0, and only the database that is damaged. A restore loses everything since the copy: in a workspace
  its runs, settings and accounts; in the identity database every sign-up, and everyone signs in again. `2aecf021`
  leaves a restored workspace at 0037, and `b437c5ec` applies 0038 to it again. After a workspace restore, ask the
  switch, and give the workspace a fresh Metrics MCP `overrides` entry before MCP traffic is allowed ("Secrets" at the
  top).
- The hosted site has no staged restore, so no image compares migration histories here. The standalone's chart does, and
  there `2aecf021` refuses a history that names `0038_release_policy`. Never upload a hosted copy there with the old
  image pinned.
- `scripts/specpulse-clone/` still names `80bb608e`, as the entries above say.

2026-12-28: moves from `586cfeb3` (specpulse `9688ba7b`, the release that can hold a workspace on PostgreSQL; its
pin was step 1 of `docs/runbooks/specpulse-hosted-postgresql-cutover.md`) to `efeb57c5` (specpulse `b35917db`, publish
run 216321). In between is #263 alone. The standalone takes the same build in a pull request of its own. Use
`no-automerge` to hold the pull request. The merge restarts the site (Recreate): visitors see 503 until the new pod
is Ready.

- **What a member sees: the feature page shows the evidence again when two or more groups of a feature set are
  open.** Since the workspace's move to PostgreSQL the page's request for the evidence of several groups answered
  500 (`UnsupportedSQL`, "? without a type"), and the page showed no evidence for them. With one group open it
  worked. The rows of the statement's list gave their placeholders no type on PostgreSQL, and each row now says its
  own (`sp_text(?)`). It is a read: nothing was written, so nothing is repaired. A workspace on its file never had
  the fault.
- **No migration**, for a workspace or for the identity database, and no change of the schema. There is no new
  setting, dependency, environment variable or Secret.
- **No restore point is taken for this roll, and none is needed.** The moved workspace's data is on PostgreSQL,
  where nothing copies it before the start: the newest copy is the nightly dump of 20:00 UTC. A release without a
  migration does not wait for one.
- **The same pull request takes the finished Jobs of the move out of
  `kubernetes/apps/specpulse-hosted-move/kustomization.yaml`**
  (`docs/runbooks/specpulse-hosted-postgresql-cutover.md`, "After the move", 4): the image is in every Job's
  template, and Flux would have run each of them again. Flux prunes the four Job objects.
- **Pins:** the four image lines of `app/deployment.yaml` (`prepare`, `migrate`, `web` and `provision`), the digest
  in `kubernetes/apps/specpulse-hosted-move/kustomization.yaml`, which a test keeps equal to them, and `IMAGE` in
  `scripts/tests/test_specpulse_hosted_phase2.py`. Never the install Job.

**After the merge**, all three read only:

```sh
K get pod -l app.kubernetes.io/name=specpulse-hosted -o jsonpath='{range .items[*].spec.initContainers[*]}{.name} {.image}{"\n"}{end}{range .items[*].spec.containers[*]}{.name} {.image}{"\n"}{end}{range .items[*].status.containerStatuses[*]}{.name}={.restartCount}{"\n"}{end}'
K get jobs
logs=$(K logs deploy/specpulse-hosted -c web) && printf '%s\n' "$logs" | awk '/UnsupportedSQL/ {u++} /Request failed/ {r++} /Traceback/ {t++} END {print "UnsupportedSQL", u+0, "Request failed", r+0, "Traceback", t+0}'
```

- The first prints `prepare`, `migrate`, `web` and `provision`, each with
  `registry.chifor.me/specpulse/specpulse@sha256:efeb57c58fa7e421d74947b3f67d3747f585085393892bb0a18c08fe51c53380`,
  then `web=0` and `provision=0`. The pod stays 2/2 Ready for at least 2 minutes.
- The second lists none of `specpulse-hosted-preflight-r2`, `specpulse-hosted-move-r1`,
  `specpulse-hosted-compare-r1` and `specpulse-hosted-resume-r1`: Flux has pruned them. None of them has run again.
- A member of the moved workspace signs in, opens a feature set that has two or more groups, and opens two of them.
  The evidence of both appears. The request is `/api/v1/pages/feature` with `group=` twice, and it answers 200.
- Only then the third command: it prints `UnsupportedSQL 0 Request failed 0 Traceback 0`. A count before the page
  was opened says nothing about #263. When the log cannot be read it prints kubectl's error and no counts: that is
  no result.

**Going back to `586cfeb3` is a re-pin**: put
`sha256:586cfeb35be0996349ad933df0e8043f9227c177ca920da7dad7c6b33318a255` back in the places that "Pins" names.
With no Job listed it runs nothing but the site's own Recreate: leave the Jobs out of the list. Both builds have the
same schema, and this release stores nothing in a new form, so `586cfeb3` reads everything that `efeb57c5` wrote.
Under it the feature page fails again as before, for several open groups.

2026-12-28: moves from `efeb57c5` (specpulse `b35917db`, publish run 216321) to `b5acfd5b` (specpulse `40f3dcca`,
publish run 216785). In between is #264 alone. The standalone takes the same build in a pull request of its own,
which is merged and checked first. Use `no-automerge` to hold the pull request, and do not merge it while a run is
in progress on this site. The merge restarts the site (Recreate): visitors see 503 until the new pod is Ready.

- **#264 changes how three things behind the pages are read, in a few statements each instead of one per row or per
  key.** The commits of a feature set's period (its **Code** tab) take two statements. The cited evidence of the keys
  that moved in a period (read for the figures that compare two runs) is read in batches of a fixed size: what is
  held in memory is bounded, for two distant runs too. A past snapshot of the code index answers many chunk
  questions of that comparison in one statement. These are reads: nothing is repaired.
- **No migration**, for a workspace or for the identity database, and no change of the schema. There is no new
  setting, dependency, environment variable or Secret.
- **No restore point is taken for this roll, and no Job runs.** A release without a migration does not wait for a
  dump, and `kubernetes/apps/specpulse-hosted-move` lists no Job.
- **Pins:** the four image lines of `app/deployment.yaml` (`prepare`, `migrate`, `web` and `provision`), the digest
  in `kubernetes/apps/specpulse-hosted-move/kustomization.yaml`, which a test keeps equal to them, `IMAGE` in
  `scripts/tests/test_specpulse_hosted_phase2.py`, and the digest in `registry-copy/kustomization.yaml`, which the
  nightly copy of the registry runs in and a test keeps equal to the site's. Never the install Job.

**After the merge**, both read only:

```sh
K get pod -l app.kubernetes.io/name=specpulse-hosted -o jsonpath='{range .items[*].spec.initContainers[*]}{.name} {.image}{"\n"}{end}{range .items[*].spec.containers[*]}{.name} {.image}{"\n"}{end}{range .items[*].status.containerStatuses[*]}{.name}={.restartCount}{"\n"}{end}'
K get pod -l app.kubernetes.io/name=specpulse-hosted -o jsonpath='{range .items[*].status.containerStatuses[*]}{.name}={.restartCount}{"\n"}{end}' && logs=$(K logs deploy/specpulse-hosted -c web) && printf '%s\n' "$logs" | awk '/UnsupportedSQL/ {u++} /Request failed/ {r++} /Traceback/ {t++} END {print "UnsupportedSQL", u+0, "Request failed", r+0, "Traceback", t+0}'
```

- The first prints `prepare`, `migrate`, `web` and `provision`, each with
  `registry.chifor.me/specpulse/specpulse@sha256:b5acfd5b753a52bb620f3cb8daf24ffbdd1ab0bf2a60280ec4f9a40ba88e8d92`,
  then `web=0` and `provision=0`. The pod stays 2/2 Ready for at least 2 minutes.
- A member of a workspace signs in, opens **Iterations**, which compares two runs, and on a feature set the
  **History** and **Code** tabs, which show a run's metric evidence and the commits of the period. Their requests
  (`/api/v1/pages/iterations`, `/api/v1/pages/feature` with `tab=hist` and with `tab=code`) answer 200.
- Only then the second command: it prints `web=0` and `provision=0` again, then
  `UnsupportedSQL 0 Request failed 0 Traceback 0`. A count before the pages were opened says nothing about #264.
  When the log cannot be read it prints kubectl's error and no counts: that is no result. The log is of the latest
  start alone: when `web` is above 0, the start before it is counted the same way with `--previous` on `K logs`,
  and what stopped it is read there first.

**Going back to `efeb57c5` is a re-pin**: put
`sha256:efeb57c58fa7e421d74947b3f67d3747f585085393892bb0a18c08fe51c53380` back in the places that "Pins" names.
With no Job listed it runs nothing but the site's own Recreate. Both builds have the same schema, and this release
stores nothing in a new form, so `efeb57c5` reads everything that `b5acfd5b` wrote.

2026-12-29: moves from `b5acfd5b` (specpulse `40f3dcca`, publish run 216785) to `c44c86b9` (specpulse `7a9565b9`,
publish run 216968). In between is #266 alone. The standalone takes the same build in a pull request of its own,
which is merged and checked first. Use `no-automerge` to hold the pull request, and do not merge it while a run is
in progress on this site. The merge restarts the site (Recreate): visitors see 503 until the new pod is Ready.

- **#266 makes `secret-set` and `secret-check` work on a workspace whose database is on PostgreSQL.** Until this
  build each ended there with exit 2 and `error: the command failed (UnsupportedSQL)`, before it read or wrote a row:
  the key check of "Once `cchifor/specpulse` #122 is deployed" below could not be made for such a workspace.
  Both commands now open the database that `SP_PG_TARGETS` names, as the web does, and have the outcomes and exit
  codes they have on a file. `secret-set` writes through the write gate of every write of the web.
- **A state of that database that is in the way has a sentence of its own**, exit 2 and one line on stderr that
  says what to do next: a database that takes no write of the application now (not opened, on another timeline,
  restored or copied, a standby, sessions that begin read-only), one that is marked for another workspace or
  generation, a missing `SPECPULSE_PG_PREVIEW`, a server that takes no connection, and a commit whose end is not
  known. No sentence holds a host, the name of a database or a word of what a server said. `secret-check` still
  reads the rows of a database that the web refuses to read, and then adds one line of warning on stderr.
- **Nothing of the web changes**: no page, route or read.
- **No migration**, for a workspace or for the identity database, and no change of the schema. There is no new
  setting, dependency, environment variable or Secret.
- **No restore point is taken for this roll, and no Job runs.** A release without a migration does not wait for a
  dump, and `kubernetes/apps/specpulse-hosted-move` lists no Job.
- **Pins:** the four image lines of `app/deployment.yaml` (`prepare`, `migrate`, `web` and `provision`), the digest
  in `kubernetes/apps/specpulse-hosted-move/kustomization.yaml`, which a test keeps equal to them, `IMAGE` in
  `scripts/tests/test_specpulse_hosted_phase2.py`, and the digest in `registry-copy/kustomization.yaml`, which the
  nightly copy of the registry runs in and a test keeps equal to the site's. Never the install Job.

**After the merge**, both read only, from outside the container:

```sh
K get pod -l app.kubernetes.io/name=specpulse-hosted -o jsonpath='{range .items[*].spec.initContainers[*]}{.name} {.image}{"\n"}{end}{range .items[*].spec.containers[*]}{.name} {.image}{"\n"}{end}{range .items[*].status.containerStatuses[*]}{.name}={.restartCount}{"\n"}{end}'
K get pod -l app.kubernetes.io/name=specpulse-hosted -o jsonpath='{range .items[*].status.containerStatuses[*]}{.name}={.restartCount}{"\n"}{end}' && logs=$(K logs deploy/specpulse-hosted -c web) && printf '%s\n' "$logs" | awk '/UnsupportedSQL/ {u++} /Request failed/ {r++} /Traceback/ {t++} END {print "UnsupportedSQL", u+0, "Request failed", r+0, "Traceback", t+0}'
```

- The first prints `prepare`, `migrate`, `web` and `provision`, each with
  `registry.chifor.me/specpulse/specpulse@sha256:c44c86b95d16cc17c2dd23ab745b6052567c08503845d077982539df20faa310`,
  then `web=0` and `provision=0`. The pod stays 2/2 Ready for at least 2 minutes.
- A member of a workspace signs in and opens the dashboard and one feature set, so that the log holds requests of
  this start.
- Only then the second command: it prints `web=0` and `provision=0` again, then
  `UnsupportedSQL 0 Request failed 0 Traceback 0`. When the log cannot be read it prints kubectl's error and no
  counts: that is no result. The log is of the latest start alone: when `web` is above 0, the start before it is
  counted the same way with `--previous` on `K logs`, and what stopped it is read there first.

**#266 itself is not checked at the roll**: nothing is run in the container for it. It shows the next time a
secret is set or the key is checked for a workspace on PostgreSQL ("Once `cchifor/specpulse` #122 is deployed",
below): `K exec deploy/specpulse-hosted -c web -- python -m specpulse.hosted secret-check "$R"` then prints one line
for each stored secret, its name (`(other)` for a name the check does not know), its fingerprint and `readable`, and
exits 0; with nothing stored it prints `no stored secrets (this does not test the key)` and exits 0. It writes
nothing. Exit 2 with `error: the command failed (UnsupportedSQL)` is the build before this one: the pod is not the
new one. Exit 2 with one of the sentences above names a state of the database, which is then the thing to look at,
not the pin. A line with `mismatch` or `unreadable` is the key check's own finding, and neither comes from this
build.

**Going back to `b5acfd5b` is a re-pin**: put
`sha256:b5acfd5b753a52bb620f3cb8daf24ffbdd1ab0bf2a60280ec4f9a40ba88e8d92` back in the places that "Pins" names.
With no Job listed it runs nothing but the site's own Recreate. Both builds have the same schema, and this release
stores nothing in a new form, so `b5acfd5b` reads everything that `c44c86b9` wrote. Under `b5acfd5b` the two
commands end with `UnsupportedSQL` again.

2026-12-30: moves from `c44c86b9` (specpulse `7a9565b9`, publish run 216968) to `679ecf76` (specpulse `7982e610`,
publish run 219477). In between are #265 and #274 to #279, the conversion of the data layer, and #271 and #272, which
change tests and CI alone. The standalone takes the same build in a pull request of its own, which is merged and
checked first. This one is not merged while a run is in progress on this site. The merge restarts the site
(Recreate): visitors see 503 until the new pod is Ready.

- **The statements of the data layer are SQLAlchemy 2.1 Core constructs**, where they were SQL texts: one place in
  the store compiles a construct into the text that a connection sends. Every page, every run and the commands of a
  hosted deployment read and write through them, so the roll is checked on the pages and on a run, not on one feature.
- **Nothing is prepared on the server, as before, and the query times are watched after the roll.** Every connection
  of the store is opened with psycopg's prepared statements off, and has been since the workspace moved to
  PostgreSQL. The constructs now depend on it: a construct binds a constant that a text wrote out
  (`state = 'pending'`), and only a statement that is planned for the values it is sent with meets the condition of
  a partial index with such a value. A prepared statement goes over to a generic plan, which does not. The cost is a
  plan for every statement. So for the day after the roll the times of the pages and of a run, and the load of the
  data server, are compared with the readings taken before it.
- **`web` and `provision` load SQLAlchemy and every table's model when they start, and refuse another release of the
  library** than the one the application pins (`sqlalchemy==2.1.10`), with a message that names both numbers: both
  are `python -m specpulse.hosted`, which imports the data layer. `migrate`, the init container, does not load the
  library at its start: the command line loads it with the first construct it sends, and the migration runner sends
  texts. So a refusal of the release shows in the logs of `web` and `provision`, with the pod past its init
  containers; were `migrate` ever to load it, the pod would stay in `Init:CrashLoopBackOff` and the message would be
  in `K logs deploy/specpulse-hosted -c migrate`, which the steps below read too. The image of the publish workflow
  is built from the repository's own Dockerfile, which installs that pin; an image built another way does not start.
- **The nightly copy of the registry runs in this image too** (`registry-copy/kustomization.yaml`), as
  `python -I -B /opt/registry-copy/copy.py`: a program of this repository that imports the standard library alone,
  no module of the application, so the refusal above cannot meet it. It needs the image's Python and SQLite, which
  are the base image's and did not change. Its first run on the new image is checked all the same (below). The
  identity dump and the install Job do not run in this image.
- **No migration**, for a workspace or for the identity database, and no change of the schema. One new dependency
  (above); no new setting, environment variable or Secret.
- **No restore point is taken for this roll, and no Job runs.** A release without a migration does not wait for a
  dump, and `kubernetes/apps/specpulse-hosted-move` lists no Job.
- **Pins:** the four image lines of `app/deployment.yaml` (`prepare`, `migrate`, `web` and `provision`), the digest
  in `kubernetes/apps/specpulse-hosted-move/kustomization.yaml`, which a test keeps equal to them, `IMAGE` in
  `scripts/tests/test_specpulse_hosted_phase2.py`, and the digest in `registry-copy/kustomization.yaml`, which the
  nightly copy of the registry runs in and a test keeps equal to the site's. Never the install Job.

**Before the merge**, the readings that the times after it are compared with, written into a comment on the pull
request of the pin:

- For a signed-in member, in the browser's network panel, the time of the document request of the dashboard, of
  **Iterations** and of one feature set: each opened three times, the middle value noted.
- How long the last run took (the Runs page).
- The CPU of the data server: `K top pod -l cnpg.io/cluster=sp-data-pg --containers`, read three times a minute
  apart while nobody runs anything.

**After the merge**, all read only, from outside the container:

```sh
K() { kubectl --context admin@ai -n specpulse-hosted "$@"; }
K get deploy specpulse-hosted -o jsonpath='{range .spec.template.spec.containers[*]}{.name} {.image}{"\n"}{end}'
K rollout status deploy/specpulse-hosted --timeout=600s
K get pod -l app.kubernetes.io/name=specpulse-hosted -o jsonpath='{range .items[*].spec.initContainers[*]}{.name} {.image}{"\n"}{end}{range .items[*].spec.containers[*]}{.name} {.image}{"\n"}{end}'
end=$(($(date +%s) + 120)); while s=$(K get pod -l app.kubernetes.io/name=specpulse-hosted -o jsonpath='{range .items[*]}{.metadata.name}{range .status.containerStatuses[*]} {.name}={.ready}/{.restartCount}{end}{"\n"}{end}'); do case "$s" in *' web=true/0'*) ;; *) echo "NOT STEADY: $s"; break ;; esac; case "$s" in *' provision=true/0'*) ;; *) echo "NOT STEADY: $s"; break ;; esac; [ "$(date +%s)" -ge "$end" ] && { echo "STEADY: $s"; break; }; sleep 5; done
K get pod -l app.kubernetes.io/name=specpulse-hosted -o jsonpath='{range .items[*].status.containerStatuses[*]}{.name}={.restartCount}{"\n"}{end}' && logs=$(K logs deploy/specpulse-hosted -c web) && printf '%s\n' "$logs" | awk '/UnsupportedSQL/ {u++} /NotAvailable/ {n++} /Request failed/ {r++} /Traceback/ {t++} END {print "UnsupportedSQL", u+0, "NotAvailable", n+0, "Request failed", r+0, "Traceback", t+0}'
```

1. The first command says whether Flux has applied the merge: it prints `web` and `provision`, each with the
   digest `679ecf76...`. While it still prints `c44c86b9...`, the merge is not applied yet (the Flux Kustomization
   `specpulse-hosted` is not Ready at the merge commit): that is no failed roll and no reason to go back. Wait, and
   begin again with this command; nothing below is run before it prints the new digest, because until then
   `rollout status` would answer for the old pod, at once. With the new digest in the Deployment, `rollout status`
   follows the new ReplicaSet, so the old pod cannot answer it, and it waits through the
   gap in which a Recreate has no pod. It ends with `deployment "specpulse-hosted" successfully rolled out`. When
   it ends with a timeout instead, `K get pod -l app.kubernetes.io/name=specpulse-hosted` says which case it is.
   A pod in `Init:0/2`, `Init:1/2`,
   `PodInitializing` or `ContainerCreating` with 0 restarts is still starting (a slow pull, `prepare`, `migrate`):
   the same `rollout status` is run once more. A pod in `Init:Error`, `Init:CrashLoopBackOff`, `Error`,
   `CrashLoopBackOff` or `ImagePullBackOff`, or one that is still starting after the second wait, did not come up
   and nothing below is a result: read why, each as a command of its own
   (`K describe pod -l app.kubernetes.io/name=specpulse-hosted`,
   `K logs deploy/specpulse-hosted -c migrate`, `K logs deploy/specpulse-hosted -c web`,
   `K logs deploy/specpulse-hosted -c provision` and `K logs deploy/specpulse-hosted -c web --previous`, the last
   of which prints the start that failed once the container has restarted), then go back (below). A refusal of the
   library's release is a message there that names both numbers.
2. The third command prints `prepare`, `migrate`, `web` and `provision`, each with
   `registry.chifor.me/specpulse/specpulse@sha256:679ecf765c9cbd48750177225745f4009a23ea8ceda19a432e102c5a904530c7`,
   and one pod alone.
3. The fourth samples the pod every 5 seconds for two minutes and ends with `STEADY:` and the pod's name with
   `web=true/0` and `provision=true/0`: at every one of those reads both containers were Ready (Ready is the answer
   of `/healthz`) and neither had restarted since the roll. It ends at once with `NOT STEADY:` and what it read
   when a container is not Ready or has restarted: that is read as the timeout of step 1 is. When it prints
   neither line, kubectl itself failed (its error is on the screen): that is no result, and the command is run
   again. It is a sample, not a proof of two unbroken minutes: between two reads 5 seconds pass, so a lapse
   shorter than that can go unseen here; the restart counts and the log of step 5 would still show a container
   that fell.
4. A member of a workspace signs in and opens the dashboard, **Iterations**, and one feature set with its **History**
   and **Code** tabs, so that the log holds requests of this start.
5. Only then the fifth command: it prints `web=0` and `provision=0`, then
   `UnsupportedSQL 0 NotAvailable 0 Request failed 0 Traceback 0`. When the log cannot be read it prints kubectl's
   error and no counts: that is no result. The log is of the latest start alone: when `web` is above 0, the start
   before it is read first, as it is, with `K logs deploy/specpulse-hosted -c web --previous`, and then counted the
   same way with `--previous` on the fifth command's `K logs`. Asked once more, a kubectl error that stays means
   the pod is read as in step 1, not asked again.
6. The query times, read as before the merge and written into the same comment: the three pages, the next run, and
   the data server's CPU. A page whose middle value is more than twice its reading before the merge and over one
   second, a run that takes more than one and a half times the last one for a comparable change, or a CPU that
   stays above twice its reading while nobody runs anything, is looked at the same day: the data server keeps no
   statistics per statement, so the look is the slow page's requests in the log of `web` and the plan of its
   statements on a copy. Going back (below) is the answer when the site is slow for its members and the cause is
   not found that day. The fifth command is run again after that run.
7. The first copy of the registry on the new image: either a copy by hand right after step 3 ("Run a copy of the
   registry by hand" below: `condition met` and a last log line `COPY_OK /copies/<time>`), or, the morning after
   the roll, `K get cronjob sp-registry-copy -o jsonpath='{.status.lastSuccessfulTime}'` prints a time after
   23:15 UTC of the night before, `K get job` lists a Job `sp-registry-copy-<number>` of that night with `1/1`
   completions (the Jobs carry no label of their CronJob, so they are found by their name), and the checks of
   "Nightly copy of the registry" answer `OK` for the newest copy. A copy that
   failed on the new image and not on the old one is a reason to go back.

**Going back to `c44c86b9` is a re-pin**: put
`sha256:c44c86b95d16cc17c2dd23ab745b6052567c08503845d077982539df20faa310` back in the places that "Pins" names.
With no Job listed it runs nothing but the site's own Recreate. Both builds have the same schema, and the conversion
changes how a statement is made, not what it stores, so `c44c86b9` reads everything that
`679ecf76` wrote.

2027-01-01: moves from `679ecf76` (specpulse `7982e610`, publish run 219477) to `81900531` (specpulse `bb7d0e9c`,
publish run 222605). In between are #293, #294 and #295. The standalone takes the same build in a pull request of its
own, which was merged and checked first. This one is not merged while a run is in progress on this site. The merge
restarts the site (Recreate): visitors see 503 until the new pod is Ready.

- **The list of the validation page answers for a window with a negative size** (#295). SQLite reads a negative
  `LIMIT` as "no limit" and PostgreSQL refuses one, so the list failed on a workspace on PostgreSQL for such a
  window. It now sends the same ordered statement without a limit and takes the window from its rows; a size of 0
  or more sends what it sent before.
- **`specpulse history clear` runs on PostgreSQL** (#294). That is a command of the standalone's command line: the
  hosted site's processes (`web`, `provision`) and its commands do not call it, and nobody runs it here as part of
  the roll.
- **#293 changes records and comments alone.**
- **No migration**, for a workspace or for the identity database, and no change of the schema. No new dependency
  (the release of SQLAlchemy is the same pin, `2.1.10`), setting, environment variable or Secret.
- **No restore point is taken for this roll, and no Job runs.** A release without a migration does not wait for a
  dump, and `kubernetes/apps/specpulse-hosted-move` lists no Job.
- **The nightly copy of the registry runs in this image too**, as before: `copy.py` imports the standard library
  alone, and the image's Python and SQLite are the base image's, unchanged.
- **Pins:** the four image lines of `app/deployment.yaml` (`prepare`, `migrate`, `web` and `provision`), the digest
  in `kubernetes/apps/specpulse-hosted-move/kustomization.yaml`, which a test keeps equal to them, `IMAGE` in
  `scripts/tests/test_specpulse_hosted_phase2.py`, and the digest in `registry-copy/kustomization.yaml`, which the
  nightly copy of the registry runs in and a test keeps equal to the site's. Never the install Job.

**After the merge** the steps are those of the entry above ("2026-12-30: moves from `c44c86b9`"), with its five
commands unchanged and these values in its steps: the digest that the first and the third command print is
`sha256:81900531e1cd7015aa6fad87e55895d69e262be72ab26ad166e6e0567686b78b`
(while the first still prints `679ecf76...`, Flux has not applied the merge yet); in step 4 the member also opens
the validation page of one feature set; step 6, the comparison of the times, is not repeated for this release,
which changes no statement of a page that is opened there apart from that list; step 7, the first copy of the
registry on the new image, is done as written. When `rollout status` ends with
`error: deployment "specpulse-hosted" exceeded its progress deadline` and not with its own timeout, the Deployment
keeps that condition and the command answers at once, so it is not run again as a wait: the pod is watched in its
place (`K get pod -l app.kubernetes.io/name=specpulse-hosted -w`), for at most 10 minutes more and only while it is
still starting with 0 restarts, and `K get deploy specpulse-hosted -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}{"\n"}{end}'`
prints `Available=True` and `Progressing=True NewReplicaSetAvailable` once the pod is Ready.

**Going back to `679ecf76` is the revert of this pin's pull request**, which puts
`sha256:679ecf765c9cbd48750177225745f4009a23ea8ceda19a432e102c5a904530c7` back in the places that "Pins" names,
the comment over `IMAGE` included. With no Job listed it runs nothing but the site's own Recreate. Both builds have
the same schema and store the same rows, so `679ecf76` reads everything that `81900531` wrote. Under `679ecf76` the
list of the validation page fails again for a window with a negative size.

2027-01-02: moves from `81900531` (specpulse `bb7d0e9c`, publish run 222605) to `509ecd82` (specpulse `a08c8596`,
publish run 225370). In between are #296 and #299. The standalone has had the same build since 2027-01-02, by a pull
request of its own (#3126 of this repository), and this one follows the operator's read of that site. It is not
merged while a run is in progress on this site. The merge restarts the site (Recreate): visitors see 503 until the
new pod is Ready.

- **The first document of a page carries what the UI asks for next** (#299). A first load took three requests: the
  document, then `/api/v1/bootstrap`, then the page's read under `/api/v1/pages/`. The document now ends with two
  inert `<template>` blocks that hold both answers, `sp-bootstrap` and `sp-projection`. They are made for the same
  request, through the same permission and redaction checks as the two reads.
- **That holds on this site too.** The gateway chooses the workspace by the session, never by the address, and hands
  the request to the workspace's own application, which is the one that the standalone runs; `SPECPULSE_UI` is `all`
  here as well. The address that the document names beside the blocks is therefore the browser's own, which the UI
  compares before it uses them. The application's tests hold the address and the bootstrap's block through the
  gateway; the page's own block is tested on the application without the gateway. The gateway's own pages (`/login`,
  `/signup` and those under `/auth/`) have no signed-in user and carry no block.
- **Where a block is left out, the UI sends its read as before.** That is so for an address with a query field that
  is not listed for its page, for one that the redaction would change, for a client that sends
  `X-SpecPulse-First: plain`, and for page data that cannot be built: that document carries the bootstrap alone. A
  page that is not listed, like **Plugins**, carries the bootstrap alone too. A click inside the application is no
  first load, and works as it did.
- **The log does not say when a page's data was left out.** The application logs
  `The first document of <page> carries no projection: <error>`, and the hosted web process disables logging, so that
  line never appears here. Its absence from `K logs` says nothing, and no command counts it. The check of this
  release on this site is the one in the browser (below), and nothing else.
- **#296 changes tests alone.**
- **No migration**, for a workspace or for the identity database, and no change of the schema. No new dependency,
  setting, environment variable or Secret key.
- **No restore point is taken for this roll, and no Job runs.** A release without a migration does not wait for a
  dump, and `kubernetes/apps/specpulse-hosted-move` lists no Job.
- **The nightly copy of the registry runs in this image too**, as before: `copy.py` imports the standard library
  alone, and the application's `Dockerfile` did not change.
- **Pins:** the four image lines of `app/deployment.yaml` (`prepare`, `migrate`, `web` and `provision`), the digest
  in `kubernetes/apps/specpulse-hosted-move/kustomization.yaml`, which a test keeps equal to them, `IMAGE` in
  `scripts/tests/test_specpulse_hosted_phase2.py`, and the digest in `registry-copy/kustomization.yaml`, which the
  nightly copy of the registry runs in and a test keeps equal to the site's. Never the install Job.

**After the merge** the steps are those of the entry "2026-12-30: moves from `c44c86b9`" (above), with its five
commands unchanged and these values in its steps. Of its seven steps, 1, 2, 3 and 5 read what a command prints
(step 1 the first and the second, step 2 the third, step 3 the fourth, step 5 the fifth); step 4 is made by a member
in a browser, step 6 compares times, and step 7 reads the Job of the registry's copy:

- Steps 1 and 2: the digest that the first and the third command print is
  `sha256:509ecd8250305dd50303dc244668d0ad351e4799d86ce570f4a9687820bffd2d`. While the first still prints
  `81900531...`, Flux has not applied the merge yet. When `rollout status` ends with
  `error: deployment "specpulse-hosted" exceeded its progress deadline`, it is not run again as a wait: the pod is
  watched as the entry "2027-01-01: moves from `679ecf76`" (above) says, in the sentence that begins with the same
  error line: `K get pod -l app.kubernetes.io/name=specpulse-hosted -w`, for at most 10 minutes more and only while
  the pod is still starting with 0 restarts.
- Step 4: the member also opens **Validation**, **Runs** and **Settings**, as far as the member's role shows them,
  and then a member whose role shows **Runs** makes the check of this release. It needs a signed-in session, so no
  command stands in for it. With the network list of the browser's developer tools open,
  `https://specpulse.ai/runs` is entered in the address bar (a click on **Runs** is no first load). The list has
  the document `runs`, and neither `/api/v1/bootstrap` nor `/api/v1/pages/runs`. The response of that document
  contains `id="sp-bootstrap"` and `id="sp-projection"`.

  This is the only check of the release on this site, so it is read in a way that cannot mislead. The row of the
  document `runs` has status 200 and a size that came over the network: a row marked as served from a cache, or a
  tab that the browser restored, shows a document from before the roll and looks like the first case below; the
  address is then loaded again with the cache switched off in the developer tools. The blocks are looked for in the
  **response body** of that row, not in the page's live elements, where the UI has removed them once it has read
  them.

  Anything else is a failed check of the release, and it is one of three:
  - both requests are there and the document has neither block: the UI fell back to the way it worked before;
  - `/api/v1/pages/runs` alone is there and the document has `sp-bootstrap` without `sp-projection`: the page's data
    was left out of the document. The log of this site cannot say why;
  - the blocks are there and were not used: the document has one or both, and the browser still sends
    `/api/v1/bootstrap`, `/api/v1/pages/runs` or both. The UI refused what the document carried, which is what an
    address beside the blocks that differs from the browser's own would do behind the gateway. That case is the one
    that no test of the application covers through the gateway, so it is reported with the address that was
    entered and the `data-page` and `data-route` attributes of the `sp-bootstrap` block as the response body has
    them, which the UI compares with the page and the address of the browser (they hold a page name and an address, no
    data of the workspace).

  In all three the page shows its runs, because the UI then asks as it did before this release, and the site is
  good: the release does not do what it is for, and the owner of the application is told which of the three it is.
  None of them alone is a reason to go back. A page that does not show its runs, or an error in the browser's
  console on that load, is another matter: that is a fault of the site, not of the check, and the way back below is
  weighed for it.
- Step 5 is done as written. Its counts are of the lines that the process writes without logging, so they do not
  cover the check of step 4.
- Step 6, the comparison of the times, is not repeated: no readings are taken before this merge, so there are none to
  compare with.
- Step 7, the first copy of the registry on the new image, is done as written.

**Going back to `81900531` is the revert of this pin's pull request**, which puts
`sha256:81900531e1cd7015aa6fad87e55895d69e262be72ab26ad166e6e0567686b78b` back in the places that "Pins" names,
the comment over `IMAGE` included. With no Job listed it runs nothing but the site's own Recreate. Both builds have
the same schema and store the same rows, so `81900531` reads everything that `509ecd82` wrote. Under `81900531` a
first load takes its three requests again.

2027-01-02: moves from `509ecd82` (specpulse `a08c8596`, publish run 225370) to `c5465f0e` (specpulse `6c503e1b`,
publish run 226785). In between are #300 and #303. The standalone takes the same build first, in a pull request of its
own (#3160 of this repository), and this one follows the operator's read of that site.
The merge restarts the site (Recreate): visitors see 503 until the new pod is Ready.

**Before the merge** no run is in progress on this site. That is read with the command under "Is a run in progress
in any workspace" ("Updating the image", above), right before the merge: its last line must be `NORUN`. `RUNS <n>`
and `UNKNOWN <reason>` both mean that the merge waits, as it says there.

- **The application compresses its own answers** (#303). An answer to a `GET` that is sent whole, has 1,024 bytes or
  more and is HTML, JSON, CSV, CSS, JavaScript or SVG goes out with gzip when the request's `Accept-Encoding` takes
  it. The UI's own files under `/ui/assets/` go out as the brotli or gzip file that the image build wrote beside them,
  and the CSS and JavaScript files under `/static/`, from the same size on, as gzip, made once and kept in memory.
- **On this site the gateway does it**, once, around its own pages and every workspace's application, which has no
  compression of its own here. The edge has none either. What Cloudflare does to an answer after that is its own
  matter: it may compress, decompress or code it again for the visitor.
- **What the application leaves as it is:** every answer to another method (`HEAD` and `POST` among them), event
  streams and whatever else is sent in parts, byte ranges, plain text, fonts and archives, and the settings pages
  of the Metrics MCP server at and under `/settings/mcp`, the one path that the compression names as exempt. The
  Metrics MCP endpoint itself, `/mcp`, is not an exempt path: it is served outside the compression, which never sees
  it. HTML, JSON and CSV also stay plain for a request that the browser marks `Sec-Fetch-Site: cross-site`.
- **`Vary` names `Accept-Encoding`** on every answer of the compressed kinds, also on one that went out plain because
  it is small or the client takes no gzip, and `Sec-Fetch-Site` too on HTML, JSON and CSV. A path that is left out has
  neither.
- **The CSRF token in a page is masked afresh in every answer**, so that the length of a compressed page does not give
  it away, whoever compressed it. The session's token is the same one, and its plain form is still accepted: a page
  that was open during this roll keeps working. The way back is different (below).
- **Validation builds its view once for a version of the data** (#300). What the page reads of a run is kept in the
  memory of the process until the data changes, for each workspace by itself. Redaction, filter and search still run
  for each request. Nothing on the page changes but the time it takes.
- **What bounds that memory**, as the application's source has it at `6c503e1b`. It is the store of read models that
  each workspace's application already had; Validation now puts its own into it, one entry for each run and feature
  set that is opened, of each of three kinds, and one for a run's verdicts. A workspace's store holds at most 256
  entries, and the one used longest ago leaves first. All of a workspace's entries go when its data changes, when a
  connection to the data server is lost, and when its application is closed. The gateway closes the application used
  longest ago once more than 16 are open and that one serves no request. So one process holds at most 256 entries
  for each open workspace, and a restart empties it. **The bound is a count of entries, not of bytes:** an entry is as
  large as the run's Validation data, and nothing in the application limits the sum. The container's limit of 4Gi is
  the only bound in bytes, so the memory of `web` is read after the roll ("Later: the memory of `web`", below).
- **No migration**, for a workspace or for the identity database, and no change of the schema. No new dependency,
  setting, environment variable or Secret key: nothing switches the compression on or off.
- **No restore point is taken for this roll, and no Job runs.** A release without a migration does not wait for a
  dump, and `kubernetes/apps/specpulse-hosted-move` lists no Job.
- **The nightly copy of the registry runs in this image too**, as before: `copy.py` imports the standard library
  alone, and the application's `Dockerfile` did not change.
- **Pins:** the four image lines of `app/deployment.yaml` (`prepare`, `migrate`, `web` and `provision`), the digest
  in `kubernetes/apps/specpulse-hosted-move/kustomization.yaml`, which a test keeps equal to them, `IMAGE` in
  `scripts/tests/test_specpulse_hosted_phase2.py`, and the digest in `registry-copy/kustomization.yaml`, which the
  nightly copy of the registry runs in and a test keeps equal to the site's. Never the install Job.

**After the merge** the steps are those of the entry "2026-12-30: moves from `c44c86b9`" (above), with its five
commands unchanged and these values in its steps, and one check more, which is this release's. Of its seven steps, 1,
2, 3 and 5 read what a command prints (step 1 the first and the second, step 2 the third, step 3 the fourth, step 5
the fifth); step 4 is made by a member in a browser, step 6 compares times, and step 7 reads the Job of the registry's
copy:

- Steps 1 and 2: the digest that the first and the third command print is
  `sha256:c5465f0ed9d613c19440b62b0ad2075f1a0496854b5069ba0eda83fc632b917f`. While the first still prints
  `509ecd82...`, Flux has not applied the merge yet. When `rollout status` ends with
  `error: deployment "specpulse-hosted" exceeded its progress deadline`, it is not run again as a wait: the pod is
  watched as the entry "2027-01-01: moves from `679ecf76`" (above) says, in the sentence that begins with the same
  error line: `K get pod -l app.kubernetes.io/name=specpulse-hosted -w`, for at most 10 minutes more and only while
  the pod is still starting with 0 restarts.
- Step 3 is done as written. The check of this release (below, after these steps) follows it.
- Step 4 needs a member who can sign in, and there is no account for tests. It waits for a member, who also opens
  **Validation**, **Runs** and **Settings**, as far as the member's role shows them. The signed-in check of the
  release before this one (the first document that carries the page's data: step 4 of the entry "2027-01-02: moves from
  `81900531`", above) is still open as well. This release neither waits for it nor answers it. This build has that
  change too, so the check can be made on it as it is written there; what it finds is about that release.
- Step 5 is done after the check of this release, and once more after step 4 when a member has made it. Before that
  its zeros speak for the start and the sign-in page alone. Its counts are of the lines that the process writes without
  logging, and none of them is about compression.
- Step 6, the comparison of the times, is not repeated: no readings are taken before this merge, so there are none to
  compare with.
- Step 7, the first copy of the registry on the new image, is done as written.

**The check of this release**, made after step 3, needs no signed-in session. It asks the application itself, inside
the `web` container, for the sign-in page, and changes nothing (`K` is the function at the top of the five
commands):

```sh
K exec -i deploy/specpulse-hosted -c web -- python - <<'PY'
import gzip, sys, urllib.error, urllib.request as u, zlib
H = {"Host": "specpulse.ai", "Accept-Encoding": "gzip"}
try:
    try:
        r = u.urlopen(u.Request("http://127.0.0.1:8000/login", headers=H), timeout=10)
    except urllib.error.HTTPError as answer:  # a 4xx or a 5xx is an answer of the application too
        r = answer
except Exception as exc:  # refused, timed out: nothing answered
    reason = getattr(exc, "reason", None)
    print("no answer:", type(reason if isinstance(reason, BaseException) else exc).__name__)
    sys.exit(2)
coding = r.headers["Content-Encoding"]
vary = [name.strip().lower() for name in ",".join(r.headers.get_all("Vary") or []).split(",")]
print("status", r.code)
print("Content-Encoding", coding)
print("Vary has Accept-Encoding:", "accept-encoding" in vary)
print("Vary has Sec-Fetch-Site:", "sec-fetch-site" in vary)
try:
    with r:
        body = r.read()
except Exception as exc:  # the answer began and did not arrive whole
    print("body: not read whole:", type(exc).__name__)
    sys.exit(1)
if coding == "gzip":
    try:
        body = gzip.decompress(body)
    except (OSError, EOFError, zlib.error):
        print("body: gzip answer does not decompress")
        sys.exit(1)
elif coding is not None:
    print("body: not decoded, so no sign-in form is looked for")
    sys.exit(1)
form = b'name="csrf_token"' in body
print("sign-in form", form)
sys.exit(0 if (r.code, coding, form) == (200, "gzip", True) and {"accept-encoding", "sec-fetch-site"} <= set(vary) else 1)
PY
```

It prints these five lines, and ends with exit code 0 for them alone:

```text
status 200
Content-Encoding gzip
Vary has Accept-Encoding: True
Vary has Sec-Fetch-Site: True
sign-in form True
```

The two `Vary` lines are the criterion: the header names more than these two, and the other names are not checked.
The program prints a line for every outcome, never a traceback, and only class names of errors. Every outcome but
the five lines above is one of these, by the line that shows it. "A fault of the site" means that the way back below
is weighed for it; exit code 1 is an answer that is not the expected one, 2 is no answer:

| What it prints | What it is |
|---|---|
| `Content-Encoding None`, both `Vary` lines `False`, `sign-in form True` | What the build before this one prints. With step 2 as expected it is a failed check: the site works, its answers leave the application larger than they need be, and the owner of the application is told. It alone is no reason to go back. |
| `sign-in form False`, with `gzip` or with `None` | A fault of the site: the answer is not the sign-in page. |
| `body: gzip answer does not decompress` | A fault of the site: the application said `gzip` and the body is not whole, valid gzip. |
| `body: not read whole: <class>` | The answer began and broke off. Read the pod as in step 1 and run the check once more; the same line again is a fault of the site. |
| `status` with anything but `200` (a `403`, a `500`, a `502`) | A fault of the site: the application answered with an error. The lines after it are about the error's own page and decide nothing. |
| a `Content-Encoding` that is neither `gzip` nor `None`, then `body: not decoded, ...` | On this path the application sends gzip or nothing: its compression marks an answer with `gzip` alone. So the answer was changed between the application and the check, which asks the process directly, or the build is not the pinned one. Read steps 1 and 2 again; it is a failed check, told to the owner of the application, and the way back is weighed once the digest is known to be right. |
| one `Vary` line `False` beside `gzip` | A failed check like the first row: told to the owner of the application, alone no reason to go back. |
| `no answer: <class>` (`ConnectionRefusedError`, `TimeoutError`), exit code 2 | No result: nothing listened or nothing answered within 10 seconds. The pod is read as in step 1, and the check is run again when `web` is Ready. |
| an error of kubectl, and no line of the program | No result, as the row above. |

**Later: the memory of `web`.** Validation's view now stays in the memory of the one process that serves every
workspace, and nothing watches that after the merge. These two commands only read. They are run once a member has
opened **Validation** (step 4), or the morning after if no member has:

```sh
K get pod -l app.kubernetes.io/name=specpulse-hosted -o jsonpath='{range .items[*].status.containerStatuses[*]}{.name}={.restartCount} {.lastState.terminated.reason}{"\n"}{end}'
K top pod -l app.kubernetes.io/name=specpulse-hosted --containers
```

The first prints `web=0` and `provision=0` with nothing after the number. A `web` with restarts and the reason
`OOMKilled` was stopped at its limit of 4Gi. One such restart is noted in the pull request with its time, and the
owner of the application is told. A second one, or memory in `top` that stays near the limit and grows from one
reading to the next, is a fault of the site, and the way back is the one below: the previous digest, under which
Validation keeps nothing. Any other reason, or restarts without one, is read as in step 1. The numbers of `top` are
noted in the pull request; there is no earlier reading to compare them with.

**Through Cloudflare this cannot be told.** `https://specpulse.ai/login` comes through Cloudflare, which may
compress a plain answer or code a compressed one again, so a `Content-Encoding` seen there proves nothing about the
application, and a missing one disproves nothing. What a visitor's browser receives is therefore not checked here.
The log does not help: the hosted web process disables logging and keeps no access log.

**Going back to `509ecd82` is the revert of this pin's pull request**, which puts
`sha256:509ecd8250305dd50303dc244668d0ad351e4799d86ce570f4a9687820bffd2d` back in the places that "Pins" names,
the comment over `IMAGE` included. With no Job listed it runs nothing but the site's own Recreate. Both builds have
the same schema and store the same rows, so `509ecd82` reads everything that `c5465f0e` wrote. **Open pages have to be
reloaded after it**, the sign-in page too: `509ecd82` does not know the masked token and refuses the next form or
action of a page that `c5465f0e` sent with 403. Sessions stay, and a reload mends it. The application's answers then
leave it uncompressed again.

## Delete the old restore points

**All but the newest two are deleted**, by the owner's decision of 2026-12-26. That replaces the earlier decision that the
older ones stay, which an entry above still states. It is for `/data` alone: the restore points under `/control` stay. A
one-shot Job, `prune-r1`, did it beside the running site, after it had proven that both of those open. The pull request that
took the Job out, #2737, has these lines of its log: every restore point with the number of its files and its bytes, kept
or deleted, and the last line. The SHA-256 of the two that were kept, before and after the deletions, were lines of the
same log, and the operator compared them there before the Job went. The last line was:

```text
PRUNE_OK kept=2 deleted=7 freed_bytes=20551213056
```

That is 7 restore points and 20551213056 bytes.

The way back to a build before those two is gone, wherever an entry above needs one of the deleted restore points for it.
`/data/.pre-roll-20261223-80bb608e` went too: it was `BASE` of `scripts/specpulse-clone/clone.py`, so a data refresh with
that script needs another base first.

What the Job did not prove or prevent:

- It moved each file into a directory of its own and compared it there before the deletion, so another file that took the name
  was not deleted. A file that somebody wrote to in place, after that last comparison, would still have been deleted. Nothing
  that runs on the volume writes in a restore point.
- It compared the device of a file as well as its inode, size and time, but no test covered the device by itself.
- Nothing but the time of the merge was there to keep it clear of 02:00 to 03:00 UTC. It had no schedule and did not look at
  the clock.

**A copy whose name begins with `pre-model-accounts-` is never selected or touched, wherever it lives.** It was saved by
itself and is never rotated.

To do it again, take the files back from the merge commit of #2736, which still has them and has the guard for that copy,
and from no earlier one:

```text
5dc4db5d0482fda15d26d0189656a99ce01554a4
```

From it come the Job (`kubernetes/apps/specpulse-hosted/prune/`), the Flux file that applies it
(`kubernetes/apps/clusters/ai/specpulse-hosted-prune.yaml`: without it Flux makes no Job), its tests
(`scripts/tests/test_specpulse_hosted_prune.py`), its entry in `scripts/tests/test_manifest_paths.py`, and this section as
it was there, with the table of the Job's last lines: that table says what a refusal or a failure means. The tests do not
pass as they come back. They hold the image and the names of that day (`IMAGE`, `DELETE`, `KEEP`) and ask this section for
the Job's name and the name of the branch that takes it out again: all of these are set anew, with the Job.

Give the Job a name that was not used yet and the site's image of then, in a reviewed pull request. List the volume first and
give the Job those names, to delete and to keep: with other names it deletes nothing. Merge it so that the Job is clear of
02:00 to 03:00 UTC, and of the other backups with a fixed time. Do not restart or roll the site while it runs. Nobody deletes
a restore point of an earlier roll by hand.

| UTC | What runs then |
|---|---|
| 22:30 | the dump of the hosted site's identity database (`sp-identity-pg-dump`) |
| 23:00 | the dump of the private site's database (`specpulse-pg-dump`) |
| 23:30, Sunday | the check that the newest hosted dump opens (`sp-identity-pg-open`) |
| 01:30 | the Velero schedule `specpulse-identity`, which copies the hosted dumps |
| 02:00 | Velero's daily |
| 03:00, Sunday | Velero's weekly |

## The kartra.com workspace: analyses with the standalone's keys

Enabled 2026-12-15, 14:37Z to 14:39Z (owner: "Enable analysis for kartra on specpulse.ai. Use the same keys that are
used on specpulse.chifor.me"). The workspace is `sp-1c3d4381c297bf3674e8a2b798ff3e5c`, written `<dir>` below for
`/data/workspaces/sp-1c3d4381c297bf3674e8a2b798ff3e5c`. The clone of the standalone's data left it with no GitHub
token, no seat and no schedule. Nothing in this section restarts or rolls anything: a scheduled run is a fresh child
process that reads the workspace's secrets and its seats file each time (`scheduler_process.py` sets
`SPECPULSE_SEATS_FILE` and `SPECPULSE_SECRET_KEY` for it), and no manifest, Secret, env or image changed. The web
process also reads the stored secrets on every signed-in page, so a restart is never needed, and it repairs nothing:
a secret stored under the wrong key broke every signed-in page of the workspace until it was stored again ("Incident
2026-12-15" below). Run the key check (below) after every secret write.

**Why the operator set it, and not Settings.** The workspace is on the legacy (non-guided) path:
- it has no `workspace_setup` row, because the clone predates migration 0023, and `connections.initialize` adds that
  row only to an empty workspace;
- it has no `workspace_connections` row.

So `connections.ready()` is true, `SecretStore.managed_model()` returns nothing, and the seat comes from the
workspace's seats file, as in the standalone. The guided Connections flow offers only an Anthropic API key or a router
workspace subscription (`SP_ROUTER_ORIGIN`, an env change), never a fixed router key.

**What it holds.** The GitHub token and the router key are **one-time copies** of the standalone's
`specpulse-secrets` values (`kubernetes/apps/apps/specpulse/specpulse-secrets.sops.yaml`):

| Value | Where in the workspace | Copy of | Fingerprint |
|---|---|---|---|
| GitHub token | the workspace's encrypted store, `secrets.github_token`, under the gateway's workspace key `key(key(root, "workspaces"), "data:<realm>")` (`specpulse.hosted.registry.key`; `gateway.py` builds `Workspaces(path, key(root, "workspaces"))`, then `runtime.Workspaces.get`). Stored again under that key at 16:21Z; the 14:38Z write used `key(root, "data:<realm>")` (the incident below) | `github-token` | `310274` (sha256 `31027464953c…`, 93 characters, a fine-grained token) |
| Router key | `<dir>/router-key`, a regular file, 0600, 10001:10001 | `router-key` (the `specpulse-app` router key) | `da0632` (sha256 `da063240bce6…`) |

**A rotation must be repeated for the workspace.** The standalone stores its `github-token` again from the Secret
on every start; the workspace never does. After rotating `github-token` or `router-key` in `specpulse-secrets`, copy
the new value into the workspace (below). The token expires on the same date in both apps.

**The seats file**, `<dir>/seats.toml` (0600, 10001:10001). It names files, never a secret. It holds the standalone's
two tables, with the workspace's key file:

```toml
[router]
url = "https://router.chifor.me"
route = "claude-sub-opus"
target_model = "opus"
key_file = "/data/workspaces/sp-1c3d4381c297bf3674e8a2b798ff3e5c/router-key"
billing = "included"

[router-chat]
url = "https://router.chifor.me"
route = "pool-codex"
target_model = "gpt-6-astra"
key_file = "/data/workspaces/sp-1c3d4381c297bf3674e8a2b798ff3e5c/router-key"
billing = "included"
```

The judge is `[router]` (judgement `seat = "router"`, model `claude-opus-5-5`, no fallback seats). `[router-chat]` is
provisioned but unused, as in the standalone. The pod reaches `router.chifor.me` at the edge VIP (Talos host entry)
through `specpulse-hosted-to-edge`.

**The schedule is `0 6 * * 0` (UTC): Sunday 06:00.** That is two hours after the standalone's `0 4 * * 0`. Both runs use
the same `claude-sub-opus` route and the same key, with concurrency 6 each. Run at the same time, they would double
the calls against one subscription's limits, and either run could fail. The first fire is 2026-12-20 06:00 UTC: the
hosted poller recorded `scheduler_state` = (`0 6 * * 0`, `UTC`, since 14:38:56Z). No manual run was started.

**How it was set.** Each setting used the app's own mechanism. Each value moved only through a pipe from the
standalone pod into the hosted `web` container, inside one shell, and only its fingerprint was printed. In the `web`
container, the workspace key goes into that shell's environment, never into an argument. **This is the corrected
derivation, the gateway's two steps.** The one run at 14:38Z had `key(root, "data:" + realm)`, one step short, and
caused the incident below. Once `cchifor/specpulse` #122 is deployed, use its `secret-set` for a first install (below)
and derive nothing. Until then, **run the root guard first** ("The key check", below), and derive or write nothing if
it fails: a key derived from a mounted root the web does not hold reproduces the incident.

```sh
R=sp-1c3d4381c297bf3674e8a2b798ff3e5c
SPECPULSE_SECRET_KEY=$(python -c 'import sys
from pathlib import Path
from specpulse.hosted.registry import key
root = Path("/run/secrets/root").read_text(encoding="utf-8").strip().encode()
sys.stdout.write(key(key(root, "workspaces"), "data:" + sys.argv[1]).decode())' "$R")
export SPECPULSE_SECRET_KEY
```

1. **Dry checks first, nothing stored.** Both ran in the hosted pod, with the value in memory.
   - The token: `gitio.preflight.check_connection`, the check behind Settings "Test credentials". It ls-remotes both
     repositories in a temporary directory. Then the Connections CI check: `GitHub.read` of
     `/repos/kartrainc/kartra-ai/actions/runs?per_page=1`. Result: both readable, `main` and `develop` found, CI
     results readable.
   - The key: `RouterSeat(...).probe("claude-opus-5-5")`, which is `GET /v1/routes`: free, no inference. Result:
     passed.
2. **The token:** the standalone's `github_token`, decrypted from its database (read-only), piped into
   `specpulse secret set github_token --value-file /dev/stdin --db <dir>/app.db`. This is the command the
   standalone's `github-token` init container runs. It printed `stored github_token (310274)`, but under the
   one-step key, and its check decrypted with that same key, so it passed. At 16:21Z the operator stored the row again
   under the gateway key with `SecretStore.set` (the same fingerprint, `310274`).
3. **The key, then the seats file.** `/run/specpulse/keys/router-key` of the standalone was piped into a new
   `<dir>/router-key`, created with `O_EXCL` and mode 0600. Then `seats.toml` was replaced atomically: a temporary
   file in the same directory, then `os.replace`. Key first, so no run can see `[router]` without its key. Check
   (read-only, free probe): `SPECPULSE_SEATS_FILE=<dir>/seats.toml specpulse seat status --db <dir>/app.db --probe`
   printed `router: usable`, the key file's `da0632`, and `probe router: passed`.
4. **The schedule, last**, so it cannot fire without a token and a seat:
   `printf '[operational]\nschedule_cron = "0 6 * * 0"\n' | specpulse profile import --db <dir>/app.db --dry-run -`,
   then the same command without `--dry-run`. Only the given field changes (`merge_profile`). It printed `The next
   scheduled run is Sun 20 Dec, 06:00 (UTC)`.

**Repeating a copy after a rotation:**
- The token: the root guard first (below; write nothing if it fails), then revoke the old token at GitHub, then step 2
  again with the corrected key above, then the key check (below). `secret set` replaces the stored value, but the
  running web stops redacting the old one, so it must be worthless by then. A workspace admin can instead replace it
  in Settings' credential form, which keeps the old value redacted. `secret-set` from #122 does not rotate: it refuses
  to replace a readable value, for the same reason.
- A first install with #122 deployed (no `github_token` row yet): pipe the value into
  `K exec -i deploy/specpulse-hosted -c web -- python -m specpulse.hosted secret-set "$R" github_token`. It stores it
  under the gateway's own key, prints only `stored github_token (<fingerprint>)`, and then runs the key check itself.
- The key: write the new value to a temporary file in `<dir>`, mode 0600 and owner 10001:10001, as the original
  was. Writing it from the `web` container gives the owner, because the container runs as 10001. Create the file with
  `O_EXCL` and mode 0600, as step 3 did. Then `os.replace` it over `router-key`, and run the step 3 check.
- In both cases, compare the new fingerprint with the Secret's: the sha256 of the value, never the value.

**Undo: pause, or revoke.** They are two different undos, and none of their steps restarts anything.
- **Pausing** stops the scheduled runs and all spending on the owner's router key. It leaves the token in the
  workspace, and there the token is not harmless. A workspace admin can still list the repositories it reads
  (Connections "discover"). The admin can also start analyses again on a model connection of their own (Settings,
  Connections), and those runs fetch with the token.
- **Revoking** the workspace's access is the pause, then the token's removal. For a revoke, the removal and its check
  are mandatory.

**The state check** (read-only) is used by the steps below. It prints the recorded schedule, the live run (from the
run lease, as the scheduler decides it), the pending and started analysis and validation requests, and whether a
`github_token` row is stored:

```sh
R=sp-1c3d4381c297bf3674e8a2b798ff3e5c
K exec -i deploy/specpulse-hosted -c web -- python - "$R" <<'EOF'
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from specpulse.db import connect_read_only
from specpulse.pipeline import lease
with closing(connect_read_only(Path("/data/workspaces") / sys.argv[1] / "app.db")) as db:
    row = db.execute("SELECT cron FROM scheduler_state WHERE id = 1").fetchone()
    print("schedule", repr(row and row[0]))
    since = lease._stamp(datetime.now(UTC) - timedelta(seconds=lease.STALE_AFTER_S))  # as the scheduler decides
    live = db.execute("SELECT r.id, r.trigger FROM run_lease l JOIN runs r ON r.id = l.run_id WHERE l.id = 1"
                      " AND r.status = 'running' AND l.heartbeat_at >= ?", (since,)).fetchall()
    print("live", ", ".join(f"run {i} ({t})" for i, t in live) or "none")
    for table in ("run_requests", "validation_requests"):
        states = db.execute(f"SELECT state, count(*) FROM {table} WHERE state IN ('pending', 'started')"
                            " GROUP BY state ORDER BY state").fetchall()
        print(table, ", ".join(f"{s}={n}" for s, n in states) or "none")
    stored = db.execute("SELECT 1 FROM secrets WHERE name = 'github_token'").fetchone()
    print("github_token", "stored" if stored else "not stored")
EOF
```

**To pause**, in this order:
1. **Schedule off:** the step 4 import with `schedule_cron = ""`. Then repeat the state check until it prints
   `schedule ''`: the poller has recorded it. It checks every workspace every 5 seconds.
2. **Seat off, which also stops manual launches on the owner's key.** It does not stop a run on a model connection
   that an admin adds in Settings. Only removing the token stops that (the revoke, below). Replace `seats.toml`
   atomically with exactly the default
   that `provision_storage` writes (90 bytes, sha256 `aad1c14da82b55c8…`):

   ```toml
   [anthropic-api]
   key_file = "/data/workspaces/sp-1c3d4381c297bf3674e8a2b798ff3e5c/api-key"
   ```

   The app has no switch that refuses an admin's "Request analysis" on this legacy workspace, and no cancel for a
   running analysis. A workspace admin can also turn the schedule on again in Settings. The seat is the lever. The
   scheduler resolves a run's seat before it takes the run lease (`scheduler.py`: `seat_for`, then `run_analysis`).
   The judgement names `router`, and the default has no `[router]` table. So from here a requested or scheduled run
   fails before its lease and before any fetch, and uses neither the key nor the token. A request made now stays
   `pending` and fails again on each check, so it starts as soon as a `[router]` seat returns. Read the state check
   before ever restoring one.
3. **Wait for the work in flight.** A run that started before step 2 keeps the seat and the key it loaded, and its
   child process reads the token. Changing files does not stop it. Repeat the state check until it prints `live none`
   and neither request table has `started`. A workspace admin can cancel a validation (the Validation page, "Cancel").
   An analysis has no cancel. Only a pod replacement ends one early, and that stops the analyses of every workspace:
   it is the owner's decision.
4. **Then delete `<dir>/router-key`.** No run holds it any more. The pause is complete.

**To revoke the workspace's access**, pause first (steps 1 to 4), then:

5. **Make the token worthless first.** It is also the standalone's token: the same value, `310274`.
   - Deleting the row ends the hosted web's render-time redaction of it on this workspace's pages, but the value
     stays valid at GitHub.
   - Revoking it at GitHub also breaks the standalone's analyses until the standalone has a new token.

   So, in this order:
   1. rotate the standalone's token (`docs/runbooks/specpulse.md`, "GitHub token");
   2. revoke the old token at GitHub;
   3. go on to step 6.

   If the owner keeps the old token valid instead, record that decision with the revoke.
6. **Delete the row** with the app's own delete, the one Connections "Disconnect" uses. There is no CLI for it. It
   matches the row by name, so no key check is needed first:

   ```sh
   K exec -i deploy/specpulse-hosted -c web -- python - "$R" <<'EOF'
   import sys
   from contextlib import closing
   from pathlib import Path
   from specpulse.db import connect
   from specpulse.hosted.registry import key
   from specpulse.secrets import SecretStore
   realm = sys.argv[1]
   root = Path("/run/secrets/root").read_text(encoding="utf-8").strip().encode()
   with closing(connect(Path("/data/workspaces") / realm / "app.db")) as db:
       SecretStore(db, key(key(root, "workspaces"), "data:" + realm)).delete("github_token")  # commits on its own
   EOF
   ```

7. **Check the revoke.** The state check must print `github_token not stored`. It prints nothing for the delete
   itself, and the delete succeeds even when there was no row. With #122 deployed, `secret-check "$R"` must then list
   no `github_token` row and exit 0.

Both snippets were drilled in the deployed image (8f9983e2, specpulse be42f89) on a synthetic workspace with no
network. The state check printed the schedule, a live manual run, and `live none` once its heartbeat was stale. The
delete bumped the secret generation, as Disconnect does. A realm with no directory fails with `unable to open
database file`, and creates nothing.

**Who can spend it.** When this was enabled, the workspace had 1 admin and 3 viewers. A kartra admin can request runs
and change the schedule and the budget, all on the owner's router key. An admin can also list the repositories the
token reads (Connections "discover"). A later guided Connections connect in Settings takes over: a verified model
connection replaces the seats-file seat, and a repository connection replaces this token.

**Residual.** Hosted render-time redaction knows the stored secrets (the token, from step 2) and an `api-key` file,
not `router-key`. The key is read only in a run's child process, and that process redacts its logs and the model's
output with it.

### The key check: run it after every secret write

It decrypts every stored secret of the workspace under the gateway's key, read-only, and prints each one's name,
fingerprint and state, never a value. Every row must print `readable`. One `UNREADABLE` row breaks every signed-in
page of the workspace (the incident below); a restart does not help.

**First, the root guard.** The check reads the mounted `/run/secrets/root`. `secrets-web` is a projected Secret
volume, updated in place under a running pod, while the web keeps the root it started with. So the check is only
meaningful if `specpulse-hosted-keys` has not changed since the `web` container started:

```sh
K get secret specpulse-hosted-keys -o jsonpath='{range .metadata.managedFields[*]}{.time}{"\n"}{end}' | sort | tail -1
K get pod -l app.kubernetes.io/name=specpulse-hosted \
  -o jsonpath='{.items[0].status.containerStatuses[?(@.name=="web")].state.running.startedAt}{"\n"}'
```

The first time must be older than the second. Any change of the Secret counts, not only `root`. If it is newer,
stop and write nothing: the check could pass under a key the web does not hold, or flag a working row as unreadable,
and rewriting that row would break it. A root change is a coordinated migration (`docs/hosted.md` in specpulse).

**Then the check**, with each secret that must be there as `NAME=FINGERPRINT` (the six hex characters of the
value's sha256, from the source). An expected name that is absent prints `MISSING`, one stored with another
fingerprint prints `WRONG-VALUE`, and both fail it, so an empty store or a write to the wrong workspace cannot pass:

```sh
R=sp-1c3d4381c297bf3674e8a2b798ff3e5c
K exec -i deploy/specpulse-hosted -c web -- python - "$R" github_token=310274 <<'EOF'
import sys
from contextlib import closing
from pathlib import Path
from specpulse.db import connect_read_only
from specpulse.hosted.registry import key
from specpulse.secrets import SecretStore, fingerprint
realm, expected = sys.argv[1], dict(a.split("=", 1) for a in sys.argv[2:])
if not expected:
    sys.exit("name at least one NAME=FINGERPRINT that must be stored")
root = Path("/run/secrets/root").read_text(encoding="utf-8").strip().encode()
store_key = key(key(root, "workspaces"), "data:" + realm)  # the gateway's two steps
bad = 0
with closing(connect_read_only(Path("/data/workspaces") / realm / "app.db")) as db:
    store = SecretStore(db, store_key)
    rows = db.execute("SELECT name, fingerprint FROM secrets ORDER BY name").fetchall()
    for name, stored in rows:
        try:
            ok = fingerprint(store.get(name)) == stored
        except Exception:
            ok = False
        wrong = name in expected and expected[name] != stored
        bad += not ok or wrong
        print(name, stored, "UNREADABLE" if not ok else "WRONG-VALUE" if wrong else "readable")
for name in sorted(set(expected) - {name for name, _ in rows}):
    bad += 1
    print(name, "-", "MISSING")
sys.exit(1 if bad else 0)
EOF
```

**If a row is `UNREADABLE`** and the root guard holds, it was stored under another key. Store it again under the
gateway key only if you know its history: it was the first value of that name in the workspace, and you hold the
same value (the 16:21Z fix below). Otherwise an earlier value may have been overwritten, and making the pages render
again would show it unredacted: restore the workspace from its restore point instead.

Once `cchifor/specpulse` #122 is deployed, the commands replace both steps. `secret-set` and `secret-check` refuse a
mounted root that is not the one the running web started with: the web records a one-way mark of it in its own `/tmp`
at startup. `K exec deploy/specpulse-hosted -c web -- python -m specpulse.hosted secret-check "$R"` prints each row's
name, fingerprint and `readable`, `mismatch` or `unreadable`, and exits 0 only when every row is readable; it takes no
expected names, so on an empty store it prints `no stored secrets (this does not test the key)` and exits 0. After a
`secret-set`, compare the fingerprint on its `stored` line with the source's. `secret-set` repairs an unreadable row
only when the history above holds and can be proved: the sole row, at secret generation 1.

### Incident 2026-12-15: every signed-in page returned 500 (15:14Z to 16:21Z)

**Timeline (UTC):**
- 12:19:53: the last successful signed-in page load before the change.
- ~14:38: step 2 stored `github_token` with `specpulse secret set`, under `key(root, "data:" + realm)`. The CLI ran in
  a separate `python` process in the `web` container (`kubectl exec`); the web process kept running. Steps 3 and 4
  followed: the router key file, `seats.toml`, then the schedule import. The poller recorded the schedule at 14:38:56.
- 15:14:23: the first signed-in request after the change. `GET /`, just after a successful `/auth/callback` 303, and
  `GET /favicon.ico` got Starlette's plain-text 500 (21 bytes, `Internal Server Error`). Every signed-in request
  failed from then on. Signed-out pages (`/login`, `/auth/start`, `/auth/callback`) worked.
- 16:16:45: the pod was deleted. The new process was Ready at 16:17:15, and signed-in pages still returned 500.
- 16:21: the operator stored the row again under the gateway key, with `SecretStore.set` (fingerprint unchanged,
  `310274`; the hosted web keeps no cached copy of the stored secrets, so the next request used it). A full-stack
  in-process check (`hosted_app`, with only `resolve` replaced) gave 200 for `/`, `/settings` and `/api/v1/bootstrap`.

**Cause.** The two derivations differ. The gateway's workspace key is `key(key(root, "workspaces"), "data:" + realm)`:
`gateway.py` builds `Workspaces(path, key(root, "workspaces"), ...)`, and `runtime.Workspaces.get` and its scheduler
poller apply `key(self.root, "data:" + realm)`. The script applied `key(root, "data:" + realm)` to the raw root, so
the row was encrypted under a key the web app does not have. Every signed-in render builds its redaction set with
`render.protected()`, which decrypts every stored secret (`SecretStore.values()`), the 404 handler's included. That
raised `cryptography.fernet.InvalidToken` for every signed-in page and API call. Redaction fails closed by design. The
signed-out pages render with an empty redaction set, so they worked. The step 2 check, and the operator's first
in-process test (it built `Workspaces(path, root, ...)` directly), used the same one-step key, so both passed.

**Why nothing showed it.** `specpulse.hosted` calls `logging.disable(logging.CRITICAL)` and runs uvicorn with
`log_config=None`, so the traceback was dropped: no line in the pod log. Reproduced locally with synthetic data
(specpulse `be42f89`, the deployed source):

```
GET /
  hosted/gateway.py:146 __call__          await target(scope, receive, send)
  web/pages.py:92 index                   view = dashboard.dashboard_view(
  web/dashboard.py:526 _chart             aria = redact(f"Completion by week, ...")
  web/render.py:109 redact_text           return logredact.redact(text, protected(request))
  web/render.py:96 protected              values.extend(state.secret_store_factory(conn).values())
  secrets.py:125 values                   return [self._fernet.decrypt(r[0]).decode("utf-8") for r in rows]
cryptography.fernet.InvalidToken
GET /favicon.ico (no route: the 404 handler)
  web/app.py:228 http_error               render.redact_deep(exc.detail, lambda text: render.redact_text(request, text))
  web/render.py:96 protected              (as above)
cryptography.fernet.InvalidToken
```

**Fix:** the live fix was the 16:21Z store under the gateway key. The operator knew the row's history: the clone had
left the workspace without a token, so the 14:38Z write was a first install and nothing earlier lost its redaction.
The product fix is `cchifor/specpulse` #122 (open, not yet released or deployed):
- `python -m specpulse.hosted secret-set REALM NAME`, value on stdin, stores a workspace secret under the gateway's
  own key, so no key is derived by hand again. It installs a missing secret. It repairs a row like this one only when
  it can prove that row was the workspace's first and only secret write (the sole row, `secret_generation` 1) and the
  supplied value is the same. A cloned workspace may carry its source's generation counter, so here it may refuse.
  It refuses a replacement, a guided workspace, a running analysis, any store with a row the key cannot read, and a
  mounted root that differs from the one the running web started with. `secret-check REALM` is the key check.
- The web writes one stderr line for each exception that escapes a request: `Request failed <ExceptionType> <route
  template>` (or `unmatched`), never the message, path, query or workspace. Alloy ships it to Loki, like the
  `Provisioning deferred` line; the probe for it is proposed under "Monitoring: stalled provisioning".
Until #122 is deployed, use the corrected derivation and the key check above.

**Lessons:**
- After any out-of-band secret write, decrypt every row under the gateway's key (the key check).
- A restart is not a diagnostic step for this app: the web keeps no per-process copy of the stored secrets.
- Test an operator change through the full stack (`hosted_app`), not by building `Workspaces` by hand: the hand-built
  test repeated the wrong derivation and passed.

**What else could cause it again.** Any write to a workspace's `secrets` under a key other than the gateway's: a
hand-derived `SPECPULSE_SECRET_KEY` for `specpulse secret set`, or a script calling `SecretStore` with such a key. A
change of the `root` Secret does the same to every stored row at the web's next start; until then the running web
keeps its startup root, while a key check or `secret-set` reads the new file. Changes to the seats file, the router
key file or the schedule (`profile import`) do not touch the redaction set and cannot cause it. A run whose child
process cannot decrypt the token fails that run only.

## Maintenance scale-down (how Flux is kept from undoing it)

Use reviewed Git commits throughout. Flux reconciles manual scale changes. An approved window
uses the following sequence. Routine image updates leave the markers off.

1. In `kubernetes/apps/apps/edge/proxy/maintenance.yaml` change only `data`. Use
   `{specpulse-ai: ""}` for an app-only stop or `{specpulse-ai: "", specpulse-ai-auth: ""}`
   for a window including identity. Prepare the off change in advance. Key presence, including
   an empty value, activates the page. Verify convergence below before proceeding.
2. For offline backup, wait for `edge-proxy`, `specpulse-hosted-identity`, `specpulse-hosted-install`
   and `specpulse-hosted-app` to be Ready at the **same marker revision**, then take
   `just sp-backup-baseline`. Keep main clear until the first stop commit. The diff from the
   baseline must contain exactly the one replica line.
3. Confirm no provisioning is running. Stop the app with its own `replicas: 0` commit in
   `app/deployment.yaml`. Verify the old pod and writers are gone. If required, stop identity in
   a second replica-only commit in `identity/keycloak.yaml`. Reconcile the Git source and affected
   Kustomizations after each merge, in dependency order (identity, install, app). Check Ready and
   `lastAppliedRevision`. Leave the install Job and suspension flags alone. Verify volume ownership
   and writer shutdown before offline work.
4. Resume with separate replica-only commits in reverse order. Wait for identity readiness before
   starting the app. Keep **all** markers until the app is 2/2 Ready, its worker is healthy and
   sign-in works through the admin LAN bypass. Reserve clone tooling's postcheck for the clone
   procedure with matching image pins.
5. Remove every key together (`data: {}`) in a forward commit. Verify convergence again, including
   public login and identity discovery.

The switch changes what visitors see. Schedulers keep running and admitted writers can still
write. Admin VLAN peers (including other devices) and the two hosts' allowed cluster callers
continue to the normal sign-in and backend routes. If the backend is down they see the scheduled
page too. The tunnel has no bypass. The Gatus login check pages after five minutes, including
during planned windows. Expect that page and check for recovery.

### Check the marker in both directions

Reconcile the source and `edge-proxy`. Allow at most five minutes from reconcile. Confirm the
`apps` dependency and `edge-proxy` are Ready and the latter applied the intended revision.
Compare the desired and Ready DaemonSet counts with the pod list. Run the following on **every**
current pod and re-list if the membership changed. Require a successful exec and the expected
state of **both** keys. Missing output or transport errors leave the state unknown.

```sh
kubectl -n flux-system get kustomization apps edge-proxy
kubectl -n edge get ds edge-proxy
kubectl -n edge get pods -l app.kubernetes.io/name=edge-proxy
kubectl -n edge exec <pod> -c caddy -- sh -ec '
  for key in specpulse-ai specpulse-ai-auth; do
    if test -e "/etc/edge-maintenance/$key"; then echo "$key on"; else echo "$key off"; fi
  done'
```

Resolve each host with public DNS. Use its own Cloudflare A record. Confirm the Cloudflare
ray and repeat the same requests on recovery. Filter cookies and login forms out of the output.

```bash
check_public() {
  curl -sS --max-time 10 --resolve "$1:443:$2" -H "Accept: $3" -i "https://$1$4" |
    grep -Ei '^(HTTP/|cf-ray:|content-security-policy:|cache-control:|retry-after:|refresh:|content-type:)|^\{"error":|<title>SpecPulse is'
}
check_public specpulse.ai "$APP_IP" text/html /login
check_public specpulse.ai "$APP_IP" application/json /login
check_public auth.specpulse.ai "$AUTH_IP" text/html /realms/sp-login/protocol/openid-connect/auth
check_public auth.specpulse.ai "$AUTH_IP" application/json /realms/sp-login/.well-known/openid-configuration
# Once identity is back, confirm the issuer without printing the discovery document.
curl -fsS --max-time 10 --resolve "auth.specpulse.ai:443:$AUTH_IP" \
  https://auth.specpulse.ai/realms/sp-login/.well-known/openid-configuration |
  jq -e '.issuer == "https://auth.specpulse.ai/realms/sp-login"'
```

An enabled host must give 503, `Retry-After: 60`, no-store, the page CSP and the scheduled
maintenance wording for HTML. Check JSON for `busy` on the app and `temporarily_unavailable` on
discovery. Only the app document refreshes. An unmarked, healthy app serves login with 200 and
an unmarked identity serves discovery with 200 and the expected issuer. Verify that neither
returns a cached maintenance page. The bare identity authorization URL lacks client parameters
and may return a client error when running.

If enabling fails, remove the keys in a **new commit** and complete the full off check before
proceeding with automatic fallback alone. If disabling fails, hold the window, unblock Flux,
remove the keys again in a forward commit and repeat all checks. If the optional ConfigMap
itself must be removed, include its resource reference and update the renderer and projection
test for that absence in the same recovery PR. **Never revert marker-off.** A revert turns the
page back on.

### Public acceptance during an ordinary release

While the app rolls, repeat the two public login requests above with markers off. Check 503,
the temporary-unavailability text or JSON, retry hint, CSP and no-store, followed by a fresh
200. Record the result here. If no 503 is seen, retry on the next roll or approved window.
Keep the LAN fallback even if Cloudflare substitutes a response and report that result to the
owner. Never stop the service just to test it.

### 2026-12-18 release verification (UTC)

- Edge #2474 (`a4ed5311`). Relay queued the four workers’ advance notices at 18:40:45–46,
  rollout notices at 18:52:15–16 and the all-clear at 19:00:52–53. The Relay E2E lease was clear.
  All three replacement pods served both staged names with matching certificates, zero restarts and
  both markers absent. The full LAN smoke passed. Both login pages answered 200 in 86 paired samples.
  The Gatus reload retained all 24 prior endpoints and added the public login check. The new probe
  passed both conditions. No live maintenance switch was exercised.
- App #2475 (`670324b5`). SpecPulse #143 (`ca442a44`), publish run 197044, image digest prefix
  `ca70b60e` on both installations. The schema remained at 0028. The hosted restore point
  `/data/.pre-roll-20261218-ca70b60e` passed integrity and migration checks using the
  online backup API above. A separate comparison confirmed that the token ledger row count
  and sum of the generated amount column matched the source. The hosted web and provisioning containers reached 2/2 Ready
  with zero restarts. Public identity discovery passed and anonymous home returned 303 to login.
- During the ordinary Recreate roll, paired public `/login` requests used a Cloudflare address
  with `--resolve`. From 19:03:12 to 19:03:45 we observed 22 HTML and 22 JSON 503s with a Cloudflare
  ray. Every body matched the unavailable page or busy JSON byte for byte. The CSP, no-store
  and 60-second retry hint survived. Only HTML had the 60-second refresh. Both requests returned
  fresh 200s at 19:03:47. This is an observation of this roll, with markers off.
- Standalone login returned the same HTML and JSON 503s from 19:03:00 to 19:07:01 during
  startup backup and integrity checks. All 150 pairs matched. Both returned 200 at 19:07:03.
  Chromium, Firefox and WebKit rendered the styled fallback at 360 pixels with one request.

### Scheduled page exercise, 2026-12-19 (UTC)

With owner approval and operator GO after notice to all four workers, both upstream
services stayed up. The two independent PRs had passed all checks at their reviewed
heads. We compared all 15 proxy resources on the final base `3eec647c`. Enabling
changed only the two marker keys. Both merge orders restored the exact baseline.
The recovery override in #2492 was temporary. Cleanup removed the source keys, the
override and its test assertions together with no change in rendered resources.
Keep the recovered state. Reverting the cleanup would restore both source keys behind
the override. Removing that override alone would activate both public switches. Use
a forward change that keeps the source keys empty.

| Observation | Enable #2491 (`9845cb13`) | Disable #2492 (`4fde1ec2`) |
| --- | --- | --- |
| Merged | 09:20:08 | 09:21:48 |
| Flux Ready at revision and live ConfigMap verified | 09:20:37 | 09:22:17 |
| Both keys verified on proxy ending j4w8b | 09:21:46 | 09:23:08 |
| Both keys verified on proxy ending lfxsw | 09:21:21 | 09:22:26 |
| Both keys verified on proxy ending mzrwn | 09:20:46 | 09:23:01 |

The times are observations rounded down to seconds. Public responses varied while
projections caught up. Check **every** proxy before relying on a switch. Once all
three mounts were enabled, Cloudflare returned the exact scheduled HTML and JSON
503 bodies on both hosts, with the expected CSP, no-store and 60-second retry hint.
Only the app HTML refreshed. Recovery proceeded through GitOps.

At 09:23:09 a second check with fresh public DNS confirmed uncached login and discovery
200s and the expected issuer. The bare authorization URL again returned its normal 400.
All mounts and the live ConfigMap were clear. The admin paths and private login stayed
healthy. The LAN smoke passed before and after the exercise. All three proxy pods kept
their identities with zero restarts. Gatus recorded five consecutive 503s from 09:20:47
through 09:22:47, then 200s at 09:23:17 and 09:23:47.

### Hosted login release, 2026-12-19 (UTC)

- Publish run 198725 built image digest `sha256:cfe62ea9…` from SpecPulse commit
  `76908a29` (#148). The image revision label matched that commit. Hosted release
  #2514 (`fe7984d9`) changed the app pin. Its diff left the standalone Kustomization
  and the `install-r1` Job manifest unchanged.
- At 17:20 the SQLite online copy in `/data/.pre-roll-20261219-cfe62ea9` passed
  integrity and migration checks for the one workspace. The token ledger count and
  generated total matched the source. The schema stayed at `0028_model_accounts`.
  This copy supports workspace rollback on the live volume only. This roll neither
  created nor verified an off-volume phase 2.5 backup set.
- Both maintenance markers were absent on all three proxies before and after the roll.
  During Recreate, paired public `/login` requests via Cloudflare first returned 503 at
  18:19:12. All 16 HTML responses matched the unavailable page and all 16 JSON
  responses matched the busy response. The page CSP, no-store and 60-second retry
  hint survived. Only HTML had the 60-second refresh. Both requests returned 200
  with the new login at 18:19:53.
- Flux applied `fe7984d9`. The prepare, web and provision image IDs matched the
  published digest. The pod reached 2/2 Ready with zero restarts. On the LAN and public
  routes, anonymous home redirected to login, identity discovery returned the expected
  issuer, and login, signup and both versioned assets passed. In a public browser
  check, `POST /auth/start` returned 204. The page script then navigated to
  `GET /auth/go`, which redirected the browser to the identity provider. The browser
  reached Google without another SpecPulse document. The check stopped before
  account authentication.

## Offline backup and restore drill (phase 2.5)

Design and reasons: `plans/2026-12-14-specpulse-hosted-phase25-backup-plan.md`. A backup is ONE matched set: the
Keycloak database dump, the `control` and `customers` volumes copied offline, and a manifest binding them to the exact
images and Git revisions. It is taken only with every writer stopped, encrypted to one age public key, kept on the
workstation outside any worktree, and copied to Drive. It is UNVERIFIED until the Drive read-back and a drill pass.
The workstation state directory (`SP_BACKUP_STATE`, default `~/.sp-backup`) must be owner-only, and every recipe proves it
first. Only Linux and Windows (Git Bash) hosts are supported; any other refuses (`FAIL state-host-unknown`). On Linux that
is mode 700 on each directory, none a symlink, each on a filesystem that enforces modes. Under Git Bash on Windows the
emulated mode is never read: the directory must be inside the user's profile, its NTFS ACL must be protected and hold one
rule, the invoking user's, inherited by everything inside, and nothing inside may grant anyone else, be a junction or have a
name ending in a dot or a space (`FAIL state-acl-*` names what failed). A missing directory is
created that way and an empty one is repaired; a populated one is never rewritten. `scripts/tests/specpulse-backup-acl-live.sh`
checks this on the workstation.
The set is secret-bearing (realm signing keys, possibly the Google broker secret, customer repositories): Tier C.

Before the first backup the owner generates the key: `just sp-backup-keygen` (network-disabled container, the private
identity goes only to the clipboard, then into the password manager entry; clipboard history and cloud sync must be off,
the recipe refuses otherwise). Commit the public recipient as `kubernetes/apps/specpulse-hosted/backup/recipients.txt`
(exactly one key; absent = the recipes refuse). The recipes also compare the cluster they talk to with the committed
`kubernetes/apps/specpulse-hosted/backup/cluster-id.txt` (the `kube-system` namespace UID) and refuse any other cluster,
whatever the context says. Keep every earlier private key until the sets it protects have expired.
Never put the key in OpenBao, CI, a transcript or argv.

**Capture (one outage, budget 90 min, the recipe's own timeout inside it):**

1. After marker convergence and the four-revision check in Maintenance scale-down, run
   `just sp-backup-baseline` BEFORE any stop commit (image IDs, revisions, the installer Job name resolved from the
   applied install revision, never assumed to be `install-r1`).
2. Stop by commits, as in "Maintenance scale-down": app to 0 and applied; confirm `web` and `provision` exited and no
   provisioning was in progress; then Keycloak to 0. `just sp-backup-clock-start` starts the outage clock at the FIRST stop
   (it is persisted and never silently restarted); `just sp-backup-stopped <baseline-sha> <first-stop-sha> <second-stop-sha>`
   checks that each stop commit changed ONLY its one `replicas: 1 -> 0` line, in that order, and DERIVES the expected
   applied revisions from them (Flux is compared with that derivation, never read back as "what it says now").
   `just sp-backup-check` is the read-only two-sample preflight (`backup` repeats it inside).
3. `just sp-backup <confirmed-public-key>`. It refuses unless the preconditions hold (twice, 20 s apart, with the same
   primary, claims and pod set; again at the end, with a watch kept from a snapshot resourceVersion): both Deployments at 0;
   applied revisions as derived; exactly the two claims bound to the recorded volumes; no pod but the CNPG instances
   (by ownership and label), the holder of the nightly dumps and dumps that have ended ("Nightly dump of the identity
   database"), the same pods and the instance of `sp-data-pg` ("PostgreSQL server for the workspace data"), the holder
   of the registry's copies and copies that have ended ("Nightly copy of the registry"), the
   baseline's completed installer pod and its own copy pod (admitted by UID, naming exactly
   the two claims); no `identity` session; the primary settled and never changed; exactly the two volume attachments, both
   on the copy pod's node. Inside the pod it checks the EFFECTIVE read-only flag of both mounts and the mount-root owner
   and mode before reading and again before publishing. It refuses a provisioned customer whose workspace database is
   missing, and Keycloak facts that are wrong (realms, `sp-provision`, no `sp-install`, the enabled Google broker, the exact
   callback list). It copies, never opens the source SQLite, verifies each stream's digest and byte count before age, and
   publishes atomically. It prints the manifest SHA-256: RECORD IT in the password-manager entry, keyed by the stamp.
4. Resume immediately (Keycloak Ready first, then the app), then run the post-resume checks (Keycloak Ready, app 2/2,
   worker health). Upload, read-back and the drill are OFF the outage path.
5. Off-site (off the outage path): `just sp-backup-upload <stamp>` copies the ciphertext to the dedicated versitygw bucket
   `specpulse-backups` with a bucket-scoped uploader key (clipboard: key id, newline, secret; cleared at once) over TLS that
   VERIFIES the versitygw CA (`SP_VERSITYGW_CA`; `SP_VERSITYGW_ENDPOINT` overrides the default), then starts the unscheduled
   leg itself, as a lowercase-named Job in the identity-checked context, and waits for its verdict. The leg freezes the
   generations whose objects are exactly the four ciphertexts plus the marker, copies and checks only those, re-lists to
   prove nothing moved, and writes each `COMPLETE` marker last; it never syncs or deletes. Pruning old generations is a
   separate manual step after verification.
   Then `just sp-backup-readback <stamp> <manifest-sha256>` downloads a FRESH copy from Drive into an empty directory with an
   independently recoverable rclone config (`SP_RCLONE_CONF`: Drive authorization and the crypt password/salt, ADR 0010),
   never the running cluster's Secret or the workstation copy. That config is made once, with the owner present, by
   `SP_CRYPT_ESCROW=<offline escrow file> just sp-readback-auth` (`scripts/specpulse-readback-auth.sh`): a token of its own with scope
   `drive.readonly` under rclone's built-in OAuth client (not the cluster's client, whose reset in an incident would revoke
   it), the crypt values from the escrow, and the refresh token only (no usable access token is stored). It is published
   as `~/.sp-readback/rclone.conf` only once verified: the refresh token works, it lists the decrypted backups, and Google
   reports exactly `drive.readonly` for rclone's client. If Google reports another grant, the file is kept unused and what it
   reported (the scope names and the client id) is printed: a wider or another client's grant is deleted and revoked at
   https://myaccount.google.com/permissions before authorizing again; a correct one means the check misread the answer
   (report it; no second sign-in). The owner's only step is one browser sign-in and approval on the
   printed `http://127.0.0.1:53682/...` link. Attach the file to the password-manager entry; `just sp-readback-auth-verify`
   re-checks it (run it every few months: Google expires a refresh token unused for six months). Every read-back first
   requires `SP_RCLONE_CONF` to be an absolute path (as the helper prints it) to a file the user owns in an owner-only
   directory outside the state directory, then runs the same verification in the container that downloads, and downloads
   with the token it just checked, so any other config (the cluster's included) is refused with
   `FAIL readback-conf-not-the-readback-shape`. Only fixed codes are printed, never rclone's own messages. One-off prerequisites for the owner: the bucket
   `specpulse-backups` on versitygw, an uploader key and a read-only key scoped to it, and Secret `specpulse-backups-reader`
   (keys `access_key_id`, `secret_access_key`) in `backup-offsite`.
   In place since 2026-12-15. The bucket is owned by the gateway's admin account (no IAM user may create a bucket), and its
   bucket policy is the only grant: the reader key has `s3:ListBucket` and `s3:GetObject`; the uploader key has those plus
   `s3:PutObject`, `s3:AbortMultipartUpload` and the two multipart listings. Neither key can delete, change the policy or
   see any bucket in ListBuckets, and both are refused on every other bucket (all checked live with throwaway objects, the
   recipes' own rclone commands included). Pruning a generation therefore needs the gateway admin key (`versitygw.env` on
   the NAS). The uploader key is in the owner's file (key id, secret, then a line naming bucket and endpoint): put ONLY the
   first two lines on the clipboard, because `sp-backup-upload` refuses anything but exactly two.

A stranded copy pod (the recipe died): `kubectl --context admin@ai -n specpulse-hosted delete pod sp-backup-copy
--wait` AND delete its deny policy (`kubectl --context admin@ai -n specpulse-hosted delete networkpolicy
sp-backup-copy-deny`; the recipe deletes both itself, by UID, on every exit it survives and creates both exclusively, so a
leftover of either makes the next run refuse), and confirm `kubectl get volumeattachments` no longer lists the two PVs
before resuming. A kill also leaves TWO markers in the state directory, `sets/.lock` and `run/copy.json`, and while either exists
`finalize` and `baseline --supersede` refuse with capture-active and the next `backup` with capture-in-progress, forever:
deleting the pod and the policy does not clear them, `just sp-backup-recover-capture` does (next paragraph).

A capture killed hard (power cut, closed terminal) also leaves `sets/.lock` and `run/copy.json` in the state directory, and its
`run.lock` (recovered by the next `drill-down`, or by the recovery below). After the pod and deny policy are deleted as above,
run `just sp-backup-recover-capture`: it recovers the dead run lock, proves the pod and policy are gone, checks that the two
records belong to ONE capture (matching token), removes them and the partial `.staging-*` directory, and refuses otherwise.
Then `just sp-backup-finalize` and a new baseline work.

**Drill memory ceiling.** The drill pod is memory-backed throughout (decrypted repositories and SQLite never reach node-local
storage), sized from the manifest inventory: the customers volume is twice the archived bytes plus 256 MiB, and the pod's
memory limit covers it. A drill whose total would exceed `SP_DRILL_MEM_CEILING_MIB` (default 32768, 32 GiB) is REFUSED with
`FAIL drill-exceeds-memory-ceiling` before anything is created; there is no disk fallback. When you hit it, either raise the
ceiling for a node that really has the memory (`SP_DRILL_MEM_CEILING_MIB=<n> just sp-restore-drill ...`; the node-fit check
still applies) or restore that set by the disaster-recovery procedure on a node sized for it.

**Ending a cycle.** After the resume (and after `just sp-restore-drill-down` if a drill ran) run `just sp-backup-finalize`: it
archives the cycle's records (`baseline.json`, `stopped.json`, `clock.json`) under the state's `run/archive/<run id>/` so the
next `just sp-backup-baseline` can start. It refuses while a capture is active (`copy.json`) or a drill is (`drill.json`, which
only `drill-down` removes), and while the cluster still shows a drill namespace or the copy pod. `sp-backup-baseline` itself
refuses over an open cycle and names this path; `just sp-backup-baseline-supersede` performs the same finalize first and never discards a
live drill's ownership record.

**Locks.** The recipes hold `run.lock` in the state directory and record its owner (PID plus process start). `just
sp-restore-drill-down` refuses while that owner is alive (a live drill or capture is never torn down), recovers the lock of a
dead owner by moving it aside and removing only the containers it recorded, and refuses a lock whose owner it cannot read:
inspect it and remove it by hand only once no run is active.

**Drill (any time, after the outage; only after `sp-backup-readback`):** `just sp-restore-drill <stamp> <manifest-sha256>`
with the identity on the clipboard and `SP_SOPS_AGE_KEY` pointing at the estate age identity (optional `SP_SPOOL_MIB`: the
decryptor's memory-backed spool; by default the wrapper sizes it from the largest read-back artifact plus 64 MiB, minimum 256,
so an archive of any size is accepted as long as the workstation has the memory; set it only to override. The data client's
`/tmp`, which holds the per-file inventory, is sized from the manifest the same way). It restores ONLY the fresh
Drive read-back (never the workstation copy), every object checked against the decrypted manifest first. The clipboard is
read once into a network-disabled container, then cleared and verified empty. It creates `sp-restore-drill` exclusively
(an existing one is refused, and teardown deletes only the namespace UID this run created), proves isolation FROM THE DATA
POD before any secret or archive arrives (a valid DNS query and TCP connects to controlled targets; only a timeout counts as
denial; a timeout counts ONLY where a data-less control pod in the same namespace, which policy lets egress, reached the same
target; otherwise the verdict is INCONCLUSIVE and the drill stops; the live `identity` target stays INCONCLUSIVE by design,
because the live namespace's own ingress policy refuses the control pod too), checks the drill token before every stage with
SelfSubjectAccessReview on the `pods/exec` subresource (allowed in the drill namespace, forbidden in `specpulse-hosted`), recovers the three SOPS Secrets at the commits and blobs recorded in the manifest (the revisions Flux
had applied), restores into a plain PostgreSQL pod (non-superuser `identity` owner) and memory-backed volumes, runs the
owner's SQLite checks, the exact inventory comparison and the PostgreSQL fact checks, then releases Keycloak and the app
health gate in order. The first failed stage stops the run: no gate is released after a failure. Output is PASS/FAIL lines only. `just sp-restore-drill-down` removes
the namespace; any PV left behind is reported and NEVER deleted by the recipe (investigate by claimRef, UID and handle).
Record a non-sensitive acceptance line keyed by stamp and digest. `just sp-backup-rehearsal` runs the whole path locally in
Docker with fault injection.

**Disaster recovery (the real restore, not the drill).** The scenario this section covers is the one the backup exists
for: the NAS is lost, so the cluster's PVCs, the CNPG cluster, the installer Job and Flux's applied state may all be gone
or replaced. NOTHING here assumes a surviving installer Job, a surviving Keycloak or a surviving namespace. Every gate
must pass before the next step. Commands run from a clean shell, `--context admin@ai` only after step 1 proves it is the
right cluster.

1. Trust the target cluster first. Compare the replacement cluster's `kube-system` namespace UID with the one recorded in
   the manifest (`baseline.cluster`). A REBUILT cluster has a new UID: that is expected, and is accepted only by an owner
   decision recorded in the password manager entry for this stamp, followed by a reviewed commit that updates
   `kubernetes/apps/specpulse-hosted/backup/cluster-id.txt`. The recipes refuse any other cluster until that commit lands.
   In the SAME commit add the OLD cluster's UID (the manifest's `baseline.cluster`) as a line in
   `kubernetes/apps/specpulse-hosted/backup/accepted-source-cluster-ids` (next to `cluster-id.txt`; one UID per line, `#`
   comments allowed; each line is added by an owner commit). Without it the drill refuses the set (`FAIL
   manifest-cluster-mismatch`), because a drill accepts a manifest only from the current cluster or from a listed one; it
   prints `PASS source-cluster-current` or `PASS source-cluster-accepted:<uid>` to say which.
2. Prepare a reviewed RECOVERY revision (a commit, reviewed like any change) BEFORE Flux reconciles the layers:
   `identity` and `specpulse-hosted` at `replicas: 0`; the install layer's Job EXCLUDED (the installer Job did not survive
   and must not run: it would create a fresh realm and clients over the data being restored); the images pinned to the
   digests in the manifest (`app_image`, `cnpg_image`, `keycloak_image`) and the layers' config revision to the manifest's.
   Only then point Flux at it. Gate: after reconciliation no pod of the namespace is a writer, no Job exists, both
   Deployments are at 0, and nothing is attached to any volume.
3. Prove the storage is fresh. The new PVCs and CNPG cluster exist; record the PV names, the CNPG Cluster, pod and PVC UIDs
   and the primary, and confirm no `identity` session and no mount by another pod (`backup` does the same two-sample
   proof). Gate: identities stable across two samples, both claims Bound with matching claimRef UIDs.
4. Authenticated read-back. Download the generation from Drive with the independent rclone config
   (`just sp-backup-readback`, into a staging directory published only when whole), check the manifest digest against the
   value recorded in the password manager, and check EVERY object's ciphertext SHA-256 and size against the decrypted
   manifest (the drill's ingestion does this inside the decryptor, from a copy that cannot change afterwards).
   Gate: exactly the four objects and `COMPLETE`.
5. Safe validation before any write. Pass 1 of each artifact authenticates to the end and compares the plaintext digest and
   count; only then does pass 2 feed the restore from the SAME ingested ciphertext. Gate: all three PASS.
6. Restore. initdb a fresh cluster (owner `identity`; CNPG generates a NEW `sp-identity-pg-app` password that Keycloak
   reads from the Secret); `pg_restore --role=identity -O -x -e`; extract both archives as the invoking tooling's matched
   uid into the new volumes, excluding the archive's root entry. Gate: every stage reports PASS.
7. Verify the restored data: the exact inventory comparison (names, modes, owners, xattr names, hard links refused), the
   SQLite checks (integrity, foreign keys, counts, the registry's expected workspaces, ticket invalidation: every pending
   sign-in and install ticket is dead after a restore) and the PostgreSQL counts and required Keycloak facts (including the
   enabled `google` broker with the `google` provider), as the application role. Gate: all PASS.
   - Since 2026-12-20 this step also records one more fact: whether master's `kc-admin-api` client scope is a default
     scope of `sp-provision`. Check it by hand with the query in "Incident 2026-12-20" under "Keycloak administration";
     the drill's tooling does not check it yet.
   - A dump taken before 2026-12-20 17:55:05Z gives 0. That is expected, and it does not fail this gate: step 9
     applies the link, once Keycloak runs on the restored database.
8. Matched configuration. The three SOPS Secrets at the manifest's commits and blobs must be what the cluster holds
   (`sops decrypt` both and compare the fields, never printing them). If Git has moved on, restore the recorded versions by
   a reviewed commit first; none is regenerated.
   - **Metrics MCP (since 2026-12-23, #2645).** The keyring `specpulse-hosted-metrics-mcp` is NOT in the manifest, on
     purpose: SpecPulse keeps MCP roots apart from database backups. This restore does none of the chart restore job's MCP
     steps (SpecPulse `docs/mcp.md`, "Restore safely"): it does not disable the plugin, revoke restored keys or block
     their epochs. Flux re-applies the current keyring from git, so a key revoked after the backup would verify again.
     So, BEFORE step 9 resumes the app, commit a keyring edit with the `ailab.io/config-revision` bump. This is required:
     it is what makes every restored key inert, because a key verifies only at its workspace's current epoch.
     - For a full restore (every workspace): a new random top-level `epoch`, and a fresh value for every existing
       `overrides` entry.
     - For one workspace: a fresh `overrides` entry keyed by its customer ID.
     Never reuse a retired epoch. Gate: an old credential is rejected (401) and no restored key authenticates. The
     gate depends only on the epoch edit. Afterwards a workspace admin reviews MCP in Settings, uses **Revoke all
     keys** on the restored keys, and issues new ones. That step is hygiene, because the epoch edit already made the
     keys inert, so an admin who can't be reached does not hold the restore. To keep MCP off until that review, also
     set `SPECPULSE_MCP_DISABLED` to `"1"` in the same commit. While it is `"1"`, Settings cannot enable MCP or issue
     or rotate keys, and `/mcp` answers 404, so the gate cannot be observed. Set it back to `"0"` before checking the
     gate and before the admin's review.
9. Resume in order, by commit: Keycloak (wait Ready), then the app (2/2 Ready). If step 7 found the `kc-admin-api`
   link missing, apply it between the two: Keycloak must be Ready first, then the link, then the check must return 1.
   The procedure is in "Incident 2026-12-20" under "Keycloak administration". Without the link, the app's `provision`
   crash-loops and the site returns 503. Gate: the `app-health` verdict and the
   post-resume checks of "Maintenance scale-down". Only then re-open ingress.

**Acceptance for a backup run (each stage leaves one non-sensitive evidence line, keyed by stamp and manifest digest):**

- Before the outage: `just sp-backup-keycheck` PASS (the identity in the password manager decrypts what the committed
  recipient encrypts; run it with the identity on the clipboard); the tooling image is built (`just sp-backup-build`) and
  `just sp-backup-rehearsal` is green; the clipboard manager exclusion (history and cloud sync off) is confirmed by the
  recipe's own guard; the state directory and kubeconfig are readable by the invoking user (the recipes run their containers
  as that user and refuse with `FAIL state-*-unwritable`/`kubeconfig-unreadable` before the outage clock starts).
- Capture: the baseline, stopped and check lines PASS; the backup prints the manifest digest; the outage budget used.
- After resume: Keycloak Ready, app 2/2, worker health and a Loki search for the sentinel strings of the failure paths
  (none may appear in the copy pod or drill pod logs); a representative-size set (a dump and archives at production size)
  has passed through the exec transport at least once in the rehearsal or the first drill.
- Drive read-back: `PASS readback`, then a drill PASS with every stage line, then `just sp-restore-drill-down` reporting
  `no-pv-left` (zero PVs; any PV left is investigated by claimRef, UID and handle, never deleted by the recipe).
- One run at a time: the recipes hold `run.lock` in the state directory and refuse a second run; a dead run is cleared by
  `just sp-restore-drill-down` (it removes only the containers that run recorded).

The empty-database bootstrap and the bootstrap-admin procedure in this runbook are NOT recovery of populated data.

**Residuals:** the identity is on the clipboard during a drill; one site holds the NAS and the workstation, so Drive is the
only off-site copy; the recovery point is the last ACCEPTED run; Windows paging and host egress are uncontrolled; the SOPS
age key is not escrowed by this work. The recurring schedule and its alerts are not built here. The plan made them a
phase 4 prerequisite, but the owner decided on 2026-12-14 ("Public now", 16:3xZ, in the operator session) that
publication does not wait for phase 2.5. They follow phase 4, and sign-ups before the first verified backup are at
risk, as the owner accepted. The record is phase 4, step 4 ("Gates for the flip PR": no backup gate).

## Nightly dump of the identity database

`identity-dump/pg-dump-cronjob.yaml`: the CronJob `sp-identity-pg-dump` dumps every database of `sp-identity-pg` at
22:30 UTC to the volume `sp-identity-pg-dumps` (10Gi) and keeps the newest 7 complete ones. The Deployment
`sp-identity-pg-dumps-holder` keeps the volume mounted, read-only. Velero's schedule `velero-specpulse-identity` copies
that volume at 01:30 and keeps it for 7 days, and `rclone-offsite` takes it off site at 04:00. Of this namespace, only
the dumps of `sp-data-pg` ("PostgreSQL server for the workspace data") and the encrypted copies of the registry
("Nightly copy of the registry") are in Velero besides.

It is the way back from a broken or lost identity database, with the application's volumes intact. **Not covered:**

- **Up to a day.** Sign-ups, new workspaces and changes in Keycloak since the last dump are gone.
- **A dump whose two keys are lost** (OpenBao and the owner's escrow). Nobody can open it.
- **Sessions.** The restore ends every sign-in on purpose (step 6 below).
- **The application's data.** `control` and `customers` are not in it. The registry on `control` has its own encrypted
  copy every night ("Nightly copy of the registry"), taken at another time than this dump. If those volumes are lost
  too, only the matched set of "Offline backup and restore drill" restores the site as one state.

**Encrypted.** A dump holds the realms' signing keys and client secrets, so the Job pipes it through `sops` before it
reaches the volume. No plaintext is ever in a file, not even in memory. The volume, Velero's copy and the off-site copy
hold ciphertext only. Either of two keys opens a dump:

- **OpenBao's transit key `sp-identity-dump`**, the normal way. The key never leaves OpenBao: the Jobs log in with their
  ServiceAccounts and ask OpenBao to use it. The dump's role may only encrypt, the drill's and restore's role may only
  decrypt. No passphrase. `openbao/sp-identity-dump-provision-job.yaml` makes the key and the roles.
- **The owner's escrow key**, for the day when OpenBao is lost. It needs the owner's passphrase
  (`docs/runbooks/owner-escrow.md`): "With OpenBao lost", below.

**Read-only.** The dump and the drill sign in to the database as `identity_dump`, a role that can read everything and
change nothing (`managed.roles` in `identity/cnpg.yaml`). Its password is in the Secret `sp-identity-pg-role-dump`,
which external-secrets makes once in the cluster. Only the load of a real restore uses the owner's `sp-identity-pg-app`.
`K get cluster sp-identity-pg -o jsonpath='{.status.managedRolesStatus}'` lists the role under `reconciled`. If a run
ends with `password authentication failed`, look there and at `K describe externalsecret sp-identity-pg-role-dump`.
`pg_read_all_data` does not cover large objects. Keycloak is not known to make any; with one, the dump fails and says
so (`permission denied for large object`), it never leaves it out.

So a dump also needs OpenBao up and unsealed at 22:30 UTC. If it is not, the run fails and the older dumps stay.

Never copy a decrypted dump to a workstation, a pull request or a log.

**To do once, on a quiet day:** rehearse "If the whole cluster is lost" in a throwaway namespace, and correct the steps
marked *(to verify in the rehearsal)*. They rest on how the CNPG operator, Velero and Keycloak are known to behave.

Alerts:

- `SpecpulseIdentityPgDumpMissing`: the dump's CronJob has not existed for 30 minutes. The other alerts need it, so they
  are silent then. Look at `flux --context admin@ai get kustomizations specpulse-hosted-identity-dump`, or without the
  flux CLI, for Ready, the applied revision, `suspended=` (empty or `false` is right) and the last message or error:

  ```sh
  kubectl --context admin@ai -n flux-system get kustomization specpulse-hosted-identity-dump \
    -o jsonpath='{.status.conditions[?(@.type=="Ready")].status} {.status.lastAppliedRevision} suspended={.spec.suspend}{"\n"}{.status.conditions[?(@.type=="Ready")].message}{"\n"}'
  ```
- `SpecpulseIdentityPgDumpStale`: no dump has succeeded for 26 hours.
- `SpecpulseIdentityPgDumpFailed`: the newest scheduled dump failed. A failed dump by hand raises only `KubeJobFailed`.
- `SpecpulseIdentityPgDrillStale`: no restore drill has passed for 8 days.
- `VeleroSpecpulseIdentityBackupStale`: Velero has not copied the dumps' volume for 36 hours. It reads the copy of the
  volume itself, not the schedule's success: a backup that found no holder also says `Completed`.

### Run an identity dump by hand

Before a Keycloak upgrade or work on its database, for example:

```sh
K() { kubectl --context admin@ai -n specpulse-hosted "$@"; }
job=sp-identity-pg-dump-hand-$(date -u +%Y%m%d%H%M%S)
K create job --from=cronjob/sp-identity-pg-dump "$job"
K wait --for=condition=complete --timeout=30m "job/$job"
K logs "job/$job"
```

It succeeded only if `wait` answers `condition met` **and** the last line of the log is `DUMP_OK /dumps/<time>`. A
failed Job leaves `wait` standing until its timeout, so look at the log from a second terminal. It counts as one of the
7 and so removes the oldest. Keep the name's form: the offline backup's check of the namespace's pods knows ended dumps
by it. A dump that runs during an offline capture makes it refuse, so start no capture between 22:25 and the end of
the night's dump. Two dumps never run at once: the second waits up to 10 minutes for the first, then fails with
`FATAL: another dump has held the lock` and has changed nothing.

### The restore drill

The CronJob `sp-identity-pg-open` runs it **every Sunday at 23:30 UTC**, an hour after the dump, in the cluster and
never on a workstation. It decrypts the newest dump with OpenBao's key, restores
it into a new scratch database, compares the numbers of realms and of clients with the live database, and drops the
scratch database. The scratch database is in a server inside the Job's own pod, in memory: the live server is only read.

The last line of its log says how it ended:

- `DRILL_OK <time>`: passed. If somebody signed up since the dump, the line before says that live has changed: the dump
  is then compared with the numbers that were live when it was made, which it holds.
- Anything else: failed, also when there is no dump yet (`FATAL: no complete dump`). `SpecpulseIdentityPgDrillStale`
  fires when no drill has passed for 8 days.

**The offline backup and the drill keep apart.** `just sp-backup` refuses to run beside the drill's pod. That backup has
no fixed window: it is started by hand. So start none between Sunday 22:25 and Monday 01:15 UTC, and let none run into
that time. The drill has 30 minutes, starts 15 minutes late at most, and its pod is removed an hour after it ended.

By hand, after a change of the keys, of the server's version or of Keycloak's, and to clear the alert:

```sh
K() { kubectl --context admin@ai -n specpulse-hosted "$@"; }
job=sp-identity-pg-open-$(date -u +%Y%m%d%H%M%S)
K create job --from=cronjob/sp-identity-pg-open "$job"
K wait --for=condition=complete --timeout=30m "job/$job"
K logs "job/$job"
K delete job "$job"
```

It passed only if `wait` answers `condition met` **and** the last line is
`DRILL_OK <time>`. The last command makes room for an offline backup at once.

### Restore an identity dump

The dump goes into a **new** database, which then takes the name `identity`. The old one stays beside it under another
name, so there is a way back. Nothing in Git changes the name of the database: Keycloak, the offline backup and the
queries of this runbook all say `identity`. That also makes `identity.dump.sops` the right file in every dump.

The dump is opened in the cluster, by a Job that may decrypt with OpenBao's key. **No passphrase is needed**, but
OpenBao must be up and unsealed. Before anything is stopped, this prints `true`:
`kubectl --context admin@ai -n openbao get pod openbao-0 -o jsonpath='{.status.containerStatuses[0].ready}{"\n"}'`.
If OpenBao is lost, step 5 has another way.

**What users see:** the maintenance page on both hosts from step 3 to step 8. Afterwards everybody signs in again.

1. Look. This only reads:

   ```sh
   K() { kubectl --context admin@ai -n specpulse-hosted "$@"; }
   P=$(K get cluster sp-identity-pg -o jsonpath='{.status.currentPrimary}'); echo "$P"
   K exec -i "$P" -c postgres -- psql -X -At -U postgres <<'SQL'
   SELECT datname, pg_encoding_to_char(encoding), datcollate, datctype, pg_get_userbyid(datdba),
          pg_size_pretty(pg_database_size(datname)) FROM pg_database WHERE NOT datistemplate ORDER BY 1;
   SQL
   K exec deploy/sp-identity-pg-dumps-holder -- sh -c \
     'cd /dumps && for d in [0-9]*; do if [ -f "$d/COMPLETE" ]; then echo "$d:" $(cd "$d" && echo *.sops); fi; done'
   ```

   The line of `identity` is `identity|UTF8|C|C|identity|<size>`. With other values change step 5's `CREATE DATABASE` to
   match them.

2. Choose the dump, and list the workspaces that the application knows, while its pod still runs:

   ```sh
   DUMP='<time>'
   OLD="identity_old_$(date -u +%Y%m%d%H%M)"
   KNOWN=$(K exec deploy/specpulse-hosted -c web -- python -c "import sqlite3
   db = sqlite3.connect('file:/control/identity.db?mode=ro', uri=True)
   print('\n'.join(sorted({r[0] for r in db.execute('select customer from members where stage = \'ready\'')})))")
   echo "$KNOWN" | grep -c '^sp-'
   ```

   `DUMP` is the newest complete one, the last line of step 1. Take an older one only when the newest already has the
   damage. If it is the oldest on the list, suspend the CronJob first ("If the whole cluster is lost", step 1), because
   tonight's dump would remove it.

3. Stop the application, then Keycloak, with both maintenance markers, by commits: "Maintenance scale-down", steps 1 and
   3. Then this must print `0`:

   ```sh
   K exec "$P" -c postgres -- psql -X -At -U postgres -c \
     "SELECT count(*) FROM pg_stat_activity WHERE datname = 'identity' AND usename = 'identity'"
   ```

4. Check the dump. The last line is the file that will be loaded:

   ```sh
   K exec deploy/sp-identity-pg-dumps-holder -- sh -c \
     'cd "/dumps/$1" && cat COMPLETE && sha256sum -c SHA256SUMS && ls -l identity.dump.sops' sh "$DUMP"
   ```

5. Make the new database, and load it with the drill's Job in its other mode. The load is one transaction: it ends with
   `LOAD_OK`, or nothing was loaded. The patch gives this one Job the owner's credential, because the drill's can only
   read.

   ```sh
   K exec -i "$P" -c postgres -- psql -X -U postgres -v ON_ERROR_STOP=1 <<'SQL'
   CREATE DATABASE identity_restored OWNER identity TEMPLATE template0 ENCODING 'UTF8' LOCALE_PROVIDER libc LOCALE 'C';
   SQL
   job=sp-identity-pg-open-$(date -u +%Y%m%d%H%M%S)
   K create job --from=cronjob/sp-identity-pg-open "$job" --dry-run=client -o yaml |
     kubectl patch --local -f - --type=strategic -o yaml -p '{"spec":{"template":{"spec":{"containers":[{"name":"open",
       "env":[{"name":"PGUSER","valueFrom":{"secretKeyRef":{"name":"sp-identity-pg-app"}}},
              {"name":"PGPASSWORD","valueFrom":{"secretKeyRef":{"name":"sp-identity-pg-app"}}}]}]}}}}' |
     kubectl set env --local -c open -f - MODE=load DUMP="$DUMP" -o yaml |
     K create -f -
   K wait --for=condition=complete --timeout=30m "job/$job"
   K logs "job/$job"
   ```

   Delete this Job when the restore is over (`K delete job "$job"`): the offline backup refuses to run beside it.

   **With OpenBao lost**, or with a new transit key after a wipe, the owner's escrow key opens the dump instead of the
   Job. With the owner present, on a Linux workstation with `escrow-identity.age`. The opened identity stays in memory
   (`/dev/shm`), and the decrypted dump is only ever in the pipe:

   ```sh
   T=$(mktemp -d -p /dev/shm)
   age -d -o "$T/escrow-identity.txt" escrow-identity.age # the owner types the passphrase
   K exec deploy/sp-identity-pg-dumps-holder -- cat "/dumps/$DUMP/identity.dump.sops" > "$T/identity.dump.sops"
   set -o pipefail
   SOPS_AGE_KEY_FILE="$T/escrow-identity.txt" sops decrypt --input-type json --output-type binary \
     "$T/identity.dump.sops" |
     K exec -i "$P" -c postgres -- pg_restore -U postgres --no-owner --role=identity --no-privileges \
       --single-transaction --exit-on-error -d identity_restored && echo LOADED
   rm -r "$T"
   ```

   It prints `LOADED`, or nothing was loaded.
   If the first command says that `identity_restored` exists, an earlier attempt left it. No program uses that name:
   `DROP DATABASE identity_restored;` and start this step again.

6. End the sessions, and compare. Keycloak 26 keeps its sessions in these two tables, online ones too, so without the
   `TRUNCATE` a session that ended after the dump would be valid again *(to verify in the rehearsal)*.
   **The weekly drill does not prove this step.** It restores into a scratch server and compares counts; it starts
   no Keycloak. That Keycloak starts normally on a database whose two session tables were emptied is checked on
   the first real restore: in step 8, once Keycloak is Ready, make one sign-in to a workspace before the
   site is opened to people, and note the result here:

   ```sh
   K exec -i "$P" -c postgres -- psql -X -U postgres -v ON_ERROR_STOP=1 -d identity_restored <<'SQL'
   TRUNCATE offline_client_session, offline_user_session;
   SQL
   HAVE=$(K exec "$P" -c postgres -- psql -X -At -U postgres -d identity_restored -c "SELECT name FROM realm")
   echo "$HAVE" | grep -cx -e master -e sp-login
   comm -13 <(echo "$HAVE" | LC_ALL=C sort) <(echo "$KNOWN" | LC_ALL=C sort)
   ```

   The first number is `2`. The last command prints the workspaces that the application has and the dump does not: they
   were made after the dump. **It must print nothing.** Otherwise their people cannot sign in after the restore, and the
   application does not make the realm again for a workspace that is `ready`. That is the owner's decision: do not go
   on.

7. Swap the names. Both change, or neither:

   ```sh
   K exec -i "$P" -c postgres -- psql -X -U postgres -v ON_ERROR_STOP=1 -v old="$OLD" <<'SQL'
   BEGIN;
   ALTER DATABASE identity RENAME TO :"old";
   ALTER DATABASE identity_restored RENAME TO identity;
   COMMIT;
   SQL
   ```

   It prints `COMMIT`. `is being accessed by other users` means that something is still connected: find out what.
   To go back later, stop both programs again and swap in the other direction.

8. Start Keycloak by a commit, wait until it is Ready, and run the check of "Incident 2026-12-20" (`kc-admin-api`),
   which must print 1. Then start the application by a commit, and take the markers off ("Maintenance scale-down",
   steps 4 and 5). Sign in once.
9. Run a dump by hand (above). Its log names `identity` and the old database, and ends with `DUMP_OK`. Until the old
   one is dropped, both are in every dump. Drop it when sign-in works and the owner agrees:

   ```sh
   K exec -i "$P" -c postgres -- psql -X -U postgres -v ON_ERROR_STOP=1 -v old="$OLD" <<'SQL'
   DROP DATABASE :"old";
   SQL
   ```

   The old state is then only in the dumps, for 7 nights.

### The identity dump refuses a server without customers

A new server has an empty database `identity`. Dumped every night, it would push out every dump from before within a
week, and each run would be a success. So the first dump that holds a customer's realm (`sp-` and 32 hex digits) leaves
the file `/dumps/.application-data`. From then on, a run that finds no such realm ends with this line, publishes nothing
and removes nothing, and `SpecpulseIdentityPgDumpFailed` fires:

```text
FATAL: no database here holds a customer's realm, and earlier dumps do: nothing published, nothing removed
```

The answer is the next section. **Never remove the file to make the job green:** the dumps it protects are then the only
copy, and the job would replace them with empty ones. It goes for one reason only: the owner has decided that all
customers' identities are given up. The volume is writable for the dump's own pod only, so the command borrows that:

```sh
K() { kubectl --context admin@ai -n specpulse-hosted "$@"; }
K create job --from=cronjob/sp-identity-pg-dump "sp-identity-pg-dump-hand-$(date -u +%Y%m%d%H%M%S)" \
    --dry-run=client -o yaml |
  kubectl patch --local -f - --type=json -o yaml -p \
    '[{"op":"replace","path":"/spec/template/spec/containers/0/args","value":["rm -v /dumps/.application-data"]}]' |
  K create -f -
```

### If the whole cluster is lost

This is the case when **neither** instance's volume can be read. With one good instance left, "Replication alert /
failed standby" is the way, not this. Nothing repairs it by itself: the CNPG operator makes a database
(`bootstrap.initdb`) only for a new `Cluster` object, the old object is still there, and Flux never deletes it. So the
object is deleted by hand and Flux makes it again. Every deletion here is the cluster operator's own act, with the
owner's word.

**The trap:** a Keycloak that runs when the new, empty database appears initialises it. So both programs are at 0 in Git
before anything is deleted, and stay there until the restored database has its name.

1. **Suspend the dump, before anything else**, and leave the dumps alone. The field manager is not kubectl's own,
   because Flux takes back what `kubectl` wrote:

   ```sh
   K() { kubectl --context admin@ai -n specpulse-hosted "$@"; }
   K patch cronjob sp-identity-pg-dump --type=merge -p '{"spec":{"suspend":true}}' --field-manager=specpulse-runbook
   K get cronjob sp-identity-pg-dump -o jsonpath='{.spec.suspend}{"\n"}'
   K exec deploy/sp-identity-pg-dumps-holder -- sh -c 'cd /dumps && ls -d [0-9]*/COMPLETE'
   ```

   The second command prints `true`. A run that is under way is not stopped: wait until its Job has ended. The third
   lists the complete dumps: write the newest down. `SpecpulseIdentityPgDumpStale` fires after 26 hours; that is right
   while the dump is suspended. If the dumps' volume is lost too, see "Bring the dumps back from Velero" first.

2. Run step 2 of "Restore an identity dump" (the list of workspaces), then stop the application and Keycloak by
   commits, as its step 3 says, without its query. The layer of the application waits for the identity layer, which is
   not Ready now. If the stop of the application is not applied for that reason, scale it by hand; Git says 0 too:

   ```sh
   K scale deploy/specpulse-hosted --replicas=0
   K get deploy identity specpulse-hosted \
     -o custom-columns=NAME:.metadata.name,WANT:.spec.replicas,READY:.status.readyReplicas
   ```

   Go on only when both lines say `0` and `<none>`.

3. Pause Flux for the layer `specpulse-hosted-identity`, so that it does not make the new object while the old one is
   still going. It is the smallest unit that holds the `Cluster`. **This pauses reconciliation only.**
   - Tell the operator before the suspend, and hold every merge that touches `kubernetes/apps/specpulse-hosted/**`
     until the resume of step 5: a merge made meanwhile is applied only then.
   - Keep the window to the minimum: steps 4 and 5 follow at once, and the resume comes before the restore.

   ```sh
   kubectl --context admin@ai -n flux-system patch kustomization specpulse-hosted-identity --type=merge \
     -p '{"spec":{"suspend":true}}' --field-manager=specpulse-runbook
   ```

   The layer `specpulse-hosted-identity-dump` needs no pause. It holds none of what step 4 deletes, and it leaves the
   CronJob suspended: Git does not name that field, and Flux does not take back what this field manager wrote. Step 5
   checks it again.

4. Delete the `Cluster` and what is left of its claims. **Never `sp-identity-pg-dumps`.** The label is on the instances'
   claims only:

   ```sh
   K delete clusters.postgresql.cnpg.io sp-identity-pg
   K delete pvc -l cnpg.io/cluster=sp-identity-pg
   K get clusters.postgresql.cnpg.io,pvc,secret -o name | grep sp-identity-pg
   ```

   Repeat the last command until it prints `persistentvolumeclaim/sp-identity-pg-dumps` and
   `secret/sp-identity-pg-role-dump` and nothing else *(to verify in the rehearsal)*.

   - `sp-identity-pg-role-dump`, the password of the dump's role, belongs to its ExternalSecret. It stays, and the new
     server gets the role with the same password.
   - `sp-identity-pg-app`, the password that Keycloak and a load read, belongs to the `Cluster` object. Kubernetes
     deletes it with the object, and the operator makes a new one with a **new** password *(to verify in the
     rehearsal)*. Both read it when their pod starts, so they need nothing. Wait until the old Secret is gone: made too
     early, the new `Cluster` could take it over just before it is deleted.
   - The storage class keeps the old volumes (`Retain`). Do not delete them before the owner agrees: they may be all
     there is of the day since the last dump.

5. Let Flux go on **as soon as the `Cluster` and its claims are gone, before the restore**, and wait for the new server:

   ```sh
   kubectl --context admin@ai -n flux-system patch kustomization specpulse-hosted-identity --type=merge \
     -p '{"spec":{"suspend":false}}' --field-manager=specpulse-runbook
   kubectl --context admin@ai -n flux-system get kustomization specpulse-hosted-identity \
     -o jsonpath='{.status.conditions[?(@.type=="Ready")].status} {.status.lastAppliedRevision} suspended={.spec.suspend}{"\n"}{.status.conditions[?(@.type=="Ready")].message}{"\n"}'
   # with the flux CLI, the same: flux --context admin@ai get kustomizations specpulse-hosted-identity
   K wait --for=condition=Ready clusters.postgresql.cnpg.io/sp-identity-pg --timeout=20m
   K get deploy identity -o jsonpath='{.spec.replicas}{"\n"}'
   K get cronjob sp-identity-pg-dump -o jsonpath='{.spec.suspend}{"\n"}'
   ```

   The second command must come to `True`, the current revision of `main` and `suspended=false` (the flux CLI shows them
   as `READY`, `REVISION` and `SUSPENDED`): repeat it until it does, and tell the operator that merges may go on.
   Flux makes the object within 10 minutes. `NotFound` from the third command means not yet: repeat it. The last two must
   print `0` and `true`.

6. Restore: "Restore an identity dump", steps 1 and 4 to 9, with the dump and the list from step 2. The `identity` that
   is swapped out is the empty one, so the owner's word for dropping it is not needed. The dump by hand works while the
   CronJob is suspended.
7. Only now resume the dump. The second command prints `false`:

   ```sh
   K patch cronjob sp-identity-pg-dump --type=merge -p '{"spec":{"suspend":false}}' --field-manager=specpulse-runbook
   K get cronjob sp-identity-pg-dump -o jsonpath='{.spec.suspend}{"\n"}'
   ```

### Bring the dumps back from Velero

*(All of it to verify in the rehearsal.)* Only when the volume `sp-identity-pg-dumps` itself is lost. Velero does not
write into a claim or a pod that exists, so the empty ones go first, with the dump suspended (step 1 above) and the
layer `specpulse-hosted-identity-dump` paused (the command and the conditions of step 3 above, with this name).

**First choose the backup, before anything is deleted.** Two things must both be `Completed`: the backup itself, of the
schedule `velero-specpulse-identity`, and its copy of the volume. A backup that found no holder also says `Completed`,
and has no dumps in it. A copy can also be `Completed` in a backup that is `Failed` or `PartiallyFailed`: Velero does
not refuse to restore from that one, and what the backup lacks is then missing.

```sh
V() { kubectl --context admin@ai -n velero "$@"; }
{
  V get backups.velero.io -l velero.io/schedule-name=velero-specpulse-identity --no-headers \
    -o custom-columns='BACKUP:.metadata.name,PHASE:.status.phase'
  V get podvolumebackups.velero.io --no-headers \
    -o custom-columns='BACKUP:.metadata.labels.velero\.io/backup-name,NAMESPACE:.spec.pod.namespace,VOLUME:.spec.volume,PHASE:.status.phase,DONE:.status.completionTimestamp,BYTES:.status.progress.bytesDone'
} | awk 'NF == 2 && $2 == "Completed" { good[$1] = 1 }
  NF == 6 && ($1 in good) && $2 == "specpulse-hosted" && $3 == "dumps" && $4 == "Completed"' | sort -k5
```

Each line is a backup that passes both checks, the newest last. `BACKUP` is the first word of the last line, unless its
bytes are far fewer than those of the lines before: the volume was then already damaged or empty, so take an older one.
**If it prints nothing, stop: delete nothing.** Then:

```sh
BACKUP='<the first word of the chosen line>'
K delete deploy sp-identity-pg-dumps-holder
K delete pvc sp-identity-pg-dumps
kubectl --context admin@ai create -f - <<YAML
apiVersion: velero.io/v1
kind: Restore
metadata:
  name: sp-identity-pg-dumps-$(date -u +%Y%m%d%H%M%S)
  namespace: velero
spec:
  backupName: $BACKUP
  includedNamespaces: [specpulse-hosted]
  labelSelector: # the backup also holds the data server's dumps and the registry's copies: leave those alone
    matchLabels:
      app.kubernetes.io/name: sp-identity-pg-dumps-holder
YAML
kubectl --context admin@ai -n velero get restores.velero.io
```

When the restore is `Completed`, look into the volume through the restored pod
(`K get pods -l app.kubernetes.io/name=sp-identity-pg-dumps-holder`, then `ls /dumps`). Delete that pod, resume the
layer `specpulse-hosted-identity-dump` as in step 5, and Flux makes the Deployment again on
the same claim. If the QNAP itself is lost, Velero's bucket is lost with it, and the copy is on Google Drive
(`docs/decisions/`, ADR 0010).

## Nightly copy of the registry

`registry-copy/cronjob.yaml` and its program `registry-copy/copy.py` (Flux Kustomization
`specpulse-hosted-registry-copy`): the CronJob `sp-registry-copy` copies the site's registry, `/control/identity.db`
(customers, members, sign-in tickets), at 23:15 UTC to the volume `sp-registry-copies` (1Gi, on NFS) and keeps the
newest 7 complete copies. The Deployment `sp-registry-copies-holder` keeps that volume mounted, read-only. Velero's
schedule `velero-specpulse-identity` copies the volume at 01:30 and keeps it for 7 days, and `rclone-offsite` takes
Velero's copies off site at 04:00. Until 2026-12-28 the registry had no copy off its volume at all (infrastructure
issue #2843).

**No restore of a copy has been rehearsed on the cluster.** The program was run in the Job's images against a
throwaway registry (`scripts/tests/test-specpulse-registry-copy.sh`), and there a copy was opened with each key and
compared row by row. On the cluster nobody has decrypted a copy or put one back. "Restore a copy of the registry" below
is written from that test and from how SQLite, sops and the site are known to behave. Rehearse it once in a throwaway
namespace, and correct the steps marked *(to verify in the rehearsal)*.

**Nothing in the cluster ever opens a copy, and there is no drill.** The Job cannot decrypt, and it checks only the
outside of what `sops` wrote. A green run and quiet alerts say that a file was written, not that it opens to the
registry. Until a drill exists, the rehearsal is the only proof. Follow-up, not built yet: a scheduled drill, with the
identity dump's decrypt ServiceAccount `sp-identity-pg-open`, that decrypts the newest copy into memory, compares it
with the manifest's `plaintext.sha256` and runs `PRAGMA integrity_check`.

It is the way back from a broken or lost registry. **Not covered:**

- **Up to a day.** Workspaces and members made since 23:15 UTC are not in the newest copy.
- **A copy whose two keys are lost** (OpenBao and the owner's escrow). Nobody can open it.
- **Sign-ins.** A restore ends every sign-in on purpose (step 4 below).
- **The rest of `control`.** Only the one file `identity.db` is copied. The restore points of a roll
  (`.pre-roll-<label>`, "Updating the image") stay on the volume and nowhere else.
- **The identity database and the workspace's data.** They have their own dumps ("Nightly dump of the identity
  database", "PostgreSQL server for the workspace data"). The three are taken at different times of the evening, so
  together they are no matched set: only "Offline backup and restore drill" makes one.

**Encrypted, with the identity dump's two keys.** The registry holds the members and their encrypted sign-in tickets,
so it leaves `control` as ciphertext only. The Job uses the identity dump's ServiceAccount `sp-identity-pg-dump` and
its OpenBao role `sp-identity-dump-encrypt`, which may encrypt and nothing else: the Job cannot open what it wrote.
Either of the two keys of "Nightly dump of the identity database" opens a copy: OpenBao's transit key
`sp-identity-dump`, or the owner's escrow key. The layer makes no account, no role and no Secret of its own.

**How it reads a registry that is in use.** `control` is a volume for one node, and the site's pod has it mounted. So
the Job's pod runs only on the node of the site's pod (a required pod affinity) and mounts `control` **read-only**, in
the mount only, as the Jobs of the move did beside the running site. The claim's volume does not say `readOnly`: the
storage driver publishes the device once for each pod, and a read-only publish of a device that the site has mounted
read-write is refused. The copy writes nothing there, and no commit of the site waits for it: the registry is in WAL
mode, where a reader blocks no writer. It takes one consistent copy with SQLite's online backup into the pod's memory.
When the site has the registry closed there is no log beside it, and the file is read as it is and compared before
and after, byte for byte. SQLite then checks the copy (`PRAGMA integrity_check`). The copy in the clear is only in the
pod's memory and is gone with the pod. The Job's image is the site's own, pinned in `registry-copy/kustomization.yaml`
to the digest of `app/deployment.yaml`.

On the volume, one directory for each copy:

| File | What |
|---|---|
| `/copies/<time>/identity.db.sops` | The registry, encrypted by `sops` for the two keys. |
| `/copies/<time>/MANIFEST.json` | When it was taken, how it was read, the size and SHA-256 of the registry in the clear and of the encrypted file, and the number of rows of each table. No row, no name of a customer. |
| `/copies/<time>/SHA256SUMS` | The checksums of the two files above, for `sha256sum -c`. |
| `/copies/<time>/COMPLETE` | The marker: only a directory with it counts as a copy, and only such a one is ever removed. |
| `/copies/.registry-data` | Says that an earlier copy held a customer ("The copy refuses an empty registry"). |

The log of a good run has this form and no more, with a line `removing <time>` for each old copy that goes. Its last
line is `COPY_OK /copies/<time>`:

```text
=== registry copy 20261228T231502Z ===
    registry: 262144 bytes, 4 tables, 57 rows, read as a file at rest
    encrypted: 350012 bytes
COPY_OK /copies/20261228T231502Z
```

So a copy also needs, at 23:15 UTC: OpenBao up and unsealed, and the site's pod on a node. If either is missing the run
fails and the older copies stay. **The registry may have 32 MiB at most** (`LIMIT` in `copy.py`): `sops` needs many
times the file's size in memory, and the pod has 1Gi. The program bounds it with `GOMEMLIMIT`; at 32 MiB the measured
peak was about half of the pod's memory. A larger registry ends the run with a line that says so.
Measure `sops` again before raising `LIMIT`, and change it together with its `GOMEMLIMIT`, the container's memory limit and the size of the volume `work`, in one pull request.

**A roll of the site at 23:15 UTC** can wait for the copy: while the Job's pod has `control` mounted, the volume stays
on that node. A copy takes seconds, and the Job is ended after 15 minutes at the latest.

Never copy a decrypted registry to a workstation's disk, a pull request or a log.

Alerts:

- `SpecpulseRegistryCopyMissing`: the CronJob has not existed for 30 minutes. The other alerts need it, so they are
  silent then. Look at `flux --context admin@ai get kustomizations specpulse-hosted-registry-copy`, or without the flux
  CLI at `kubectl --context admin@ai -n flux-system get kustomization specpulse-hosted-registry-copy`.
- `SpecpulseRegistryCopyStale`: no copy has succeeded for 26 hours.
- `SpecpulseRegistryCopyFailed`: the newest scheduled copy failed. A failed copy by hand raises only `KubeJobFailed`.
- `VeleroSpecpulseRegistryBackupStale`: Velero has not copied the volume `registry-copies` for 36 hours. It reads the
  copy of the volume itself, not the schedule's success.

### Check the copies

This only reads:

```sh
K() { kubectl --context admin@ai -n specpulse-hosted "$@"; }
kubectl --context admin@ai -n flux-system get kustomization specpulse-hosted-registry-copy
K get cronjob sp-registry-copy
K get deploy sp-registry-copies-holder
K exec deploy/sp-registry-copies-holder -- sh -c 'cd /copies && df -h . && ls -d [0-9]*/COMPLETE'
K exec deploy/sp-registry-copies-holder -- sh -c 'cd /copies && cd "$(ls -d [0-9]* | tail -n 1)" &&
  sha256sum -c SHA256SUMS && cat MANIFEST.json'
```

Both files answer `OK`. The manifest's numbers of rows are those of the registry at that moment. Before the first night
there is no copy.

### Run a copy of the registry by hand

Before a roll of the site or work on `control`, for example:

```sh
K() { kubectl --context admin@ai -n specpulse-hosted "$@"; }
job=sp-registry-copy-hand-$(date -u +%Y%m%d%H%M%S)
K create job --from=cronjob/sp-registry-copy "$job"
K wait --for=condition=complete --timeout=20m "job/$job"
K logs "job/$job"
```

It succeeded only if `wait` answers `condition met` **and** the last line of the log is `COPY_OK /copies/<time>`. A
failed Job leaves `wait` standing until its timeout, so look at the log from a second terminal. It counts as one of the
7 and so removes the oldest. Keep the name's form: the offline backup's check of the namespace's pods knows ended
copies by it. A copy that runs or waits during an offline capture makes it refuse, so start no capture between 23:10
and 23:35 UTC: with the site stopped the night's copy waits for a node until its 15 minutes are over. **Start no copy while another runs.** There is no lock between two runs: both would
publish their own copy, and the one that loses the removal of an old copy ends with `FATAL`, having damaged nothing.

### When a copy fails

Every failure that the program sees ends the log with a line that starts with `FATAL:` and ends with what the run left:
`nothing published, nothing removed`, or `<directory> is published and complete, the older copies were not all removed`.
No line of the log ever holds a row of the registry, a name or a message of SQLite's. Two ends print no such line: the
kernel ends a pod for memory, and while the registry stays locked the program waits inside SQLite's backup call, where it
cannot end itself, so the Job's deadline ends it.

| What you see | What it means, and what to do |
|---|---|
| The pod is `Pending` and has no log; the Job fails after 15 minutes | The site's pod is not there (the site is at 0 replicas, or it cannot start), so the copy has no node. Expected during a window with the site stopped. The alert clears with the next good night. |
| The pod stays in `ContainerCreating`, with a `FailedMount` or `FailedAttachVolume` warning (`K describe pod <pod>`); the Job fails after 15 minutes | A volume of the pod could not be mounted. For `control`, the storage driver refused the second mount of a volume that the site has mounted. The site is not touched: check that its pod is ready. Read which volume and which error the event names. A refusal that comes again the next night is fixed by a pull request to `cronjob.yaml`, not by another run. |
| The pod is `Failed` with the reason `OOMKilled`, or the Job failed with `DeadlineExceeded`, and no log ends with `FATAL` | Read `K describe job <job>` and `K describe pod <pod>`. The deadline removes the running pod, and its log with it: then read the Job's events, and run one by hand while you follow its log (`K logs -f "job/$job"`). `OOMKilled`: the registry, with its log, needs more memory than the pod has (see the limit above). The deadline with a log that stops after the first line: the registry stayed locked for the whole run; look at what the site is doing. A staging directory that was left is swept by a run 8 hours later. |
| `OpenBao gave no token (the login ended with <n>)` | OpenBao is down or sealed, or the role `sp-identity-dump-encrypt` or its binding is gone: `openbao/sp-identity-dump-provision-job.yaml`. |
| `sops ended with <n>` | OpenBao refused the encryption or went away. |
| `the copies' volume is full or cannot be written (<name>)` | The volume `sp-registry-copies` took no more (`ENOSPC`: the NFS export is full; the claim's 1Gi is not a limit there) or cannot be written (`EROFS`, `EACCES`, `EIO`). Read `df` above and the holder's events, make room or repair the export, then run one by hand. |
| `a step of the copy failed in the system, and not for a full volume (<name>)` | The system refused a step while the copy was staged, and not as a full or unwritable volume does. `ENOENT`: a program or a directory that the Job expects is not there (the tools of the init containers, the staging directory). Read the pod's events and its init containers' logs; a fault of the image or of `cronjob.yaml` is fixed by a pull request, not by another run. |
| `what sops wrote is not a sops file for OpenBao and the owner` | The file was not wrapped for exactly the two keys. Nothing was published. Compare `TRANSIT_KEY` and `ESCROW` in `cronjob.yaml` with the identity dump's. |
| `no consistent copy of the registry in 20 attempts (the last: <name>)` | For a minute or more the registry could not be read as one state. `SQLITE_BUSY`: a writer held it the whole time. `the registry changed during the copy`: the site wrote each time. `SQLITE_FULL`: the copy does not fit the memory volume `work` (128 MiB), so the registry with its log is far beyond the limit above. Run one by hand; if it repeats, look at the site. |
| `the copy does not pass SQLite's integrity check`, or `SQLite cannot read the copy (<name>)` | **The registry on `control` is damaged**, or was read while torn. Run one by hand. If it repeats, the newest good copy is the way back: do not wait, 7 nights later it is gone. |
| `the registry cannot be read (<name>)` | `/control/identity.db` is not there or not readable for the site's user. |
| `the registry has <n> bytes, more than the <limit>` | See the limit above. It is checked on the main file before the copy, and again on the copy, which holds the pages of the log too. |
| `this registry holds no customer, and earlier copies do` | Next section. |
| `a copy of this very second is there already` | Two runs in one second. Run it again. |
| `<name> at line <n>` | An error the program does not know, named without its message. The number is the line of `copy.py`. |

### The copy refuses an empty registry

A site that starts on a new, empty `control` makes an empty registry. Copied every night, it would push out every
copy from before within a week, and each run would be a success. So the first copy that holds a customer leaves the
file `/copies/.registry-data`. From then on, a run that finds no customer ends with this line, publishes nothing and
removes nothing, and `SpecpulseRegistryCopyFailed` fires:

```text
FATAL: this registry holds no customer, and earlier copies do: nothing published, nothing removed
```

The answer is the restore below. **Never remove the file to make the job green:** the copies it protects are then the
only ones, and the job would replace them with empty ones. It goes for one reason only: the owner has decided that the
customers of the registry are given up. Only the Job's own pod has the volume writable, so it then goes by a reviewed
change that runs the Job once with another command. This runbook has no command for it, on purpose.

### Restore a copy of the registry

*(All of it to verify in the rehearsal: see the top of this section.)* The copy replaces `/control/identity.db` while
the site is stopped. **What it does not bring back:** workspaces and members made after the copy. Their realms in
Keycloak and their data are still there, and the restored registry does not know them. Whether to go on then is the
owner's decision. **What users see:** the maintenance page from step 3 to step 6, and everybody signs in again.

With the owner present, on a Linux workstation with `escrow-identity.age`, `sops`, `age` and `sqlite3`. Everything in
the clear stays in memory (`/dev/shm`).

1. Choose the copy and check it where it is. This only reads:

   ```sh
   K() { kubectl --context admin@ai -n specpulse-hosted "$@"; }
   K exec deploy/sp-registry-copies-holder -- sh -c 'cd /copies && ls -d [0-9]*/COMPLETE'
   COPY='<the time of the chosen copy>'
   K exec deploy/sp-registry-copies-holder -- sh -c "cd /copies/$COPY && sha256sum -c SHA256SUMS && cat MANIFEST.json"
   ```

   Both files answer `OK`. Take the newest copy from before the damage: the numbers of rows in the manifests show a
   registry that lost its customers. If the volume itself is lost, "Bring the copies back from Velero" comes first.

2. Open it with the owner's escrow key, and check that it is the registry that was copied:

   ```sh
   T=$(mktemp -d -p /dev/shm)
   age -d -o "$T/escrow-identity.txt" escrow-identity.age # the owner types the passphrase
   K exec deploy/sp-registry-copies-holder -- cat "/copies/$COPY/MANIFEST.json" > "$T/MANIFEST.json"
   K exec deploy/sp-registry-copies-holder -- cat "/copies/$COPY/identity.db.sops" > "$T/identity.db.sops"
   SOPS_AGE_KEY_FILE="$T/escrow-identity.txt" sops decrypt --input-type json --output-type binary \
     "$T/identity.db.sops" > "$T/identity.db"
   sha256sum "$T/identity.db.sops" "$T/identity.db"
   grep sha256 "$T/MANIFEST.json"
   sqlite3 "$T/identity.db" 'PRAGMA integrity_check'
   ```

   The first checksum is the manifest's `ciphertext`, the second its `plaintext`, and the last command prints `ok`.
   **If one differs, stop:** take another copy. With OpenBao up, its transit key opens a copy as well, but only for the
   ServiceAccount of the identity dump's drill and restore (`sp-identity-pg-open`): no Job that does this for the
   registry exists yet.

3. Stop the site by commits: "Maintenance scale-down", steps 1 and 3, for the app only. Keycloak may run. Wait until
   the site's pod is gone. From here on the night's copy fails, as the table above says.

4. End the sign-ins in the copy, as after a roll's restore point ("Updating the image"): a ticket that was used or
   withdrawn after the copy would be valid again.

   ```sh
   sqlite3 "$T/identity.db" 'DELETE FROM tickets; PRAGMA integrity_check; SELECT count(*) FROM tickets'
   ls "$T"
   sha256sum "$T/identity.db"
   ```

   It prints `ok` and `0`, and no `identity.db-wal` or `identity.db-shm` is left in the directory. Note the checksum
   for step 5.

5. Put it back. Nothing has `control` mounted now, so a pod that does comes from a pull request: a Job in
   `registry-copy/`, of the holder's image, as the site's user 10001, with `control` mounted writable at `/control`,
   with no ServiceAccount token, that only waits (`sleep`) and has a deadline of an hour. The namespace's default
   policy gives it no network. Flux reports the layer as not ready while that Job runs; that is expected. Then, with
   `JOB` its name:

   ```sh
   K exec -i "job/$JOB" -- sh -c 'umask 077 && cat > /control/identity.db.restored' < "$T/identity.db"
   K exec "job/$JOB" -- sha256sum /control/identity.db.restored
   ```

   The checksum is the one of step 4, or do not go on. Then the old registry steps aside, with its log if it has one,
   and the copy takes its name:

   ```sh
   K exec "job/$JOB" -- sh -ec 'cd /control
     for f in identity.db identity.db-wal identity.db-shm; do
       if [ -e "$f" ]; then mv "$f" "before-restore.$f"; fi
     done
     mv identity.db.restored identity.db
     ls -la'
   rm -r "$T"
   ```

   The listing shows `identity.db`, owned by 10001, no `identity.db-wal` and no `identity.db-shm`, and the old files
   under `before-restore.`. If such files are there from an earlier restore, the owner decides first whether they go.

6. Remove the Job by its pull request **before** the site starts: its pod holds `control`, and the offline backup
   refuses to run beside it. Then start the site by a commit and take the marker off ("Maintenance scale-down", steps 4
   and 5). Sign in once, and open a workspace.

7. Run a copy by hand (above): it ends with `COPY_OK`, and its manifest has the restored numbers of rows. Remove the
   `before-restore.` files, by a pull request as in step 5, when the site works and the owner agrees: they are a
   registry in the clear, on the volume where the registry is.

### Bring the copies back from Velero

*(All of it to verify in the rehearsal.)* Only when the volume `sp-registry-copies` itself is lost. It is "Bring the
dumps back from Velero" of the identity dump, with these names: the CronJob `sp-registry-copy`, the layer
`specpulse-hosted-registry-copy`, the Deployment `sp-registry-copies-holder`, the claim `sp-registry-copies`, the
volume `registry-copies` in the list of copied volumes (where that section says `dumps`), and the path `/copies`. The
restore's `labelSelector` is `app.kubernetes.io/name: sp-registry-copies-holder`: the same backup also holds the two
volumes of dumps, which stay as they are.

## PostgreSQL server for the workspace data

`sp-data-pg` (`kubernetes/apps/specpulse-hosted/data/`, Flux Kustomization `specpulse-hosted-data`) is the server that
holds the data of the one customer workspace since its move (`docs/runbooks/specpulse-hosted-postgresql-cutover.md`,
application issue #168). `SP_PG_TARGETS` in `app/deployment.yaml` names it. The workspace's old `app.db` is not read any
more, and the commands below that name that file do not reach its data. No layer waits for this one, but **without this
server the site does not start**, because its init container `migrate` needs it.

**Not to be confused with `specpulse-pg`** in namespace `specpulse`: that is the private site's server, on talos-cp2, with
its own dumps and its own runbook. `sp-data-pg` is a copy of it for this site and shares nothing with it.
`docs/runbooks/specpulse.md`, "PostgreSQL instance", has the reasons for the settings.

| What | Where |
|---|---|
| Server | `Cluster` `sp-data-pg`: **one** instance, no standby, 40Gi on `qnap-iscsi`, 2Gi memory. Never raise `instances` alone. It prefers a node other than talos-cp2 and is tied to none: a drain moves it, and its volume follows. The database is down until it has started again. |
| Database | `workspace_a`, UTF8, collation and character type C. Which workspace that is, is not in Git. |
| Owner's role | `specpulse_owner`, for migrations and the dump. Its password is in the operator's Secret `sp-data-pg-app`, which in spite of its name is **not** the application's. |
| Application's role | `specpulse_app`, 80 connections at most. Its password is in `sp-data-pg-role-app`, made once by external-secrets. No right on any table until the application's migration gives it. |
| Server CA | The operator's Secret `sp-data-pg-ca`. It also holds the CA's **private key**: a client mounts the one item `ca.crt`, never the whole Secret. A test refuses anything else. |
| Dumps | CronJob `sp-data-pg-dump`, 20:00 UTC, the newest 7 complete ones on the volume `sp-data-pg-dumps` (20Gi), **readable**, not encrypted. `velero-specpulse-identity` copies the volume at 01:30 and keeps it 7 days; `rclone-offsite` takes it off site at 04:00. |

### Check that the data server is healthy

This only reads:

```sh
K() { kubectl --context admin@ai -n specpulse-hosted "$@"; }
kubectl --context admin@ai -n flux-system get kustomization specpulse-hosted-data
K get cluster sp-data-pg
K get cluster sp-data-pg -o jsonpath='{.status.managedRolesStatus}{"\n"}'
K get cronjob sp-data-pg-dump
K get deploy sp-data-pg-dumps-holder
K exec deploy/sp-data-pg-dumps-holder -- sh -c 'cd /dumps && df -h . && ls -d [0-9]*/COMPLETE'
```

The cluster shows 1 instance, 1 ready, `Cluster in healthy state`, and `specpulse_app` is under `reconciled`. If it is
not, look at `K describe externalsecret sp-data-pg-role-app`. Before the first night there is no dump.

Alerts:

- `SpecpulseDataPostgresPodCountLow`: the instance has not been Ready for 10 minutes. There is no standby.
- `SpecpulseDataPgDumpStale`: no good dump for 26 hours. `SpecpulseDataPgDumpFailed`: the newest scheduled one failed.
- `SpecpulseDataPgDumpMissing`: the server has a pod and the dump's CronJob has not existed for 30 minutes. The two
  alerts above and Velero's are silent then. Look at `flux --context admin@ai get kustomizations specpulse-hosted-data`,
  or without the flux CLI at `kubectl --context admin@ai -n flux-system get kustomization specpulse-hosted-data`.
- `VeleroSpecpulseDataBackupStale`: Velero has not copied the volume `data-dumps` for 36 hours.
- With the other servers: `CNPGVolumeNearlyFull`, `PostgresMetricsMissing`, `PostgresMetricsTargetDown`.

`FATAL: no database here holds the application's data`: earlier dumps hold data and the server is an empty one. Nothing
was published or removed. Leave the dumps and the file `/dumps/.application-data` alone and restore.

**One workspace only, while the dump is readable.** The dump takes every database of `specpulse_owner`. A test stops a
second workspace in Git until a person has decided: encrypt the dump, or accept the second one readable. A database made
by hand is not seen by that test, so make none.

### The offline backup beside the data server

The offline backup admits the server's instance, the holder, ended dumps and the ended pod of a staged restore
(`sp-data-pg-restore-rN`), which stays until the pull request that ends the restore. **Its set holds nothing of this
server.**
That is complete while nothing uses the server. Once the workspace has moved, its `app.db` is gone from `customers`, and
the capture refuses with `workspace-missing-at-capture`, but only after the site was stopped. So the last set comes before
the **move**, from a checkout that knows this server, and none after it. The first move was made without such a set, by the owner's decision
(`docs/runbooks/specpulse-hosted-postgresql-cutover.md`, "No offline set for this move"). **No Job of the move may be in the namespace while a set is captured.** A
dump that is running makes a capture refuse too: start none between 19:55 UTC and the end of that dump. A restore that
is running does the same.

### Restore a dump of the data server

Always into a **new** database, never `--clean` and never into the one that the dump came from: the application would
take the old state for the current one. `docs/runbooks/specpulse.md`, "Restore a dump into a new database", has the
reasons, and how to find the active database and choose the dump.

**In production: by pull requests, never by typed commands.** The Job is ready in
`kubernetes/apps/specpulse-hosted/data/pg-restore-job.yaml`, and no layer applies it. It was tried on a throwaway server,
not on the cluster.

1. Stop the application by a commit ("Maintenance scale-down").
2. In one pull request: list `pg-restore-job.yaml` in the `kustomization.yaml` beside it, and set `DUMP` to the time of a
   complete dump. A test refuses one without the other. If the application already runs on `workspace_a_r1`, `FROM` is
   that name, and `_r1` becomes `_r2` in the other places of the file.
3. After the merge the operator makes the new database, and the Job checks the dump's checksums and loads it in one
   transaction. This only reads:

   ```sh
   K get database.postgresql.cnpg.io,job
   K logs job/sp-data-pg-restore-r1
   ```

   The last line is `LOAD_OK <time>/<from>.dump into <new>`. After any other end nothing was loaded: correct the cause in
   Git, and the changed Job runs again. A database that is loaded already refuses a second load.

   Flux waits for the Job, as for everything in the layer, but for 20 minutes only, and the Job may run for 2 hours. A
   load that takes longer makes `specpulse-hosted-data` not Ready, with a failed health check, while the Job still
   works. That is no failure of the restore: nothing waits for that layer, and Flux leaves the running Job as it is.
   The layer is Ready again only when the Job has **succeeded**. A Job that ends in any other way, the limit of 2 hours
   included, is not tried again (`backoffLimit: 0`), and the layer stays failed until the pull request that corrects
   the restore, or the one that ends it. Judge the restore by the Job and its log, not by the layer.
4. The load brings no rights, and the application refuses the new database until its own two steps have run as the owner
   (`migrate` with the application's role, and the write gate's reset). **They are not written for this site yet. They
   come with the switch, as reviewed Jobs too.** The right to connect is not among them: `migrate` never gives it to a
   database that names its workspace, and the dump of a moved workspace does. The Job gives it itself, as the owner
   and before the load, to the roles in `CONNECT_ROLES`; its log has the line `CONNECT on <new>: <roles>`.
5. Check that the dumps' volume has room for two databases a night (step 8 in `docs/runbooks/specpulse.md`, whose
   commands only read).
6. By a commit, set the new name in the application's `SP_PG_TARGETS`, and start the application.
7. In a last pull request, take the file out of `kustomization.yaml` and empty `DUMP`. The Job and the `Database` object
   go, the database stays.

**To look into a dump, or to prove it: local work.** Copy it from the holder to an owner-only directory, load it into a
throwaway PostgreSQL 17 container without a network, and delete both afterwards. It holds the customer's data in readable
form: never put it into a pull request, a log or an archive.

If the volume of the dumps is lost, "Bring the dumps back from Velero" above has the way, with this server's names in
place of the identity server's, the label in the `Restore` included.

## Keycloak administration

After the installer runs no human administrator exists: `sp-install` is deleted, `sp-provision` can only create
realms and manage the ones it made. The console is reached only through a private path, never a public host (the
master realm and `/admin` are never routed).

**Boundary.** Three clients are admitted to the WHOLE 8080 listener, the master realm and the admin REST API included:
- the install Job;
- the app pod;
- since phase 3, the edge proxy (`identity-from-edge`).

`sp-provision`'s power is limited by Keycloak's roles alone. The edge proxy forwards only the allowlisted sign-in
surface (`kubernetes/edge/hostnames.yaml` `specpulse-ai-auth`): master, `/admin` and the account consoles are 404 at the
edge, and the edge runtime fixture tests that. So the boundary is three things:
- the NetworkPolicy set (Keycloak ingress from exactly those three);
- the edge's allowlist;
- who can create pods in this namespace or in `edge`.

**No admin console, and phase 3 does not add one (deferred).** No `KC_HOSTNAME_ADMIN` is set. The console's login runs
in the master realm at the frontend authority `https://auth.specpulse.ai` (confirmed against Keycloak 26.7.5).
Phase 3's allowlist refuses the master realm there, so neither a port-forward nor the edge can complete a console
login. That is deliberate: the staged allowlist stays closed.

A private console needs three things, none of which phase 3 has:
- its own admin-tier host;
- isolated name resolution for it;
- a trusted certificate for it.

It is deferred to a reviewed change of its own, and the master realm is never opened on `auth.specpulse.ai` to get
one.

**Administration until then: kcadm inside the Keycloak pod.** This is the estate pattern (`docs/runbooks/keycloak.md`
"kcadm"), and it never crosses the edge. kcadm talks to the pod's own `http://localhost:8080`. The credential is an
administrator that the offline recovery below created. Its password is typed at kcadm's prompt on an attached
terminal (`exec -it`), so it is never an argument:

```sh
K exec -it deploy/identity -c keycloak -- bash -c 'export C=/tmp/kc-$$.cfg; trap "rm -f $C" EXIT
  /opt/keycloak/bin/kcadm.sh config credentials --config "$C" --server http://localhost:8080 --realm master --user tmp-admin &&
  bash -i'
# in the child shell: /opt/keycloak/bin/kcadm.sh get realms --config "$C" --fields realm ; `exit` when done
```

How the cleanup works:
- `C` is exported, so the child shell's `--config "$C"` names the file.
- The child is a plain `bash -i`, not `exec`. When you `exit` it, control returns to the outer shell, and the outer
  shell's EXIT trap removes the file.

The file holds a master-realm token, and it must be removed. If the session ends any other way (the connection
drops, or the terminal is killed), the trap may not run. Then remove the file yourself:
`K exec deploy/identity -c keycloak -- sh -c 'rm -f /tmp/kc-*.cfg; ls /tmp/kc-*.cfg 2>/dev/null'` must print
nothing. Run that check after every session. Not yet proven live.

**There is NO administrator after install.** `install-rN` deletes `sp-install` as part of its run, so from the Job's
completion onward no administrator exists until the offline `bootstrap-admin` recovery below has been run. That
recovery, followed by kcadm in the pod (above), is the ONLY administration path, in phase 2 and in phase 3.

**No secret in any argv.** Nowhere in this runbook is a secret expanded into a command's arguments, inside a pod
included (`--secret "$VAR"` lands in `/proc/<pid>/cmdline`). Where a credential is unavoidable it is read from a
mounted file or sent in an HTTP body built from a file, as the pre-retirement token-rejection check does, or typed at a
prompt on an attached terminal, as the recovery does.

### Administrator recovery: `kc.sh bootstrap-admin` (offline)

`bootstrap-admin` requires every Keycloak node to be stopped, so the PRIMARY procedure is an isolated one-off pod with
the server scaled to zero. It is how the first human administrator is created after install (always) and how a lost
one is replaced.

1. Maintenance scale-down (above): the app pod, then `identity`, to 0 replicas by commits. Verify no Keycloak pod runs:
   `K get pods -l app.kubernetes.io/name=identity` is empty.
2. Run the one-off pod. It keeps the pinned image, the database settings and a restricted security context. Its label
   `app.kubernetes.io/name: identity` gives it the Keycloak pod's policy (DNS, the database, nothing inbound); the
   Service `identity` selects the same label, so it stays unused while nothing else runs. The command prompts for the
   password on the attached terminal (never an argument, never printed):

   ```sh
   IMG=$(K get deploy identity -o jsonpath='{.spec.template.spec.containers[?(@.name=="keycloak")].image}')
   cat <<'YAML' | sed "s|IMAGE_FROM_LIVE|$IMG|" | K apply -f -
   apiVersion: v1
   kind: Pod
   metadata: {name: kc-bootstrap-admin, labels: {app.kubernetes.io/name: identity}}
   spec:
     restartPolicy: Never
     automountServiceAccountToken: false
     securityContext: {runAsNonRoot: true, runAsUser: 1000, seccompProfile: {type: RuntimeDefault}}
     containers:
       - name: kc
         image: IMAGE_FROM_LIVE
         args: ["bootstrap-admin", "user", "--username", "tmp-admin"]
         stdin: true
         tty: true
         env:
           - {name: KC_DB, value: postgres}
           - {name: KC_DB_URL, value: "jdbc:postgresql://sp-identity-pg-rw:5432/identity"}
           - {name: KC_DB_USERNAME, value: identity}
           - name: KC_DB_PASSWORD
             valueFrom: {secretKeyRef: {name: sp-identity-pg-app, key: password}}
           - {name: KC_HOSTNAME, value: "https://auth.specpulse.ai"}
         securityContext: {allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}, runAsNonRoot: true, runAsUser: 1000, seccompProfile: {type: RuntimeDefault}}
         resources: {requests: {cpu: 250m, memory: 512Mi}, limits: {memory: 1Gi}}
         volumeMounts: [{name: tmp, mountPath: /tmp}]
     volumes: [{name: tmp, emptyDir: {}}]
   YAML
   K attach -it kc-bootstrap-admin      # enter the password twice when asked
   K get pod kc-bootstrap-admin -o jsonpath='{.status.containerStatuses[0].state.terminated.exitCode}'   # 0
   K delete pod kc-bootstrap-admin
   ```
3. Resume (above): `identity` first and wait for Ready (this restart is what makes the new account usable: restart
   Keycloak explicitly even if nothing seemed to change), then the app pod.
4. Use `tmp-admin` with kcadm in the pod (above), and only there: there is no console. When the task is done, delete it
   (`delete users/<id> -r master` from the same session, as itself, last). The next task runs this recovery again.
   An account that stays around is the one thing the boundary above does not cover. Not yet proven live.

### Incident 2026-12-20: provision could not start after the Keycloak 26.8.3 upgrade (17:39Z to 17:56Z)

**What users saw:** specpulse.ai returned 503 on every page, on the LAN and publicly, from 17:39:44Z to 17:56Z.

**Timeline (UTC):**
- 15:29: Keycloak moved to 26.8.3 (#2359, Renovate). The `identity` pod restarted at 15:30:07.
  - The app pod did not restart. Its `provision` process had run since 2026-12-19 and did not have to start again.
  - The registry (`/control/identity.db`), read at about 18:00Z, shows no sign-up affected while the fault was latent. All
    11 members are `ready`, none waits for a retry, and no customer or ticket row is dated after 15:25Z.
  - Loki has no lines from that pod at all, so it is not evidence either way: the hosted web logs nothing by design.
- 17:39:44: the image release (#2548, `cfe62ea9` to `73d75774`; see "Updating the image") stopped the old pod. The
  new pod started at 17:40:14.
  - The new pod's `web` passed every post-roll data check.
  - Its `provision` exited 1 at every start: `Hosted service unavailable HTTPStatusError`, 7 times by 17:45:49.
    Then came `CrashLoopBackOff`.
  - A pod is Ready only when both containers are, so the Service had no endpoint and the edge returned 503.
- 17:55:05: the fix below. Both pods were then restarted.
- 17:56: the pod was 2/2 Ready with no `provision` restart. `/` redirected to `/login`, which returned 200. Keycloak's
  discovery document returned 200.

**Cause:** Keycloak 26.8.2 and later check the audience on the admin REST API. A token must carry the `kc-admin-api`
client scope.
- The upgrade added that scope only to master's `admin-cli` and `security-admin-console`.
- So master's `sp-provision` still got a token (200 from `/realms/master/protocol/openid-connect/token`). Every
  `/admin/realms` call made with that token then returned 401.
- `provision` authenticates and configures the broker before its retry loop starts. So the 401 came at startup and
  ended the process, instead of the loop deferring it.
- Two checks ruled out the image (it changed with the release):
  - `src/specpulse/hosted` is identical in both builds;
  - from the new image (httpx 0.29.0), a token request in `provision`'s own form, for a client that does not exist,
    got Keycloak's normal 401 `invalid_client`, so httpx sends the form correctly.

**Fix (live, 17:55:05Z):** master's `kc-admin-api` client scope was linked to `sp-provision` as a DEFAULT scope.
- The operator session made the link as one `client_scope_client` row in the identity database. There was no
  administrator to go through the admin API.
- Keycloak and the app pod were then restarted, so that Keycloak's cache reads the row.
- The operator's record has the exact command. "Fallback: the row" below writes the same row.

**The durable fix** is going into SpecPulse's `install()`, in another session's change, not yet released when this
was written.
- `install()` runs once, against an empty database. A restored dump already holds `sp-provision`, so the restore step
  below stays necessary unless that release also repairs an existing client.
- Retire the step only when the release notes say the release repairs an existing client.

**The check.** It is read-only, on the CNPG primary over its local socket, like the pre-retirement check. It must
print 1. It printed 1 live at 18:02Z:

```sh
P=$(K get cluster sp-identity-pg -o jsonpath='{.status.currentPrimary}')
K exec "$P" -c postgres -- psql -U postgres -d identity -tAc "
  SELECT count(*) FROM client_scope_client l
  JOIN client c ON c.id = l.client_id JOIN client_scope s ON s.id = l.scope_id
  JOIN realm r ON r.id = c.realm_id AND r.id = s.realm_id
  WHERE r.name = 'master' AND c.client_id = 'sp-provision' AND s.name = 'kc-admin-api' AND l.default_scope"
```

**Applying the link, and undoing it: the admin API** (preferred; it keeps Keycloak's caches right). Not yet proven live.
- There is no administrator after install, so first run "Administrator recovery" above for `tmp-admin`.
- Then, in the kcadm session in the pod. `-n` skips kcadm's GET-and-merge: this endpoint takes only PUT and DELETE.

  ```sh
  CID=$(/opt/keycloak/bin/kcadm.sh get clients -r master -q clientId=sp-provision --fields id --format csv --noquotes --config "$C")
  SID=$(/opt/keycloak/bin/kcadm.sh get client-scopes -r master --fields id,name --format csv --noquotes --config "$C" | awk -F, '$2=="kc-admin-api"{print $1}')
  /opt/keycloak/bin/kcadm.sh update "clients/$CID/default-client-scopes/$SID" -r master -n --config "$C"    # link
  # undo: /opt/keycloak/bin/kcadm.sh delete "clients/$CID/default-client-scopes/$SID" -r master --config "$C"
  ```

- Then run the check above (it must print 1), and restart the app pod.
- Delete `tmp-admin` afterwards, as the recovery says.

**Fallback: the row** (the state the live fix produced). Use it when the admin path is not available, as at 17:55Z.
1. On the CNPG primary:

   ```sh
   K exec "$P" -c postgres -- psql -U postgres -d identity -v ON_ERROR_STOP=1 -tAc "
     INSERT INTO client_scope_client (client_id, scope_id, default_scope)
     SELECT c.id, s.id, true FROM client c JOIN realm r ON r.id = c.realm_id
     JOIN client_scope s ON s.realm_id = r.id
     WHERE r.name = 'master' AND c.client_id = 'sp-provision' AND s.name = 'kc-admin-api'"
   ```

2. It must report `INSERT 0 1`. A primary-key error means the link already exists.
3. Restart Keycloak (`K rollout restart deploy/identity`, wait Ready), so its cache reads the row.
4. Run the check above: it must print 1.
5. Restart the app pod.

To undo it, `DELETE` the same row, then restart Keycloak and the app the same way.

**Restoring the identity database:** a dump taken before 2026-12-20 17:55:05Z does not hold the link.
- A dump from before the 15:29Z upgrade does not even hold the `kc-admin-api` scope: Keycloak 26.8.x creates it when
  it first starts on that database and migrates it.
- So the order is: Keycloak Ready on the restored database, then the link, then the check prints 1, then the app.
- Skipping the link makes `provision` crash-loop and the site return 503, exactly as above.
- Phase 2.5 steps 7 and 9 say where this fits. The check is manual until the drill's tooling checks it too.

**Lessons:**
- A Keycloak upgrade is not verified until `provision` has started against it. Restart the app pod after every
  Keycloak image change, in the same window. Then check that the pod STAYS 2/2 Ready for at least 2 minutes, with
  `provision`'s restart count unchanged: with no probe, `provision` is Ready as soon as it starts, and it fails seconds
  later. A long-running `provision` hides a startup failure until the next unrelated roll.
- `provision` has no probe, but a crash still takes the whole pod out of the Service. A Keycloak-side fault becomes a
  site outage at the app's next start.

## Monitoring: stalled provisioning

The worker catches reconciliation errors and keeps running, so readiness cannot see a stalled queue. The stack
logs almost nothing (logging is disabled in-process) and emits exactly these stderr lines: `Provisioning deferred
<ExceptionType>` (provision container), `Workspace polling deferred <Type>` and `Workspace tick failed <Type>` (web),
`Hosted service unavailable <Type>` (a crash). Cadence: a failing enrollment is pushed back 30 seconds (`retry_after`)
and retried then; the 2-second sleep belongs to the outer loop that prints the line. So expect at most one
`Provisioning deferred` line per failed attempt (about one per 30 s per stuck enrollment, more with several), and NO line
while every enrollment is waiting out its 30 s: silence does not prove progress. The stack exports no metrics (only
`/healthz`), and the stages live in a SQLite file on a volume only the app pod can read.

Chosen mechanism: log-based, on the container logs Alloy already ships to Loki (`{namespace="specpulse-hosted",
container="provision"} |= "Provisioning deferred"`). Why not a metric: scraping needs an ingress grant to the app pod
(the phase 2 contract is that it has none), and an exporter would add code and a second reader of the registry.

**What is wired: a Gatus probe of Loki and two alerts.** A gate before Phase 4 (Phase 4, step 4, lists it: the
alert merged, loaded, and seen to fire and to resolve).

- The Gatus endpoint `sp-deferred`, group `SpecPulse` (`kubernetes/apps/apps/gatus/configmap.yaml`), sends this LogQL
  to Loki's instant query API (`/loki/api/v1/query`) every 30 s:

  ```
  sum(count_over_time({namespace="specpulse-hosted",container="provision"} |= "Provisioning deferred" [3m])) >= 3
  ```

  Its conditions: `[STATUS] == 200`, `[BODY].status == success`, `[BODY].data.resultType == vector` and
  `len([BODY].data.result) == 0`. Loki answers an empty vector while fewer than 3 such lines landed in the last
  3 minutes, so the probe is green. Three or more turn it red, and so does a failed query: Loki down, a 5xx, a 400, a
  timeout, a body of another shape. It fails closed. All of these outcomes were checked on 2026-12-15 against Gatus
  v5.38.0, the pinned image, run locally: the live Loki and a mock (the comment on the endpoint lists them).
- `SpecPulseProvisioningStalled`, critical (`kubernetes/apps/apps/gatus/prometheusrule.yaml`):
  `min(gatus_results_endpoint_success{group="SpecPulse", name="sp-deferred"}) == 0` for 10m, `unless` Gatus's own
  `Loki` endpoint (group `Observability`) has read 0 at every scrape for the last 5 minutes
  (`max(max_over_time(...[5m])) == 0`). A shorter Loki failure suppresses nothing.
- `SpecPulseProvisioningSignalMissing`, warning: that series absent for 5m. A renamed endpoint, no Gatus scrape, or
  a Gatus config rejected on reload would otherwise leave the first alert with no input. The deployed config sets
  `skip-invalid-config-update: true`, but on v5.38.0 that does not keep the old config running: Gatus stops its
  server and every check before it parses the new file, restarts neither, and the pod then crash-loops on the same
  file (seen locally on 2026-12-15). So a rejected reload takes all of Gatus down, not this probe alone.
- `GatusEndpointDown` excludes the exact pair (group `SpecPulse`, name `sp-deferred`), so a red probe pages once, by
  the stall alert. Both alerts reach the owner's phone topic (`ailab-alerts`) through Alertmanager: the stall alert
  as a critical, the signal-missing one as a named warning (kube-prometheus-stack.yaml). The probe has no native
  Gatus alert.

**Proposed, not wired: failed requests.** Once `cchifor/specpulse` #122 is deployed, the web also writes
`Request failed <ExceptionType> <route template>` for each exception that escapes a request (the 2026-12-15
incident produced none of the lines above). The same mechanism fits: a second Gatus endpoint on
`sum(count_over_time({namespace="specpulse-hosted",container="web"} |= "Request failed" [5m])) >= 1` and a warning
rule on it. The line names the failing route template and exception type, so the triage starts from the alert. It is
a separate change, made after the deploy, with the same fire-and-resolve test as `sp-deferred`.

Why Gatus: the estate has no Loki ruler and Alloy's pipeline has no `stage.metrics`, and adding either is a
cluster-wide change (Alloy is a DaemonSet). The probe needs neither: no Loki or Alloy restart, only a ConfigMap
that Gatus hot-reloads (an invalid one takes Gatus down, above, so run the pinned image locally against an edited
file first). The scrape (the `gatus` ServiceMonitor), the rule path and ntfy are the ones every other Gatus
endpoint already uses. Gatus already reaches Loki: its `Loki` endpoint probes `/ready` on the same Service, and
neither `gatus` nor `monitoring` has a NetworkPolicy. And a query that fails turns the probe red, where a counter that
stops counting would read as healthy.

What it cannot see. Green means no repeated deferral was seen, not that enrollments progress: there is no line while
every enrollment waits out its 30 s, and none if Alloy stops shipping the pod's logs. One or two deferrals in
3 minutes stay under the threshold on purpose. One stuck enrollment writes 5 or 6 lines per 3 minutes, so it holds
the probe red for as long as it is stuck. Loki down is reported by Gatus's own `Loki` endpoint (native alert after
3 failed probes, about 3 minutes; `GatusEndpointDown` after 5). Once that endpoint has been red at five scrapes in
a row (4 to 5 minutes; the Loki probe and the scrape both run every 60 s), the stall alert is suppressed, so by
then Loki has paged in its own name. A Loki that flaps, red for up to four scrapes at a time, suppresses nothing:
the stall's 10-minute `for:` keeps running through the blips (the probe reads 0 during them as well) and pages on
time. The trade-off: a stall during a Loki outage is not reported as one (the sensor cannot read Loki anyway). One
that has not fired by Loki's fifth red scrape does not fire, one already firing resolves then, and if it outlasts
the outage it pages 10 minutes after Loki's first green scrape. A query that fails while Loki's `/ready` is green
(a timeout, a querier error) still pages as a stall, and so does a stall with no `Loki` series at all (that
endpoint renamed), or with one Gatus pod (of two, in a rollout) still seeing Loki green: the suppression fails
closed. The promtool fixtures pin each of these and the 5-minute window from both sides. As of 2026-12-15 no line
from the app pod (`web`,
`provision`, `prepare`) had reached Loki in 7 days, as expected of a stack that logs only on failure. So the app's own
stream is unobserved: the test pod below proves the selector with a container of the same name in the same
namespace, through the same per-node Alloy tail.

Latency, from the rule and the live intervals (probe 30 s, Gatus scrape 60 s, rule evaluation 30 s, Alertmanager
`group_wait: 30s` and `group_interval: 5m`):

- Page: a stuck enrollment's third line comes about 1 minute after its first. The probe sees it within 30 s, the
  scrape within 60 s and the rule within 30 s; then come 10 minutes of `for:` and the 30 s `group_wait`. The page
  reaches ntfy about 11.5 to 13.5 minutes after the first line.
- Resolve: at one line per 30 s, the window holds fewer than 3 lines about 2 minutes after the last line. Probe,
  scrape and evaluation add up to 2 minutes more, so Prometheus resolves the alert 2 to 4 minutes after the last line.
  Alertmanager sends the resolved message at the group's next 5-minute flush: on ntfy, 2 to 9 minutes after the last
  line.

**When it fires.** On the Gatus page, the `sp-deferred` row's last result says which kind: only the `len(...)`
condition failing, with a number (`len([BODY].data.result) (1) == 0`), means real deferrals; a failed `[STATUS]`
or an `(INVALID)` value means the Loki query itself failed. The same result is in Gatus's endpoint status API
(step 4 below). For real deferrals, `{namespace="specpulse-hosted",container="provision"} |= "Provisioning deferred"` in
Grafana Explore shows the exception type on each line. Then the hand checks below. Run them by hand as well after any
Keycloak or Google incident and before any sign-in test:

```sh
K="kubectl --context admin@ai -n specpulse-hosted"
$K logs deploy/specpulse-hosted -c provision --tail=100 | grep "Provisioning deferred"
```

and read the enrollment stages from inside the pod (the registry is SQLite on `/control`; read-only, never edit):

```sh
$K exec deploy/specpulse-hosted -c provision -- python -c \
  "import sqlite3;print(sqlite3.connect('file:/control/identity.db?mode=ro',uri=True).execute('select stage,count(*) from members group by stage').fetchall())"
```

Healthy is every row `ready` or `disabled` (both are valid stages: `disabled` is a deliberately disabled membership).
`reserved` or `linked` that stays past a few minutes means the worker is stuck.

**Verification after the merge (the Phase 4 gate).** The operator runs it once, after telling the owner. ntfy is NOT
silenced: the page arriving is part of what is verified.

1. Loaded. `flux --context admin@ai get kustomizations apps` shows the merge commit. Gatus reloads within about
   2 minutes (the ConfigMap volume sync, then its own 30 s file check), and
   `kubectl --context admin@ai -n gatus logs deploy/gatus --since=15m` shows no config error. Through a Prometheus
   port-forward (`svc/kube-prometheus-stack-prometheus` in `monitoring`):
   - `gatus_results_endpoint_success{group="SpecPulse",name="sp-deferred"}` is `1`;
   - `/api/v1/rules` lists the group `specpulse-provisioning` with both alerts, `inactive`.
2. The test pod: a bare pod in `specpulse-hosted` whose container is named `provision`, printing `Provisioning
   deferred TestStall` to stderr every 30 s. It runs the app's image, read from the live Deployment, restricted like
   the app, with no service-account token. It has NO `app.kubernetes.io/name` label: no Service selects it and no
   allow policy applies, so `default-deny` leaves it without network. `activeDeadlineSeconds: 1800` ends it after
   30 minutes if it is forgotten, well past the 12 to 14 minutes the page takes. Render it, then a server-side dry
   run, which must pass Pod Security `restricted` without a warning:

   ```sh
   K="kubectl --context admin@ai -n specpulse-hosted"
   IMG=$($K get deploy specpulse-hosted -o jsonpath='{.spec.template.spec.containers[?(@.name=="provision")].image}')
   sed "s|IMAGE_FROM_LIVE|$IMG|" > sp-stall-test.yaml <<'YAML'
   apiVersion: v1
   kind: Pod
   metadata: {name: sp-stall-test}
   spec:
     restartPolicy: Never
     activeDeadlineSeconds: 1800
     automountServiceAccountToken: false
     securityContext: {runAsNonRoot: true, runAsUser: 10001, runAsGroup: 10001, seccompProfile: {type: RuntimeDefault}}
     containers:
       - name: provision
         image: IMAGE_FROM_LIVE
         command:
           - python
           - -c
           - |
             import sys, time
             while True:
                 print("Provisioning deferred TestStall", file=sys.stderr, flush=True)
                 time.sleep(30)
         securityContext: {allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}, readOnlyRootFilesystem: true, runAsNonRoot: true, runAsUser: 10001, runAsGroup: 10001, seccompProfile: {type: RuntimeDefault}}
         resources: {requests: {cpu: 10m, memory: 32Mi}, limits: {cpu: 100m, memory: 64Mi}}
   YAML
   grep -c 'image: registry.chifor.me/specpulse/specpulse@sha256:' sp-stall-test.yaml   # 1
   $K apply --dry-run=server -f sp-stall-test.yaml
   ```

3. Tell the owner, before the apply: a test of the SpecPulse stalled-provisioning alert, a critical
   `SpecPulseProvisioningStalled` page expected on ntfy in about 12 to 14 minutes and its resolve later, nothing is
   wrong. Then start it and record the time (UTC):

   ```sh
   $K apply -f sp-stall-test.yaml; date -u
   $K logs sp-stall-test --timestamps     # one line every 30 s
   ```

4. Watch and record (UTC):
   - the probe red: the series reads `0` within about 3 minutes of the start, and the row is red on the Gatus page;
   - `ALERTS{alertname="SpecPulseProvisioningStalled"}` `pending`, then `firing` 10 minutes later;
   - the firing message on ntfy, `SpecPulseProvisioningStalled (specpulse-hosted)`: record its time.

   The probe fails closed, so a red probe and a page do not by themselves prove that the test lines reached Loki: a
   Loki query failing through the test would look the same. Before deleting the pod, while the alert fires, run both
   checks. Each must pass, or the test is not a pass:

   - (a) Loki holds the test pod's lines. The count must equal the pod's own count, or be one less (a line in flight):

     ```sh
     kubectl --context admin@ai -n monitoring port-forward svc/loki 13100:3100 >/dev/null &
     curl -sG http://127.0.0.1:13100/loki/api/v1/query --data-urlencode \
       'query=sum(count_over_time({namespace="specpulse-hosted",container="provision",pod="sp-stall-test"} |= "Provisioning deferred TestStall" [1h]))' \
       | python3 -c 'import json,sys; r=json.load(sys.stdin)["data"]["result"]; print("loki:", r[0]["value"][1] if r else 0)'
     $K logs sp-stall-test | grep -c "Provisioning deferred TestStall"
     ```

     No result, or 0, means the lines never reached Loki, whatever the alert did.
   - (b) Only the `len(...)` condition failed, in every red result. Gatus v5.38.0's endpoint status API is
     `GET /api/v1/endpoints/specpulse_sp-deferred/statuses?page=1&pageSize=100` (`specpulse_sp-deferred` is the key
     Gatus derives from the group and the name; 100 results at 30 s cover the last 50 minutes, oldest first). Each entry of `results[]` has
     `timestamp` and `conditionResults[]`, whose `condition` and `success` fields are read here:

     ```sh
     kubectl --context admin@ai -n gatus port-forward svc/gatus 18080:8080 >/dev/null &
     curl -s 'http://127.0.0.1:18080/api/v1/endpoints/specpulse_sp-deferred/statuses?page=1&pageSize=100' | python3 -c '
     import json, re, sys
     for r in json.load(sys.stdin)["results"]:
         bad = [c["condition"] for c in r["conditionResults"] if not c["success"]]
         lines = len(bad) == 1 and re.fullmatch(r"len\(\[BODY\]\.data\.result\) \(\d+\) == 0", bad[0])
         print(r["timestamp"], "green" if not bad else "lines" if lines else "QUERY FAILED: " + ", ".join(bad))'
     ```

     From the start on, every result reads `green` (before the third line) or `lines`. One `QUERY FAILED` after the
     start means the Loki query failed during the test: rerun it.

   Then:
   - delete the pod, `$K delete pod sp-stall-test`, and record the time: this is the last line. If the pod reached its
     deadline (`DeadlineExceeded`) before the alert fired, the test is NOT a pass: delete the pod and rerun from
     step 2. Delete a pod that reached its deadline in any case: a failed bare pod left for 15 minutes fires
     `KubePodNotReady`;
   - the alert resolved in Prometheus 2 to 4 minutes after the last line, and the resolved message on ntfy within
     about 9 minutes: record both times;
   - `SpecPulseProvisioningSignalMissing` and `GatusEndpointDown` stay silent throughout.
5. Record the result here: the date, the start, firing, last-line and resolved times, the two counts of check (a), the
   result of check (b), and who ran it. Until that record exists, the Phase 4 gate is not met.

**Result, 2026-12-15: PASS on the server side; the owner's receipt of the page is still to be confirmed.** Run by the
operator: the workstation session, Gitea account `workstation-bot`, kubectl context `admin@ai`. The alert fired,
resolved and was published to the owner's ntfy topic (below). Whether the owner's subscribed device showed it is
recorded here once the owner confirms; until then, delivery to the recipient is unverified. specpulse.ai went public
at 11:52Z the same day, on the owner's instruction, without waiting for that confirmation.

- Loaded: Flux applied `ee32406c` (the #2387 merge, 09:52:08Z), Gatus logged no config error, the probe read `1`, and
  both rules were listed `inactive` with health `ok`. The dry run passed with no Pod Security warning. The test pod
  ran the live app image `8f9983e2`.
- Times (UTC). The probe and alert states come from a once-a-minute Prometheus read, so each is "by" that read:

  | Step | Time |
  |---|---|
  | Owner told in advance (a heads-up, not the page) | 10:05Z |
  | Pod started | 10:05:15 |
  | Gatus first red result | 10:06:37 (third line) |
  | Probe series `0`, alert `pending` | by 10:07:25 |
  | Alert `firing` | by 10:17:26 |
  | **Firing message on ntfy**, `🔥 SpecPulseProvisioningStalled (specpulse-hosted)` | **10:17:39** |
  | Last test line | 10:17:46 |
  | Pod deleted | 10:18:23 |
  | Probe series `1`, no alert | by 10:21:33, 3.8 minutes after the last line |
  | **Resolved message on ntfy**, `✅ SpecPulseProvisioningStalled (specpulse-hosted)` | **10:22:39**, 4.9 minutes after the last line |

  The two ntfy times are the messages' own timestamps in ntfy's cache (`/var/cache/ntfy/cache.db`, table
  `messages`, topic `ailab-alerts`, the topic the owner's ntfy app subscribes to), read at 11:28Z. They are the only
  SpecPulse messages since 10:00Z. Alertmanager's webhook counter (not per alert, 30 s resolution) stepped at 10:18:00,
  10:21:00 and 10:23:00.

- Check (a): Loki held 25 lines of the test pod, and the pod's own count was 25.
- Check (b): every Gatus result from 10:05:07Z to 10:17:37Z reads `green` (the first three) or `lines`, with no
  `QUERY FAILED`.
- `SpecPulseProvisioningSignalMissing` and `GatusEndpointDown` did not appear in `ALERTS` at any read.

## Replication alert / failed standby

Nothing re-clones this cluster automatically (the `cnpg-lost-slot-reclone` CronJob targets `infra-pg` only), and a
standby with a dead WAL receiver still reads 1/1 Ready. Alerts that point here: `PostgresReplicaNotStreaming`,
`CNPGReplicationSlotInactive`, `CNPGClusterHasNoStreamingReplica`, `SpIdentityPostgresPodCountLow`. An inactive slot or an
empty `pg_stat_replication` is also what an ordinary restart, switchover, or a network or storage hiccup looks like:
re-clone ONLY once step 2 proves the standby cannot catch up. Deleting a standby's PVC is the one irreversible step.

1. Identify the roles from the Cluster status, not from how a pod looks:

   ```sh
   kubectl -n specpulse-hosted get cluster sp-identity-pg -o jsonpath='{.status.phase}{" primary="}{.status.currentPrimary}{" target="}{.status.targetPrimary}{"\n"}'
   kubectl -n specpulse-hosted get pods -l cnpg.io/cluster=sp-identity-pg -L cnpg.io/instanceRole -o wide
   ```

   A phase other than "Cluster in healthy state" (switchover, rolling update, "Waiting for ...") with
   `currentPrimary != targetPrimary` is a transition in progress: wait for it and re-check; do nothing else.
2. Diagnose on the primary. The standby is lost ONLY if one of these holds:
   - `pg_replication_slots.wal_status = 'lost'` for its slot, or
   - the standby's log says the WAL it needs is gone (`requested WAL segment ... has already been removed`).

   ```sh
   kubectl -n specpulse-hosted exec <primary> -c postgres -- psql -U postgres -c \
     "select slot_name, active, wal_status, safe_wal_size from pg_replication_slots; select application_name, state, replay_lag from pg_stat_replication;"
   kubectl -n specpulse-hosted logs <standby> -c postgres --tail=50
   ```

   Anything else is NOT lost; take the non-destructive branch and stop here:
   - slot `active=f` with `wal_status` `reserved` or `extended`, or no `pg_stat_replication` row: the standby is
     restarting or disconnected and its WAL is still retained. Check the pod (`describe`, events, restarts), the
     node, the network (the standby can reach the primary on 5432) and its volume
     (`kubectl get pvc`, NAS reachable), and watch `safe_wal_size` fall toward 0. It usually reconnects by itself.
   - `wal_status=unreserved`: WAL retention is about to be lost; fix the cause within minutes or the slot becomes lost.
3. The primary is never touched in this procedure: no deletion of its pod or PVC, no `kubectl cnpg destroy`.
   If the primary is the instance that looks broken:
   - healthy but needs to move (node drain, maintenance): a controlled switchover,
     `kubectl cnpg promote sp-identity-pg <healthy-standby> -n specpulse-hosted`, only when the standby is streaming
     and caught up (replay lag near zero).
   - actually down (failover): replication here is asynchronous and this runbook is entered because replication may
     have stopped, so the candidate can be far behind. Before promoting, compare the candidate's replay position
     (`select pg_last_wal_replay_lsn(), pg_last_xact_replay_timestamp()` on it) with the primary's last known
     position (its `pg_current_wal_lsn()` if reachable; the last `cnpg_pg_replication_lag` before the fault
     otherwise) and check the primary's real state (pod, node, volume). If the candidate is behind, promoting it
     LOSES the difference (Keycloak realms and sessions written since): do it only with the owner's explicit
     acceptance of that data loss. CNPG's own automatic failover is the normal path; do not race it.
4. Re-clone (only after step 2 proved the standby lost). Set `STANDBY` to the standby's instance name and run the whole
   block as is: it re-reads both `currentPrimary` and `targetPrimary` and deletes ONLY the standby's PVC and pod when
   both are non-empty, equal to each other and different from `STANDBY`; on any difference (a transition in progress)
   or a failed lookup it prints ABORT and deletes nothing (`--keep-pvc` would keep the stale data directory):

   ```sh
   STANDBY=sp-identity-pg-N
   CUR=$(kubectl -n specpulse-hosted get cluster sp-identity-pg -o jsonpath='{.status.currentPrimary}') || CUR=
   TGT=$(kubectl -n specpulse-hosted get cluster sp-identity-pg -o jsonpath='{.status.targetPrimary}') || TGT=
   if [ -n "$STANDBY" ] && [ -n "$CUR" ] && [ "$CUR" = "$TGT" ] && [ "$CUR" != "$STANDBY" ]; then
     kubectl -n specpulse-hosted delete pvc "$STANDBY" --ignore-not-found --wait=false &&
     kubectl -n specpulse-hosted delete pod "$STANDBY" --wait=false &&
     kubectl -n specpulse-hosted get cluster sp-identity-pg -w   # "Creating a new replica" -> healthy
   else
     echo "ABORT: currentPrimary='$CUR' targetPrimary='$TGT' standby='$STANDBY' (empty, differing or equal to the standby); nothing deleted" >&2
   fi
   ```
5. `qnap-iscsi` reclaims with `Retain`: the old PV stays `Released` and its LUN stays on the NAS. Inventory it, then
   remove it through Trident (a bare `kubectl delete pv` orphans the LUN):

   ```sh
   kubectl get pv | grep specpulse-hosted/sp-identity-pg        # Released entries
   kubectl -n trident exec deploy/trident-controller -c trident-main -- tridentctl -n trident delete volume <pv-name>
   kubectl delete pv <pv-name>                                  # only if Trident left it behind
   ```
6. Verify streaming again: step 2's queries on the (new) primary show an active slot with `wal_status=reserved` and one
   `streaming` row; `kubectl -n specpulse-hosted get pods` shows 2 instances Ready on different nodes; Keycloak
   (`deploy/identity`) is Ready.

See `docs/runbooks/infra-pg.md` ("The 30-second health check", "Re-clone a dead standby") for the same checks on the
shared cluster.
