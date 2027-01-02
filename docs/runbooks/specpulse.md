# Runbook: specpulse on ailab

specpulse (`cchifor/specpulse`) is a single-replica web app with one SQLite database. It runs at
**https://specpulse.chifor.me**, which is **private**: the admin tier of the LAN (people's devices and the owner's VM)
only, never the tunnel. It uses the app's own login.

Owner decisions (2026-11-26, operator session):
- GitOps on ailab;
- private exposure with the app's own login, no Authelia;
- a new Router key on `claude-sub-opus` only;
- start empty;
- deploy only from specpulse `main`.

## Where things are

**The data is in PostgreSQL since the cutover** (`docs/runbooks/specpulse-postgresql-cutover.md`). The sections on older
releases below keep their commands with `/data/specpulse.db` as a record: that file is not there any more, and a command
that makes a missing file would make an empty one. For the site's database a command in the site's container takes

    --db 'postgresql://specpulse-pg-rw.specpulse.svc:5432/specpulse?user=specpulse_app' \
    --db-password-file /run/specpulse-db/application/password

| What | Where |
|---|---|
| Manifests | `kubernetes/apps/apps/specpulse/`. `manifests.yaml` is a **verbatim copy** of the specpulse repo's `deploy/manifests/postgresql/manifests.yaml` (the chart rendered; no Secret, no infrastructure names). Every cluster value is set by `kustomization.yaml`: the image digest (from `kubernetes/components/specpulse-image/`, shared with the Jobs of the move to PostgreSQL), the PVC `storageClassName: qnap-iscsi`, and the seats file. |
| Secret | `specpulse-secrets.sops.yaml` (SOPS/age): `secret-key` (Fernet; it must stay the same for the life of the database), `session-secret`, `router-key`, and optionally `github-token`. |
| Router key | `key_f01d078c1542`, route `claude-sub-opus` only, 90 days. It is separate from the controller's key `specpulse`. |
| Image | `registry.chifor.me/specpulse/specpulse`, pushed by specpulse's `publish.yml` as `sha-<40 hex>` with the scoped push user `specpulse-ci` (`specpulse/**`; docs/runbooks/registry-cache.md). |
| Edge | The `specpulse` entry in `kubernetes/edge/hostnames.yaml` (`exposure: private`, `auth: native`). The Caddy route admits the admin tier only. During Recreate or chart maintenance, admitted clients get the temporary HTML or JSON 503. The hosted maintenance switch has no effect here. |
| Data | PVC `specpulse-data`, 50Gi, `qnap-iscsi` (RWO, Retain). It holds the database, clones and `/data/backups`. Velero file-system backup runs daily; the pod's pre-backup hook writes an app-consistent copy first. |

## The data volume grows to 50Gi (2026-12-26)

The claim `specpulse-data` grows from 35Gi to 50Gi before the move to PostgreSQL, which needs twice the database
with its `-wal` free (8.28 GB for 4.14 GB). The volume held 19.6 GiB, with a 7-day peak of 29.9 GiB (87%) from
the copies in `/data/backups`. A claim never shrinks. Trident grows the volume online.

### After the merge

Read these; nothing is done by hand, and no pod is restarted for it.

- The PVC's `status.capacity` shows 50Gi (`kubectl -n specpulse get pvc specpulse-data -o yaml`).
- `kubelet_volume_stats_capacity_bytes{namespace="specpulse",persistentvolumeclaim="specpulse-data"}` agrees.
- A `FileSystemResizePending` condition is no failure at first: the filesystem normally grows online within
  minutes, with the pod running, as it did on 2026-12-20. One that is still there after that is not waited out
  until a roll: read the logs of the `trident-node` pod on the node that has the volume.

## Update to a new specpulse release

Before replacing the pod, check `kubectl -n specpulse get pvc specpulse-data` and
`kubectl -n specpulse exec deploy/specpulse -c specpulse -- df -h /data`. After an expansion, wait
for the bound capacity and filesystem to grow. Allow space for a full checked copy before pruning
and another after rotation for rollback. When reverting an image pin, keep the 50Gi request.
Kubernetes cannot shrink this volume.

Check capacity again when the database reaches 5.3 GiB (an estimate: the 3.75 GiB set for 35Gi, in the same
proportion) or other usage increases. Since
2026-12-24 the backups keep three rotating copies, not five (owner decision; the retention patch in
`kustomization.yaml` sets `SPECPULSE_BACKUP_KEEP=3` for the init container, the server container
and the Velero hook). Velero's daily pre-backup hook (about 02:13Z) also makes a rotating copy, so
expect three copies at any time. At 50Gi, roughly 43 GiB is available for the database, three retained
copies, the separately saved copies and one copy in progress. That is an estimate in the proportion of the
roughly 30 GiB that 35Gi gave with the observed overhead; it is not measured at 50Gi. Use actual
free bytes and file sizes for the decision. Verify that the next copy fits before pruning and that
free bytes plus any space reclaimed by that rotation exceed twice the database size for a
subsequent rollback. Count the oldest rotating copy only when three copies are already retained.
If either check fails, defer replacement and arrange an owner-approved capacity increase.
Keep backup retention and any separately saved copies intact.

1. specpulse merges to `main`. Run `publish.yml` (workflow_dispatch on `main`) and note the run and the commit.
2. Resolve the digest from the registry, not from logs (accept every manifest type, so the digest is the one kubelet pulls):
   `curl -sI -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json' https://registry.chifor.me/v2/specpulse/specpulse/manifests/sha-<commit> | grep -i docker-content-digest`.
3. Copy `deploy/manifests/postgresql/manifests.yaml` from that commit over `kubernetes/apps/apps/specpulse/manifests.yaml`. Set
   `images[0].digest` in `kubernetes/components/specpulse-image/kustomization.yaml` and write its provenance in the
   site's `kustomization.yaml`. `kubernetes/apps/specpulse-move` lists no Job since the pin of application #263, and a
   test keeps it so: a pin runs none. If one is listed again, read "A pin during the move" in
   `docs/runbooks/specpulse-postgresql-cutover.md` first. Check that the specpulse README lists no new placeholder.
4. `kubectl kustomize` the directory with a dummy Secret: no `PLACEHOLDER` may remain.
5. Open the PR. Flux rolls it as a Recreate. The `migrate` init container applies the migrations, and only then does
   the server start. **On PostgreSQL no copy is made before `migrate`**: the `backup` init container went with the
   SQLite file, and the newest copy is the nightly dump, up to a day old. So a pin whose release carries a schema
   migration is merged only after a dump that ended with `DUMP_OK` after the last work that matters, and that was
   checked: "Run a dump by hand, before a release that carries a migration", below.

### Deploy the line of each request in the log (application #298)

The image (specpulse main `bc1d82e1`, digest prefix `6371f2e3`, publish run 227215) is the release of the section
below (main `6c503e1b`, digest prefix `c5465f0e`) plus one change, and the pin replaces that digest.

