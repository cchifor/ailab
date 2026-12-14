# specpulse-hosted — hosted SpecPulse (Keycloak + its own CNPG cluster)

Plan: `plans/2026-12-14-specpulse-hosted-signin.md`. Manifests: `kubernetes/apps/specpulse-hosted/` (Flux
Kustomization `specpulse-hosted-identity`). Namespace `specpulse-hosted`, CNPG cluster `sp-identity-pg` (2 instances,
10 Gi data+WAL on `qnap-iscsi`, `max_slot_wal_keep_size: 1GB`). Context: `kubectl --context admin@ai -n specpulse-hosted`.

## Layers and rollout order

Flux Kustomizations, each `dependsOn` the previous with `wait: true`: `specpulse-hosted-identity` (namespace, policies,
CNPG, Keycloak) -> `specpulse-hosted-install` (the generated keys, Job `install-rN`; Flux waits for the Job to
complete) -> `specpulse-hosted-app` (Google Secret, PVCs, Service, Deployment `specpulse-hosted` with `web` and
`provision`). No ingress exists: nothing is admitted to the app pod, and Keycloak's 8080 is admitted only to the install
Job and the app pod. The retirement commit (below) is merged by hand AFTER the Job has succeeded AND the pre-retirement
checks pass.

Secrets (never printed, never regenerated; names only): `specpulse-hosted-install` (`install`, identity layer),
`specpulse-hosted-keys` (`policy`, `clients`, `root`, `provision`, install layer), `specpulse-hosted-google`
(`google_id`, `google_secret`, app layer). All three are prune-disabled. Replacing `root` breaks encrypted data and
sessions; replacing `clients` changes derived client secrets and realm ownership markers: rotation is its own reviewed
runbook.

**A policy or Google credential change needs a restart that a mounted-Secret update does not do** (the processes read
the files once at start). So the Deployment's pod template carries `ailab.io/config-revision` (a plain counter,
`app/deployment.yaml`): **bump it in the SAME commit** as any edit to `specpulse-hosted-keys` (policy) or
`specpulse-hosted-google`. Flux then rolls `web` and `provision` together even if nobody restarts anything by hand. A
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

## Maintenance scale-down (how Flux is kept from undoing it)

A `kubectl scale` is reverted by the next reconciliation. Do it in Git, in this order, each as its own reviewed commit
that Flux applies and you verify (`K get pods`):

1. `replicas: 0` on `Deployment/specpulse-hosted` (`app/deployment.yaml`): nothing may be mid-provisioning.
2. `replicas: 0` on `Deployment/identity` (`identity/keycloak.yaml`).

Resume in the reverse order, again by commit: `identity` to 1 and wait for Ready (`K rollout status deploy/identity`),
then `specpulse-hosted` to 1 and wait for 2/2 Ready. Do NOT use `suspend: true` for this: a suspended Kustomization
ignores later replica changes in Git. Keep the window short; the install layer's Job is untouched.

## Offline backup and restore drill (phase 2.5)

Design and reasons: the phase 2.5 plan (it ships in the follow-up part 2 of this change). A backup is ONE matched set: the
Keycloak database dump, the `control` and `customers` volumes copied offline, and a manifest binding them to the exact
images and Git revisions. It is taken only with every writer stopped, encrypted to one age public key, kept on the
workstation outside any worktree, and copied to Drive. It is UNVERIFIED until the Drive read-back and a drill pass.
The set is secret-bearing (realm signing keys, possibly the Google broker secret, customer repositories): Tier C.

Before the first backup the owner generates the key: `just sp-backup-keygen` (network-disabled container, the private
identity goes only to the clipboard, then into the password manager entry; clipboard history and cloud sync must be off,
the recipe refuses otherwise). Commit the public recipient as `kubernetes/apps/specpulse-hosted/backup/recipients.txt`
(exactly one key; absent = the recipes refuse). The recipes also compare the cluster they talk to with the committed
`kubernetes/apps/specpulse-hosted/backup/cluster-id.txt` (the `kube-system` namespace UID) and refuse any other cluster,
whatever the context says. Keep every earlier private key until the sets it protects have expired.
Never put the key in OpenBao, CI, a transcript or argv.