- **The web process writes one line to its log for each request, when the answer is finished** (#298):

  ```text
  INFO:     request method=GET route=/sets/{key} status=200 total_ms=812.4 db_ms=640.2 statements=311 cache=miss cache_emptied_by=table:users
  ```

  The word `request`, then eight `key=value` pairs in this order, one space between them and none inside one:
  `method`; `route`, the template of the route that answered, or `unmatched`; `status`, or `-` when no answer was
  begun; `total_ms`, the whole request; `db_ms`, the part of it spent waiting for the database; `statements`, how
  many were sent for it; `cache`, what the cache of read models did (`hit`, `miss`, or `none` for a request that
  asked it for nothing); and `cache_emptied_by`, what had emptied that cache when this request found it empty
  (`table:<name>`, `other_process`, `connection_lost`), else `-`.
- **What the line never holds:** the path, the query, a header, a user, a session, a statement or a value. The route
  is the template (`/sets/{key}`), not the address that was asked. The line passes the redaction of the log like
  every other line. The server's own access line, which was there before and has the path, is as it was.
- **`/healthz`, `/livez`, `/theme.css` and the files under `/static` and `/ui/assets` have a line only when they
  took half a second or more**, so the probes do not fill the log.
- **It is written at INFO, to the logger of the server's own lines.** `serve` shows that level unless it is told
  otherwise, and the `args` of the web container in `manifests.yaml` tell it nothing about the log, so this site
  writes the line. A process whose log shows no INFO writes none and measures nothing.
- **What it costs:** for a request, two clock reads and a few counters; for a statement, two clock reads and two
  additions. Nothing is stored, and no statement is sent for it.

**What the lines are for:** they say, for each route, how often it is asked, how long it takes, how much of that
is the database, and how often the cache of read models served it or was found emptied. That is the ground for
deciding which pages' read models are worth a cache version of their own.

No migration and no change of the schema. No new dependency, setting, environment variable or Secret key: nothing
switches the line on or off but the level of the log. The chart's manifests are the same file, so `manifests.yaml`
is unchanged: only the digest and its provenance change.

**No Job and no copy before the start.** `kubernetes/apps/specpulse-move` lists no Job, so the pin runs none. A
release without a migration does not wait for a dump.

The merge restarts the site (Recreate): it answers 503 until the new pod is Ready. It is not merged while an analysis
is running.

**After the merge**, every command reads only. The fifth is run on a machine that the site answers (the admin tier of
the LAN):

```sh
kubectl --context admin@ai -n specpulse get deploy specpulse -o jsonpath='{range .spec.template.spec.containers[*]}{.name} {.image}{"\n"}{end}'
kubectl --context admin@ai -n specpulse rollout status deploy/specpulse --timeout=600s
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{range .items[*].spec.initContainers[*]}{.name} {.image}{"\n"}{end}{range .items[*].spec.containers[*]}{.name} {.image}{"\n"}{end}'
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{range .items[*].status.initContainerStatuses[*]}{.name} {.restartCount}{"\n"}{end}{range .items[*].status.containerStatuses[*]}{.name} {.restartCount}{"\n"}{end}'
curl -sS -o /dev/null -H 'Accept-Encoding: gzip' -w 'status %{http_code}\nContent-Encoding: %header{content-encoding}\nVary: %header{vary}\n' https://specpulse.chifor.me/login
logs=$(kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse) && printf '%s\n' "$logs" | awk '/UnsupportedSQL/ {u++} /NotAvailable/ {n++} /" 500 / {f++} /carries no projection/ {p++} END {print "UnsupportedSQL", u+0, "NotAvailable", n+0, "status 500", f+0, "no projection", p+0}'
logs=$(kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse) && printf '%s\n' "$logs" | awk '/Application startup complete/ {s++} / request method=/ {r++} END {print "startup lines", s+0, "request lines", r+0}'
kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse --since=1h | awk '/ request method=/ {split("", f); for (i = 1; i <= NF; i++) {k = index($i, "="); if (k) f[substr($i, 1, k - 1)] = substr($i, k + 1)} r = f["method"] " " f["route"]; n[r]++; t[r] += f["total_ms"]; d[r] += f["db_ms"]; q[r] += f["statements"]; if (f["total_ms"] + 0 > m[r] + 0) m[r] = f["total_ms"]; if (f["cache"] == "hit") h[r]++; if (f["cache"] == "miss") c[r]++; if (f["cache_emptied_by"] != "-") e[r]++} END {for (r in n) printf "%6d %9.1f %9.1f %9.1f %6.0f %5d %5d %7d  %s\n", n[r], m[r], t[r] / n[r], d[r] / n[r], q[r] / n[r], h[r], c[r], e[r], r}' | sort -k2,2nr
```

Each step reads the command of the same number. None needs a signed-in session.

1. It prints `specpulse` with the digest `6371f2e3...`. While it still prints `c5465f0e...`, Flux has not applied the
   merge yet: that is no failed roll and no reason to go back. Wait, and begin again with this command; until it
   prints the new digest, `rollout status` would answer for the old pod, at once.
2. It ends with `deployment "specpulse" successfully rolled out`. Any other ending is read as step 2 of the section
   "Deploy the first document that carries the page's data" (below) says, and nothing after it is a result until the
   pod is Ready.
3. It prints four lines, `prepare`, `migrate`, `github-token` and `specpulse`, each with
   `registry.chifor.me/specpulse/specpulse@sha256:6371f2e33f3a502d1d277e913a6fb80f9585a6057656f9a818a1eed44ea883c1`.
4. It prints the same four names, each with `0`. A count above 0 is read as step 3 of the same section says.
5. It prints `status 200`, `Content-Encoding: gzip` and the `Vary` of step 5 of the section below, and is read as
   that step says: this build compresses as the one before it does. Here it has a second use: it is a request for a
   page, so it leaves one line with `route=/login` for step 7. A status 403 is the edge's answer, which never
   reached the application and leaves no line.
6. It prints `UnsupportedSQL 0 NotAvailable 0 status 500 0 no projection 0`. The log covers what was asked of this
   start and no more. When the log cannot be read the command prints kubectl's error and no counts: that is no
   result.
7. **The check of this release**, some minutes after the roll and after step 5 printed `status 200`. It prints
   `startup lines 1 request lines N`, with N at least 1. The startup line is one that the server writes to the same
   logger at the same level, so it says whether the log shows INFO at all. What it can print:
   - `startup lines 1` and N of 1 or more: the line is written. The check is passed;
   - `startup lines 1 request lines 0`: the log shows INFO and no request left a line. Either no page was asked
     since the start (the probes leave none: run step 5 first, from a machine that gets `status 200`), or the pod
     does not run this build (step 3). With step 3 as expected and a `status 200` in step 5 it is a failed check:
     the site works as before, nothing is counted, and the owner of the application is told. That alone is no reason
     to go back;
   - `startup lines 0 request lines 0`: the log shows no INFO, and then the application measures nothing, by
     design. The site works. The owner of the application is told, because this site is expected to show it;
   - `startup lines 0` and N of 1 or more: the log is long enough that the node no longer keeps its beginning. The
     lines are written;
   - kubectl's error and no counts: the log cannot be read. That is no result.
8. **The count, after an hour**, and again whenever the figures are wanted. It reads the last hour; without
   `--since=1h` it reads all that the node keeps of this start. One row for each method and route, the slowest
   first. The columns: the number of requests; the longest, the mean and the mean database time, in milliseconds;
   the mean number of statements; how many were served from the cache (`hit`), how many computed a read model
   (`miss`), and how many found the cache emptied; then the method and the route. For example:

   ```text
        6      81.0      23.9       3.9     46     3     2       1  GET /
        7      49.3      12.7       2.8     11     0     0       0  GET /login
        1       1.1       1.1       0.0      1     0     0       0  GET unmatched
   ```

   No row at all: no request line in that hour (step 7 says whether there is any), or kubectl's error above it.
   The rows are figures to decide by, not a check: no value in them is a failure. A route with many requests, a
   long database time and many `miss` is one whose read model is asked for often and kept seldom. A single line's
   `cache_emptied_by` is a hint, since the process guesses the cause; over an hour the counts are close:

   ```sh
   kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse --since=1h | grep -o 'cache_emptied_by=[^ ]*' | sort | uniq -c
   ```

**Going back is the revert of this pin's pull request** (`git revert` of its commit on main, as a pull request):
that puts `sha256:c5465f0ed9d613c19440b62b0ad2075f1a0496854b5069ba0eda83fc632b917f` back in
`kubernetes/components/specpulse-image/kustomization.yaml` and takes this release's lines out of the comment in
`kubernetes/apps/apps/specpulse/kustomization.yaml`, so that the digest and what the comment says of it stay in
step. A re-pin by hand changes both files the same way. With no Job listed it runs nothing but the site's own
Recreate. Both builds have the same schema and store the same rows, so the previous build reads everything this one
wrote, and open pages keep working. The previous build writes no request line: the count ends with it, and nothing
else changes.

### Deploy the compressed answers and the kept view of Validation (application #303 and #300)

The image (specpulse main `6c503e1b`, digest prefix `c5465f0e`, publish run 226785) is the release of the section
below (main `a08c8596`, digest prefix `509ecd82`) plus two changes, and the pin replaces that digest.

- **The application compresses its own answers** (#303). The edge in front does not compress, so until now every
  answer went out whole. What is compressed now:
  - an answer to a `GET` that is sent whole, has 1,024 bytes or more and is HTML, JSON, CSV, CSS, JavaScript or SVG
    goes out with gzip when the request's `Accept-Encoding` takes it;
  - the UI's own files under `/ui/assets/` go out as the brotli or gzip file that the image build wrote beside them,
    and the CSS and JavaScript files under `/static/`, from the same size on, as gzip, made once and kept in memory.
- **What stays as it is:** every answer to another method (`HEAD` and `POST` among them), event streams and whatever
  else is sent in parts, byte ranges, plain text, fonts and archives, the metrics endpoint `/mcp`, and the pages at
  and under `/settings/mcp`. HTML, JSON and CSV also stay plain for a request that the browser marks
  `Sec-Fetch-Site: cross-site`, so a page that is opened by a link on another site loads uncompressed that once.
- **`Vary` names `Accept-Encoding`** on every answer of these kinds, also on one that went out plain because it is small
  or the client takes no gzip, and `Sec-Fetch-Site` too on HTML, JSON and CSV. A path that is left out has neither.
- **The CSRF token in a page is masked afresh in every answer**, so that the length of a compressed page does not
  give it away. The session's token is the same one, and its plain form is still accepted: a page that was open
  during this roll keeps working. The way back is different (below).
- **Validation builds its view once for a version of the data** (#300). What the page reads of a run is kept in the
  memory of the process until the data changes. Redaction, filter and search still run for each request. Nothing on
  the page changes but the time it takes.

No migration and no change of the schema. No new dependency, setting, environment variable or Secret key: nothing
switches the compression on or off. The chart's manifests are the same file, so `manifests.yaml` is unchanged: only
the digest and its provenance change.

**No Job and no copy before the start.** `kubernetes/apps/specpulse-move` lists no Job, so the pin runs none. A
release without a migration does not wait for a dump.

The merge restarts the site (Recreate): it answers 503 until the new pod is Ready. It is not merged while an analysis
is running.

**After the merge**, every command reads only. The fifth is run on a machine that the site answers (the admin tier of
the LAN):

```sh
kubectl --context admin@ai -n specpulse get deploy specpulse -o jsonpath='{range .spec.template.spec.containers[*]}{.name} {.image}{"\n"}{end}'
kubectl --context admin@ai -n specpulse rollout status deploy/specpulse --timeout=600s
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{range .items[*].spec.initContainers[*]}{.name} {.image}{"\n"}{end}{range .items[*].spec.containers[*]}{.name} {.image}{"\n"}{end}'
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{range .items[*].status.initContainerStatuses[*]}{.name} {.restartCount}{"\n"}{end}{range .items[*].status.containerStatuses[*]}{.name} {.restartCount}{"\n"}{end}'
curl -sS -o /dev/null -H 'Accept-Encoding: gzip' -w 'status %{http_code}\nContent-Encoding: %header{content-encoding}\nVary: %header{vary}\n' https://specpulse.chifor.me/login
logs=$(kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse) && printf '%s\n' "$logs" | awk '/UnsupportedSQL/ {u++} /NotAvailable/ {n++} /" 500 / {f++} /carries no projection/ {p++} END {print "UnsupportedSQL", u+0, "NotAvailable", n+0, "status 500", f+0, "no projection", p+0}'
```

Steps 1 to 5 each read the command of the same number, and step 6 reads the sixth. None needs a signed-in session.

1. It prints `specpulse` with the digest `c5465f0e...`. While it still prints `509ecd82...`, Flux has not applied the
   merge yet: that is no failed roll and no reason to go back. Wait, and begin again with this command; until it
   prints the new digest, `rollout status` would answer for the old pod, at once.
2. It ends with `deployment "specpulse" successfully rolled out`. Any other ending is read as step 2 of the section
   "Deploy the first document that carries the page's data" (below) says, and nothing after it is a result until the
   pod is Ready.
3. It prints four lines, `prepare`, `migrate`, `github-token` and `specpulse`, each with
   `registry.chifor.me/specpulse/specpulse@sha256:c5465f0ed9d613c19440b62b0ad2075f1a0496854b5069ba0eda83fc632b917f`.
4. It prints the same four names, each with `0`. A count above 0 is read as step 3 of the same section says.
5. **The check of this release.** It prints

   ```text
   status 200
   Content-Encoding: gzip
   Vary: Cookie, Accept-Encoding, Sec-Fetch-Site, X-SpecPulse-Navigate, X-SpecPulse-Change-Details
   ```

   The edge has no compression of its own, so the gzip is the application's. The build before this one answers the
   same request with an empty `Content-Encoding:` and a `Vary:` without `Accept-Encoding` and `Sec-Fetch-Site`. What
   else it can print:
   - a status other than 200: the sign-in page did not answer (403 is the edge's answer to a machine outside the
     admin tier, 503 that of a site that is not up), and the two other lines say nothing about this release;
   - status 200 and an empty `Content-Encoding:`, with step 3 as expected: a failed check. The site works, its
     answers are larger than they need be, and the owner of the application is told. That alone is no reason to go
     back;
   - the words `%header{...}` themselves: that curl is older than 7.84. It is no result; take a newer one.

   The command is not shortened to `curl -I`: that sends a `HEAD`, which is never compressed, and looks like the
   failed check.
6. It prints `UnsupportedSQL 0 NotAvailable 0 status 500 0 no projection 0`. The log covers what was asked of this
   start and no more: before a person has signed in and opened pages, the zeros speak for the start and the sign-in
   page alone. When the log cannot be read the command prints kubectl's error and no counts: that is no result.

**The signed-in check of the release before this one is still open**: steps 4 and 5 of the section "Deploy the first
document that carries the page's data" (below), which need a person with an account. This release neither waits for it
nor answers it. This build has that change too, so the check can be made on it as it is written there; what it finds
is about that release. The person who makes it then runs the sixth command once more.

**Going back is the revert of this pin's pull request** (`git revert` of its commit on main, as a pull request):
that puts `sha256:509ecd8250305dd50303dc244668d0ad351e4799d86ce570f4a9687820bffd2d` back in
`kubernetes/components/specpulse-image/kustomization.yaml` and takes this release's lines out of the comment in
`kubernetes/apps/apps/specpulse/kustomization.yaml`, so that the digest and what the comment says of it stay in
step. A re-pin by hand changes both files the same way. With no Job listed it runs nothing but the site's own
Recreate. Both builds have the same schema and store the same rows, so the previous build reads everything this one
wrote. **Open pages have to be reloaded after it:** the previous build does not know the masked token and refuses the
next form or action of a page that this build sent with 403. Sessions stay, and a reload mends it. Answers then go
out uncompressed again.

### Deploy the first document that carries the page's data (application #299, with #296)

The image (specpulse main `a08c8596`, digest prefix `509ecd82`, publish run 225370) is the release of the section
below (main `bb7d0e9c`, digest prefix `81900531`) plus two changes, and the pin replaces that digest.

- **The first document of a page carries what the UI asks for next** (#299). A first load took three requests: the
  document, then `/api/v1/bootstrap`, then the page's read under `/api/v1/pages/`. The document now ends with two
  inert `<template>` blocks that hold both answers, `sp-bootstrap` and `sp-projection`, so one request brings them.
  They are made for the same request, through the same permission and redaction checks as the two reads.
- **Where the blocks are left out, the UI sends the two reads as before.** That is so for an address with a query
  field that is not listed for its page, for one that the redaction would change, and for a client that sends
  `X-SpecPulse-First: plain`. A document whose page data cannot be built carries the bootstrap alone, and the log
  has a line `The first document of <page> carries no projection: <error>`. A page that is not listed, like
  **Plugins**, carries the bootstrap alone too. A classic document (`?legacy=1`) has no blocks and needs none. A
  click inside the application is no first load, and works as it did.
- **#296 changes tests alone.**

No migration and no change of the schema. No new dependency, setting, environment variable or Secret key. The
chart's manifests are the same file, so `manifests.yaml` is unchanged: only the digest and its provenance change.

**No Job and no copy before the start.** `kubernetes/apps/specpulse-move` lists no Job, so the pin runs none. A
release without a migration does not wait for a dump.

The merge restarts the site (Recreate): it answers 503 until the new pod is Ready. It is not merged while an analysis
is running.

**After the merge**, every command reads only:

```sh
kubectl --context admin@ai -n specpulse get deploy specpulse -o jsonpath='{range .spec.template.spec.containers[*]}{.name} {.image}{"\n"}{end}'
kubectl --context admin@ai -n specpulse rollout status deploy/specpulse --timeout=600s
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{range .items[*].spec.initContainers[*]}{.name} {.image}{"\n"}{end}{range .items[*].spec.containers[*]}{.name} {.image}{"\n"}{end}'
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{range .items[*].status.initContainerStatuses[*]}{.name} {.restartCount}{"\n"}{end}{range .items[*].status.containerStatuses[*]}{.name} {.restartCount}{"\n"}{end}'
logs=$(kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse) && printf '%s\n' "$logs" | awk '/UnsupportedSQL/ {u++} /NotAvailable/ {n++} /" 500 / {f++} /carries no projection/ {p++} END {print "UnsupportedSQL", u+0, "NotAvailable", n+0, "status 500", f+0, "no projection", p+0}'
```

1. The first says whether Flux has applied the merge: it prints `specpulse` with the digest `509ecd82...`. While it
   still prints `81900531...`, the merge is not applied yet: that is no failed roll and no reason to go back. Wait,
   and begin again with this command; until it prints the new digest, `rollout status` would answer for the old
   pod, at once.
2. `rollout status` follows the new ReplicaSet and waits through the gap in which a Recreate has no pod. It ends
   with `deployment "specpulse" successfully rolled out`. When it ends with anything else, it is one of two lines,
   and `kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse`
   says which case the pod is in:

   - `error: timed out waiting for the condition`: the command's own 600 seconds ran out. A pod in `Init:0/3`,
     `Init:1/3`, `Init:2/3`, `PodInitializing` or `ContainerCreating` with 0 restarts is still starting: the same
     `rollout status` is run once more.
   - `error: deployment "specpulse" exceeded its progress deadline`: the Deployment's own deadline (600 seconds, the
     default, which the chart does not change) passed without a Ready pod, and the Deployment keeps that condition.
     `rollout status` now answers with this line at once, so it is not run again as a wait. The pod is watched in
     its place, for at most 10 minutes more and only while it is still starting with 0 restarts:
     `kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -w`,
     and `kubectl --context admin@ai -n specpulse get deploy specpulse -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}{"\n"}{end}'`
     prints `Available=True` and `Progressing=True NewReplicaSetAvailable` once the pod is Ready, which is the
     success that `rollout status` would have reported.

   In either case a pod in `Init:Error`, `Init:CrashLoopBackOff`, `Error`, `CrashLoopBackOff` or
   `ImagePullBackOff`, or one that is still starting after the second wait, did not come up, and nothing below is a
   result. Read why, each as a command of its own (the events are at the end of `describe`), then go back (below):

   ```sh
   kubectl --context admin@ai -n specpulse describe pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse
   kubectl --context admin@ai -n specpulse logs deploy/specpulse -c migrate
   kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse
   kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse --previous
   ```

3. The third prints four lines, `prepare`, `migrate`, `github-token` and `specpulse` (the three init containers,
   then the site's own), each with
   `registry.chifor.me/specpulse/specpulse@sha256:509ecd8250305dd50303dc244668d0ad351e4799d86ce570f4a9687820bffd2d`.
   The fourth prints the same four names, each with `0`: nothing has restarted, so the log is whole since the start.
   Above `0` for `specpulse`, the start that failed is read first, as it is, with
   `kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse --previous`.
   Above `0` for an init container (`prepare`, `migrate` or `github-token`), that container failed and was started
   again before the pod came up. With the pod Ready the roll stands, but the count is not passed over: the log of
   the try that failed is read with `--previous` on that container
   (`kubectl --context admin@ai -n specpulse logs deploy/specpulse -c migrate --previous`), and the log of
   the try that passed without it. For `migrate` the try that passed has the line `database is up to date`;
   a `migrate` that failed on this release, which has no migration, is reported to the owner of the application
   before the site is called good.
4. Signed in, a person opens the dashboard, **Iterations**, one feature set with its **History** and **Code** tabs,
   **Validation**, **Runs** and **Settings**, so that the log holds requests of this start.
5. The check of this release needs a signed-in session, from a network that the site answers, so that person makes it
   in the browser and no command stands in for it. With the network list of the browser's developer tools open,
   `https://specpulse.chifor.me/runs` is entered in the address bar (a click on **Runs** is no first load). The list
   has the document `runs`, and neither `/api/v1/bootstrap` nor `/api/v1/pages/runs`. The response of that document
   contains `id="sp-bootstrap"` and `id="sp-projection"`; the page's live elements do not, because the UI removes the
   blocks once it has read them. Anything else is a failed check of the release, whichever part is missing:
   - both requests are there and the document has neither block: the UI fell back to the way it worked before;
   - `/api/v1/pages/runs` alone is there and the document has `sp-bootstrap` without `sp-projection`: the page's
     data could not be built for the document. The log then has the line
     `The first document of runs carries no projection: <error>`, and that error is what is reported.

   In both cases the page shows its runs and the site is good: the release does not do what it is for, and the
   owner of the application is told, with the line of the log where there is one. That alone is no reason to go
   back.
6. Only then the fifth command: it prints `UnsupportedSQL 0 NotAvailable 0 status 500 0 no projection 0`. A count
   of `no projection` above 0 means that a page opened in step 4 or 5 was sent without its data and the UI asked
   for it as before: it is reported to the owner of the application like the fallback of step 5, with the lines
   (`printf '%s\n' "$logs" | grep 'carries no projection'`), and is no reason to go back. When the log cannot be
   read it prints kubectl's error and no counts: that is no result. Asked once more, an error that stays means the
   pod is read as in step 2, not asked again.

**Going back is the revert of this pin's pull request** (`git revert` of its commit on main, as a pull request):
that puts `sha256:81900531e1cd7015aa6fad87e55895d69e262be72ab26ad166e6e0567686b78b` back in
`kubernetes/components/specpulse-image/kustomization.yaml` and takes this release's lines out of the comment in
`kubernetes/apps/apps/specpulse/kustomization.yaml`, so that the digest and what the comment says of it stay in
step. A re-pin by hand changes both files the same way. With no Job listed it runs nothing but the site's own
Recreate. Both builds have the same schema and store the same rows, so the previous build reads everything this one
wrote. Under the previous build a first load takes its three requests again.

### Deploy `history clear` and the validation list's window on PostgreSQL (application #294 and #295, with #293)

The image (specpulse main `bb7d0e9c`, digest prefix `81900531`, publish run 222605) is the release of the section
below (main `7982e610`, digest prefix `679ecf76`) plus three changes, and the pin replaces that digest.

- **`specpulse history clear` runs on PostgreSQL** (#294). It ended with an error there. It detaches and deletes
  the rows of the cleared runs inside the write gate, as on SQLite; `--vacuum` does nothing on PostgreSQL and says
  so. Nobody runs it as part of this roll: it is a command of the owner's, and it deletes history.
- **The list of the validation page answers for a window with a negative size** (#295). SQLite reads a negative
  `LIMIT` as "no limit" and PostgreSQL refuses one, so the list failed there for such a window. It now sends the
  same ordered statement without a limit and takes the window from its rows; a size of 0 or more sends what it
  sent before.
- **#293 changes records and comments alone**: the decision record says that PostgreSQL is the supported backend
  and that SQLite is being retired in stages. PostgreSQL still opens with the preview flag, which the site sets.

No migration and no change of the schema. No new dependency, setting, environment variable or Secret key. The
chart's manifests are the same file, so `manifests.yaml` is unchanged: only the digest and its provenance change.

**No Job and no copy before the start.** `kubernetes/apps/specpulse-move` lists no Job, so the pin runs none. A
release without a migration does not wait for a dump.

The merge restarts the site (Recreate): it answers 503 until the new pod is Ready. It is not merged while an analysis
is running.

**After the merge**, every command reads only:

```sh
kubectl --context admin@ai -n specpulse get deploy specpulse -o jsonpath='{range .spec.template.spec.containers[*]}{.name} {.image}{"\n"}{end}'
kubectl --context admin@ai -n specpulse rollout status deploy/specpulse --timeout=600s
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{range .items[*].spec.initContainers[*]}{.name} {.image}{"\n"}{end}{range .items[*].spec.containers[*]}{.name} {.image}{"\n"}{end}'
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{range .items[*].status.initContainerStatuses[*]}{.name} {.restartCount}{"\n"}{end}{range .items[*].status.containerStatuses[*]}{.name} {.restartCount}{"\n"}{end}'
logs=$(kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse) && printf '%s\n' "$logs" | awk '/UnsupportedSQL/ {u++} /NotAvailable/ {n++} /" 500 / {f++} END {print "UnsupportedSQL", u+0, "NotAvailable", n+0, "status 500", f+0}'
```

1. The first says whether Flux has applied the merge: it prints `specpulse` with the digest `81900531...`. While it
   still prints `679ecf76...`, the merge is not applied yet: that is no failed roll and no reason to go back. Wait,
   and begin again with this command; until it prints the new digest, `rollout status` would answer for the old
   pod, at once.
2. `rollout status` follows the new ReplicaSet and waits through the gap in which a Recreate has no pod. It ends
   with `deployment "specpulse" successfully rolled out`. When it ends with anything else, it is one of two lines,
   and `kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse`
   says which case the pod is in:

   - `error: timed out waiting for the condition`: the command's own 600 seconds ran out. A pod in `Init:0/3`,
     `Init:1/3`, `Init:2/3`, `PodInitializing` or `ContainerCreating` with 0 restarts is still starting: the same
     `rollout status` is run once more.
   - `error: deployment "specpulse" exceeded its progress deadline`: the Deployment's own deadline (600 seconds, the
     default, which the chart does not change) passed without a Ready pod, and the Deployment keeps that condition.
     `rollout status` now answers with this line at once, so it is not run again as a wait. The pod is watched in
     its place, for at most 10 minutes more and only while it is still starting with 0 restarts:
     `kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -w`,
     and `kubectl --context admin@ai -n specpulse get deploy specpulse -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}{"\n"}{end}'`
     prints `Available=True` and `Progressing=True NewReplicaSetAvailable` once the pod is Ready, which is the
     success that `rollout status` would have reported.

   In either case a pod in `Init:Error`, `Init:CrashLoopBackOff`, `Error`, `CrashLoopBackOff` or
   `ImagePullBackOff`, or one that is still starting after the second wait, did not come up, and nothing below is a
   result. Read why, each as a command of its own (the events are at the end of `describe`), then go back (below):

   ```sh
   kubectl --context admin@ai -n specpulse describe pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse
   kubectl --context admin@ai -n specpulse logs deploy/specpulse -c migrate
   kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse
   kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse --previous
   ```

3. The third prints four lines, `prepare`, `migrate`, `github-token` and `specpulse` (the three init containers,
   then the site's own), each with
   `registry.chifor.me/specpulse/specpulse@sha256:81900531e1cd7015aa6fad87e55895d69e262be72ab26ad166e6e0567686b78b`.
   The fourth prints the same four names, each with `0`: nothing has restarted, so the log is whole since the start.
   Above `0` for `specpulse`, the start that failed is read first, as it is, with
   `kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse --previous`.
   Above `0` for an init container (`prepare`, `migrate` or `github-token`), that container failed and was started
   again before the pod came up. With the pod Ready the roll stands, but the count is not passed over: the log of
   the try that failed is read with `--previous` on that container
   (`kubectl --context admin@ai -n specpulse logs deploy/specpulse -c migrate --previous`), and the log of
   the try that passed without it. For `migrate` the try that passed has the line `database is up to date`;
   a `migrate` that failed on this release, which has no migration, is reported to the owner of the application
   before the site is called good.
4. Signed in, a person opens the dashboard, **Iterations**, one feature set with its **History** and **Code** tabs,
   **Runs**, **Settings**, and the list of validations of one feature set, so that the log holds requests of this
   start.
5. Only then the fifth command: it prints `UnsupportedSQL 0 NotAvailable 0 status 500 0`. When the log cannot be
   read it prints kubectl's error and no counts: that is no result. Asked once more, an error that stays means the
   pod is read as in step 2, not asked again.

**Going back is the revert of this pin's pull request** (`git revert` of its commit on main, as a pull request):
that puts `sha256:679ecf765c9cbd48750177225745f4009a23ea8ceda19a432e102c5a904530c7` back in
`kubernetes/components/specpulse-image/kustomization.yaml` and takes this release's lines out of the comment in
`kubernetes/apps/apps/specpulse/kustomization.yaml`, so that the digest and what the comment says of it stay in
step. A re-pin by hand changes both files the same way. With no Job listed it runs nothing but the site's own
Recreate. Both builds have the same schema and store the same rows, so the previous build reads everything this one
wrote. Under the previous build `history clear` ends with its error again, and so does the list of the validation
page for a window with a negative size. Rows that a `history clear` under this build deleted stay deleted.

### Deploy the data layer on SQLAlchemy constructs (application #265, #274 to #279)

The image (specpulse main `7982e610`, digest prefix `679ecf76`, publish run 219477) is the release of the section
below (main `7a9565b9`, digest prefix `c44c86b9`) plus the conversion of the data layer, and the pin replaces that
digest.

- **The statements of the data layer are SQLAlchemy 2.1 Core constructs** (#265, #274 to #279), where they were SQL
  texts: one place in the store compiles a construct into the text that a connection sends. Every page and every run
  reads and writes through them, so this roll is checked on the pages and on a run, not on one feature. #271 and #272
  change tests and CI alone.
- **Nothing is prepared on the server, as before.** Every connection of the store is opened with psycopg's
  prepared statements off, and has been since the site moved to PostgreSQL. The constructs now depend on it: a
  construct binds a constant that a text wrote out (`state = 'pending'`), and only a statement that is planned for
  the values it is sent with meets the condition of a partial index with such a value. A prepared statement goes
  over to a generic plan, which does not. The cost is a plan for every statement, so the times of the pages and of a
  run are compared with those before the roll.
- **A process loads SQLAlchemy and every table's model when it starts, and refuses another release of the library**
  than the one the application pins (`sqlalchemy==2.1.10`), with a message that names both numbers. The image of the
  publish workflow is built from the repository's own Dockerfile, which installs that pin. An image built another way
  does not start: `specpulse` ends at its import.

No migration and no change of the schema. One new dependency (above); no new setting, environment variable or Secret
key. The chart's manifests are the same file, so `manifests.yaml` is unchanged: only the digest and its provenance
change.

**No Job and no copy before the start.** `kubernetes/apps/specpulse-move` lists no Job, so the pin runs none. A
release without a migration does not wait for a dump.

The merge restarts the site (Recreate): it answers 503 until the new pod is Ready. It is not merged while an analysis
is running.

**Before the merge**, signed in, a person notes how long the dashboard, **Iterations** and one feature set take to
open (the browser's network panel gives the time of the document), and how long the last run took (**Runs**). Step
4 compares with these.

**After the merge**, every command reads only:

```sh
kubectl --context admin@ai -n specpulse wait --for=condition=Ready pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse --timeout=180s
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{range .items[*].spec.initContainers[*]}{.name} {.image}{"\n"}{end}{range .items[*].spec.containers[*]}{.name} {.image}{"\n"}{end}'
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{range .items[*].status.initContainerStatuses[*]}{.name} {.restartCount}{"\n"}{end}{range .items[*].status.containerStatuses[*]}{.name} {.restartCount}{"\n"}{end}'
logs=$(kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse) && printf '%s\n' "$logs" | awk '/UnsupportedSQL/ {u++} /NotAvailable/ {n++} /" 500 / {f++} END {print "UnsupportedSQL", u+0, "NotAvailable", n+0, "status 500", f+0}'
```

1. The first ends with `condition met`: the pod is Ready, which is the answer of `/healthz`. When it ends with a
   timeout instead, the pod did not come up, and nothing below is a result. Read why, then go back (below):

   ```sh
   kubectl --context admin@ai -n specpulse describe pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse
   kubectl --context admin@ai -n specpulse logs deploy/specpulse -c migrate
   kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse
   kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse --previous
   ```

   The last of them prints the start that failed, once the container has restarted; a refusal of the library's
   release is a message there (or in `migrate`'s log) that names both numbers.
2. The second prints four lines, `prepare`, `migrate`, `github-token` and `specpulse` (the three init containers,
   then the site's own), each with
   `registry.chifor.me/specpulse/specpulse@sha256:679ecf765c9cbd48750177225745f4009a23ea8ceda19a432e102c5a904530c7`.
   The third prints the same four names, each with `0`: nothing has restarted, so the log is whole since the start.
   Above `0` for `specpulse`, the start that failed is read first, as it is, with
   `kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse --previous`.
3. Signed in, a person opens the dashboard, **Iterations**, one feature set with its **History** and **Code** tabs,
   **Runs** and **Settings**, so that the log holds requests of this start, and notes the three times of "Before the
   merge" again. The sign-in itself writes a session.
4. Only then the fourth command: it prints `UnsupportedSQL 0 NotAvailable 0 status 500 0`. When the log cannot be
   read it prints kubectl's error and no counts: that is no result. Asked once more, an error that stays means the
   pod is read as in step 1, not asked again.
5. The three pages open about as fast as before the merge, and the next run of the site ends as the runs before it
   did and takes about as long.

**Going back is a re-pin**: put
`sha256:c44c86b95d16cc17c2dd23ab745b6052567c08503845d077982539df20faa310` back in
`kubernetes/components/specpulse-image/kustomization.yaml`. With no Job listed it runs nothing but the site's own
Recreate. Both builds have the same schema, and the conversion changes how a statement is made, not what it stores,
so the previous build reads everything this one wrote.

### Deploy the hosted secret commands on PostgreSQL (application #266)

The image (specpulse main `7a9565b9`, digest prefix `c44c86b9`, publish run 216968) is the release of the section below
(main `40f3dcca`, digest prefix `b5acfd5b`) plus this one change, and the pin replaces that digest.

- **#266 makes the two secret commands of a hosted deployment (`secret-set`, `secret-check`) work on a workspace whose
  database is on PostgreSQL.** This site is not a hosted deployment: no container of it runs either command, and no
  page, route or read of it changes. The pin keeps this site on the image that specpulse.ai runs, so that the two do
  not drift apart.

No migration and no change of the schema. There is no new setting, dependency, environment variable or Secret key.
The chart's manifests are the same file, so `manifests.yaml` is unchanged: only the digest and its provenance change.

**No Job and no copy before the start.** `kubernetes/apps/specpulse-move` lists no Job, so the pin runs none. A
release without a migration does not wait for a dump.

Hold the pull request with `no-automerge`. The merge restarts the site (Recreate): it answers 503 until the new pod
is Ready.

**After the merge**, all three commands read only:

```sh
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{range .items[*].spec.initContainers[*]}{.name} {.image}{"\n"}{end}{range .items[*].spec.containers[*]}{.name} {.image}{"\n"}{end}'
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{.items[*].status.containerStatuses[?(@.name=="specpulse")].restartCount}{"\n"}'
logs=$(kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse) && printf '%s\n' "$logs" | awk '/UnsupportedSQL/ {u++} /" 500 / {f++} END {print "UnsupportedSQL", u+0, "status 500", f+0}'
```

1. The first prints four lines, `prepare`, `migrate`, `github-token` and `specpulse` (the three init containers,
   then the site's own), each with
   `registry.chifor.me/specpulse/specpulse@sha256:c44c86b95d16cc17c2dd23ab745b6052567c08503845d077982539df20faa310`.
   The second prints `0`: the container has not restarted, so the log is whole since the start. Above `0`, the log
   of the start that failed is read with `--previous` on the third command's `kubectl logs`, before anything else.
2. Signed in, open the dashboard and one feature set. Nothing of #266 can be seen on this site: the pages are opened
   so that the log holds requests of this start.
3. Only then the third command: it prints `UnsupportedSQL 0 status 500 0`. When the log cannot be read it prints
   kubectl's error and no counts: that is no result, so ask again.

**Going back is a re-pin**: put
`sha256:b5acfd5b753a52bb620f3cb8daf24ffbdd1ab0bf2a60280ec4f9a40ba88e8d92` back in
`kubernetes/components/specpulse-image/kustomization.yaml`. With no Job listed it runs nothing but the site's own
Recreate. Both builds have the same schema, and this release stores nothing in a new form, so the previous build
reads everything this one wrote.

### Deploy the page reads in a few statements each (application #264)

The image (specpulse main `40f3dcca`, digest prefix `b5acfd5b`, publish run 216785) is the release of the section below
(main `b35917db`, digest prefix `efeb57c5`) plus this one change, and the pin replaces that digest.

- **#264 changes how three things behind the pages are read, in a few statements each instead of one per row or per
  key.** The commits of a feature set's period (its **Code** tab) take two statements. The cited evidence of the keys
  that moved in a period (read for the figures that compare two runs) is read in batches of a fixed size: what is
  held in memory is bounded, for two distant runs too. A past snapshot of the code index answers many chunk
  questions of that comparison in one statement. These are reads: nothing is repaired.

No migration and no change of the schema. There is no new setting, dependency, environment variable or Secret key.
The chart's manifests are the same file, so `manifests.yaml` is unchanged: only the digest and its provenance change.

**No Job and no copy before the start.** `kubernetes/apps/specpulse-move` lists no Job, so the pin runs none. A
release without a migration does not wait for a dump.

Hold the pull request with `no-automerge`. The merge restarts the site (Recreate): it answers 503 until the new pod
is Ready.

**After the merge**, all three commands read only:

```sh
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{range .items[*].spec.initContainers[*]}{.name} {.image}{"\n"}{end}{range .items[*].spec.containers[*]}{.name} {.image}{"\n"}{end}'
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{.items[*].status.containerStatuses[?(@.name=="specpulse")].restartCount}{"\n"}'
logs=$(kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse) && printf '%s\n' "$logs" | awk '/UnsupportedSQL/ {u++} /" 500 / {f++} END {print "UnsupportedSQL", u+0, "status 500", f+0}'
```

1. The first prints four lines, `prepare`, `migrate`, `github-token` and `specpulse` (the three init containers,
   then the site's own), each with
   `registry.chifor.me/specpulse/specpulse@sha256:b5acfd5b753a52bb620f3cb8daf24ffbdd1ab0bf2a60280ec4f9a40ba88e8d92`.
   The second prints `0`: the container has not restarted, so the log is whole since the start.
2. Signed in, open **Iterations**, which compares two runs, and on a feature set the **History** and **Code** tabs,
   which show a run's metric evidence and the commits of the period. Their requests (`/api/v1/pages/iterations`,
   `/api/v1/pages/feature` with `tab=hist` and with `tab=code`) answer 200.
3. Only then the third command: it prints `UnsupportedSQL 0 status 500 0`. A count before the pages were opened says
   nothing about #264. When the log cannot be read it prints kubectl's error and no counts: that is no result, so
   ask again.

**Going back is a re-pin**: put
`sha256:efeb57c58fa7e421d74947b3f67d3747f585085393892bb0a18c08fe51c53380` back in
`kubernetes/components/specpulse-image/kustomization.yaml`. With no Job listed it runs nothing but the site's own
Recreate. Both builds have the same schema, and this release stores nothing in a new form, so the previous build
reads everything this one wrote.

### Deploy the evidence of several open groups on PostgreSQL (application #263, with #262)

The image (specpulse main `b35917db`, digest prefix `efeb57c5`, publish run 216321) is the release of the move to
PostgreSQL (main `29c645e6`, digest prefix `c77f6d23`) plus these two changes, and the pin replaces that digest.

- **#263 is what a reader sees: the feature page shows the evidence again when two or more groups of a feature set
  are open.** Since the move, the page's request for the evidence of several groups answered 500 (`UnsupportedSQL`,
  "? without a type"), and the page showed no evidence for them. With one group open it worked. The rows of the
  statement's list gave their placeholders no type on PostgreSQL, and each row now says its own (`sp_text(?)`). It
  is a read: nothing was written, so nothing is repaired.
- #262 changes the commands of the move alone: `specpulse db <subcommand>` and `migrate --for-import` refuse a server
  on another host unless its certificate is checked, and `db open --moved-from` makes the mark of a moved hosted
  workspace. No container of this site runs one of them.

No migration and no change of the schema. There is no new setting, dependency, environment variable or Secret key.
The chart did not change, so `manifests.yaml` is unchanged: only the digest and its provenance change.

**No copy before the start, and none is needed.** On PostgreSQL nothing copies the database before `migrate`
("Update to a new specpulse release", 5), and a release without a migration does not wait for a dump.

**The same pull request takes the finished Jobs of the move out of
`kubernetes/apps/specpulse-move/kustomization.yaml`**, as the cutover runbook asks of a pin that cannot wait
(`docs/runbooks/specpulse-postgresql-cutover.md`, "A pin during the move"): the image is in every Job's template,
and Flux would have run each of them again. Flux prunes the five Job objects. `specpulse-pg-dump-once-r1` is not
one of them: it has the server's image and a directory of its own, and it stays.

Hold the pull request with `no-automerge`. The merge restarts the site (Recreate): it answers 503 until the new pod
is Ready.

**After the merge**, all four read only:

```sh
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{range .items[*].spec.initContainers[*]}{.name} {.image}{"\n"}{end}{range .items[*].spec.containers[*]}{.name} {.image}{"\n"}{end}'
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{.items[*].status.containerStatuses[?(@.name=="specpulse")].restartCount}{"\n"}'
kubectl --context admin@ai -n specpulse get jobs
logs=$(kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse) && printf '%s\n' "$logs" | awk '/UnsupportedSQL/ {u++} /" 500 / {f++} END {print "UnsupportedSQL", u+0, "status 500", f+0}'
```

1. The first prints four lines, `prepare`, `migrate`, `github-token` and `specpulse` (the three init containers,
   then the site's own), each with
   `registry.chifor.me/specpulse/specpulse@sha256:efeb57c58fa7e421d74947b3f67d3747f585085393892bb0a18c08fe51c53380`.
   The second prints `0`: the container has not restarted, so the log is whole since the start.
2. The third lists none of `specpulse-preflight-r1`, `specpulse-source-r2`, `specpulse-move-r1`,
   `specpulse-compare-r1` and `specpulse-resume-r1`: Flux has pruned them. That does not show that none of them ran
   again, because a pruned Job is not listed whether it ran or not. The namespace's events show it, while they last:

   ```sh
   kubectl --context admin@ai -n specpulse get events --field-selector involvedObject.kind=Job,reason=SuccessfulCreate
   ```

   An event lives as long as the API server's event TTL, one hour by default: read this within the hour after the
   reconcile. None of the five should have a `SuccessfulCreate` since the reconcile. Other Jobs' events appear too,
   and so does an earlier, legitimate run of one of the five inside that hour: compare the event's time with the
   reconcile's. An empty list read hours later says nothing.

   What a second run of each would do on the moved site, by `kubernetes/apps/specpulse-move/move.sh`. This is a
   guard against harm, not proof that none ran. A `$..` in a quoted line stands for a value in the log.

   - **preflight** is not refused as a second run. It writes nothing, and against the database that holds the data it
     ends `PREFLIGHT_FAILED step=target`, at the latest with `the target is not empty`.
   - **source** is not refused as a second run. It can change nothing (`/data` read-only, no Secret, no network). The
     old file is set aside, so it ends `SOURCE_FAILED step=file` with `$LIVE is missing`, or `step=window` in the hours
     in which it refuses.
   - **move** is refused. After `MOVE_OK` it ends at its first look, `MOVE_FAILED step=preflight`, with
     `the move $MOVE_ID has ended already with: $(cat "$D/move.ok"). Nothing was changed`. Inside a move that goes on,
     a step that finds the target past it says `the target is $STATE already: this step is not run again`.
   - **compare** is not refused, and is harmless: it only reads. Since the application may write after RESUME, it ends
     `COMPARE_FAILED step=writes`.
   - **resume** changes nothing after a good resume. While work goes on it ends `RESUME_OK` with
     `work goes on already: a resume has ended here before. Nothing was changed`. Where somebody stopped work since,
     and the application may still write, it ends `RESUME_FAILED step=status` with
     `work was stopped by somebody after a resume, not by the move. Nothing was changed: it is theirs to resume`.
     The other states are in the cutover runbook, "A pin during the move".
3. Signed in, open a feature set that has two or more groups, and open two of them. The evidence of both appears.
   The request is `/api/v1/pages/feature` with `group=` twice, and it answers 200.
4. Only then the fourth command: it prints `UnsupportedSQL 0 status 500 0`. A count before the page was opened says
   nothing about #263. When the log cannot be read it prints kubectl's error and no counts: that is no result, so
   ask again.

**Going back is a re-pin**: put
`sha256:c77f6d23572867709253649f28ba25dffc65735fb2c20d52f9a34a383e6db191` back in
`kubernetes/components/specpulse-image/kustomization.yaml`. With no Job listed it runs nothing but the site's own
Recreate: leave the Jobs out of the list. Both builds have the same schema, and this release stores nothing in a
new form, so the previous build reads everything this one wrote. Under it the feature page fails again as before,
for several open groups.

### Deploy the shorter overview cards and the developers of every change (application #239, with #225, #228 and #231 to #233)

Roll this only after the release of the next section is live. The image
(specpulse main `f79aec47`, digest prefix `7f34965a`) is that release plus
these changes, and the pin replaces that release's digest.

- #239 changes three things that a reader sees:
  - **Delivery overview**: each summary card has at most two short lines under
    its figure. The rest of the text is in the card's information tip. A
    narrow card shows the first line only.
  - **Completion over time** opens on "All feature sets", one combined line.
    A reader's choice of lines is kept in the browser, for each workspace and
    user name. A link that names its lines wins over the kept choice.
  - **Iterations > Combined results**: the Developers column names everyone
    whose commits changed a file that a change of the row cites, those with
    credit first. Until now it named only people with credit, and an
    iteration with a new judgement method gives almost none. A row without
    such a commit says "No matching commit". Credit, the trends and
    **Contributors** are calculated as before. The number of commits without a
    matching change goes down, because more changes are matched. An agent that
    reads the figures (Metrics MCP) gets the same new count, and the
    definitions of `linked` and `unlinked` are version 2.
- #232 and #233 (dev-worker-4) prepare the move to PostgreSQL (#168): the
  store can open a server behind a preview flag that is not supported and that
  this site does not set, and a run, the scheduler and the logs tell a lost
  database from a refused one. They change the code of the run lease, the
  heartbeat, the scheduler and the worker on SQLite too. A secret that a
  process has read stays redacted in its log lines until the process ends.
- #225 and #228 (dev-worker-4) add the PostgreSQL baseline and the module that
  translates statements. The site keeps SQLite.
- #231 changes the build only.

Nothing is stored and nothing is calculated ahead: the figures are computed
when the page is read. The release starts no analysis and calls no model.

No migration: the schema stays at `0038_release_policy`. There is no new
supported setting and no new Secret key. The image has one new package,
`psycopg[binary]` 3.3.11, which is imported only when a PostgreSQL target is
opened. That storage is behind `SPECPULSE_PG_PREVIEW`, which must stay unset
on this site. The chart did not change, so `manifests.yaml` is unchanged: only
the `digest` line and its comment change.

Hold the merge with a `WIP: ` title. **Before the merge**, follow steps 1 to 6
of the section about the migrations' own init container as they stand: the
capacity checks, the idle checks, the ten minutes' notice, the restore point
with its name and SHA-256 noted in the pull request, the read-only check, and
the repeat of steps 1 and 2 immediately before the merge. The first line of
the read-only check must be `0038_release_policy`. "Keep the restore point" of
that section holds here too.

**Before the merge, note what Iterations counts now.** The check is read-only
and prints counts, never a name:

```sh
kubectl --context admin@ai -n specpulse exec -i deploy/specpulse -c specpulse -- python - <<'PY'
from datetime import datetime
from zoneinfo import ZoneInfo

from specpulse.config import load_settings
from specpulse.store import connect_read_only
from specpulse.web import period, reporting

db = connect_read_only("/data/specpulse.db")
settings = load_settings(db)
today = datetime.now(ZoneInfo(settings.operational.timezone)).date()
for name, query in (("latest iteration", {}), ("all iterations", {"show": "all"})):
    choice = period.choose_period(db, settings, query, today)
    data = reporting.report(db, settings, choice, query, lambda text: text, names_visible=True)
    print(name, "| sets", len(data.groups), "| with a developer", sum(bool(g.authors) for g in data.groups),
          "| commits", data.commits, "| without a matching change", data.selection["unlinked"])
db.close()
PY
```

It prints one line for the latest iteration and one for all iterations: the
feature sets with a change, how many of them name a developer, the commits and
how many of those have no matching change. The lines change only when an
analysis ends. Run the count once more in the repeat of steps 1 and 2
immediately before the merge, when no analysis runs, and note that output. It
is the one to compare with.

**While the pod starts**, use the four commands of the section about the
migrations' own init container. The four init containers are the same, each
with the pinned digest. The log of `migrate` is one line:

```text
database is up to date
```

Any `applied:` line is wrong in this roll: this release has no migration.

**After startup** run the read-only check of that section again. The first
line is still `0038_release_policy`, and the three values of each table's line
are the noted ones. Ask the switch as in the section of #197: the first line
must be `not stopped`, and `triggers: intact` must follow. Then verify
readiness, the pinned image and the sign-in page.

Then run the count of this section again and compare it with the noted lines,
before the next analysis ends:

Compare each line with the noted line of the same name:

- `sets` and `commits` equal the noted values: this release changes no change
  and no commit.
- `with a developer` is higher than noted in at least one line and lower than
  noted in none. That proves the new rule for the Developers column on this
  site's data.
- `without a matching change` is not higher than noted in either line.

If `with a developer` equals the noted value in both lines, the roll is not
proven for that rule: tell the owner of #239 with the two outputs, which hold counts only.
Any other difference from the three points goes to the owner of #239 too.

The author of #239 then checks the pages from outside as the viewer account:
the cards of **Delivery overview**, the combined line that **Completion over
time** opens with, a kept choice of lines on a later visit, and the Developers
column of **Iterations**.

**Check the run lease and the scheduler** (#232 and #233, by dev-worker-4).
What differs on SQLite shows only when a write to the database fails:

- a run whose failure or end cannot be recorded, because the database was
  locked for longer than 5 seconds, keeps its lease. The next run can start
  once the lease has had no heartbeat for 120 seconds, and marks that run
  `failed:abandoned`;
- a lease that cannot be given back is logged and does not fail the run;
- a heartbeat that could not write is tried again after 5 seconds, where it
  was 30. A database that is only busy is tried again on the same connection,
  and nothing is logged. Any other database error is logged once
  (`run lease: the heartbeat failed (<type>); it is tried again`) and tried
  again on a new connection, where the heartbeat used to end silently.

After the start, `/healthz` answers 200 with `{"status":"ok"}`, one Metrics MCP
call answers, and **Runs** does not say "The scheduler of this server has
stopped." No line in the log says that the scheduler has started.

Ten minutes after the start, look for lines of trouble. First ask for the
restart count, with the second command of the section about typed JSON readers.
It must print `0`: `kubectl logs` shows the running container only. Then:

```sh
logs=$(kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse --timestamps) && printf '%s\n' "$logs" | awk '
  NR == 1 {from = $1}
  /scheduler: stopped:/ {print $1, "scheduler stopped"; t++}
  /ChildRunFailed/ {print $1, "analysis child failed"; t++}
  /the run lease was not given back/ {print $1, "lease not given back"; t++}
  /could not be recorded/ {print $1, "end or failure not recorded"; t++}
  /the heartbeat failed \(/ {type = $0; sub(/.*the heartbeat failed \(/, "", type); sub(/\).*/, "", type); gsub(/[^A-Za-z0-9_.]/, "", type); print $1, "heartbeat failed", type; t++}
  /the heartbeat works again/ {print $1, "heartbeat back"; w++}
  END {print "trouble", t + 0, "heartbeat back", w + 0, "lines", NR, "from", from}'
```

It prints one line for each event, in the order of the log: the time, what
happened and, for a heartbeat, the type of the error. It prints nothing else
of the log. The last line has the totals. `trouble 0 heartbeat back 0` is the
result to expect, and `from` is the time of the first line that was read. When
the log cannot be read it prints kubectl's error and no totals: that is no
result, so ask again.

- `heartbeat failed <type>` with a later `heartbeat back` is an error other
  than a busy database, from which the heartbeat recovered on a new
  connection. The run goes on and nothing is to be done at once, but tell the
  owner of #232 and #233 the type.
- `heartbeat failed <type>` without a later `heartbeat back` goes to them at
  once, and so do `scheduler stopped`, `lease not given back` and
  `end or failure not recorded`.
- One `analysis child failed` means that one analysis ended with an error, as
  **Runs** then shows. Look at that run: it is trouble of this release only
  when it repeats.

Start no analysis for this check: it would cost money. Run both commands once
more after the next scheduled analysis has ended (Sundays, 04:00 UTC). The time
after `from` must then be before that analysis started. When it is later, or
the restart count is not `0`, the log does not cover the analysis: that is no
result, so look at the analysis on **Runs** instead.
While it runs, **Runs** shows it as running, also when it takes longer than two
minutes.

Count what the pod's log holds, with the two commands of the section about
typed JSON readers. The first prints `StatementError 0 status 500 0`, the
second `0`.

**For an application rollback when the pod runs**, repeat the idle and capacity
checks and revert only this pin's change to `kustomization.yaml`. This section
stays, with its rollback notes. The previous digest is
`sha256:dcf9f832799622719c10ba74f1f14e881a7fd15e53fdca89080192a5887d0e7c`.
`manifests.yaml` stays: it did not change.

- Both images are at 0038. The previous image's `migrate` prints
  `database is up to date`.
- A stopped database needs no resume before this rollback: both images have
  the `specpulse work` commands.
- This release stores no new value, key or file. dev-worker-4 tried the old
  code, the new code and the old code again on one SQLite database: each start
  answered `/healthz` with 200. A rollback during an analysis was not tried.
  The idle check comes first for that reason. A lease that is left behind goes
  stale after 120 seconds, and the next run takes it over.
- The choice of chart lines stays in the browsers. The previous image does not
  read it.

**Database recovery needs no order here.** Both images accept a backup taken
on 0038, the restore point of this roll included.

Keep the PVC at the size it has, the keyring and the saved policy.

### Deploy Predictability for every measured iteration (application #229, with #224 and #230)

Roll this only after the release of the next section is live. The image
(specpulse main `a83fc57d`, digest prefix `dcf9f832`) is that release plus
these changes, and the pin replaces that release's digest.

- #229 changes **Contributors > Trends**. Predictability had a score only for
  an iteration that was complete and without a warning, and whose two
  iterations before were so too. One warning removed three scores, and the
  running iteration never had one. Now every iteration that has delivery
  figures and something earlier to compare with has a score:
  - the forecast is the person's daily rate over the two iterations just
    before, and one of them is enough. A partial iteration, or one with a gap
    or without full credit, is left out;
  - a partial iteration or one with a warning keeps its own score. Its point
    is drawn hollow and it stays out of the mean, which still averages only
    complete iterations without a warning;
  - the first measured iteration has no score: nothing earlier exists.
  The iteration that holds a selection's starting observation is marked
  "Partial" in every selection, on **Iterations** too. An agent that reads the
  figures (Metrics MCP) gets no forecast and no score for a partial or warned
  iteration, and the definitions of the two are version 2.
- #224 adds one SQL file for PostgreSQL and its tests to the repository
  (`migrations/pg/0038_baseline/10_sp_functions.sql`). The file is not in the
  image: the package takes only the numbered files of `migrations/` itself,
  and so does `migrate`. Nothing applies or reads it, and the site keeps
  SQLite.
- #230 changes one line that `specpulse work drain --http` prints. When the
  command's time ends while a web server is asked, that server's line keeps
  the last answer it gave and ends with
  `(its last answer; a later look got none in the time left)`. The line
  `no answer in the time left` alone now stands for a server that never
  answered. What ends a drain and its exit codes are unchanged, and no step of
  a roll runs the command.

Nothing is stored and nothing is calculated ahead: the figures are computed
when the page is read, from the iterations the site already has. The release
starts no analysis, calls no model and sends no request.

No migration: the schema stays at `0038_release_policy`. There is no new
setting, dependency, environment variable or Secret key, and the chart did not
change, so `manifests.yaml` is unchanged: only the `digest` line and its
comment change.

Use `no-automerge` to hold the merge. **Before the merge**, follow steps 1 to 6
of the section about the migrations' own init container as they stand: the
capacity checks, the idle checks, the ten minutes' notice, the restore point
with its name and SHA-256 noted in the pull request, the read-only check, and
the repeat of steps 1 and 2 immediately before the merge. The first line of
the read-only check must be `0038_release_policy`. "Keep the restore point" of
that section holds here too.

**Before the merge, note what the page counts now.** The check is read-only
and prints counts, never a name or a figure:

```sh
kubectl --context admin@ai -n specpulse exec -i deploy/specpulse -c specpulse -- python - <<'PY'
from datetime import datetime
from zoneinfo import ZoneInfo

from specpulse.config import load_settings
from specpulse.store import connect_read_only
from specpulse.web import period, reporting

db = connect_read_only("/data/specpulse.db")
settings = load_settings(db)
today = datetime.now(ZoneInfo(settings.operational.timezone)).date()
query = {"preset": "all"}
choice = period.choose_period(db, settings, query, today)
data = reporting.report(db, settings, choice, query, lambda text: text, names_visible=True, trends=True)
print(data.cadence, "|", len(data.periods), "iterations |", len(data.people), "people")
for i, block in enumerate(data.periods):
    points = [person.points[i] for person in data.people]
    kind = "not observed" if not block.observed else "in the mean" if block.comparable else "outside the mean"
    print(block.start, "|", block.days, "days |", kind,
          "| delivery", sum(p.delivery is not None for p in points),
          "| forecast", sum(p.forecast is not None for p in points),
          "| score", sum(p.agreement is not None for p in points))
print("mean |", sum(person.total.agreement is not None for person in data.people))
db.close()
PY
```

It prints the cadence, one line for each iteration of **All time** and the
number of people who have a mean. An iteration's line gives its first day, its
days, whether it is in the mean, and how many people have a delivery figure, a
forecast and a score there. On the image that runs now a line has
`forecast 0` unless it and the two lines before it all say `in the mean`.

The lines follow the analyses and not the clock: the same database gives the
same lines on any day, and they change only when an analysis ends. Run the
count once more in the repeat of steps 1 and 2 immediately before the merge,
when the idle checks have shown that no analysis runs, and note that output.
It is the one to compare with.

**While the pod starts**, use the four commands of the section about the
migrations' own init container. The four init containers are the same, each
with the pinned digest. The log of `migrate` is one line:

```text
database is up to date
```

Any `applied:` line is wrong in this roll: this release has no migration.

**After startup** run the read-only check of that section again. The first
line is still `0038_release_policy`, and the three values of each table's line
are the noted ones. Ask the switch as in the section of #197: the first line
must be `not stopped`, and `triggers: intact` must follow. Then verify
readiness, the pinned image and the sign-in page.

Then run the check of this section again and compare it with the noted lines,
before the next analysis ends:

- The first line is the same. In every other line the first day, the days,
  the word about the mean and the number after `delivery` are the same: this
  release changes no iteration and no delivery.
  - If an analysis ended between the note and this run all the same, the last
    line can have other days and counts and a line can follow it. Compare the
    lines above them only.
  - One change of the word is no fault: the line of the iteration that holds
    the starting observation can go from `in the mean` to `outside the mean`,
    because #229 marks that iteration partial. On this site it is the first
    iteration, 3 to 8 November 2026. It was partial already and no observation
    ends in it, so its line says `not observed` before and after and no line
    is expected to change. The author read this on 25 December 2026 as the
    viewer, on **Iterations** with **All time**.
- The new rule has two halves. Each is proven by a line that had
  `forecast 0 | score 0` in the noted output and has a number above 0 after
  `forecast` and after `score` now. The data is the same, so only the new rule
  can give both, and a forecast alone is not enough.
  - A partial iteration or one with a warning keeps its score: the line is one
    that says `outside the mean`.
  - One usable iteration is enough for a forecast: the line is one that says
    `in the mean` and has a line that does not within the two before it. The
    second measured iteration is such a line too: it has only one before it.

  Each half that the noted output has such a line for must show. Name in the
  pull request a half that it has no line for: that half is then not verified
  on this site's data.
- No line has a smaller number after `forecast` or `score` than before, and
  the number after `mean` is not smaller.
- The first line that has a number above 0 after `delivery` still has
  `forecast 0`: nothing earlier exists to forecast it from.

When a half does not show, the roll is not proven. Do not call it done: tell
the owner of #229 with the two outputs, which hold counts only. Three readings
say that the data could not prove that half, and the owner then reads the
page:

- the noted output has no line of that half's kind with `forecast 0`, the
  first measured iteration apart: nothing was missing, so nothing can appear;
- a line keeps `forecast 0` and neither of the two lines before it says
  `in the mean`. A forecast leaves out an iteration that was not observed, a
  partial one and one with a gap or without full credit. The count cannot
  tell these from an iteration that only carries a note about the method,
  which a forecast uses. So `forecast 0` can be right there;
- a line has a number above 0 after `forecast` and `score 0`: two zeroes give
  no score, so this is right only when nobody was credited with a delivery in
  that iteration and in the two before it. **Iterations** shows each
  iteration's deliveries. With deliveries there, `score 0` is a fault.

A line that has a number above 0 after `delivery` and keeps `forecast 0`
although one of the two lines before it says `in the mean` is a fault. Any
other difference from the four points goes to the owner of #229 too.

Signed in as a user who may see **Contributors**, open **Contributors >
Trends**, choose **Predictability** and **All time**. The chart has a point for
every iteration from the second measured one on. A point of a partial
iteration or of one with a warning is a ring, and the row under the chart
names the warning beside "Partial". The viewer account of the live checks
cannot open this page: **Contributors** is hidden from viewers on this site.
Open **Iterations** with it instead, which must load without a 500.

Count what the pod's log holds, with the two commands of the next section.
The first prints `StatementError 0 status 500 0`, the second `0`.

**For an application rollback when the pod runs**, repeat the idle and capacity
checks and restore the `images` entry for
`REGISTRY_PLACEHOLDER/specpulse/specpulse` as infrastructure #2666 left it: the
`digest` line with its provenance comment, and without the comment block that
this pin adds above the entry. Reverting this pin's change to
`kustomization.yaml` does exactly that. The previous digest is
`sha256:b437c5eceaacda2c870e4fb78b5edea057e810d38c38ec002a5aa27a6620a04a`.
`manifests.yaml` stays: it did not change.

- Both images are at 0038. The previous image's `migrate` prints
  `database is up to date`.
- Nothing stored has a new form: this release writes nothing that the
  previous one did not write. After the rollback the page shows the scores of
  the earlier rule again.
- A stopped database needs no resume before this rollback: both images have
  the `specpulse work` commands, `work drain --http` included. The previous
  image's drain prints `no answer in the time left` where this one keeps a
  server's last answer.

**Database recovery needs no order here.** Both images accept a backup taken
on 0038, the restore point of this roll included.

Keep the 50Gi PVC, the keyring and the saved policy.

### Deploy typed JSON readers, JSON edited in Python and checkpoints without triggers (application #199 to #202, with #192, #203 and #223)

Roll this only after the release of the next section is live. The image
(specpulse main `993cb0d5`, digest prefix `b437c5ec`) is that release plus
these changes, and the pin replaces that release's digest.

All of them prepare the move of the storage to PostgreSQL (application #168).
The site keeps SQLite. No page, figure or command is meant to change: what
changes is how the server writes its SQL and where it edits stored JSON.

- #199 reads stored JSON through typed helpers of the store (`sp_json_text`,
  `sp_json_int`, `sp_json_valid`, `sp_json_type` and `sp_json_length`; a list
  for `IN` is bound through `sp_values`, and a document is listed by
  `sp_json_each`). The store writes each out as the native SQLite expression
  before a statement runs, as it does the helpers of #196. One statement has a
  new form: the one that finds the earlier runs of the same repositories. It
  gives the same rows.
- #200 names the type of an optional bound that a statement tests for NULL
  (`sp_int(?) IS NULL`, `sp_text(?) IS NULL`): sixteen statements, the same
  rows. The password change chooses between two statements in Python.
- #201 edits stored JSON in Python where SQLite's `json_set`, `json_patch`,
  `json_remove` and `json(..)` did: ten places, each of which reads the text,
  edits it and writes it back inside one write transaction. The text written is
  byte for byte what SQLite 3.40.1, the image's release, wrote. The save of a
  release observation wrote in autocommit and now has such a transaction, with
  its lease check inside.
- #202 writes a validation's checkpoints in Python. While a validation stages
  its cache, two temporary triggers per staged table copied each answer into
  `validation_attempts`. The code that writes the answer now writes the
  checkpoint in the same transaction, with the same payload byte for byte.
- #192, #203 and #223 change the tests and CI. #203 also adds one read-only
  module, `store/audit.py`, which nothing in the server calls. The PostgreSQL
  driver is a test dependency only: it is not in the image.

What it costs: editing in Python is slower than inside SQLite for a large
document. The largest one edited for a page is a test result's detail, about 40
ms for a 0.7 MB detail against about 1 ms before, once per page view. The
Quality page makes one more read on a request that is not cached.

No migration: the schema stays at `0038_release_policy`. There is no new
setting, dependency, environment variable or Secret key, and the chart did not
change, so `manifests.yaml` is unchanged: only the `digest` line and its
comment change.

Use `no-automerge` to hold the merge. **Before the merge**, follow steps 1 to 6
of the section about the migrations' own init container as they stand: the
capacity checks, the idle checks, the ten minutes' notice, the restore point
with its name and SHA-256 noted in the pull request, the read-only check, and
the repeat of steps 1 and 2 immediately before the merge. The first line of
the read-only check must be `0038_release_policy`. "Keep the restore point" of
that section holds here too.

**Before the merge, start to follow the log** of the pod that runs now, by its
name and in a terminal of its own. The pod that this roll replaces runs #207,
so this is the first stop with the deadline. A follow that starts after the
merge can attach to the new pod, or to none:

```sh
pod=$(kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o name)
echo "$pod"
kubectl --context admin@ai -n specpulse logs -f "$pod" -c specpulse
```

The second line names exactly one pod. A clean stop prints neither of the two
lines that the next section quotes. If either line appears, the stop was a
cut: note the line in the pull request. It is not a failed roll, and the next
start recovers the run.

**While the pod starts**, use the four commands of the section about the
migrations' own init container. The four init containers are the same, each
with the pinned digest. The log of `migrate` is one line:

```text
database is up to date
```

Any `applied:` line is wrong in this roll: this release has no migration.

**After startup** run the read-only check again. The first line is still
`0038_release_policy`, and the three values of each table's line are the noted
ones. Compare before the next run starts.

Ask the switch as in the section of #197: the first line must be `not stopped`,
and `triggers: intact` must follow. Then verify readiness, the pinned image and
the sign-in page. Signed in, open these pages, which read through the new
helpers or edit JSON in Python. Each must load without a 500:

- the dashboard and **Runs**;
- **Quality**, with its history;
- **Validation**, which shows the latest run's test results. It is the page
  that edits a stored document in Python before it shows it.

Only then count what the pod's log holds. The store writes a helper out when
its statement first runs, so a count before the pages says nothing:

```sh
logs=$(kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse) && printf '%s\n' "$logs" | awk '/StatementError/ {s++} /" 500 / {f++} END {print "StatementError", s+0, "status 500", f+0}'
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse -o jsonpath='{.items[*].status.containerStatuses[?(@.name=="specpulse")].restartCount}{"\n"}'
```

- The first prints `StatementError 0 status 500 0`. When the log cannot be
  read it prints kubectl's error and no counts: that is no result, so ask
  again.
- The second prints `0`: the container has not restarted, so the log is whole
  since the start. `kubectl logs` shows the running instance only. With
  another number, count the instance before it too (the first command with
  `logs --previous`) and tell the owner of #199.
- A `StatementError` line names the helper and never the statement, for
  example `sp_x: not a typed helper of the store`. The page that ran the
  statement answered 500. A line with status 500 names the path. Tell the
  owner of #199 with the path and the time, and never with a page's content.

Note two numbers for later. The check is read-only:

```sh
kubectl --context admin@ai -n specpulse exec -i deploy/specpulse -c specpulse -- python - <<'PY'
import sqlite3
db = sqlite3.connect("file:/data/specpulse.db?mode=ro", uri=True)
print(*db.execute("SELECT count(*), coalesce(max(id), 0) FROM validation_attempts").fetchone())
db.close()
PY
```

It prints the number of a validation's checkpoints and the newest one's id.

**After the first analysis on the new image has ended**, run the three
commands again. The four pages only read. The places that write, which #201 and
#202 changed, first run with an analysis: the progress that a run's stages
record, the priority of the Quality jobs, the save of a release observation
and, where **Settings > Validation** names a workflow, the validation's
documents and its checkpoints.

- The counts are still `StatementError 0 status 500 0`, with 0 restarts.
- The analysis ended as analyses on this site end. One that failed with a
  database error in its log goes to the owner of #201, with the stage's name
  and the time.
- The two numbers of the checkpoints are larger when the validation wrote at
  least one answer. A validation that reused every answer of its cache writes
  none, and neither does a site without a validation workflow: equal numbers
  are right then. Smaller numbers are wrong at any time: nothing deletes a
  checkpoint. Tell the owner of #202.

**A validation that the roll interrupts** needs nothing. The idle checks keep
the roll away from a run. If one is cut all the same, the checkpoints that the
previous release wrote are the ones this release reads: the continuation
replays them and asks no model again for an answer it has.

**For an application rollback when the pod runs**, repeat the idle and capacity
checks and restore the `images` entry for
`REGISTRY_PLACEHOLDER/specpulse/specpulse` as infrastructure #2663 left it: the
`digest` line with its provenance comment, and without the comment block that
this pin adds above the entry. Reverting this pin's change to
`kustomization.yaml` does exactly that. The previous digest is
`sha256:04567414bbf95e957aa40d85a38c27af85a13b11af7fbc0172f47ff954767c34`.
`manifests.yaml` stays: it did not change.

- Both images are at 0038. The previous image's `migrate` prints
  `database is up to date`.
- Nothing stored has a new form. The JSON that this release edited is the text
  the previous release would have written, and so are the checkpoints of a
  validation: the previous image reads both.
- A stopped database needs no resume before this rollback: both images have
  the `specpulse work` commands, `work drain --http` included.

**Database recovery needs no order here.** Both images accept a backup taken
on 0038, the restore point of this roll included.

Keep the 50Gi PVC, the keyring and the saved policy.

### Deploy the server's stop deadline, typed SQL helpers and the half-coverage rule of Security (application #207, #196 and #222)

Roll this only after the release of the next section is live. The image
(specpulse main `fb3d34f3`, digest prefix `04567414`) is that release plus these
three changes, and the pin replaces that release's digest.

- #207 gives the web server's stop a deadline. At SIGTERM the server stops
  accepting and has 20 seconds to answer the requests in flight and end. A
  process that still lives then is cut: it ends within 3 seconds more, with
  exit 1 and one line on stderr. A cut request's transaction is whole or
  absent, and a run lease the process held is recovered by the next start, as
  after a crash. A clean stop prints no such line. The two lines:

  ```text
  specpulse: the server did not stop within 20 s and was cut with N request(s) in flight
  specpulse: the process did not end within 20 s and was cut after the server had stopped with no request in flight
  ```

  The first means that the server was cut: N requests lost their answer, and N
  can be 0. The second means that no answer was lost: the process's own ending
  took the time.
- #207 also counts the requests in flight. `GET /healthz/requests` answers
  `{"in_flight":N,"streams":M}` to a client on the pod's own loopback
  address and 404 to any other. `specpulse work drain` takes
  `--http http://127.0.0.1:8000` and then also waits until the server has
  answered 0 at two looks in a row.
- #196 changes how the server's SQL writes casts and LIKE: as typed helpers
  (`sp_int`, `sp_real`, `sp_text`, `sp_octets` and `sp_like`) that the store
  writes out as the native SQLite expression before a statement runs. No
  statement's result changes. In SQL that the store runs, a word that begins
  with `sp_` and is followed by `(` is a helper call. No table, index or view
  has such a name, so this asks nothing of the operator.
- #222 changes when a feature set gets a Security score on the Quality page. A
  set is scored only when the security scan covers at least half of its code
  files. Below that it shows the dash of a set that was not scanned, and its
  reason gives both numbers.

No migration: the schema stays at `0038_release_policy`. There is no new
setting, dependency, environment variable or Secret key. In the chart only a
comment in `values.yaml` and one line of its README changed, so
`manifests.yaml` is unchanged: only the `digest` line and its comment change.

`terminationGracePeriodSeconds: 30` in `manifests.yaml` is what #207 needs: 20
seconds of deadline, 3 for the cut, and up to 5 while a busy database holds
the signal back. Do not lower it. `serve` needs no `--stop-grace`: 20 is the
default.

Use `no-automerge` to hold the merge. **Before the merge**, follow steps 1 to 6
of the section about the migrations' own init container as they stand: the
capacity checks, the idle checks, the ten minutes' notice, the restore point
with its name and SHA-256 noted in the pull request, the read-only check, and
the repeat of steps 1 and 2 immediately before the merge. The first line of
the read-only check must be `0038_release_policy`. "Keep the restore point" of
that section holds here too. The pod that this roll replaces runs the code
before #207, so its stop is still the old one. The new stop is first seen at
the roll after this one.

**While the pod starts**, use the four commands of that section. The four init
containers are the same, each with the pinned digest. The log of `migrate` is
one line:

```text
database is up to date
```

Any `applied:` line is wrong in this roll: this release has no migration.

**After startup** run the read-only check again. The first line is still
`0038_release_policy`, and the three values of each table's line are the noted
ones. Compare before the next run starts.

Then two checks of #207. Both only read.

```sh
kubectl --context admin@ai -n specpulse exec deploy/specpulse -c specpulse -- python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/healthz/requests', timeout=5).read().decode())"
curl -sS -o /dev/null -w '%{http_code}\n' https://specpulse.chifor.me/healthz/requests
```

- The first prints `{"in_flight":0,"streams":0}` on an idle site. A page
  that loads at that moment counts as 1. `/healthz` and the count itself never
  count.
- The second prints `404`, signed in or not. A 200 with a count would mean that
  something on the pod's own loopback forwards the path: stop and ask the
  owner of #207.

Do not run `work drain` as a check. It stops work first and would leave the
site stopped.

Ask the switch as in the section of #197: the first line must be `not stopped`,
and `triggers: intact` must follow. Then verify readiness, the pinned image and
the sign-in page, and open the dashboard, **Runs** and **Quality**.

Then one look for #196, read-only as well. Take it after those pages were
opened: a statement that misuses a helper fails only when it runs. The pod's
log must hold no `StatementError`:

```sh
kubectl --context admin@ai -n specpulse logs deploy/specpulse -c specpulse | awk '/StatementError/{n++} END{print NR " lines read, " n+0 " with StatementError"}'
```

It prints how many lines it read and `0 with StatementError`. `0 lines read`
means that the log was not read: see the error of `kubectl` and repeat. A line
with the error names the helper and never the statement, for example
`sp_x: not a typed helper of the store`. The page that ran the statement
answered 500: tell the owner of #196.

**What #222 does by itself after the roll.** Nobody has to start anything.

- The Security figures that the previous release stored were scored by its
  rule. While no analysis runs, the scheduler looks every 5 seconds for an
  analysis of the last 31 days whose figures were scored by another rule and
  queues the newest one. The next pass calculates it again from the scan
  result stored with it.
- This needs no connection to the code host and no token. It makes no request,
  calls no model and starts no run. It pauses while an analysis runs or a
  request waits.
- On an idle site it is done within minutes of the start.
- On the page, a set whose scan covers less than half of its code files
  changes from a percentage to a dash. Its reason reads "Not scanned: the
  security scan covers less than half of this feature set's code files", with
  both numbers. The other sets keep their figures.
- An analysis for which the previous release had read no report yet has
  nothing to calculate again. The idle check asks for its report at the pace
  that the next section describes, and the new rule scores it from the start.

To see where it stands, read the rule that is recorded with each analysis's
published figures. The check is read-only and prints states only:

```sh
kubectl --context admin@ai -n specpulse exec -i deploy/specpulse -c specpulse -- python - <<'PY'
import sqlite3
db = sqlite3.connect("file:/data/specpulse.db?mode=ro", uri=True)
scan = ("coalesce(json_extract(c.provenance, '$.scan.state'), 'none'),"
        " coalesce(json_extract(c.provenance, '$.scan.rule'), 'no rule')")
source = (" FROM quality_jobs j JOIN runs r ON r.id = j.run_id"
          " LEFT JOIN quality_collections c ON c.id = j.published")
print("the last 31 days:")
for row in db.execute("SELECT count(*), j.state, " + scan + source
                      + " WHERE julianday(r.finished_at) >= julianday('now') - 31"
                      " GROUP BY 2, 3, 4 ORDER BY 2, 3, 4"):
    print("%d x %s | %s %s" % row)
print("the newest eight:")
for row in db.execute("SELECT j.run_id, j.state, " + scan + source + " ORDER BY j.run_id DESC LIMIT 8"):
    print("%d %s | %s %s" % row)
db.close()
PY
```

The first part counts the analyses that finished in the last 31 days, which
are the ones this release calculates again: how many have which state of
their calculation, which scan result their figures used and which rule scored
them. The second part lists the newest eight analyses one by one, in the same
words after the analysis's number.

- `done | read scan-2`: calculated by this release.
- `done | read no rule`: figures of the previous release that wait their turn.
  On an idle site this lasts minutes. The newest analysis comes first.
- `queued` or `running`: its turn has come.
- `failed`: the calculation failed. It is tried again by itself twice, 30 and
  then 60 seconds later, and stays `failed` after a third failure. The figures
  published before stay on the page. The log has a line that starts with
  `Quality collection deferred for run`, with the kind of error.
- `done | none no rule`: no scan result was used. Nothing to calculate again.
- `unreadable` in the third place: a report was found and refused. No set was
  scored from it, so there is nothing to calculate again either.

It is done when the first part has no line `done | read no rule` and none
with `queued` or `running`. The newest eight alone do not show that: the
older analyses come after them. A `failed` line stays as it is.

**At the next roll**, the first stop of the new code: Recreate deletes the pod,
so follow its log while it stops.

```sh
kubectl --context admin@ai -n specpulse logs -f deploy/specpulse -c specpulse
```

No line of the two above is a clean stop. One of them is a cut. Note it in the
pull request of that roll: it is not a failed roll, and the next start recovers
the run.

Note also how long the stop took. A clean stop ends well within the 20
seconds. A pod that took the whole 30 seconds and printed neither line was
killed by the kubelet before the server cut itself: tell the owner of #207.

**For an application rollback when the pod runs**, repeat the idle and capacity
checks and restore the `images` entry for
`REGISTRY_PLACEHOLDER/specpulse/specpulse` as infrastructure #2658 left it: the
`digest` line with its provenance comment, and without the comment block that
this pin adds above the entry. Reverting this pin's change to
`kustomization.yaml` does exactly that. The previous digest is
`sha256:92f28a6c40db02f1b2e3a38f583ae42436af219d689529b56ac9d229ad56b0e4`.
`manifests.yaml` stays: it did not change.

- Both images are at 0038. The previous image's `migrate` prints
  `database is up to date`, and nothing in the database belongs to #207 or
  #196.
- The previous image ignores the rule recorded with the figures. Figures that
  this release calculated stay as they are. When a new observation has an
  analysis calculated anew, the previous rule scores it: a set under half
  shows a percentage again.
- A stopped database needs no resume before this rollback: both images have
  the `specpulse work` commands. The previous image's `work drain` has no
  `--http` option.

**Database recovery needs no order here.** Both images accept a backup taken
on 0038, the restore point of this roll included.

Keep the 50Gi PVC, the keyring and the saved policy.

### Deploy the release policy's copy and Security from scan reports (application #208 and #219)

Roll this only after the migrations' own init container, the next section, is
live. The image (specpulse main `ee72b95f`, digest prefix `92f28a6c`) is that
release plus these two changes, and the pin replaces that release's digest.

- #208 keeps a copy of the release policy file in the database, for a web
  process that will run without the data volume. This site runs `serve` without
  a role, so it still reads the file itself, `/data/specpulse.db.release.json`,
  and answers from it as before. It also copies the file into the new table,
  once before it serves and again when the file changes.
- #219 makes the Quality page's Security column a percentage per feature set,
  from the security scan reports that the analysed repository's CI already
  publishes. A set with no reported issue scores 100. A set that was not scanned
  shows a dash that says so.

One migration, `0038_release_policy`. It creates the table
`release_policy_file` with one row, seeded as `unknown`. It rebuilds and
rewrites no existing table, so it needs neither time nor space worth planning
for.

There is no new setting, dependency, environment variable or Secret key. The
chart and `manifests.yaml` are unchanged: only the `digest` line and its comment
change.

Use `no-automerge` to hold the merge. **Before the merge**, follow steps 1 to 6
of the next section as they stand: the capacity checks, the idle checks, the
ten minutes' notice, the restore point with its name and SHA-256 noted in the
pull request, the read-only check, and the repeat of steps 1 and 2 immediately
before the merge. The first line of the read-only check must be
`0037_work_state`. "Keep the restore point" of that section holds here too: if
this roll fails, revert the pull request first and let nothing else create a
pod.

**While the pod starts**, use the four commands of the next section. The four
init containers are the same, each with the pinned digest. The log of `migrate`
is one line:

```text
applied: 0038_release_policy
```

`database is up to date` is wrong in this roll: the database was already at
0038, so find out what applied it. Any other name beside 0038 is wrong too.

**After startup** run the read-only check again.

- The first line is `0038_release_policy`.
- The three values of each table's line are the noted ones: the migration
  rewrites no row of them. Compare before the next run starts.

Then read the new row. It prints the state, the length of the copy, the first
twelve characters of its SHA-256 and the time a worker last looked, and never
the policy itself:

```sh
kubectl --context admin@ai -n specpulse exec -i deploy/specpulse -c specpulse -- python - <<'PY'
import sqlite3
db = sqlite3.connect("file:/data/specpulse.db?mode=ro", uri=True)
print(*db.execute("SELECT state, length(body), substr(sha256, 1, 12), seen_at"
                  " FROM release_policy_file WHERE id = 1").fetchone())
db.close()
PY
kubectl --context admin@ai -n specpulse exec deploy/specpulse -c specpulse -- sh -c 'sha256sum /data/specpulse.db.release.json | cut -c1-12'
```

- If the site has a release policy file, the first line is `present`, a
  length, twelve characters and `None`. The twelve characters are the ones the
  second command prints: the copy is the file. This file is not the saved
  policy of Metrics MCP.
- If the site has none, the first line is `missing None None None` and the
  second command answers that there is no such file. That is the state of a
  site without a release policy, not a fault of the roll.
- `unreadable None None None`: the file is there and could not be read, or it
  changed during the read at three passes in a row. `oversize None None None`:
  the file is over 65,536 bytes. Like `missing`, both describe the file and not
  the roll.
- `None` for the time is right on this site. Only `specpulse worker` writes it,
  and this site runs `serve` alone. Nothing here reads the row.
- The seeded row, `unknown None None None`, is right only for a few seconds:
  the server writes the row before it serves, and looks again every 5 seconds
  if the database was busy then. If it stays for more than five minutes, the
  server's log has a line that starts with `release policy:`. A failure other
  than a busy database is logged at its first pass, a busy database only after
  60 passes in a row.

Ask the switch as in the section of #197: the first line must be `not stopped`,
and `triggers: intact` must follow. Then verify readiness, the pinned image and
the sign-in page, and open the dashboard and **Runs**. What the site answers
about a release is what it answered before the roll: it reads the file.

**What #219 does by itself after the roll.** Nobody has to start anything.

- It reads at three moments: during an analysis, on a Validation refresh, and in
  the idle check, the pass the scheduler makes while no analysis runs.
- One try lists the CI runs of the analysed commit with the stored GitHub token,
  the same reads the CI evidence already makes, and downloads at most two scan
  artifacts of at most 32 MiB each. It starts no request after 20 seconds, and
  the idle check gives one pass 30 seconds. On this site's repository one report
  is about 3 MB.
- The idle check revisits the analyses that finished between an hour and 31
  days ago, the newest of each commit and 32 commits at most, one per pass. It
  did so before this release, for the CI results; now the same visit looks for
  the scan report too. After a finished visit, the next one of that analysis is
  six hours later. After an interrupted one it is ten minutes later.
- A report that was read is stored with its analysis and never fetched again.
  A commit without a report is asked again at that pace while it is recent.
- A stored result makes the scheduler calculate that analysis's Quality figures
  again, one analysis per tick, from what the database already holds.
- It calls no model and starts no run. It keeps counts only: no finding text,
  code or package name. A fault in it is contained and never fails an analysis.

**When the Security column fills in.** Six hours is the pace of the visits, not
a deadline. The previous release already set each analysis's next visit, at
most six hours after its last one, and a pass takes seconds. So on a site that
stays idle, each recent analysis is asked within about six hours of the roll,
in the order of those times and not newest first. While an analysis runs, or
while Quality figures wait to be calculated, no visit happens, and the visits
follow afterwards. Until an analysis was asked, its Security cells show a dash
with "Not scanned: no security scan report was found for this revision".

To see where it stands, read what is stored for the newest analyses. The check
is read-only and prints states, counts and times, nothing of a report:

```sh
kubectl --context admin@ai -n specpulse exec -i deploy/specpulse -c specpulse -- python - <<'PY'
import json, sqlite3
db = sqlite3.connect("file:/data/specpulse.db?mode=ro", uri=True)
for run, finished, first, last, visit in db.execute(
        "SELECT r.id, r.finished_at, q.provenance,"
        " (SELECT inputs FROM quality_receipts WHERE run_id = r.id ORDER BY id DESC LIMIT 1),"
        " (SELECT next_at FROM quality_poll WHERE run_id = r.id)"
        " FROM runs r JOIN quality_runs q ON q.run_id = r.id ORDER BY r.id DESC LIMIT 8"):
    scan = (json.loads(last or first).get("observations") or {}).get("scans") or {}
    print(run, (finished or "")[:16], "|", scan.get("state", "none"), scan.get("files", ""), scan.get("reason", ""),
          "| next visit", (visit or "none")[:16])
db.close()
PY
```

Each line is one analysis: its number, when it finished, the scan result and
the next visit.

- `read` with a number of scanned files: done. Once the figures were calculated
  again, the page shows a percentage for each set that the scan covers.
- `unreadable` with a reason: a report was found and refused. The page then
  says "The security scan report could not be read". The next visit asks again,
  and a later report of that commit may be read.
- `none`, with a next visit earlier than six hours after the roll's start:
  this release has not asked yet. Wait.
- `none`, with a later next visit: this release asked and stored nothing.
  Either there is no report, or the read failed. A failed read is not logged
  and is tried again at the next visit.

If every recent analysis stays at `none` after it was asked:

- Look for the report on the code host. Open the CI runs of the analysed
  commit: the run of the security workflow must list a scan artifact that has
  not expired. A commit can be without such a run because the workflow ignores
  every path it changed. Then the report of the nearest earlier commit that
  the workflow ran on is taken, and that run must list the artifact.
- Check that the stored token still reads the repository's Actions runs and
  artifacts. The CI results on the Validation page come through the same reads,
  so they would be missing as well.
- The network is the one those reads already use. The NetworkPolicy allows
  HTTPS to every public address, and a download goes to the code host's
  artifact storage, as the CI evidence downloads of this site do.

**For an application rollback when the pod runs**, repeat the idle and capacity
checks and restore the `images` entry for
`REGISTRY_PLACEHOLDER/specpulse/specpulse` as infrastructure #2656 left it: the
`digest` line with its provenance comment, and without the comment block that
this pin adds above the entry. Left in place, that block would describe the
image that was rolled back from as the current one. Reverting this pin's change
to `kustomization.yaml` does exactly that. The previous digest is
`sha256:2aecf02152cd0b8567392f78becd6322fe6800faf6792d15b47bdce63d9cfa4b`.
`manifests.yaml` stays: it did not change.

- That image starts and runs on a database that is already at 0038. Its
  `migrate` applies only its own unapplied files and prints
  `database is up to date`, and it never reads `release_policy_file`.
- It ignores the scan results stored with an analysis. Security figures that
  this release calculated stay until that analysis is calculated again, and are
  then empty as before.
- A stopped database needs no resume before this rollback: both images have the
  `specpulse work` commands.
- One command of that image refuses on a database at 0038. Its
  `specpulse history clear` exits 2 and changes nothing, with
  `error: table release_policy_file is not classified for the history clear`.
  It works again when this release or a later one is pinned.

Keep 0038, the 50Gi PVC, the keyring and the saved policy.

**Database recovery is separate, as for the earlier migrations.** Before it
takes a staged `/data/restore.db`, an image compares the copy's migration
history with its own files, and the previous image refuses a history that names
`0038_release_policy`. So after a rollback, a backup taken on 0038 cannot be
restored until this release (publish run 209714) or a later image is pinned
again. A backup taken on 0037, the restore point of this roll included, can be
restored by either image; this release then applies 0038 at its next start. A
restore through the chart resets the row to `unknown`, and the server brings it
up to date again before it serves.

### Deploy the migrations' own init container (application #209, with #205, #210, #212 and #215)

Roll this only after the switch that stops new work, the next section, is
live. The image (specpulse main `e7f24f84`, digest prefix `2aecf021`) is
that release plus these changes, and the pin replaces that release's digest.

- #209 adds the init container `migrate`, which runs
  `specpulse migrate --db /data/specpulse.db`. The order is now `prepare`,
  `backup`, `migrate`, `github-token`, and then the server. No probe watches an
  init container, so a long migration is no longer cut off by the server's
  startup probe.
- #205 adds `serve --role` and `specpulse worker`, which run the pages and the
  scheduler apart. The chart passes no role, so this site runs both in one
  process, as before.
- #210 writes a batch of the code index in one call per table. The rows and
  their order are the same.
- #212 names the two time limits of a Metrics MCP request. Their values are the
  same.
- #215 makes the Metrics MCP review page follow a System theme, and writes one
  line, `Metrics MCP refused: <check>`, to the server's log when these controls
  refuse a request. Its fresh sign-in is for the hosted site only.

#185, documents only, is in the image's history too.

**No migration**: the schema stays `0037_work_state`, so `migrate` runs for the
first time here with nothing to apply. There is no new setting, dependency,
environment variable or Secret key.

`manifests.yaml` changes with this pin: copy it from the commit (step 3 above).
It gains the `migrate` container, and `checksum/scripts` follows a comment in
`backup.sh`. No patch in `kustomization.yaml` names `migrate`; the comment by
the image pin says why.

**The older migration steps stay.** Until this release, the `github-token` init
container applied the pending migrations of this site: the Secret has the key
`github-token`, and `specpulse secret set` migrates first. `serve` migrated as
well, and found nothing to do. Both still do so and now find nothing, because
`migrate` runs before them.

**If a migration fails, the server does not start.** `migrate` then ends with a
status other than 0, and neither `github-token` nor the server starts after it.
Each migration and its record commit in one transaction, so a failed one leaves
nothing of itself, and the ones before it stay. Recreate has already stopped the
previous pod: nothing serves a half-migrated database, and visitors see 503.

Use `no-automerge` to hold the merge. **Before the merge**, in this order:

1. Make the capacity checks above.
2. Confirm that no analysis, lease, pending request, job or unsettled call is
   active, that Recreate will stop the only scheduler and that no
   `/data/restore.db` is staged.
3. Give the users ten minutes' notice, through the operator, and note the time.
   The merge comes no earlier than ten minutes after it: wait out the rest
   before step 6 if steps 4 and 5 were quicker. The `backup` init container
   copies and checks the whole database while nothing serves. That took about
   7 minutes at 3.6 GB (2026-12-22), so expect 8 minutes or more.
4. Take the restore point: a checked copy, by the pod's own backup script.

   ```sh
   kubectl --context admin@ai -n specpulse exec deploy/specpulse -c specpulse -- \
     env SPECPULSE_DB=/data/specpulse.db SPECPULSE_BACKUP_DIR=/data/backups SPECPULSE_BACKUP_KEEP=3 \
     SPECPULSE_BACKUP_LOCK_WAIT=60 sh /opt/specpulse/scripts/backup.sh
   ```

   It names the file, after `copied /data/specpulse.db to` or `unchanged since`.
   The script keeps a new copy only after `PRAGMA quick_check` passed on it, and
   `unchanged since` names a copy that passed it when it was made. If the script
   fails, do not merge. Then take the copy's SHA-256, with the name the script
   gave:

   ```sh
   kubectl --context admin@ai -n specpulse exec deploy/specpulse -c specpulse -- sha256sum /data/backups/<name>
   ```

   Note the name and the SHA-256 in the pull request. The copy is one of the
   three rotating ones and takes the place of the oldest. Make no further copy
   that stays: the site keeps three. Three newer copies rotate this one out,
   the daily one included: see "Keep the restore point" below.
5. Run the read-only check of the first roll of the PostgreSQL preparation,
   below, on the web pod: the `kubectl ... exec` block that prints the newest
   name in `schema_migrations` and one line each for `run_feature_sets` and
   `run_stages`. Keep its output. The first line must be `0037_work_state`.
6. **Immediately before allowing merge**, and not before the ten minutes of
   step 3 have passed, repeat steps 1 and 2.

The `backup` init container then takes its own copy, after the previous server
has stopped. It holds everything written until then, so for a restore it is the
better of the two. When nothing was written since step 4, it keeps the copy of
step 4 and prints `unchanged since`.

**Keep the restore point.** Three copies are kept. Every run of the script that
prints `copied` adds one, and the third such run after step 4 removes that
step's copy (`removed the older copy`, with its name). `unchanged since` adds
none. Each new pod runs the script once, in `backup`:

```sh
kubectl --context admin@ai -n specpulse logs deploy/specpulse -c backup
```

So if this roll fails, **revert the pull request first**, and let nothing else
create a pod: no restart of the rollout, no deleted pod, no other merge into
this directory. The roll's pod is the first after step 4, and the revert's is
the second. If the pod of the revert fails too, stop and tell the operator
before anything creates a third.

**While the pod starts**, look at it and at its init containers:

```sh
kubectl --context admin@ai -n specpulse get pod
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse -o jsonpath='{range .items[*].spec.initContainers[*]}{.name} {.image}{"\n"}{end}'
kubectl --context admin@ai -n specpulse get pod -l app.kubernetes.io/name=specpulse -o jsonpath='{range .items[*].status.initContainerStatuses[*]}{.name} {.restartCount} {.state}{"\n"}{end}'
kubectl --context admin@ai -n specpulse logs deploy/specpulse -c migrate
```

- `get pod` shows `Init:1/4` while `backup` runs, and `Init:2/4` while `migrate`
  runs.
- The second command prints four lines in the order above, each with the
  pinned digest: it reads what the pod was asked to run. The image ID in a
  container's status is the runtime's own and may be another digest, because
  the pin names an index of images: do not compare that one.
- When the pod is `1/1 Running`, the third command prints the same four names.
  Each has the restart count 0 and a `terminated` state with `"exitCode":0`.
- The log of `migrate` is one line, `database is up to date`. `applied:` with a
  name is wrong in this roll: stop and find out which migration it was. Before
  `migrate` has started, the command answers that the container is waiting to
  start.

**After startup** run the check of step 5 again. The first line and the three
values of each table's line are the noted ones: this release has no migration
and rewrites no row. Compare before the next run starts: a run adds rows, and
the digest then differs by design. Ask the switch too, as in the next section:
the first line must be `not stopped`, and `triggers: intact` must follow. Then
verify readiness, the pinned image and the sign-in page, and open the dashboard
and **Runs**. With the theme set to System, the Metrics MCP review page must
have the light or dark colours of the browser.

**If `migrate` fails**, `get pod` shows `Init:Error` and then
`Init:CrashLoopBackOff`. Read the failed attempt and the container's last state:

```sh
kubectl --context admin@ai -n specpulse logs deploy/specpulse -c migrate --previous
kubectl --context admin@ai -n specpulse describe pod -l app.kubernetes.io/name=specpulse
```

Without `--previous` the first command shows the current attempt, often empty.
`OOMKilled` stands only in the second one's output. The kubelet runs `migrate`
again by itself, with a growing pause, until the cause is removed. In the same
pod it does not run `backup` again. After 15 minutes Flux marks the `apps` layer
failed (`timeout` in `clusters/ai/apps.yaml`). It does not stop the pod. In a
later release with a long migration, do not restart or delete the pod while
`migrate` runs: the migration would be rolled back and begin again.

In this roll there is nothing to apply, so a failure is about the database file,
the volume or the container itself. Go back first, and look for the cause
afterwards: revert the **whole** pull request, `manifests.yaml` included. Under
the new manifests the previous image runs the same `migrate` container, and may
fail there in the same way. Flux may first wait for the failed roll, up to that
same timeout. The revert's pod is the second since the restore point was taken:
"Keep the restore point" above says why nothing may create a third.

**For an application rollback when the pod runs**, repeat the idle and capacity
checks and restore only the `digest` line, including its provenance comment, for
`REGISTRY_PLACEHOLDER/specpulse/specpulse` from infrastructure #2652. The
previous digest is
`sha256:847565644080a89a651fd3f22e8c8e1c5619d5db4425e7ecd6f52fa6b8998220`.
That image has the same migration files, so it starts on the database and applies
nothing, and this release stores nothing that it cannot read.

- `manifests.yaml` may stay as this pin has it: the previous image has the same
  `specpulse migrate` command, and it prints `database is up to date` there too.
- With the older `manifests.yaml` the `migrate` container is gone. `github-token`
  and `serve` then apply pending migrations again, as before this release.
  Between these two images none is pending, so both ways end in the same state.
- The previous image has the `specpulse work` commands as well, so a stopped
  database needs no resume before this rollback, unlike in the next section. It
  stays stopped until `work resume`.
- Either image restores a backup taken on 0037. A restore disables Metrics MCP
  and revokes its keys ("Metrics MCP" below).

Keep 0037, the 50Gi PVC, the keyring and the saved policy.

### Deploy the switch that stops new work (application #197, with #206)

Roll this only after the Quality page changes, the next section, are live.
The image is that release plus two changes, and the pin replaces that
release's digest.

- #197 adds the `specpulse work` commands (`stop`, `drain`, `status`, `resume`,
  `interrupt`, `repair`): a switch, stored in the database, that stops
  everything that starts work there, for a move, a restore or a repair, and a
  command that says when the database is drained. **Nothing turns the switch in
  this roll**: the migration seeds it as not stopped. The application's
  `docs/operations.md`, section 16, has the commands and what each refuses.
- #206 redacts a text before it is cut to its length, and looks for stored
  values before token shapes. It changes no schema.

One migration, `0037_work_state`. It creates the table `work_state` with one
row and two triggers on `run_lease`, which refuse a new lease, and another
owner for the lease, while work is stopped. It rebuilds and rewrites no existing
table, so it needs neither time nor space worth planning for.

`manifests.yaml` changes with this pin: copy it from the commit (step 3 above).
The `github-token` init script now keeps the stored token and lets the pod
start when work is stopped, and the pod template's `checksum/scripts` follows.
There is no new setting or Secret key.

Use `no-automerge` to hold the merge. **Immediately before allowing merge**,
make the capacity checks above and confirm that Recreate will stop the only
scheduler, that no analysis, lease, pending request, job or unsettled call is
active and that no `/data/restore.db` is staged.

Run the read-only check of the first roll's section below on the web pod
before the merge and again after startup: the `kubectl ... exec` block that
prints the newest name in `schema_migrations` and one line each for
`run_feature_sets` and `run_stages`.

- Before, the first line is `0036_row_ids`. After, it is `0037_work_state`.
- The first column of both tables is `id` before and after, and the three
  values of each table's line (the row count, the largest row number and the
  digest) are the same: this release rewrites no row of them. Compare before
  the next run starts: a run adds rows, and the digest then differs by design.

After startup ask the switch as well:

```sh
kubectl --context admin@ai -n specpulse exec deploy/specpulse -c specpulse -- specpulse work status \
  --db 'postgresql://specpulse-pg-rw.specpulse.svc:5432/specpulse?user=specpulse_app' \
  --db-password-file /run/specpulse-db/application/password
```

**During the cutover to PostgreSQL this is different.** From SWITCH until `RESUME_OK` the first line is
`stopped since <time>: move to PostgreSQL`, the pages say that work is stopped, and that is expected: the site was
started on PostgreSQL with work stopped on purpose, and the server refuses the application's writes. Work is resumed
by the Job of RESUME alone, after the owner's word, and never by the command of this section:
`docs/runbooks/specpulse-postgresql-cutover.md` applies until `RESUME_OK`, not the ordinary procedure here.

Its first line must be `not stopped`, and it must print `triggers: intact`. It
ends with `not drained` and exit status 1: that is the ordinary state of a site
that works, since 0 means stopped and idle. `kubectl exec` passes that status
on and prints `command terminated with exit code 1`. The check passes by the
two printed lines, not by the exit status: do not run it under `set -e`. Then
verify readiness, the pinned image and the sign-in page, and open the dashboard
and **Runs**: no page may say that work is stopped.

From Git Bash on Windows, a path given directly to `kubectl exec` is rewritten
on the way (MSYS), such as the password file's, and `work status` then finds no
such file; wrapped, as `-- sh -c '<the command>'`, it arrives unchanged.

**A token changed while work is stopped is not stored.** While work is stopped,
`specpulse secret set` writes nothing and exits 3. In the application that
status means only "work is stopped" (its `docs/operations.md`, section 16, and
its tests hold every refused command to it); an unreadable file or a wrong key
ends with another status, and the init container then fails as before. On 3 the
`github-token` init container prints
`github-token: work is stopped; the stored token, if any, is kept` and the pod
starts with the token that the database already holds. `work resume` starts no
init container. So if `github-token` changed in the Secret during a stop,
restart the pod after `work resume`
(`kubectl -n specpulse rollout restart deploy/specpulse`) and read the init
container's log: it must print the new token's fingerprint, not the line above.
Until then the site uses the older token, and if that one was revoked, clones
and CI reads fail with an authentication error.

**Before an application rollback, make sure that work is not stopped.** The two
triggers stay in the database and refuse the lease under every image, and the
previous image has no command that turns the switch back. Only this image can
resume, in a running pod, so do it **before the pull request that restores the
digest is merged**, not after. If `work status` says `stopped`:

```sh
kubectl --context admin@ai -n specpulse exec deploy/specpulse -c specpulse -- specpulse work resume \
  --db 'postgresql://specpulse-pg-rw.specpulse.svc:5432/specpulse?user=specpulse_app' \
  --db-password-file /run/specpulse-db/application/password
```

Then run `work status` again, the command above, and go on only when its first
line is `not stopped`. Then repeat the idle and capacity checks and restore only
the `digest` line, including its provenance comment, for
`REGISTRY_PLACEHOLDER/specpulse/specpulse` from infrastructure #2650. The
previous digest is
`sha256:534a11a7f7f84682d0a7c2fdde2550662cd3395deb7401bbdf756e430d580573`.
`manifests.yaml` may stay as this pin has it: under the previous image the
init script's command never answers 3, and the script then ends as it did
before. That image starts and runs on a database that is already at 0037: its
`migrate()` applies only its own unapplied files, and it never reads
`work_state`. Keep 0037, the 50Gi PVC, the keyring and the saved policy.

**Database recovery is separate, as for the first roll.** Before it takes a
staged `/data/restore.db`, an image compares the copy's migration history with
its own files, and the previous image refuses a history that names
`0037_work_state`. So after a rollback, a backup taken on 0037 cannot be
restored until this release (publish run 208399) or a later image is pinned
again. A backup taken on 0036 can be restored by either image; this release
then applies 0037 at its next start.

### Deploy the Quality page changes (application #195, with #198)

Roll this only after the first roll of the PostgreSQL preparation, the next
section, is live. The image is that release plus two changes, and the pin
replaces that release's digest.

- #195 changes the Quality page only. **Feature sets** sorts by a click on a
  column heading, ends with a **Score** column and opens ordered by it.
  **Quality over time** starts with six pinned sets and holds the feature-set
  picker. A summary tile selects the chart's metric. The All, Capped and
  Incomplete tabs are gone. On every page a help tip opens only for a pointer
  that moves onto its button.
- #198 adds totals of floating-point amounts in Python where they are stored
  or compared with a budget. It rewrites no stored figure. Two totals can
  differ from the former aggregates in their last bits: the spend of a run,
  when a lost call is charged to the run among its own calls, and the cost
  the seats report, when the run's calls differ in cache, model or seat. Both
  are next computed in the next run, where the spend is compared with the
  budget by `<=`. Pages show amounts to the cent.

No migration: the schema stays `0036_row_ids`. The chart and `manifests.yaml`
are unchanged, and the application adds no setting or Secret key.

The same roll applies the backup retention of three rotating copies (owner
decision 2026-12-24; the retention patch in `kustomization.yaml`). That patch
changes the pod template, so both go out in one restart, and the `backup`
init container of this start already rotates with three.

Use `no-automerge` to hold the merge. **Immediately before allowing merge**,
make the capacity checks of **Update to a new specpulse release**, above
(`kubectl -n specpulse get pvc specpulse-data` and `df -h /data` in the web
container). Confirm that Recreate will stop the only scheduler, that no
analysis, lease, pending request, job or unsettled call is active and that no
`/data/restore.db` is staged. Note the **Cost** that **Runs** shows for the
newest finished run.

Run the read-only check of the next section on the web pod before the merge
and again after startup: the `kubectl ... exec` block that prints the newest
name in `schema_migrations` and one line each for `run_feature_sets` and
`run_stages`.

- Before and after, the first line is `0036_row_ids` and the first column of
  both tables is `id`.
- The three values of each table's line (the row count, the largest row
  number and the digest) are the same before and after. This release has no
  migration and rewrites no row.
- A run or a validation that starts after the roll adds rows, and the digest
  then differs by design. Accept a difference only if the row count and the
  largest row number have both grown and a run or a validation that started
  after the roll is shown. Any other difference is a failure: a smaller count
  or largest number, or another digest with the same count. Start no run
  then; the copy that the `backup` init container took at this roll holds the
  rows as they were.

After startup verify readiness, the pinned image and the sign-in page. In
**Quality**, **Feature sets** must open ordered by **Score**, its last column,
and a click on another column heading must sort by that column. **Quality
over time** must show six pinned sets where the period has at least six
scored sets. For #198, **Runs** must show the noted **Cost** for the same run:
that page's total is not one of the changed ones, and a changed total can
differ only past the cent.

For an application rollback repeat the idle and capacity checks and restore
the `images` entry for `REGISTRY_PLACEHOLDER/specpulse/specpulse` as
infrastructure #2647 (`694746aba32bbba787c78c4e9baea83ca8b79502`) left it:
the `digest` line with its provenance comment, and without the comment block
that this release added above the entry (from "This release adds application
#195" to the previous image's digest). The previous digest is
`sha256:5dbffbe60f1c0ca2aea6106813bf123187a80f25d590887003f5519877b52bf0`.
Both images hold the same migration files, so either starts on the database
and either restores a backup taken on 0036. Leave the retention patch in
place: `SPECPULSE_BACKUP_KEEP=3` is no part of the application release and
stays on a re-pin. Keep 0036, the 50Gi PVC, the keyring and the saved policy.

### Deploy the first roll of the PostgreSQL preparation (application #181, #184, #186 to #188, #190, #194)

SQLite stays the only store. The release rewrites statements so that they will mean
the same on PostgreSQL (application issue #168), fixes the run-deadline message (#181)
and applies one migration, `0036_row_ids`. It rebuilds `run_feature_sets` and
`run_stages` with a stored `id` that holds the order their rows were written in.
The rows are the same and the former composite keys stay unique. The chart and
`manifests.yaml` are unchanged.

Use `no-automerge` to hold the merge. **Immediately before allowing merge**, make
the idle and capacity checks of the next section. Run this read-only check on the
web pod before the merge and again after startup.

```sh
kubectl --context admin@ai -n specpulse exec -i deploy/specpulse -c specpulse -- python - <<'PY'
import hashlib, sqlite3
db = sqlite3.connect("file:/data/specpulse.db?mode=ro", uri=True)
db.execute("BEGIN")
print(db.execute("SELECT max(name) FROM schema_migrations").fetchone()[0])
for table, key in (("run_feature_sets", "key"), ("run_stages", "stage")):
    columns = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
    rows = db.execute(f"SELECT rowid, run_id, {key} FROM {table} ORDER BY rowid").fetchall()
    digest = hashlib.sha256(repr(rows).encode()).hexdigest()[:16]
    print(table, columns[0], len(rows), rows[-1][0] if rows else None, digest)
db.close()
PY
```

Each table's line gives its first column, the row count, the largest row number
and a digest of every row's number, run and key in the order of the row numbers.

- Before: `0035_manifest_files`, and the first columns are `run_id`. Note the
  three values of each line. Both tables are ordinary row-number tables, so the
  statement reads them as it stands.
- After: `0036_row_ids`, and the first columns are `id`. The three values of each
  line must be the noted ones. The migration copies each row's number into the
  new column (`INSERT ... (id, ...) SELECT rowid, ...`) and declares it
  `INTEGER PRIMARY KEY`, so afterwards the same statement reads the stored ids:
  an equal digest shows that no row was lost, added or renumbered. Compare before
  the next run starts: a run adds rows, and the digest then differs by design
  (the count and the largest number only grow).

The migration and its record commit in one transaction. After an interrupted
startup, fix the underlying problem and let the same image retry.

After startup verify readiness, the pinned image and the sign-in page. Open the
dashboard, **Runs** and the newest run's detail: its stages must stand in the
order they ran.

For an application rollback repeat the idle and capacity checks and restore only
the `digest` line, including its provenance comment, for
`REGISTRY_PLACEHOLDER/specpulse/specpulse` from infrastructure #2635
(`f759ad0441c529c34f3287ab4b29cbdd41fe0252`). The previous digest is
`sha256:80bb608e26fd88e580f7d373acedbc1b11b014752c24f705fdd5caeceb864792`.
That image starts and runs on a database that is already at 0036: its `migrate()`
applies only its own unapplied files, it writes the two rebuilt tables by column
name, and the stored `id` stands where SQLite's own row number stood. Keep 0036,
the 50Gi PVC, the keyring and the saved policy.

**Database recovery is separate, and the previous image cannot do it.** Running on
the live database and restoring a backup are two things: before it takes a staged
`/data/restore.db`, an image compares the copy's migration history with its own
files, and the previous image refuses a history that names `0036_row_ids`
("unknown or incomplete workspace migration history"). So after a rollback to
the previous image, a backup taken on 0036 cannot be restored until this release
(publish run 207709) or a later image is pinned again. A backup taken on 0035,
before this roll, can be restored by either image; this release then applies 0036
at its next start.

### Deploy the full-width Quality report and index (application #182 and #183)

Flux can replace the web pod as soon as the PR merges. Use `no-automerge`
to hold automatic merge during review. **Immediately before allowing merge**, confirm
that Recreate will stop the only scheduler, that no analysis, lease, pending
request, job or unsettled call is active and that no `/data/restore.db` is staged.
Recheck the next scheduled run and backup space as above. If the checks fail
or a merge is delayed, hold the rollout and repeat the checks. Remove your
hold when the checks pass and the window is clear.

Run this read-only check on the web pod before merge and again after startup.

```sh
kubectl --context admin@ai -n specpulse exec -i deploy/specpulse -c specpulse -- python - <<'PY'
import sqlite3
db = sqlite3.connect("file:/data/specpulse.db?mode=ro", uri=True)
db.execute("BEGIN")
print(db.execute("SELECT max(name) FROM schema_migrations").fetchone()[0])
print([r[1] for r in db.execute("PRAGMA table_info(test_results)")])
print(db.execute("SELECT type, tbl_name FROM sqlite_schema WHERE name='test_results_file' COLLATE NOCASE").fetchall())
print([r[2] for r in db.execute("PRAGMA index_info(test_results_file)")])
db.close()
PY
```

Confirm `test_results` has `set_id`, `file` and `n`. The index and migration
record commit in one transaction. After an interrupted startup, fix the
underlying problem and let the same image retry in either consistent state.

- At `0034_mcp_access` the last two results must be empty. Startup creates the index.
- At `0035_manifest_files` expect one index on `test_results` with columns
  `set_id`, `file`, `n` in order. Startup skips the completed migration.

If the results disagree, stop and investigate before continuing. Avoid manual
schema edits. A checked pre-start backup shows only the state before that startup.

Recreate stops the previous scheduler before the backup init container checks
a copy. The new server applies `0035_manifest_files` at startup. Verify the
index on `test_results(set_id, file, n)`, readiness, the pinned image and the
HTTPS assets. Compare the MCP policy and key records with the checked
pre-start backup without printing credentials. In Quality, check that the
chart spans the width of **Feature sets** and the **Needs attention** card
is gone. Open a row by name to check the evidence and runtime warnings.

For an application rollback, follow the MCP rollback precautions in the
application's `docs/mcp.md`. Block MCP access during the rollback,
repeat the idle and capacity checks and restore only the `digest` line,
including its provenance comment, for `REGISTRY_PLACEHOLDER/specpulse/specpulse`
from infrastructure #2633 (`2b50d0048e60bf22185f83f345fd5cf79eb0e3f0`).
The previous digest is `sha256:ce5a2bfc512033e59e5301e49b649392728f11ec156096c2014916061db4b5a6`.
That image supports the same MCP access schema. It can run with the additive
index in place. Keep 0035, the 50Gi PVC, keyring and saved policy. Verify
readiness, access and key history again before resuming normal traffic.

**Database recovery is separate.** The previous image refuses a staged 0035
backup. Use this release (publish run 206621) or a later image supporting
0035 and follow the MCP recovery procedure. Restoring a database disables MCP and revokes keys.
Never delete the migration row or the index to roll back the UI.

### Verify Quality over time and roll back the release with #178 and #180

After the checked startup backup, confirm the ready pod runs the pinned image.
Check the Quality page assets over HTTPS against that image. In a signed-in test
workspace, select a period with at least five measured sets. Check the median,
25th–75th percentile band and full range. Highlight a row in **Feature sets**,
pin another trace with the searchable list and open **Trace overview**.
Closing the overview and clearing chart pins must leave the row highlighted.

Rolling back to the #179 image removes the new report in #178 and the offline
review helper in #180. First check backup capacity as above. Confirm there is
no staged `/data/restore.db`, active run lease, pending request, job or unsettled
call. In GitOps restore only the `images[0].digest` line from infrastructure
PR #2631 (`d8b6d4d3ffa5bebe5adf141432a94990d4ed51fa`). Its value is
`sha256:a9cfe5c957c26834272aba180482d47820617976bf2fbfb04d602d50dd73faf1`.
Keep schema 0034, the 50Gi volume, keyring and saved access policy. Recreate
stops the only scheduler before the backup. Check readiness and compare the
effective policy and key history with the startup backup.

## Metrics MCP

The private installation serves Streamable HTTP at `https://specpulse.chifor.me/mcp`.
Keep the browser login separate. No keys are issued during deployment. An administrator controls
**Enabled** and **Viewers** in **Settings → Plugins → Metrics MCP**. Use **Configure** to
review the workspace limits. An untouched policy starts with all permissions selected.
Enabling and saving limits use the active session without a second password. Confirm any suspended workspace
keys that can resume. New viewers have no MCP access until both switches are enabled.

Generate and revoke keys in **Settings → Access → Metrics MCP**. **Generate key** immediately
issues a key with the displayed permissions and workspace lifetime. The one-time field clears
on Done, leaving Access or after 60 seconds. Copying is automatic when the browser permits it.
If the response is lost, reload Access and revoke the unused key by fingerprint and creation time.
Do not capture the field or response in screenshots, traces, logs or support requests. The browser
needs the original Origin, Fetch Metadata and X-Specpulse-MCP request header.
An administrator can issue
workspace keys and revoke any key. Viewers can manage their own keys for allowed reports.
Turning off either switch permanently revokes viewer keys. Disabling MCP suspends workspace
keys. Revoke them explicitly when retiring an agent. The keyring and workspace policy must
survive an ordinary upgrade. Check the activation flag, saved limits and existing key records
against the pre-start backup without printing any credentials.
See the application repository's `docs/mcp.md` for client configuration and key rotation.

An upgrade preserves a saved delivery-only policy. For a separately authorized change to all
permissions on a workspace with no key history, first verify the rollout and record the saved
policy digest, revision and key count. Use the supported application command on the web pod
with the observed revision. This command never issues a key.

```sh
kubectl --context admin@ai -n specpulse exec deploy/specpulse -c specpulse -- \
  specpulse mcp allow-all --expected-revision "$revision" \
  --db 'postgresql://specpulse-pg-rw.specpulse.svc:5432/specpulse?user=specpulse_app' \
  --db-password-file /run/specpulse-db/application/password
```

Verify the `allow-all` audit event, the incremented revision and the full permissions list.
All other policy fields and the key count must be unchanged. The command refuses a stale
revision, a different selection or any previous issuance. Use Settings for subsequent changes.
An image rollback to #177 retains the saved policy, the 50Gi PVC, schema 0034 and keyring.
The older UI uses password confirmation and file downloads. Reverting an image does not
revoke keys or undo a separately authorized change to the saved policy.

- Keep `metrics-mcp.sops.yaml` encrypted with the cluster SOPS rule. Its Secret holds only
  `keyring.json`, mounted read-only on the web container. Keep it separate from the data PVC,
  database backups and credentials used by other integrations. Never log headers, bodies or keys.
- Before rollout and again on the replacement pod, verify `runAsUser`, `runAsGroup` and `fsGroup`
  are all 10001. The Secret file uses 0440 (decimal 288). Check readability as the app user and
  verify the mount is read-only without displaying the file. Do not mount it on init containers.
- The proxy CIDR covers rotating pod IPs. Check every running edge-proxy IP is in range.
  Require a ClusterIP service and a single ingress grant for pods matching both namespace
  `edge` and label `app.kubernetes.io/name=edge-proxy`, on TCP 8000. Check NetworkPolicy,
  CiliumNetworkPolicy and cluster-wide policies for any additional ingress grants. Verify
  enforcement on the actual endpoint with `cilium-dbg endpoint get <id>` on its node.
  Check realized ingress enforcement and the TCP selector. Exclude other workload identities
  from both port-specific and unrestricted allowances. The reserved host identity handles node
  health checks. Stop rollout if enforcement cannot be confirmed. When changing ingress policy
  or CNI, verify a non-edge workload is denied by the cluster's network policy checks.
  Caddy must preserve Host and Authorization and overwrite X-Real-IP and X-Forwarded-Proto.
  Keep the LAN admin restriction. A plain unauthenticated POST should return 401 with a Bearer
  challenge and no session cookie. GET should return 405. A 403 indicates origin or proxy issues.
  A 404 indicates the plugin is unavailable. Check the keyring mount and startup configuration.
- For emergency shutdown set `SPECPULSE_MCP_DISABLED` to `"1"` via GitOps in the
  `specpulse` container's Deployment environment patch in
  `kubernetes/apps/apps/specpulse/kustomization.yaml`. Both #173 and #169 honor this
  setting. Confirm that the rollout completes and that `/mcp` returns 404.
  Before any restore stop schedulers, block agent access and preserve the current database.
  Use the checked restore script from the same release as the image. An older image without
  the matching restore helper can make routine backups but will refuse the restore.
  The helper retains all previous blocks from the uploaded copy, adds
  every restored key epoch and revokes all keys. Revocation and history clearing retain key
  rows. A malformed block list stops the restore. Replace the external epoch with a fresh random value in the
  encrypted keyring even when restoring an older database. Confirm all old keys are revoked and
  the workspace is disabled before removing the shutdown override. Re-enable and reissue only
  after reviewing permissions. Never drop the extra tables or revert to a stale keyring.

### Rollback from #177 to #173 on schema 0034

Images from #175 onward, including #177, check the staged backup's migration history and
MCP schema before a restore. An invalid upload stays available and the current database stays
in place. Never downgrade to bypass a restore check. Use a verified workspace copy and
the current restore procedure.

For an application rollback without a restore, confirm that `/data/restore.db` is absent.
Check the run lease, calls, queues and backup capacity as for an upgrade. Retain the 50Gi
volume, schema 0034, chart, keyring and saved policy. Re-pin the #173 image via GitOps
using `sha256:a6fa832108e0e5c5cdad6915c86f6dd4291cb665edad762754d99e4599922571`.
The infrastructure commit for PR #2628 is `efca547ee68f39a7625f1fe423bb36ad0a68df42`.
Recreate stops the only scheduler before the checked backup. Confirm readiness,
the effective access policy
and key history afterward. The #173 confirmation can incorrectly say nothing changed
after a permission change. Reload Settings and check the saved switches.

### Rolling back after schema 0034

Prefer a forward fix. Never serve a database upgraded to 0034 with any image older than
#173. These images cannot enforce viewer ownership. The previous #169 binary can read
the additive schema but predates the Quality fix in #171 and can incorrectly count
withdrawn verification evidence as current.

If rollback is unavoidable, block access, use the emergency shutdown above and stop all
writers and schedulers. Confirm the lease, calls and queues are clear. Preserve the current state
separately. Check backup space and keep the 50Gi PVC. Verify the pre-upgrade 0033 copy
offline, including its migration history and MCP schema. The #173 startup script does
not include the full staged schema checks. For an isolated recovery, pair the verified
pre-upgrade copy with the #169 image and rendered chart pinned in this repository at
`367e8f1800ed46cc704665fa1de55891d1d97d95` (PR #2618). Keep the emergency shutdown
override in place throughout recovery. Follow the restore procedure above,
including fresh epoch rotation. Reconcile later results, withdrawals, configuration and
revocations before restoring service. Keep MCP blocked until a compatible release is
running and the policy and key history have been verified.

### Restore rehearsal for schema 0034

On 2026-12-23 the published #173 image (run 205292) ran the chart backup script as UID
10001 with a read-only root, no network and an isolated synthetic database. The #169 image
created an enabled workspace with custom limits and a working key. The pre-start copy retained
0033. Migrating to 0034 preserved the key, grants, limits and activation with viewers off. After
opting in, the new reader accepted a personal key. The #169 binary opened the upgraded schema
and verified the workspace key but rejected the personal key.

The #173 script restored each of the 0033 and 0034 copies separately. Both passed integrity
and foreign-key checks. The restored workspace was disabled, the previous epoch was blocked
and the old keys failed authentication even when access was turned back on.

In a separate isolated recovery the 0033 copy passed the offline schema checks from #175.
The matching #169 image and chart restored the saved limits, disabled MCP, blocked the old
epoch and revoked the key. Integrity and foreign-key checks passed.

### Restore rehearsal for schema 0033

On 2026-12-22, the published #167 image from run 204418 ran the chart's `backup.sh` as
UID/GID 10001, with a read-only root filesystem, no network and disposable synthetic data.
The [restore helper](https://git.chifor.me/cchifor/specpulse/src/commit/0ef985fae57475a65ee7b32c56dc2c49d9afb512/src/specpulse/server_plugins/metrics_mcp/restore.py)
checks for migration 0033 before touching MCP tables. For a migrated copy, `prepare()` uses
`with conn` to commit the configuration changes and revocations together before returning.
The caller closes the connection before moving the copy into place.

Repeat these checks when changing restore code. Wait for the script process to exit and use
a **fresh SQLite connection** to verify each installed file.

1. The published #163 image created a schema 0032 upload. The #167 script restored it over a
   synthetic 0033 database, backing up the current database first. Before running migrations,
   the installed file passed `integrity_check`, held 0032 and had no MCP tables. Applying 0033
   then produced a disabled workspace with zero keys.
2. A 0033 upload contained one prior block without a corresponding key, one active key from
   another epoch and source generation 7. After restore the installed file had both epochs
   blocked, one retained key with a revocation timestamp, access disabled and generation 7.
   Restoring another copy with no key rows retained both blocks.
3. A malformed block list stopped the restore. The live file stayed byte-identical and the
   upload was retained. The #163 binary paired with the newer script also refused a restore
   cleanly while remaining able to take a routine backup.

## PostgreSQL instance

`specpulse-pg` is the PostgreSQL server that holds this site's data (application issue #168) since the cutover
(`docs/runbooks/specpulse-postgresql-cutover.md`). The old file `/data/specpulse.db` is not read any more. **A start on
that file shows old data that looks healthy**: go back only by the cutover runbook.

With a nightly dump, a loss of the instance loses up to a day of data. That is the same class as today's daily backup of
the SQLite file.

**After a way back from the cutover the site is on its file again, and the server is not empty.** Its database
`specpulse` holds the copy that the move made, the users and the stored secrets included, and the nightly dump exports
it every night. Nothing uses it and nothing clears it: another move goes into a new database, and taking the first one
away is the owner's act, in a reviewed pull request (`docs/runbooks/specpulse-postgresql-cutover.md`, "The ways back").

**The recovery point, as it stands for the cutover:**

- Nightly dumps, and nothing newer. The way to lose less is WAL archiving with recovery to a point in time:
  infrastructure issue #2735. Until then a lost server loses everything since the last complete dump.
- The cutover reads one dump back before the site may write: `docs/runbooks/specpulse-postgresql-cutover.md`, "The
  restore rehearsal". That restore is on the same server. It proves the path of dump and restore, not the loss of the
  whole server.
- **"If the whole server is lost" (below) was never rehearsed.** Its steps marked *(to verify in the rehearsal)* still
  rest on how the CNPG operator is known to behave. A rehearsal of it deletes the server's `Cluster` object, so it
  cannot be made on the instance once the site uses it: it needs a second, empty instance, in a reviewed change of its
  own.

| What | Where |
|---|---|
| Server | `pg-cluster.yaml`: CloudNativePG `Cluster` `specpulse-pg`, namespace `specpulse`, **one** instance, no standby and no failover. 40Gi on `qnap-iscsi`, 2Gi memory. |
| Database | `specpulse`, encoding UTF8, collation and character type C. The application refuses any other. |
| Owner's role | `specpulse_owner`, for migrations and the dump. The operator generates its password into the Secret `specpulse-pg-app`. In spite of its name, that Secret is **not** the application's. |
| Application's role | `specpulse_app`. Its password is in the Secret `specpulse-pg-role-app`, which external-secrets makes once from a generator (`pg-role-app.yaml`). It has no right on any table until the application's migration gives it. |
| Network | `pg-networkpolicies.yaml`: the application and the dump on 5432, the CNPG operator on 8000, Prometheus on 9187. Nothing else. |
| Dumps | `pg-dump-cronjob.yaml`: nightly at 23:00 UTC, the newest 7 complete ones, on the volume `specpulse-pg-dumps` (20Gi). Velero's daily copies that volume at 02:00 and `rclone-offsite` takes it off site at 04:00. Velero skips the server's own volume. |

**Never raise `instances` alone.** The application is opened for a server without a standby. A standby needs an
application step and more network rules.

### Check that it is healthy

```sh
kubectl --context admin@ai -n specpulse get cluster specpulse-pg
kubectl --context admin@ai -n specpulse get cluster specpulse-pg -o jsonpath='{.status.managedRolesStatus}{"\n"}'
pod=$(kubectl --context admin@ai -n specpulse get pod -l cnpg.io/cluster=specpulse-pg,cnpg.io/instanceRole=primary -o name); echo "$pod"
kubectl --context admin@ai -n specpulse exec -i "$pod" -c postgres -- psql -X -At <<'SQL'
SELECT datname, pg_encoding_to_char(encoding), datcollate, datctype, datlocprovider, pg_get_userbyid(datdba)
  FROM pg_database WHERE datname LIKE 'specpulse%' ORDER BY 1;
SELECT count(*) || ' physical slots' FROM pg_replication_slots WHERE slot_type = 'physical' AND NOT temporary;
SELECT rolname, rolcanlogin, rolconnlimit FROM pg_roles WHERE rolname LIKE 'specpulse%' ORDER BY 1;
SELECT datname, pg_size_pretty(pg_database_size(datname)) FROM pg_database WHERE NOT datistemplate;
SQL
kubectl --context admin@ai -n specpulse exec "$pod" -c postgres -- df -h /var/lib/postgresql/data
```

- The cluster shows 1 instance, 1 ready, `Cluster in healthy state`.
- `specpulse_app` is under `reconciled`. Under `cannotReconcile`, or absent: the Secret `specpulse-pg-role-app` is
  missing. Look at `kubectl --context admin@ai -n specpulse describe externalsecret specpulse-pg-role-app`.
- The queries print `specpulse|UTF8|C|C|c|specpulse_owner`, then `0 physical slots`, then `specpulse_app|t|80` and
  `specpulse_owner|t|-1`. After a restore the first query prints a line for each database. With other values in such a
  line, or a slot, do not cut over: the application would refuse it.

Alerts:

- `SpecpulsePostgresPodCountLow`: the instance has not been ready for 10 minutes, or is gone.
- `CNPGVolumeNearlyFull`: its volume is over 85% full.
- `PostgresMetricsMissing` and `PostgresMetricsTargetDown`: it runs, but its metrics do not arrive.
- `SpecpulsePgDumpStale`: no dump has succeeded for 26 hours. On a new instance it waits 26 hours from the making of the
  CronJob, so that the first night can pass.
- `SpecpulsePgDumpFailed`: the newest scheduled dump failed. A failed dump by hand raises only the stock `KubeJobFailed`.

### If the application's password is made anew

The password is made once and never refreshed. If the ExternalSecret or its Secret is deleted and comes back, it is a
**new** password. The CNPG operator takes it over from the Secret (its label asks for that), and the application reads the
same Secret. To verify, because the cutover decides how the application gets the file:

- Mounted straight from the Secret: no restart. The application reads its password file again for every new connection,
  and a direct connection that is refused retries for up to 150 seconds, while the kubelet brings the new file.
- Copied at the start of the pod, as the `prepare` init container copies `router-key`, or mounted with `subPath`: the pod
  keeps the old password, and every new connection is refused. Then restart it:
  `kubectl --context admin@ai -n specpulse rollout restart deploy/specpulse`.

Connections that are open stay open in both cases.

### Run a dump by hand, before a release that carries a migration

```sh
job=specpulse-pg-dump-hand-$(date -u +%Y%m%d%H%M%S)
kubectl --context admin@ai -n specpulse create job --from=cronjob/specpulse-pg-dump "$job"
kubectl --context admin@ai -n specpulse wait --for=condition=complete --timeout=60m "job/$job"
kubectl --context admin@ai -n specpulse logs "job/$job"
```

It succeeded only if `wait` answers `condition met` **and** the last line of the log is `DUMP_OK /dumps/<time>`. A failed
Job leaves `wait` standing until its timeout, so look at the log from a second terminal. After any other end, do not
merge the release: nothing was published, and the older dumps are untouched.

Then check the files, and note the directory's name in the pull request:

```sh
kubectl --context admin@ai -n specpulse exec deploy/specpulse-pg-dumps-holder -- \
  sh -c 'cd /dumps/<time> && cat COMPLETE && sha256sum -c SHA256SUMS && ls -l'
```

A dump by hand counts as one of the 7 and so removes the oldest. It is off the volume only after the next Velero daily.
With under 4 GiB free, a dump first removes the oldest complete ones, down to two, and says so in its log
(`low on space`). If you see that, an old database waits to be dropped (below), or the volume is too small.

How the 20Gi last, at 2 GB per database (an estimate, check the first real dump): with one database, 7 kept and 1 being
written are 16 GB. With two, a night is 4 GB, 7 do not fit, and the rule above settles at **4 dumps**, 18 GB at the most.
So while two databases are there, you can go back about 4 nights and not 7.

### Restore a dump into a new database

**Forbidden: `pg_restore --clean`, or any load into the database that the dump came from.** The application's gate knows a
restored database by the server and the database it was opened in. In the same database both still match, so it would
admit the old state without a word: ended sessions, revoked keys and spent budget would be valid again. Always load into
a **new** database.

**Restoring the wrong file loses writes without any error.** A dump holds one file for each database of the server. After
a first recovery the application runs on `specpulse_r1`, say, and the old `specpulse` may still be there: then
`specpulse.dump` in every later dump is the state from before that recovery. It loads cleanly, and every write since is
gone. So find the database that the application uses, and restore the file with that name.

1. Look. This only reads:

   ```sh
   k() { kubectl --context admin@ai -n specpulse "$@"; }
   pod=$(k get pod -l cnpg.io/cluster=specpulse-pg,cnpg.io/instanceRole=primary -o name); echo "$pod"
   k get deploy specpulse -o yaml | grep -oE "postgresql://[^\"' ]+" | sort -u
   k exec -i "$pod" -c postgres -- psql -X -At <<'SQL'
   SELECT 'on the server: ' || datname || ', ' || pg_size_pretty(pg_database_size(datname))
     FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres' ORDER BY datname;
   SELECT 'application connected to: ' || datname, count(*) FROM pg_stat_activity
     WHERE usename = 'specpulse_app' GROUP BY datname;
   SQL
   k exec deploy/specpulse-pg-dumps-holder -- sh -c \
     'cd /dumps && for d in [0-9]*; do if [ -f "$d/COMPLETE" ]; then echo "$d:" $(cd "$d" && echo *.dump); fi; done'
   ```

   - The **active** database is the name in the application's locator, `postgresql://<host>/<database>?user=<role>`,
     which the third line reads from the Deployment. It must print exactly one. The same name is in Git, in
     `kubernetes/apps/apps/specpulse/`.
   - Before the cutover it prints nothing, and the only database is `specpulse`. After the cutover nothing, or two, is no
     answer: do not guess, find the name in Git.
   - If the application still runs, its connections must be in the same database.

2. Set the names, once. No later command holds a name of its own.

   ```sh
   ACTIVE='<the active database>'
   DUMP='<time>'
   NEW='specpulse_r<n>'
   ```

   - `DUMP`: the newest complete dump, the last line of the list. Take an older one only when the newest already has the
     damage. Its line must name `<ACTIVE>.dump`. If it does not, stop: no dump holds what was written since the last
     recovery, and another file in it is not a substitute. Tell the owner.
   - `NEW`: `<n>` is one more than the highest number on the server **and** in the list of dumps, `specpulse_r1` at first.
     Never use a dropped name again: the old dumps have a file with that name.

3. Stop the application. Check that the server's volume has room for one more database (`df` as in the health check) and
   check the dump. The last line is the file that will be loaded:

   ```sh
   k exec deploy/specpulse-pg-dumps-holder -- sh -c \
     'cd "/dumps/$1" && cat COMPLETE && sha256sum -c SHA256SUMS && ls -l "$2.dump"' sh "$DUMP" "$ACTIVE"
   ```

4. Make the new database. A name that the server already has is refused, and nothing is changed:

   ```sh
   k exec -i "$pod" -c postgres -- psql -X -v ON_ERROR_STOP=1 -v new="$NEW" <<'SQL'
   CREATE DATABASE :"new" OWNER specpulse_owner TEMPLATE template0 ENCODING 'UTF8' LOCALE_PROVIDER libc LOCALE 'C';
   SQL
   ```

5. Load it. It is one transaction: it ends with exit 0, or nothing was loaded.

   ```sh
   set -o pipefail
   k exec deploy/specpulse-pg-dumps-holder -- cat "/dumps/$DUMP/$ACTIVE.dump" |
     k exec -i "$pod" -c postgres -- pg_restore --no-owner --no-privileges --role=specpulse_owner \
       --single-transaction --exit-on-error -d "$NEW"; echo "exit $?"
   ```

6. The load brings no rights, on purpose. The application's own `migrate`, run as the owner on the new database with the
   roles named, gives them again. How it is run here comes with the cutover's change.
7. > **PLACEHOLDER, to be completed by the cutover's change: after a restore, the product needs one step as the owner**,
   > in the new database.
   >
   > ```sql
   > BEGIN; SELECT sp.write_gate(5000); SELECT sp.admit_reconciled(); COMMIT;
   > ```
   >
   > Until then the application refuses the database. **Every sign-in and key ends with it:** people sign in again, and
   > keys are issued again.

8. **Check the dumps' volume. Do not start the application before this prints `CAPACITY_OK`.** From tonight each dump holds
   two databases. The last number is how many the server has now, the new one included (the first step's list, plus one):

   ```sh
   k exec deploy/specpulse-pg-dumps-holder -- sh -c '
     need=$(( $(stat -c %s "/dumps/$1/$2.dump") * $3 / 1048576 + 1 ))
     free=$(df -Pm /dumps | awk "NR==2{print \$4}")
     echo "a dump of $3 databases: about $need MiB; free: $free MiB"
     if [ "$need" -lt 4096 ] && [ "$need" -lt "$free" ]; then echo CAPACITY_OK; fi' sh "$DUMP" "$ACTIVE" 2
   ```

   Under 4096 MiB, because that is what the dump makes room for by itself. Without `CAPACITY_OK`, raise the volume's
   size in `pg-dump-cronjob.yaml` first (it grows online and never shrinks). If a dump needs 4096 MiB or more, raise the
   script's 4096 in the same change. Otherwise the nights to come can end without a dump.
9. Set the database in the application's locator in Git to the new name, and start the application.
10. Finish with the next section. Two databases are for days, not for weeks.

### Drop the old database after a restore

Until this is done both databases are dumped every night, and both take room on both volumes. Drop the old one when all
three hold:

- the application runs on the restored database: the first step's commands show its name in the locator, and the
  application's connections in it only;
- one complete dump that holds it exists, made after the application started on it. Run one by hand (above). Its log has
  a line with the new name and ends with `DUMP_OK`;
- the owner agrees. **What it gives up:** the old state then exists only in the dumps from before, and new dumps
  push those out within days. For longer, copy one of those dumps elsewhere first.

```sh
ACTIVE='<the database in the locator now>'
OLD='<the database to drop>'
DUMP='<time of the dump by hand>'
[ "$OLD" != "$ACTIVE" ] &&
  k exec deploy/specpulse-pg-dumps-holder -- sh -c \
    'cd "/dumps/$1" && cat COMPLETE && sha256sum -c SHA256SUMS && ls -l "$2.dump"' sh "$DUMP" "$ACTIVE" &&
  k exec -i "$pod" -c postgres -- psql -X -v ON_ERROR_STOP=1 -v old="$OLD" <<'SQL'
DROP DATABASE :"old";
SQL
```

It prints `DROP DATABASE`. Anything else dropped nothing: the two names are equal, the dump does not hold the active
database, or something is still connected to the old one. Find out what, and never add `FORCE`.

### The dump refuses a server without the application's data

A new server has an empty database `specpulse`. Dumped every night, it would push out every dump from before within a
week, and each run would be a success. So the first dump that holds a database that the application was opened on
(`sp.state.was_open`) leaves the file `/dumps/.application-data`. From then on, a run that finds no such database ends
with this line, publishes nothing and removes nothing, and `SpecpulsePgDumpFailed` fires:

```text
FATAL: no database here holds the application's data, and earlier dumps do: nothing published, nothing removed
```

The answer is the next section. **Never remove the file to make the job green:** the dumps it protects are then the only
copy of the data, and the job would replace them with empty ones. It goes for one reason only: the owner has decided that
the data in all dumps is given up, for example because the site starts empty again. The dumps' volume is writable for the
dump's own pod only, so the command borrows that:

```sh
k() { kubectl --context admin@ai -n specpulse "$@"; }
k create job --from=cronjob/specpulse-pg-dump specpulse-pg-dump-unmark --dry-run=client -o yaml |
  kubectl patch --local -f - --type=json -o yaml -p \
    '[{"op":"replace","path":"/spec/template/spec/containers/0/args","value":["rm -v /dumps/.application-data"]}]' |
  k create -f -
```

### If the whole server is lost

This is the case when the volume of the one instance is gone or cannot be read. **Nothing repairs it by itself.** The
CNPG operator makes a database (`bootstrap.initdb`) only for a new `Cluster` object. The old object is still there, Flux
never deletes it, and there is no second instance to copy from. So the object is deleted by hand and Flux makes it again.
Every deletion here is the cluster operator's own act, with the owner's word.

**While the site's move to PostgreSQL is under way, from the merge of MOVE until `RESUME_OK`, nothing of this section
is done before `BACK_OK`.** The way back needs what these steps take away: with the `Cluster` go the Secrets that the
back Job mounts, and a suspended `apps` keeps the site from going to 0 replicas. A new, empty server also has no record
to count a loss from. `docs/runbooks/specpulse-postgresql-cutover.md`, "The ways back".

Steps marked *(to verify in the rehearsal)* rest on how the CNPG operator is known to behave, and were not tried here.

1. **Suspend the dump, before anything else**, and leave the dumps alone. Another field manager than kubectl's own,
   because Flux takes back what `kubectl` wrote:

   ```sh
   k() { kubectl --context admin@ai -n specpulse "$@"; }
   k patch cronjob specpulse-pg-dump --type=merge -p '{"spec":{"suspend":true}}' --field-manager=specpulse-runbook
   k get cronjob specpulse-pg-dump -o jsonpath='{.spec.suspend}{"\n"}'
   k exec deploy/specpulse-pg-dumps-holder -- sh -c 'cd /dumps && ls -d [0-9]*/COMPLETE'
   ```

   The second command prints `true`. A run that is under way is not stopped: wait until its Job has ended. Look again
   after step 4. The third lists the complete dumps: write the newest down. `SpecpulsePgDumpStale` fires after 26 hours;
   that is right while the dump is suspended. If the dumps' volume is lost too, bring it back from Velero first.

2. Pause Flux for the layer `apps`, so that it does not make the new object while the old one is still going.
   **This pauses reconciliation only: every running application keeps serving.** It is no outage.
   - Tell the operator before the suspend, and hold every merge that touches `kubernetes/apps/apps/**` until the resume
     of step 4: a merge made meanwhile is applied only then.
   - Keep the window to the minimum: steps 3 and 4 follow at once, and the resume comes before the restore.
   - If a smaller Flux unit than `apps` holds only `specpulse-pg`, suspend that one instead. Today there is none.

   ```sh
   kubectl --context admin@ai -n flux-system patch kustomization apps --type=merge -p '{"spec":{"suspend":true}}' \
     --field-manager=specpulse-runbook
   ```

3. Delete the `Cluster` and what is left of its volume's claim. **Never `specpulse-pg-dumps`.**

   ```sh
   k delete clusters.postgresql.cnpg.io specpulse-pg
   k delete pvc specpulse-pg-1 --ignore-not-found
   k get clusters.postgresql.cnpg.io,pvc,secret -o name | grep specpulse-pg
   ```

   Repeat the last command until it prints these two and nothing else *(to verify in the rehearsal)*:
   `persistentvolumeclaim/specpulse-pg-dumps` and `secret/specpulse-pg-role-app`.

   - `specpulse-pg-app`, the owner's password, belongs to the `Cluster` object, so Kubernetes deletes it with the object
     and the operator makes a new one with a **new** password *(to verify in the rehearsal)*. The dump reads it at the
     start of each run and needs nothing. Whatever else holds a copy, such as the application's migration, needs the new
     one. Wait until the old Secret is gone: made too early, the new `Cluster` could take over the old Secret just before
     it is deleted.
   - `specpulse-pg-role-app`, the application's password, belongs to its ExternalSecret. It stays, and the new server
     gets the same password from it.
   - The storage class keeps the old volume (`Retain`). Do not delete it before the owner agrees: it may be all there is
     of the day since the last dump.

4. Let Flux go on **as soon as the `Cluster` and its claim are gone, before the restore**, and wait for the new server:

   ```sh
   kubectl --context admin@ai -n flux-system patch kustomization apps --type=merge -p '{"spec":{"suspend":false}}' \
     --field-manager=specpulse-runbook
   flux --context admin@ai get kustomizations apps
   k wait --for=condition=Ready clusters.postgresql.cnpg.io/specpulse-pg --timeout=20m
   k get cronjob specpulse-pg-dump -o jsonpath='{.spec.suspend}{"\n"}'
   ```

   The second command must come to `Ready True` on the current revision of `main`, not suspended: repeat it until it
   does, and tell the operator that merges may go on.
   Flux makes the object within 10 minutes. `NotFound` from the third command means not yet: repeat it. Then run the
   health check above. The new server has the roles and an **empty** `specpulse`, and its instance is `specpulse-pg-1`
   again *(to verify in the rehearsal)*. The last command must still print `true`.

5. Restore from the newest complete dump, as "Restore a dump into a new database" says. The active database is the one
   that the locator in Git names. The new server does not have it, or has only the empty `specpulse`: that is right here,
   the dump has its file. `NEW` is again a number that no dump has.
6. When the application runs on the restored database and its pages show the data, run a dump by hand (above; it works
   while the CronJob is suspended). It must end with `DUMP_OK` and hold the new name. Then drop the empty `specpulse`
   as "Drop the old database after a restore" says.
7. Only now resume the dump. The second command prints `false`:

   ```sh
   k patch cronjob specpulse-pg-dump --type=merge -p '{"spec":{"suspend":false}}' --field-manager=specpulse-runbook
   k get cronjob specpulse-pg-dump -o jsonpath='{.spec.suspend}{"\n"}'
   ```

## Preflight counts before the PostgreSQL design is fixed

Run this once. The two counts (`scripts/specpulse-preflight/`) only read, and print counts with table and column names:
never a value, a path or a row id. Run them on a **backup copy**, never on `/data/specpulse.db`. Each opens its file
read-only and immutable (`--at-rest`: no lock, no other file created) and refuses a file with a `-wal`, `-shm` or
`-journal` beside it.

1. Check that no analysis is running (**Runs**), and the backup space as in "Update to a new specpulse release". A new
   copy rotates out the oldest of the three.
2. Make a checked backup copy (the pod's own backup script):

   ```sh
   kubectl --context admin@ai -n specpulse exec deploy/specpulse -c specpulse -- \
     env SPECPULSE_DB=/data/specpulse.db SPECPULSE_BACKUP_DIR=/data/backups SPECPULSE_BACKUP_KEEP=3 \
     SPECPULSE_BACKUP_LOCK_WAIT=60 sh /opt/specpulse/scripts/backup.sh
   ```

   It names the file, after `copied /data/specpulse.db to` or `unchanged since`.

### In the pod (no data leaves the volume)

3. From this repository's root, run both counts on that file. The scripts go in on stdin; nothing is written:

   ```sh
   FILE=/data/backups/specpulse-<UTC time>.db
   kubectl --context admin@ai -n specpulse exec -i deploy/specpulse -c specpulse -- \
       python -I - --compressed --at-rest --limit-seconds 1800 "$FILE" < scripts/specpulse-preflight/nul_count.py
   echo "nul_count exit $?"
   kubectl --context admin@ai -n specpulse exec -i deploy/specpulse -c specpulse -- \
       python -I - --at-rest "$FILE" < scripts/specpulse-preflight/p4_over_limit.py
   echo "p4_over_limit exit $?"
   ```

   Expect some minutes for the first and 10 to 20 for the second on a 6 GB file with a cold cache (not measured; an
   earlier form of it, with fewer counts, took 6 on a synthetic file). If the second ends `NOT FINISHED` at its limit of
   30 minutes, run it again with `--limit-seconds 3600`. They read the backup file from the same volume the server uses, so pages may be slower
   meanwhile; the server's own file is not opened.

**An interrupted run may go on.** Without a terminal, Ctrl-C or a dropped connection ends only your `kubectl`: the
script in the pod normally runs on until it finishes or reaches `--limit-seconds` (1800 s for both), still reading
the volume and using the server container's memory. The output and exit code of an interrupted `exec` are **not a
result**. Before you run again, wait out the limit, or look for it (no output means none runs):

```sh
kubectl --context admin@ai -n specpulse exec deploy/specpulse -c specpulse -- \
  python -I -c 'import glob
for f in glob.glob("/proc/[0-9]*/cmdline"):
    try: a = open(f, "rb").read().split(b"\0")
    except OSError: continue
    if b"--at-rest" in a: print(f.split("/")[2], b" ".join(a).decode(errors="replace"))'
```

and stop it (the script then ends with exit 2):

```sh
kubectl --context admin@ai -n specpulse exec deploy/specpulse -c specpulse -- \
  python -I -c 'import glob, os, signal
for f in glob.glob("/proc/[0-9]*/cmdline"):
    try:
        if b"--at-rest" in open(f, "rb").read().split(b"\0"): os.kill(int(f.split("/")[2]), signal.SIGTERM); print("stopped", f.split("/")[2])
    except OSError: continue'
```

**Memory.** The scripts run inside the server container and count against its limit (2Gi). Measured on synthetic
files, peak resident size of `nul_count.py`: about 15 MiB, plus about four times the largest single value it
decompresses (281 MiB with values of 64 MiB), plus under 1 KiB for each chunk of the current snapshot and each row
with a finding (160 MiB with 200,000 of both). The largest value in production is not known. `p4_over_limit.py`
holds counts, the stored sources settings and one value at a time; SQLite sorts in memory the report paths of 1,000
bytes or more, or holding U+0000 or U+FFFD, to group them. Do not run beside an analysis (step 1).

### On a fetched copy (when the pod must not carry the read)

3. Fetch the file. It holds production data: keep it private. Both checksums must match.

   ```sh
   FILE=/data/backups/specpulse-<UTC time>.db
   DIR="$HOME/specpulse-preflight"; mkdir -m 700 "$DIR"
   (umask 077; kubectl --context admin@ai -n specpulse exec deploy/specpulse -c specpulse -- cat "$FILE" > "$DIR/specpulse.db")
   kubectl --context admin@ai -n specpulse exec deploy/specpulse -c specpulse -- sha256sum "$FILE"
   sha256sum "$DIR/specpulse.db"
   ```

   Then, from this repository's root (no network, read-only mount, your own unprivileged user; not as root):

   ```sh
   docker run --rm -i --network none --user "$(id -u):$(id -g)" -v "$DIR":/copy:ro python:3.13-slim \
       python -I - --compressed --at-rest --limit-seconds 1800 /copy/specpulse.db < scripts/specpulse-preflight/nul_count.py
   echo "nul_count exit $?"
   docker run --rm -i --network none --user "$(id -u):$(id -g)" -v "$DIR":/copy:ro python:3.13-slim \
       python -I - --at-rest /copy/specpulse.db < scripts/specpulse-preflight/p4_over_limit.py
   echo "p4_over_limit exit $?"
   ```

   Delete the fetched copy afterwards: `rm -r "$DIR"`.

### What to send back

The **whole output** of both, with the two exit lines. It holds counts and table and column names only. Exit 0 means
nothing found. **Exit 1 is a result, not a failure**: something was found. Exit 2 is an error or an unfinished run; send
that too. In the `summary:` line, `expected_tables` and `expected_columns` should be complete.

A line of `p4_over_limit.py` is `table|column|what is counted|number`. A `NOT LOOKED` line names tables or columns that
were not there, statements that failed, or settings that could not be read (a repository URL that is not of the form
the product accepts included); those counts were not taken, the others were, and the exit is 2. It counts:

- **Bytes over a limit**, each also "only once U+0000 is written as U+FFFD":
  - 1200: `ci_case_names.classname`, `.name`; `ci_report_entries.path`
  - 1024: `chunk_signals.value`, `.path`; `path` of `file_index`, `file_chunks`, `snapshot_files`, `run_churn`,
    `run_commit_files`, `spec_changes`, `spec_docs`, `test_declarations`, `test_inventory_files`, `quality_file_facts`,
    `quality_line_facts`; `requirements.doc_path`; `workflow_key` of `ci_runs`, `ci_workflows`
  - 1100: `requirement_versions.req_key`; `run_feature_sets.key`
  - 512: `branch` of `ci_runs`, `ci_ingest`, `ci_ingest_gaps`, `ci_newest`
  - 256: `agent_calls.served_model`; 128: `agent_calls.stop_reason`
  - 201: `repository` of `ci_ingest`, `ci_ingest_gaps`, `ci_runs`, `ci_workflows`, `ci_artifacts`, `ci_report_entries`,
    `ci_newest`, `test_result_sets`
  - 255 and 2600: `users.username`
- **Over 1,000 characters:** `ci_case_names.classname`, `.name`; `ci_report_entries.path`.
- **Exactly 1,000 characters**, and **holds `[redacted]`:** rows of `ci_case_names` (class or test name, one count) and,
  apart from them, of `ci_report_entries.path`.
- **Equal in the first 1,000 characters:** groups of `ci_report_entries.path` within one artifact.
- **Times not empty and not `YYYY-MM-DDTHH:MM:SSZ`:** `ci_runs.created_at`, `.updated_at`; `ci_artifacts.created_at`;
  `ci_newest.created_at`; `ci_ingest.cursor`; `ci_ingest_gaps.created_from`, `.created_to`.
- **Stored sources (`settings`):** names in `branches` and `impl_branch` over 512 bytes; owner and repository name of the
  two repository URLs over 100 characters. The branch and pin of a feature set are not looked at.

`nul_count.py` also says how it split the counts. `successful_run=` and `validation_base_run=` in the `summary:` line are
the ids of the two runs whose rows count as `current` (`none` when there is no such run). The line
`split_statements=N/M compiled` should have N equal to M; if not, it names the tables, and a finding there may read
`split failed`. The counts are still complete; only the current and history split is missing.

## Dependencies to keep in mind
- **The Router seat hairpins through Cloudflare.** `https://router.chifor.me` resolves from pods to Cloudflare public addresses
  (checked 2026-11-26), which the NetworkPolicy's 443 egress allows; it excludes 10/8, 172.16/12, 192.168/16 and
  169.254/16. If the cluster resolver ever returned the edge VIP (192.168.2.51) for it, every Router call would fail.
  The Router admits only its own edge component, so an in-cluster path would be an architected Router change
  (a policy plus a cluster-local URL), not a specpulse one.
- **Changing the seats patch:** update the `checksum/seats` value in `kustomization.yaml` in the same change (the comment
  there gives the command), or the pod keeps the old seat until `kubectl -n specpulse rollout restart deploy/specpulse`.
- **The ingress rule** in the rendered manifests admits namespace `edge`, pods `app.kubernetes.io/name=edge-proxy`
  (the chart's defaults, verified against the live proxy pods on 2026-11-27). If the edge proxy is ever relabelled,
  change the chart values in specpulse, not this copy.
- **The DNS record** for specpulse is already in `kubernetes/edge/dns-records.json` (the renderer emits every registry host;
  `lan_dns` only governs the gateway's local record). A private A record to the VIP serves only the admin tier, so an
  earlier `just edge-dns-apply` for another host publishing it is harmless; the planned apply follows the LAN smoke.

## First admin (the owner)
The password is read from stdin, never from the command line:
`kubectl --context admin@ai -n specpulse exec -i deploy/specpulse -c specpulse -- specpulse user add --db 'postgresql://specpulse-pg-rw.specpulse.svc:5432/specpulse?user=specpulse_app' --db-password-file /run/specpulse-db/application/password <name> --role admin < <password-file>`.

## GitHub token (for the private repositories it analyses)
The token is a **fine-grained** token whose **resource owner is the organization that owns the analysed repositories**
(`kartrainc` for `kartra-ai` and `kartra-v4`), with Repository → **Contents: Read-only** and nothing else. A token
whose resource owner is a personal account cannot see an organization's private repositories at all: they answer 404,
and the run fails at its git preflight (2026-11-27, the first token). Never use a `gh` login or a classic `repo` token.
Those can write to every repository the account reaches, including the GitHub mirror Flux deploys from.

1. **Validate before storing.** The token goes only to api.github.com, in a header, and is never printed. It must read
   each analysed repository and its branch. A non-mutating write probe (`POST /repos/R/git/refs` with an all-zero
   sha) must answer 403 on each of them and on `cchifor/ailab`; 422 means write access, so stop. It must see no
   private repository outside that organization.
2. **Store it** as `stringData.github-token` with a `sops edit` editor shim that reads it from the owner's clipboard or
   a private file (never the terminal or argv). Then clear the clipboard or delete the file.
3. **Take effect.** The `github-token` init container sets it (`specpulse secret set github_token`) on every start, so
   the Secret stays the source of truth. To switch the live app WITHOUT a restart (a long analysis is running), pipe
   the same value into the running container: `specpulse secret set github_token --value-file <tmp> --db
   'postgresql://specpulse-pg-rw.specpulse.svc:5432/specpulse?user=specpulse_app' --db-password-file
   /run/specpulse-db/application/password`, with the temp file under `/tmp`, removed at once. Otherwise roll the pod
   (`kubectl -n specpulse rollout restart deploy/specpulse`).
4. **Before revoking:**
   - Confirm that the hosted kartra.com workspace (specpulse.ai) is outside its Sunday 06:00 UTC schedule, has no run
     in flight, and that you can do step 5 straight away. Its runs fail from the revocation until step 5 is done.
   - Then **revoke the token it replaces** on GitHub, and confirm the old one answers 401.
5. **Repeat the copy in that workspace.** It has its own one-time copy of this token and never reads this Secret.
   Follow `docs/runbooks/specpulse-hosted.md`, "The kartra.com workspace", "Repeating a copy after a rotation",
   including its key check. That procedure revokes before it stores, on purpose: once a value is replaced there, the
   hosted web no longer redacts it, so it must already be worthless.

   A rotation is complete only then.

The same workspace also holds a copy of `router-key`. A rotation of that key must be repeated there too (the same
section).

The workspace's schedule, Sunday 06:00 UTC, is two hours after this installation's. Both run on the same router route
and key. Keep the gap if you change either schedule.

Rotation record: 2026-11-27, `e0784b` (personal resource owner, from #2054) was replaced by `310274` (`kartrainc`,
Contents read-only; #2057). `e0784b` was revoked by the owner the same day; `/user` and both repositories answer 401.

## Making it reachable by name (after the first deploy)
1. `just edge-smoke --host specpulse` from the LAN. It expects 303 to `/login` anonymously.
2. Then set `lan_dns: true`, run `just edge-render`, and merge. Then `just edge-gateway-plan` / `edge-gateway-apply`, and
   `just edge-dns-apply` for the A record to the VIP (docs/runbooks/edge-ingress.md "Add a hostname").

## Restart, restore, recovery
Restart only with `kubectl -n specpulse rollout restart deploy/specpulse`. To restore or repair the volume, use the
specpulse chart's `maintenance: true` mode (an idle pod with the same mounts). Its README and `docs/operations.md`
section 14 have the steps.