**Capture (one outage, budget 90 min, the recipe's own timeout inside it):**

1. `just sp-backup-baseline` BEFORE any stop commit (image IDs, revisions, the installer Job name resolved from the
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
   (by ownership and label), the baseline's completed installer pod and its own copy pod (admitted by UID, naming exactly
   the two claims); no `identity` session; the primary settled and never changed; exactly the two volume attachments, both
   on the copy pod's node. Inside the pod it checks the EFFECTIVE read-only flag of both mounts and the mount-root owner
   and mode before reading and again before publishing. It refuses a provisioned customer whose workspace database is
   missing, and Keycloak facts that are wrong (realms, `sp-provision`, no `sp-install`, the enabled Google broker, the exact
   callback list). It copies, never opens the source SQLite, verifies each stream's digest and byte count before age, and
   publishes atomically. It prints the manifest SHA-256: RECORD IT in the password-manager entry, keyed by the stamp.
4. Resume immediately (Keycloak Ready first, then the app), then run the post-resume checks (Keycloak Ready, app 2/2,
   worker health). Upload, read-back and the drill are OFF the outage path.
5. Off-site (off the outage path): the unscheduled off-site leg (the `rclone-specpulse` CronJob, `just sp-backup-upload`, and its
   tests) ships in PART 2 of this change, after this one merges. Until then a set exists only in the state directory's `sets/`
   and nothing reaches Drive, so no read-back (and therefore no drill) is possible from part 1 alone.
   Once the leg exists, `just sp-backup-readback <stamp> <manifest-sha256>` downloads a FRESH copy from Drive into an empty directory with an
   independently recoverable rclone config (`SP_RCLONE_CONF`: Drive authorization and the crypt password/salt, ADR 0010),
   never the running cluster's Secret or the workstation copy. One-off prerequisites for the owner: the bucket
   `specpulse-backups` on versitygw, an uploader key and a read-only key scoped to it, and Secret `specpulse-backups-reader`
   (keys `access_key_id`, `secret_access_key`) in `backup-offsite`.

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
Record a non-sensitive acceptance line keyed by stamp and digest. The Docker rehearsal with fault injection (`just sp-backup-rehearsal`) ships in part 2.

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
8. Matched configuration. The three SOPS Secrets at the manifest's commits and blobs must be what the cluster holds
   (`sops decrypt` both and compare the fields, never printing them). If Git has moved on, restore the recorded versions by
   a reviewed commit first; none is regenerated.
9. Resume in order, by commit: Keycloak (wait Ready), then the app (2/2 Ready). Gate: the `app-health` verdict and the
   post-resume checks of "Maintenance scale-down". Only then re-open ingress.

**Acceptance for a backup run (each stage leaves one non-sensitive evidence line, keyed by stamp and manifest digest):**

- Before the outage: `just sp-backup-keycheck` PASS (the identity in the password manager decrypts what the committed
  recipient encrypts; run it with the identity on the clipboard); the tooling image is built (`just sp-backup-build`) (once part 2 has merged,
  `just sp-backup-rehearsal` must be green too); the clipboard manager exclusion (history and cloud sync off) is confirmed by the
  recipe's own guard; the state directory and kubeconfig are readable by the invoking user (the recipes run their containers
  as that user and refuse with `FAIL state-*-unwritable`/`kubeconfig-unreadable` before the outage clock starts).
- Capture: the baseline, stopped and check lines PASS; the backup prints the manifest digest; the outage budget used.
- After resume: Keycloak Ready, app 2/2, worker health and a Loki search for the sentinel strings of the failure paths
  (none may appear in the copy pod or drill pod logs); a representative-size set (a dump and archives at production size)
  has passed through the exec transport at least once in the first drill (and, once part 2 has merged, in the rehearsal).
- Drive read-back: `PASS readback`, then a drill PASS with every stage line, then `just sp-restore-drill-down` reporting
  `no-pv-left` (zero PVs; any PV left is investigated by claimRef, UID and handle, never deleted by the recipe).
- One run at a time: the recipes hold `run.lock` in the state directory and refuse a second run; a dead run is cleared by
  `just sp-restore-drill-down` (it removes only the containers that run recorded).

The empty-database bootstrap and the bootstrap-admin procedure in this runbook are NOT recovery of populated data.

**Residuals:** the identity is on the clipboard during a drill; one site holds the NAS and the workstation, so Drive is the
only off-site copy; the recovery point is the last ACCEPTED run; Windows paging and host egress are uncontrolled; the SOPS
age key is not escrowed by this work. The recurring schedule and its alerts are a PHASE 4 PREREQUISITE (before DNS
publication) and are not built here.

## Keycloak administration

After the installer runs no human administrator exists: `sp-install` is deleted, `sp-provision` can only create
realms and manage the ones it made. The console is reached only through a private path, never a public host (the
master realm and `/admin` are never routed).

**Boundary.** The install Job and the app pod are admitted to the WHOLE 8080 listener, master realm and admin REST API
included, and `sp-provision`'s power is limited by Keycloak's roles alone. The boundary is the NetworkPolicy set
(Keycloak ingress from exactly those two pods) plus who can create pods in this namespace.

**No admin console in phase 2.** Phase 2 does not set `KC_HOSTNAME_ADMIN`. The console's login runs at the frontend
authority `https://auth.specpulse.ai` (confirmed against Keycloak 26.7.5), which phase 2 does not serve, so a
port-forward cannot complete a console login. The console path is decided and tested in PHASE 3, once
`auth.specpulse.ai` resolves privately with a valid certificate: the estate Keycloak's pattern, `KC_HOSTNAME_ADMIN` on an
admin-tier private host with the login at the frontend authority (`docs/runbooks/keycloak.md`).

**There is NO administrator after install.** `install-rN` deletes `sp-install` as part of its run, so from the Job's
completion onward no administrator exists until the offline `bootstrap-admin` recovery below has been run. That
recovery is the ONLY administration path in phase 2; the console is phase 3.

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
4. `tmp-admin` is the account the phase 3 console will use: there is no console in phase 2, and the master realm
   is reachable only from the install Job and the app pod. At the phase 3 console create the permanent
   MFA-protected operator, sign in as it, and delete `tmp-admin`. Not yet proven live.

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

**Not wired in the phase 2 PR, and a GATE BEFORE PHASE 4 (public):** the estate has no Loki ruler and Alloy's pipeline
has no `stage.metrics`; either is a cluster-wide change (Alloy is a DaemonSet), so the stalled-provisioning alert is a
separate PR that must merge before `publish: true`. Until then, check by hand after any Keycloak or Google incident
and before any sign-in test:

```sh
kubectl -n specpulse-hosted logs deploy/specpulse-hosted -c provision --tail=100 | grep "Provisioning deferred"
```

and read the enrollment stages from inside the pod (the registry is SQLite on `/control`; read-only, never edit):

```sh
kubectl -n specpulse-hosted exec deploy/specpulse-hosted -c provision -- python -c \
  "import sqlite3;print(sqlite3.connect('file:/control/identity.db?mode=ro',uri=True).execute('select stage,count(*) from members group by stage').fetchall())"
```

Healthy is every row `ready` or `disabled` (both are valid stages: `disabled` is a deliberately disabled membership).
`reserved` or `linked` that stays past a few minutes means the worker is stuck.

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
