# Runbook: move the hosted workspace (specpulse.ai) from SQLite to PostgreSQL

specpulse.ai has one customer workspace. Its data is one SQLite file, `/data/workspaces/<realm>/app.db` on the claim
`customers`. This is how the data goes to the PostgreSQL server `sp-data-pg` in namespace `specpulse-hosted`
(application issue #168; the server is in `docs/runbooks/specpulse-hosted.md`, "PostgreSQL server for the workspace
data"). Sign-in, the registry (`/control`) and Keycloak do not move.

**It is the move of the private site with other parameters**: the same script, last lines and ways back, and the same
steps with one more, `tenant` ("The mark of the database"). This set has its own copy of the script, `kubernetes/apps/specpulse-hosted-move/`. This page has what is different,
and `docs/runbooks/specpulse-postgresql-cutover.md` (below: "the private runbook") has the rest. Where that one says
`specpulse-<mode>-r1`, namespace `specpulse` and `/data`, here it is `specpulse-hosted-<mode>-r1`,
`specpulse-hosted` and `/data/workspace`: the Jobs see the workspace's directory there, whatever its name is.

**Nobody types a command into a pod or a database.** Every step is a Job in `kubernetes/apps/specpulse-hosted-move/`
that Flux applies after a reviewed pull request. The site is down from MOVE until after RESUME, for everybody.

**Before each merge of the window the operator reads Flux**, with a command that only reads: the gate line of each of
those pull requests, and every gate line is this one command.

```sh
kubectl --context admin@ai -n flux-system get kustomizations.kustomize.toolkit.fluxcd.io apps specpulse-hosted-app specpulse-hosted-move -o custom-columns=NAME:.metadata.name,READY:.status.conditions[0].status,REV:.status.lastAppliedRevision
```

`READY` is `True` and `REV` names the commit of `main`: then the step before is applied, and this one is merged.
`specpulse-hosted-app` is the site; the Jobs' layer, `specpulse-hosted-move`, comes after it by its `dependsOn`; `apps`
holds the edge's maintenance page. The site's layer waits for its pod, up to 20 minutes (`timeout: 20m` in
`kubernetes/apps/clusters/ai/specpulse-hosted.yaml`): a merge that arrives while it still waits for an earlier revision
is applied only when that wait has ended, a way back included. Two more layers stand before the Jobs while they are in
Git, `specpulse-hosted-move-gate` from GATE until SWITCH and `specpulse-hosted-move-copy` from COPY OFF until RESUME:
read them with the same command and their names. **Merge only when Ready. The two exceptions are the first steps of
the ways back**, whose gate lines hold what was read. BACK BEFORE SWITCH, step 1, is merged when `specpulse-hosted-app`
is Ready at MOVE's commit, which is the site at 0 replicas, whatever the Jobs' layer and the two layers before it show:
a backup or a gate that failed keeps all three not Ready, and this step takes those two layers out. BACK AFTER SWITCH,
step 1, is also the way on when the pod never becomes Ready after SWITCH (the private runbook, "When COMPARE or RESUME
fails", its first row): it sets 0 replicas, and it is applied when that wait has ended.

## What must be true first

1. **The claim `customers` has grown to 80Gi, and the file system shows it** (`docs/runbooks/specpulse-hosted.md`, "The
   `customers` claim grows to 80Gi"). There is no window before that. "Room on the volume" has the figures. A test
   fails on a smaller claim, and the preflight refuses without the bytes.
2. The private site's move is done and verified. This move repeats what that one has shown.
3. `sp-data-pg` is healthy, and its nightly dump (20:00 UTC) has run once and was read as good, with its copy in
   Velero and off site in the night before the window. A window before that first dump is the operator's decision,
   written into the pull request of GATE.
4. The workspace has a user with the role `admin`. The preflight looks, since the pages are compared as that user.
5. **The workspace's id is in a Secret of its own, `specpulse-hosted-workspace`, under the key `workspace-a`**, and in
   no file of this set in plain: the repository's mirror is public. The value is the name of the workspace's directory in
   `/data/workspaces`, the `REALM` of `scripts/specpulse-clone/run.sh`. PIN itself brings it, in
   `specpulse-hosted/install/specpulse-hosted-workspace.sops.yaml`, with no line end after it. It is a file of its own
   because a value is added to an encrypted file only with the private key, and a new file is encrypted to the
   repository's recipient without it. So nobody read it back when it was made: **the preflight is its proof.** It is
   no key and never changes, and the offline set does not record it. A test fails
   while it is missing or has another length. The Jobs mount that one directory by it, the site and the backup's hook
   read it as `SP_WORKSPACE_A`, and the preflight refuses if there is no `app.db` in it. The database is marked with it, too
   ("The mark of the database"). **A value of the right length that names no directory leaves one behind.** The kubelet
   makes the directory of such a mount before the container starts, of a read-only mount too: the preflight then ends
   with `PREFLIGHT_FAILED step=file`, and an empty directory of that name stands in `/data/workspaces`. It holds
   nothing, and nothing takes it for a workspace: the site opens a directory only by a realm of the registry, and the
   offline set counts only directories that hold `app.db`. It is taken away by a reviewed Job of its own, which is not
   prepared, never by hand; the preflight runs again under the next number with the right value.
6. The two placeholders are replaced in every pull request: the image's digest (`IMAGE_PIN_PLACEHOLDER`, a release
   that has `SP_PG_TARGETS`), and on the day the start of the window (`WINDOW_START_PLACEHOLDER`, UTC, as
   `20260101T200000Z`). A test fails while one is left.
7. Before GATE, on COPY TRIAL's backup: **the rehearsal below has passed**, one copy restored end to end. GATE carries its
   record, and a test fails without it. The NAS has room for a second copy of the whole volume while it stands.

## The pull requests, in order

Every one is held by the label `no-automerge`, set when it is made, so no bot merges it; none is held by a `WIP: `
title. The operator merges them, one at a time, and reads what the last column says before the next.

**Prepared, reviewed and green before the window:** all of them up to MAINTENANCE OFF, and both ways back with their
three steps each: BACK BEFORE SWITCH and BACK AFTER SWITCH; beside them step 1 of the way back for a server that is
lost, never merged unless that happens ("BACK when the server is lost"). **Nothing else is prepared.** A second try of
a step, a new copy, a new start of the window, a pull request that only stops the move, a second window and TIDY are
each written and reviewed when they are needed, never in the window that failed.

**One rule before SWITCH: any failure means BACK BEFORE SWITCH.** A backup that fails with the site already down,
`MOVE_FAILED` at any step, a comparison that says `DIFFERENT`, a move that hangs, the stop rule: none of them is
repaired in the window. The site goes back to its untouched file, and a second try is a new reviewed pull request in a
new window. It is the rule of the private site's move (`docs/runbooks/specpulse-postgresql-cutover.md`, "The pull
requests, in order" and "When MOVE fails"), and it holds here for the same reason.

| # | Name | What it changes | Merged | Next only after |
|---|---|---|---|---|
| 1 | PIN | the image; the site stays on SQLite. The network rules and `specpulse-hosted-preflight-r1` | the day before, or earlier | `PREFLIGHT_OK`, live check 1, some hours of normal use |
| 2 | COPY TRIAL | takes the preflight away; a Velero backup of the volume `customers`, to measure it; kept 72 hours | after `PREFLIGHT_OK` | the backup passes, and its times are known |
| 2a | REHEARSAL | the trial copy restored into the namespace `specpulse-hosted-restore`, and `specpulse-hosted-restore-check-r1`, which reads it | at once after the trial | `RESTORE_OK`; its last line is kept |
| 2b | REHEARSAL AWAY | that namespace, its volume and the restore go, whether it passed or not | at once after it | the volume is gone: "The rehearsal" |
| 2c | TRIAL AWAY | the trial's file goes; else Flux makes the backup again when it has expired | within 72 h of the trial | the layer `specpulse-hosted-move-copy` is gone |
| - | the offline set | no pull request: the usual procedure | under 24 h before the window | the set is **uploaded** |
| 3 | GATE | the record of the rehearsal; the check of that set, `specpulse-hosted-offline-set-r1`, and `specpulse-hosted-preflight-r2` | about T-75 min, 30 min before COPY OFF | `OFFLINE_SET_OK` and `PREFLIGHT_OK` |
| 4 | COPY OFF | the backup under the name that counts, `specpulse-hosted-before-postgresql-m1` | T-45 min or earlier: the trial's time and 15 min | the backup passes, and is not too old |
| 6 | MOVE | the edge answers with the maintenance page, the site to 0 replicas, and `specpulse-hosted-move-r1` | T0 | the marker is on every edge proxy, and `MOVE_OK id=m1 sha256=<copy>` |
| 7 | SWITCH | the site on PostgreSQL, 1 replica, work still stopped; `specpulse-hosted-compare-r1`. The gate goes | after `MOVE_OK` | `COMPARE_OK`, and **the owner's word** |
| 8 | RESUME | `specpulse-hosted-resume-r1`; the backup's file goes, the backup stays its 7 days | after the word | `RESUME_OK`: the running site writes |
| 9 | MAINTENANCE OFF | the edge lets everybody in again | after `RESUME_OK`. Each way back has its own, as its step 3 | the marker is gone from every edge proxy |
| 10 | TIDY | the other Jobs go; `specpulse-hosted-tidy-r1` checks the old file and its copy once more | days later, after "After the move", 1 to 3 | `TIDY_OK` |

There is no number 5: the maintenance page comes with MOVE.

**RESUME is the point of no return.** From the first write on, the way back loses data.

### What nothing in the tree stops

The order of the merges is kept by the people who read the gate lines, not by the Jobs. **As at the private site, the
gate lines, read by the operator before each merge, are the guard for the order**: no step is merged without the mark of
the step before it. This set stops more by itself than the private one. What a merge against its gate line does here,
and the way out:

- **MOVE before its gate** does not run: Flux makes no Job of the move before the gate has passed and the backup of
  COPY OFF is `Completed` (`dependsOn` of `specpulse-hosted-move` in
  `kubernetes/apps/clusters/ai/specpulse-hosted-move.yaml`). The site goes down all the same. BACK BEFORE SWITCH.
  **Not stopped:** a backup that is `Completed` and empty, or older than `COPY_MAX_AGE` ("The copy off the volume").
  Against an old copy the Job has only its clock: it refuses more than three hours after `WINDOW_START`
  (`kubernetes/apps/specpulse-hosted-move/move.sh:254-261`). Nor does anything read `PREFLIGHT_OK`: the move looks at
  the server, the room and the file itself before it changes anything, and not at whether the workspace has a user
  with the role `admin`.
- **SWITCH before `MOVE_OK`:** the site's pod does not start on a database that is not marked or not loaded yet, since
  its init container refuses it (`migrate` with `--tenant` in `kubernetes/apps/specpulse-hosted/app/deployment.yaml`,
  as SWITCH has it; seen in a run on a made-up workspace, 2026-12-26). On one that is loaded it may start, and it
  cannot write: the product refuses a database that is not opened, and from the opening until RESUME the application's
  role is read-only (`move.sh:450-460`). The old file is not opened. The comparison refuses without `MOVE_OK`
  (`move.sh:649`). If the move has not begun, its Job is not made while the site's pod is not Ready. If it runs, wait
  for its last line: after `MOVE_OK` go on with "After SWITCH", and the comparison, if it has failed already, runs
  again under the next number. In every other case BACK AFTER SWITCH.
- **RESUME before `COMPARE_OK`:** the Job itself compares the pages and asks whether anybody wrote, and refuses before it lets
  the writes in (`move.sh:734-747`). Before `MOVE_OK` it refuses too (`move.sh:649` and `693`). **Not stopped: RESUME
  without the owner's word.** If all fits, the application writes, and from then on no way back is without loss.
- **MAINTENANCE OFF before `RESUME_OK`** lets everybody in. While the site is at 0 replicas they get an error. After SWITCH
  they see their pages, and every save ends with an error (500): the role is still read-only. Nothing is lost. The way
  out is RESUME after its gate line, or the page on again by a new commit.
- **Step 2 of a way back before `BACK_OK`:** "What to merge when", below its table.

### The conditions of the release's gate

The gate of the release that brought PostgreSQL (application pull request #243) left three conditions for a move. The
operator checks each before its step:

1. **Every step that runs the product's `migrate --for-import`, `db export`, `db verify` or `db open` against the
   cluster sets `PGSSLMODE=verify-full`.** There is one such step, the Job `specpulse-hosted-move-r1`: its
   `move-job.yaml` sets `PGSSLMODE` to `verify-full` and `PGSSLROOTCERT` to the CA's certificate, and the script's look
   at the target (`checks.py`, the check `tls`) refuses a session whose `sslmode` is not `verify-full`. The release that
   is pinned here refuses it in the product too: these commands end with exit 2, before they connect, for a server on
   another host unless `PGSSLMODE` is `verify-full`. Nobody runs them by hand.
2. **The product itself makes the mark of a moved workspace.** The move opens the database with `db open --tenant ..
   --moved-from <the workspace's app.db>`: before it connects, the product makes the directory `before-postgresql`
   beside the file, by which the site tells a moved workspace from a new one, and with `--tenant` it opens no loaded
   database without the option. The directory is there earlier too (the copy off the volume and the Jobs' lock are
   kept in it), which changes nothing while `app.db` is in its place. An image without this option fails the move at
   its step `open` (`MOVE_FAILED step=open exit=2`), with the old file in its place and work stopped in it: BACK BEFORE
   SWITCH, which lifts the stop.
3. **One operator runs the cutover, and nobody changes a grant on the target from the merge of MOVE until
   `MOVE_OK`**: no `GRANT` or `REVOKE`, no change of a role or of the server's `Database` and role objects, by hand or
   by a pull request. The product's `db open` reads the rights once and does not hold them to its commit.

## The rehearsal: one copy restored, once

**Required before the day is set, on the final stack.** That a copy was uploaded does not prove that its format restores.
REHEARSAL restores COPY TRIAL's backup, end to end, and reads it with the product. It has to be done within the 72 hours
of that backup, and nothing of it touches `specpulse-hosted`.

**What it makes.** Everything is in `restore/` and `restore-check/` and goes with 2b:

- The namespace `specpulse-hosted-restore`. Nothing gets in or out of it over the network.
- An empty claim `customers` of 80Gi there, as large as the live one, since the backup holds the whole volume. Its class
  `qnap-iscsi-restore-rehearsal` is `qnap-iscsi` with the reclaim policy **`Delete`**: the usual class keeps a volume
  whose claim is gone, and here that would be a readable copy that nobody looks after. The nightly backups skip it.
- A Velero `Restore` of the pod alone. Velero fills a volume only through the pod that had it. So the pod comes back
  with that one volume and one container that ends at once: no part of the site runs on the copy, and no Secret is
  needed. No claim and no volume of the backup is restored, `control` included.
- `specpulse-hosted-restore-check-r1`, once the `Restore` is `Completed`. The volume is mounted read-only.

**The check is told of no workspace, and the namespace has no Secret.** It looks through `workspaces/` for files with the name
`off-the-volume.db`. **Exactly one of them must have the SHA-256 that the backup's hook took before the upload.** None, or
two, and it fails. The hook writes that digest beside the copy, so the Job reads it from the restored volume, where it came
back with the copy. That shows a copy that was damaged or cut short. It would not show that both files are of another time.
For that there is a second record that no restore touches: the hook prints the digest, and Velero's own log has it (3 below).

**Room:** the volume is a new LUN of the pool, and the volume `customers` does not become fuller. So it is not in the figures of
"Room on the volume", and no preflight can see it. It takes about what `customers` has in use, 50 GiB or so, until 2b.
Look at the free space of the pool on the NAS before the merge.

**It has passed when all of this is true.** The first three and the last are read, the others are what `RESTORE_OK` says:

1. The `Restore` is `Completed` with no error and no warning, and its one PodVolumeRestore is `Completed` with as many bytes
   done as in total:

   ```sh
   kubectl --context admin@ai -n velero get restores.velero.io specpulse-hosted-restore-rehearsal-r1 \
     -o custom-columns=PHASE:.status.phase,ERRORS:.status.errors,WARNINGS:.status.warnings,START:.status.startTimestamp,COMPLETED:.status.completionTimestamp
   kubectl --context admin@ai -n velero get podvolumerestores.velero.io -l velero.io/restore-name=specpulse-hosted-restore-rehearsal-r1 \
     -o custom-columns=NAMESPACE:.spec.pod.namespace,VOLUME:.spec.volume,PHASE:.status.phase,DONE:.status.progress.bytesDone,TOTAL:.status.progress.totalBytes
   ```
2. The time from START to COMPLETED is on the issue. A lost volume costs at least that.
3. The first 12 characters of the digest in `RESTORE_OK`, `copy_sha256`, are those in Velero's log of the trial. Read that log
   soon after the trial and put its line on the issue: it is gone when Velero's pod is replaced.

   ```sh
   kubectl --context admin@ai -n velero logs deployment/velero --since=72h | grep -o 'SHA-256 of the checked copy: [0-9a-f]*'
   ```
4. One file, and only one, is the checked copy with the recorded digest, and `app.db` is beside it.
5. **The product reads it**: `specpulse db audit --db` opens it read-only, runs SQLite's `integrity_check` and its own
   checks, and finds nothing that would stop the move.
6. After 2b nothing of it is left (below).

**What it proves:** what is in Velero's store restores to the bytes that were uploaded, and the product can read them.
**What it does not prove:** that this is the right customer's workspace. That is the matter of the preflight and of the
move, which take the one directory that the key `workspace-a` of the Secret in `specpulse-hosted` names.

**The verdict rests on the checked copy and not on `app.db`.** `app.db` was copied while the site wrote to it, so it can be torn
through no fault of the backup, and it has no digest from before the upload to be compared with. That is why the hook makes the
other file, and why that one would be restored. `app.db` has to be there; it is measured and read too, and what is found in it
decides nothing. The log has sizes, counts, names of tables and columns, and of each digest the first 12 characters. It
has no value of a row and no name of a directory.

```sh
kubectl --context admin@ai -n specpulse-hosted-restore logs job/specpulse-hosted-restore-check-r1
```

**The record** is the last line of that log, `RESTORE_OK backup=.. image=..`, as it is. GATE has it in
`restore-rehearsal.txt`. A test refuses GATE, the copy that counts and every step after them without it, and also if it was
made with another image than the site has: a new pin after the rehearsal means a new rehearsal. While the rehearsal stands,
Flux also makes no Job of the move before the check has succeeded.

**`RESTORE_FAILED <why>`, a Job that failed with any other last line, or a `Restore` that is not `Completed`:** there is
no window. Merge 2b and 2c all the same, find out why, and begin again with a trial under another name (`-trial2`), and
`-r2` for the restore and its check. A Job whose volume does not mount ends after an hour.

**Before 2b is merged:** neither layer of the rehearsal is suspended, and the name of the restored volume is written down.
Flux deletes what a layer applied when the layer itself goes, and not for a layer that is suspended: the namespace, the
claim and the volume would stay, and nothing would say so. A layer that somebody suspended, to stop its tries after a
rehearsal that failed, is resumed first. The first two lines must end with `suspended=` or `suspended=false`:

```sh
for one in restore restore-check; do
  kubectl --context admin@ai -n flux-system get kustomizations.kustomize.toolkit.fluxcd.io "specpulse-hosted-move-$one" \
    -o jsonpath='{.metadata.name} suspended={.spec.suspend}{"\n"}'
done
kubectl --context admin@ai get persistentvolumes -o custom-columns=NAME:.metadata.name,CLASS:.spec.storageClassName,PHASE:.status.phase | grep restore-rehearsal
```

**REHEARSAL AWAY** makes Flux delete the namespace, the claim, the class and the `Restore`, and the storage driver delete the
volume with its LUN. Look: the first command finds nothing, and the second has no line of that class. A line there that
stays is the customer's data on a LUN that nobody uses, and the operator settles it before GATE.

```sh
kubectl --context admin@ai get namespace specpulse-hosted-restore
kubectl --context admin@ai get persistentvolumes -o custom-columns=NAME:.metadata.name,CLASS:.spec.storageClassName,PHASE:.status.phase | grep restore-rehearsal
```

The class goes in the same pass as the claim, so the driver deletes a volume whose class is gone already. The volume has
the policy `Delete` of its own, and the class holds no secret, so nothing of the class is needed; that the driver then
removes the LUN is its expected behaviour and was not tried here. So read the NAS as well: `qcli_iscsi -l` lists no LUN
`trident-<the name written down>`. A PersistentVolume that stays `Released` or `Failed`, or a LUN that stays, is removed
before GATE as `docs/runbooks/qnap-storage-setup.md` says ("Orphan testpool PVs").

After that the customer's data in readable form is where it was before: on the volume `customers`, and in Velero's store with its
off-site copy, for the hours that the trial has left.

The restore of the server's nightly dump after the move is another rehearsal ("After the move"); neither stands in for the
other.

## Read a Job

```sh
k() { kubectl --context admin@ai -n specpulse-hosted "$@"; }
k get jobs -l app.kubernetes.io/part-of=specpulse-hosted
k logs job/specpulse-hosted-move-r1 --tail=60
kubectl --context admin@ai -n backup-offsite logs job/specpulse-hosted-offline-set-r1
```

The last line is `<MODE>_OK ..` or `<MODE>_FAILED step=<name> exit=<n>`. A Job tries once. The Jobs that read pages
have an init container `key`: it makes the workspace's key from the hosted root secret with the application's own
function, in memory, and prints nothing.

**Only the step lines and the last line of a log are ever copied out of it**, to the issue or to a pull request, never
the whole log:

```sh
k logs job/specpulse-hosted-move-r1 | grep -E '^(step [a-z]+: |[A-Z_]+_(OK|FAILED)( |$))'
```

Those lines are the script's own: steps, seconds and digests, no value of a row and no id of the workspace. The rest
is not copied anywhere: in the step `pages` the application's own error output goes to the log as it is
(`kubernetes/apps/specpulse-hosted-move/move.sh:506`), and what it says is not the script's to vouch for.

**They are copied before the next pull request is merged, and before a way back above all.** Step 1 of a way back takes
the Jobs of the move out of Git, a Job under a new number takes the place of the old one, and Flux removes what is gone
from Git with its pod and its log.

**Every Job of this set that runs the script ends itself two minutes below its own deadline** (`MOVE_ENDS_AFTER`), as
the private site's Jobs do and for the same reason: a deadline that is reached deletes the pod, and the log and the last
line go with it. The pod then stays, as Failed, and its last line is `<MODE>_FAILED step=<name> exit=143`, after a
`note:` that it ended itself. If a pod started more than two minutes after its Job was made, the deadline comes first
all the same: `k get job` then shows `DeadlineExceeded`, and there is no pod and no log. Read that as a Job without a
last line: a failure of the step that began last, and for RESUME the row of `step=resume` in "When COMPARE or RESUME
fails" of the private runbook: the next number, at once. The check of the offline set and the check of the restored
copy have scripts of their own and no such end.

## The gate: the offline set

No Job of the window is applied before the newest offline set is found fresh enough.
`specpulse-hosted-offline-set-r1` lists the bucket `specpulse-backups` with the read-only key of the off-site copy.
A set is a directory named by the time at which its capture began. It counts when it holds `COMPLETE`, which is
uploaded last, and its four parts, none empty. **The newest such set must have been captured not more than 24 hours
before `WINDOW_START`**, which makes about 27 hours before the move begins (below). The Job also refuses a
`WINDOW_START` that is over three hours old.

**What it proves:** a complete set was captured and uploaded within the bound. **The bound is about 27 hours**, and not
24: the set may be 24 hours older than `WINDOW_START`, and the move may begin up to three hours after that. A further
try of the move that has its copy already does not ask at all.

**What it does not prove:** that the set can be restored. A set is unverified until it was read back from the Drive and a
drill has passed ("Offline backup" in `docs/runbooks/specpulse-hosted.md`), and there is no time for both in a day. The
rehearsal above shows that a copy of the volume restores, and says nothing about this set. Nor
does it prove that the set has left the NAS: the off-site copy of 04:00 UTC does that.

- `OFFLINE_SET_OK set=<time> window=<time>`: go on.
- `OFFLINE_SET_FAILED <why>`: no set, too old, or the bucket cannot be read. The Kustomization
  `specpulse-hosted-move-gate` is then not Ready, and Flux applies nothing in `specpulse-hosted-move`, not even the
  preflight. The site runs on. Make a set, or correct `WINDOW_START`, and merge the Job under the next number.
- A set that is captured but not uploaded is not seen. `docs/runbooks/specpulse-hosted.md` has the upload.

**The set is made with no Job of the move in the namespace.** The offline backup refuses any pod that it does not
know, an ended one too. That is why COPY TRIAL takes the preflight away. Flux removes it only once the trial's
backup is `Completed`: until then the Jobs' layer waits for the copy's layer, and applies and removes nothing. After
a trial that did not pass, the preflight stays until TRIAL AWAY. The set needs its own stop of the site.

**If the window slips before MOVE: no MOVE in this window.** The site runs, and nothing has to be undone. The move's
Job refuses to begin more than three hours after its `WINDOW_START`. A new start is a new reviewed pull request, and it
is not prepared: `WINDOW_START` in the gate alone, whose Job runs again as `-r2`, and after `OFFLINE_SET_OK` with the
new time MOVE with the same time; a test keeps the two equal. Never both in one pull request: it would stop the site
while the gate still asks, and may refuse.

## The copy off the volume

The schedules of Velero leave this namespace out, because a file that is copied while the site writes it can be
torn. So COPY OFF makes a backup of its own. Its hook runs in the site's container `web`: SQLite's own backup of
`app.db` into `before-postgresql/off-the-volume.db`, then `PRAGMA quick_check`, then its SHA-256 beside it
and in Velero's log. It refuses without room for the copy and 1 GiB more. A hook that fails or takes over 10 minutes
leaves the phase other than `Completed`.

**It takes the volume `customers` and never `control`.** The registry holds members and sign-in tickets and must not
leave its volume. Its claim carries `ailab.io/velero-skip: always`, which the backup's policy skips; a test fails if the
selection could hold it. Of `customers` it takes the whole volume, not one file: also the home directory and the restore
points `/data/.pre-roll-*`.

**Flux waits for it.** The backup has a Kustomization of its own, `specpulse-hosted-move-copy`. It is Ready when the phase
is `Completed`, and for nothing else. `specpulse-hosted-move` depends on it, so no Job of the move is made before that, and
without `MOVE_OK` there is no SWITCH. While the backup runs that Kustomization is not Ready, which is expected.

**MOVE is still merged only after it is Completed.** The site's scale to 0 does not wait for the backup, and Velero reads
the volume of the running pod: merged too early, the site is down, the backup fails, and no Job comes. Then BACK
BEFORE SWITCH, all three steps: the data was not touched, and the window is over.

**`Completed` alone does not say that there is a copy.** The backup finds the site's pod by its label, and its hook runs in
that pod (`kubernetes/apps/specpulse-hosted-move/copy/backup.yaml`, `labelSelector` and `hooks`). If the pod was gone when
the backup began, because MOVE came with COPY OFF or right after it, nothing is selected and no hook runs. Such a backup
can end `Completed` with no PodVolumeBackup, and Flux then makes the move's Job though no copy is off the volume. (Velero
was not tried with an empty selection.) **So the second command below is read again after the merge of MOVE, and no line
means BACK BEFORE SWITCH**, once the move Job has ended.

**`COPY_MAX_AGE` is 2 hours.** (The one place that says so.)

**No MOVE unless this backup is complete and, at T0, not older than that.** The operator reads:

```sh
kubectl --context admin@ai -n velero get backups.velero.io specpulse-hosted-before-postgresql-m1 \
  -o custom-columns=NAME:.metadata.name,PHASE:.status.phase,ERRORS:.status.errors,START:.status.startTimestamp,COMPLETED:.status.completionTimestamp,EXPIRES:.status.expiration
kubectl --context admin@ai -n velero get podvolumebackups.velero.io -l velero.io/backup-name=specpulse-hosted-before-postgresql-m1 \
  -o custom-columns=POD:.spec.pod.name,VOLUME:.spec.volume,PHASE:.status.phase,DONE:.status.progress.bytesDone,TOTAL:.status.progress.totalBytes
```

1. The first line has the phase `Completed` and no errors.
2. The second command gives **exactly one line**, the volume `customers` of the site's pod, `Completed`, with as many
   bytes done as in total. A line for `control` means that the claim's label is missing: stop, and delete that backup by
   Velero's own request, in a pull request.
3. From `COMPLETED` to T0 it is not longer than `COPY_MAX_AGE`. If it is: no MOVE, and the
   window is over. The site runs. A new copy is a new pull request under `-r2`, in a new window; none is prepared.

`off-the-volume.db` is the file to restore, not `app.db` beside it. Writes between it and T0 are lost if the volume
is lost inside the window.

**At SWITCH the copy is off the volume and still on the same NAS.** Velero's store `default` and the LUN of `customers`
are both on it. Only the off-site copy of 04:00 UTC takes it to the Drive, and the window ends before that. Until then
it survives a lost volume, a lost file system or a wrong step, and not a lost NAS. Off the volume is enough to start
SWITCH: the operator has decided so.

**The old volume and its PV are not deleted, and not released for reuse, until the next off-site sync of 04:00 UTC has
carried the copy.** "After the move" has the step.

**It holds the customer's data in readable form**, as the nightly dump of the server does. The one that counts stays 7
days, whatever follows: the operator's condition. The trial stays 72 hours. RESUME takes the backup's file away, and not
the backup, or Flux would make it again after those 7 days, of the site as it is then. Step 1 of a way back takes the
file away too. **If the move is put off after COPY OFF, or this backup is deleted, the pull request that says so takes
`copy/` and its layer out as well**, as TRIAL AWAY does for the trial: while the file is in Git, Flux makes a backup of
that name again within ten minutes of the old one's end, of the site as it is then.

**TRIAL AWAY is merged before the trial's 72 hours end, whether the trial and the rehearsal have passed or not.** The
hour is the column `EXPIRES` of the first command above, read with the trial's name. Past it Velero removes the
expired trial, and Flux makes it again from its file within ten minutes, under the same name and by no reviewed step:
the hook writes the copy anew beside the running site, as the trial did, a second copy of the customer's data is in
the store for 72 hours more, and the Jobs' layer applies nothing while that backup runs. Nothing is lost by it. TRIAL
AWAY is still the way out; the second backup then stays to its own end.

**How long it takes is not known before the trial.** The schedules read 15 GB in 32 to 41 minutes. At that rate a first
read of 50 GiB takes about two hours, and Velero gives up after 150 minutes. The second backup is expected to read only
what has changed. If the trial takes over two hours, no day is set before that is settled.

The move makes a second checked copy, of the stopped file, in `before-postgresql/m1/`. For its room it removes
`off-the-volume.db`, which is in Velero's store by then. No rotation reaches `before-postgresql/`.

## The mark of the database

The site opens a PostgreSQL database only if it is marked for that very workspace: `<realm>:<generation>`, in
`SP_PG_TARGETS` as in the database. An unmarked one is refused like another workspace's. **The move writes the mark itself**,
in its step `tenant`: as the owner, after `schema` and before any row is loaded. Every later command of the move, COMPARE,
RESUME and the site's `migrate` name the pair and refuse another database. The id comes from the Secret, and no log has it.

- **The generation is 1**, a realm's first database. A database that is made anew for the same workspace gets the next
  number: `workspace_a_m2` is 2, in every Job (`TENANT`) and in both places of the site. A test compares them.
- This server and this site meet the mark for the first time in the window: live check 2, in "Live checks".
- `MOVE_FAILED step=tenant`: the database has another mark. Nothing was loaded and the mark is as it was. Find out whose
  database it is before anything else is merged. The site has not changed: BACK BEFORE SWITCH.
- `.._FAILED step=start exit=2`, "TENANT is not ..": the value in the Secret is not an id. The preflight says it before the window.
- **`migrate` gives no role the right to connect to a marked database.** The move makes the schema first, so the
  roles have it. A dump that is restored into a new database gets it from the restore's own Job
  (`CONNECT_ROLES` in `kubernetes/apps/specpulse-hosted/data/pg-restore-job.yaml`). A role that is added later needs that
  right from the database's owner in a reviewed change, and its name in that list.

## Room on the volume

- **The move needs twice the bytes of `app.db` with its `-wal`.** For 3,929,935,872 bytes that is **7,859,871,744
  bytes (7.32 GiB)**. It writes one of the two: the copy. The other stays for a way back, on which the file works
  on.
- **PIN is a roll of the site, and a roll takes a restore point first**, `/data/.pre-roll-<label>`: one more copy of the
  file. So before PIN **11,789,807,616 bytes (10.98 GiB)** must be free. SWITCH takes none: the move's own copy is it.
- `off-the-volume.db` counts as free, since the move removes it first. A restore point does not.
- **The claim at 80Gi is the precondition, not a wish.** At 60Gi the file system had 58.9 GiB, with 49.9 in use, and a
  file system may keep a part of what is left for root: no safe room for the 10.98 GiB. At 80Gi it is about 20 GiB more.
- **Both preflights read it and refuse**, beside the running site: `volume: <free> bytes free, <need> needed`, then
  `PREFLIGHT_FAILED step=file`. Nothing is stopped by then. The move reads it again before it changes anything.
- After the move the volume is fuller by one copy, until the owner decides about the old file. A second window needs the
  same bytes free again.

The server's volume needs about 5 GB for this file: 40Gi is enough.

## The window

Announce three hours. Keep clear of 19:30 to 05:00 UTC: the dumps, Velero and the off-site copy. Tell the other
workers, and hold other merges into `kubernetes/apps/**`: every step waits until Flux has the revision.

**Choose the hours so that no scheduled analysis of the workspace falls into them, where that is possible.** The owner
opens the workspace's Dashboard beforehand: the box of the latest run has the line "Next run" with the time. The
preflight does not read it. Only the time is passed on, and nothing else of the page. If it lies between T0 and the end
of the three hours, move the window. If one is skipped all the same, the log of `specpulse-hosted-resume-r1` names its
time: `skipped the occurrence of the schedule due at <time>`. The owner gets that time with the notice that the site is
back.

| When | What | Way back |
|---|---|---|
| T-75 min, or 30 min before COPY OFF | GATE. Two last lines: `OFFLINE_SET_OK`, `PREFLIGHT_OK` | none needed |
| T-45 min, or the trial's time and 15 min before T0 | COPY OFF; read it | none needed |
| T0 | MOVE, with the maintenance page. `WINDOW_START` is this hour. After the merge the marker is read on every edge proxy ("Maintenance scale-down" in `docs/runbooks/specpulse-hosted.md`); up to five minutes. The page and the stop come through two layers, so the site can be down before the page is everywhere: nothing is lost by that. The login monitor pages after five minutes: say so in the notice | BACK BEFORE SWITCH |
| `MOVE_OK` | SWITCH | BACK AFTER SWITCH |
| | "After SWITCH, before the owner's word" | BACK AFTER SWITCH |
| the owner's word | RESUME, with the word in the pull request | LATE only, with loss |
| `RESUME_OK` | MAINTENANCE OFF: a new commit, never a revert | |

**Stop rule: no `MOVE_OK` two hours after T0 means BACK BEFORE SWITCH.** The script ends itself 108 minutes after its
start (`MOVE_ENDS_AFTER: 6480`), two minutes below the deadline of its Job (`activeDeadlineSeconds: 6600`, which counts
from when the Job was made), so at the stop rule it has ended, and BACK is merged once it has ended: "A move that still runs" of the private runbook, and live check 3
here for the read. No pull request that only stops the Job is prepared. These are the private site's figures for a file of 4.14 GB, kept for this one of 3.93 GB. After
the private move they may be lowered by a pull request: the sum of its steps' seconds, times 0.95, doubled, but at
least 45 minutes.

### After SWITCH, before the owner's word

The maintenance page stays on. The operator and the owner get past it from the admin network.

1. The pod is 2/2 Ready, and the log of its init container `migrate` says that the database is up to date. **Ready
   alone proves little:** `/healthz` reads the registry only, and answered 200, in a run on a made-up workspace
   (2026-12-26), with a wrong mark, with a database that was never opened and with the server stopped; `migrate` is
   what refuses those at a start. So the log of the container `web` is read too: it has no line `Workspace tick failed`.
2. `COMPARE_OK`. Without it no RESUME. Live check 2 is read here, and live check 4 for how long the pages took.
3. The workspace's work is stopped. That comes with the data; there is no other switch for the scheduler. The hosted
   service looks every five seconds, finds work stopped and starts nothing. **A scheduled analysis that falls due now
   is not made up for.** RESUME records it as skipped, by the product's own rule, and says so in its log. The next one
   starts at its time. **Nobody starts a run by hand for the customer**, no operator and no Job: an analysis costs the
   customer's budget, and is the customer's or the owner's to ask for.
4. **Expected until `RESUME_OK`:** a save ends with an error (500), because the server refuses the application every
   write. Signing in works for a member who is known already. One who signs in for the first time, or whose role has
   changed, gets an error.
5. The server's metrics, over 10 minutes. Both must give a series, the first with the value 0:

   ```promql
   max_over_time(cnpg_collector_last_collection_error{namespace="specpulse-hosted", pod=~"sp-data-pg-.*"}[10m]) == 0
   cnpg_pg_extensions_update_available{namespace="specpulse-hosted", datname="workspace_a"}
   ```

6. The owner signs in and looks, without saving anything.

RESUME lets the application write, ends the sessions that the site still holds, proves that a new one writes, and
lifts the stop. `RESUME_OK` means that the running site works.

## Live checks: what could not be tried before the move

Four things of this move are met on the cluster for the first time in it. Each is checked live, at the first step that
meets it. **Every command here only reads.** The reviewer runs them. The worker who holds the pull requests watches the
pull request and fills in what the reviewer read. The operator merges, as everywhere here.
**Nobody runs anything by hand that changes the cluster**: another answer than the good one never means a repair by
hand, it means the step that the last column names. `k` is the function of "Read a Job". The trial of the copy, its restore and the gate are not in
this table: each of them is a step of its own that is read where it stands.

| # | What was not tried | When, and who | The good answer | Another answer |
|---|---|---|---|---|
| 1 | the read-only mount beside the running site: `specpulse-hosted-preflight-r1` mounts the workspace's directory of `customers` read-only while the site's pod has the volume | at the merge of PIN, days before, once the site has rolled; the reviewer | the Job's pod ran on the site's node and ended with `PREFLIGHT_OK`; the site's pod is the same one, Ready, with no restart | no window is announced: "Live check 1" |
| 2 | the mark of the database on this server, and the site that opens a database of its own by that mark | after `MOVE_OK`, and again after the merge of SWITCH; the reviewer | the move's log has the step `tenant` and its line of the mark, with no id; after SWITCH the pod is 2/2 Ready and `COMPARE_OK` | before SWITCH the one rule, after it BACK AFTER SWITCH: "Live check 2" |
| 3 | BACK BEFORE SWITCH merged while the move Job still runs | only if that way back is taken, before its step 1 is merged; the reviewer | the move Job is not active any more and has its last line, `MOVE_FAILED step=<name> exit=<n>` | the move still runs: wait for its deadline. "Live check 3" |
| 4 | how long the move and the comparison of the pages take on this workspace's data | in the window, as MOVE, COMPARE and RESUME end; the reviewer | each ended inside its bound, and its seconds are on the issue | over a bound the Job fails, and the rule of its step holds: "Live check 4" |

The private runbook has a live check for a scratch database of a restore rehearsal. There is none here: this set
restores no dump before RESUME ("After the move" has that rehearsal, afterwards).

### Live check 1: the read-only mount beside the running site

`specpulse-hosted-preflight-r1` is made with PIN. PIN also rolls the site, and the Job's pod waits for the site's new pod,
since it runs only beside it. `specpulse-hosted-preflight-r2`, with GATE, mounts the volume in the same way. The reviewer
reads the site's pod when the roll has ended, and all four once the Job has ended:

```sh
k get pods -l app.kubernetes.io/name=specpulse-hosted \
  -o custom-columns=NAME:.metadata.name,STARTED:.status.startTime,READY:.status.containerStatuses[*].ready,RESTARTS:.status.containerStatuses[*].restartCount,NODE:.spec.nodeName
k get pods -l job-name=specpulse-hosted-preflight-r1 -o custom-columns=NAME:.metadata.name,PHASE:.status.phase,NODE:.spec.nodeName
k logs job/specpulse-hosted-preflight-r1 --tail=3
k get events --field-selector type=Warning --sort-by=.lastTimestamp
```

**Good:** the Job's pod is `Succeeded`, on the node of the site's pod, and its last line is `PREFLIGHT_OK`. The site's pod
has the name and the `STARTED` that it had after the roll, every `READY` is `true` and every `RESTARTS` is `0`. No
warning names a mount of either pod.

| Another answer | What it means | Way on |
|---|---|---|
| the Job's pod stays `Pending` or `ContainerCreating`, and a warning says `FailedScheduling`, `FailedMount` or `Multi-Attach` | the volume cannot be mounted a second time as it was built. The site is not touched; the Job ends itself after 10 minutes | no window is announced. The fix is a reviewed pull request with the next number for this Job, and GATE's preflight gets the one after it |
| `PREFLIGHT_FAILED step=<name>` | the mount works, and the preflight refuses something: its lines `check <name>: FAILED` say what | correct what it names; the Job runs again under the next number |
| the site's pod has another name or `STARTED`, a `RESTARTS` above 0, or is not Ready | the second mount disturbed the site | **no window is announced, and no GATE**: its preflight mounts the volume in the same way. COPY TRIAL takes this Job away; then find the cause |

### Live check 2: the mark, and the site that opens the database by it

"The mark of the database" has what the mark is. The move writes it in its step `tenant`, and the site reads it for the
first time when SWITCH starts it on PostgreSQL. The script's test has a stand-in for both, which refuses every command
without the mark, and a run in local containers on a made-up workspace (2026-12-26) passed both; this server and this
site meet it in the window. After `MOVE_OK` the reviewer reads the first command, and after the merge of SWITCH the
other two:

```sh
k logs job/specpulse-hosted-move-r1 | grep -E '^step tenant: done|marked for the workspace'
k get pods -l app.kubernetes.io/name=specpulse-hosted \
  -o custom-columns=NAME:.metadata.name,READY:.status.containerStatuses[*].ready,RESTARTS:.status.containerStatuses[*].restartCount,INIT:.status.initContainerStatuses[*].state.terminated.reason
k logs job/specpulse-hosted-compare-r1 --tail=5
```

**Good:** the move's log has `the database is marked for the workspace, generation 1` and `step tenant: done
seconds=<n>`, and no id of a workspace anywhere. After SWITCH the site's pod has `true` twice under `READY`, `0` under
`RESTARTS` and `Completed` for every init container, and the last line of the comparison is `COMPARE_OK`: that Job
names the same pair, and would refuse another database.

| Another answer | What it means | Way on |
|---|---|---|
| `MOVE_FAILED step=tenant` | the database has another mark. Nothing was loaded | the one rule: BACK BEFORE SWITCH. Find out whose database it is before any second try |
| the line ends with `and was before` | the database was marked already, with the same pair, though the preflight found it empty of rows | the move goes on. A finding for the issue: say who marked it |
| after SWITCH the pod is not Ready: an init container did not end as `Completed`, or `RESTARTS` counts up | the site refuses the database, or `migrate` does | no RESUME. BACK AFTER SWITCH; nothing is lost. The log of the init container `migrate` says which of the two it is |
| no `specpulse-hosted-compare-r1` at all, minutes after SWITCH | the site's pod is not Ready, so `specpulse-hosted-app` is not Ready at SWITCH's revision, and Flux makes no Job of this set until it is | the command of the gate lines, in the introduction, shows `specpulse-hosted-app` with a `READY` that is not `True`, and the second command here shows the pod and its init containers. When the pod gets Ready the Job is made by itself. If it does not: BACK AFTER SWITCH, whose step 1 is applied when the wait of `specpulse-hosted-app` has ended, up to 20 minutes after its merge |
| `COMPARE_FAILED` | "When COMPARE or RESUME fails" of the private runbook; its row of `step=site` is not met here | as that table says |

**What this comparison does not check, and what stands in its place.** The private site's `compare` first waits until
it sees a session of the site's server in the database (its step `site`). This one does not: the hosted service opens a
session for each look of its poll and closes it again, and makes a workspace's own sessions at its first request, so
behind the maintenance page there is none to wait for. A run of the hosted service on PostgreSQL with a made-up
workspace (2026-12-26) showed just that: before a member's first request no session of the name `specpulse` lasts
longer than its look, 15 to 20 ms every five seconds; after that request the service keeps four to six idle ones,
seen up to 65 s old. The comparison passed without the wait in each of four runs.
In its place: Flux makes the Job only when the site's layer is Ready, which is after the pod's `migrate`
(`dependsOn: specpulse-hosted-app` in `kubernetes/apps/clusters/ai/specpulse-hosted-move.yaml`, and `wait: true` of that
layer in `kubernetes/apps/clusters/ai/specpulse-hosted.yaml`); and the reviewer reads the pod with the second command
above, before `COMPARE_OK` counts. No Job asks the running site itself: that is the owner's look ("After SWITCH,
before the owner's word", 6).

### Live check 3: BACK BEFORE SWITCH and a move Job that still runs

**The rule: BACK BEFORE SWITCH is merged once the move Job has ended**, by its last line. The script ends itself 108
minutes after its start, two minutes below the Job's deadline of 110 (`kubernetes/apps/specpulse-hosted-move/move-job.yaml:16`, `activeDeadlineSeconds: 6600`),
and so before the stop rule: the pod stays, as Failed, with its last line. The
script's test kills the move first and takes the way back after it. The two beside each other were run once, in local
containers on a made-up workspace (2026-12-26): the move got SIGTERM while the way back waited for its lock, and the way
back ended with `BACK_OK`. With Flux, on the cluster, they were never run. Before step 1 of that way back is merged, the
reviewer reads:

```sh
k get job specpulse-hosted-move-r1 -o custom-columns=NAME:.metadata.name,START:.status.startTime,ACTIVE:.status.active,FAILED:.status.failed,SUCCEEDED:.status.succeeded
k logs job/specpulse-hosted-move-r1 --tail=5
k get pods -l job-name=specpulse-hosted-move-r1 -o jsonpath='{..terminated.message}'
```

**Good:** nothing under `ACTIVE`, `1` under `FAILED`, and the last line is `MOVE_FAILED step=<name> exit=<n>`, with
`exit=143`, after a `note:`, if it ended itself. Then step 1 is merged, and the reviewer reads the way back itself:

```sh
k logs job/specpulse-hosted-back-r1 --tail=5
```

It ends with `LOSS 0` and `BACK_OK`.

| Another answer | What it means | Way on |
|---|---|---|
| `1` under `ACTIVE` | the move runs | wait: the script ends itself 108 minutes after its start, and the Job's deadline is at `START` and 110 minutes. That is the rule |
| no Job of that name | Flux has not made it: the backup of COPY OFF is not `Completed`, or the gate did not pass | nothing of the move ran. BACK BEFORE SWITCH may be merged: the site is at 0 replicas and its file was not touched |
| nothing under `ACTIVE`, and no last line | the pod was killed from outside, or the Job met its deadline first, which deletes the pod | a failure of the step that began last: step 1 may be merged |
| the owner will not wait, and step 1 is merged while `ACTIVE` is `1` | Flux removes the move Job, and its pod gets SIGTERM and 30 seconds. `specpulse-hosted-back-r1` waits up to 120 seconds for the lock that the move holds (`kubernetes/apps/specpulse-hosted-move/move.sh:227`) | with the lock it goes on as after any kill. Without it its log has `error: another Job of the move is at work` and `BACK_FAILED`, and it has changed nothing: the same Job with the next number, in a reviewed pull request |
| `BACK_FAILED step=loss exit=3` | PostgreSQL holds writes, or with `LOSS unknown` it did not say whether it does | "What to merge when", its rows for each |

### Live check 4: the times of the move and of the pages

The figures of the window are the private site's, for a file of about the same size. On this workspace's data, and on
the cluster, nothing was timed. **Measured on 2026-12-26 on a worker's local disk, not on the cluster**, with the
private site's scripts and PostgreSQL 17.12 with TLS, on a file of 4.1 GB, about the same size as this workspace's
(counts and seconds only): the move 1121 seconds, of which `copy` 78, `schema` 4, `load` 676, `index` 74, `verify` 184,
`figures` 33 and `pages` 56; the comparison 41; the resume 59; the way back 17. This set's copy of the script has one
step more, `tenant`, which is one statement. **The cluster's storage is slower and was not measured: these are no
promise for the window, and the bounds stand.** The bounds, and what holds them:

| What | Its bound | Where |
|---|---|---|
| MOVE, all of its steps, with `figures` and `pages`: every page of the menu from the copy and from PostgreSQL | 108 minutes, at which the script ends itself, two below the Job's deadline of 110, and the stop rule of two hours. No step has a limit of the script's own; in `schema` the product gives the statement that empties every table 900 seconds | `kubernetes/apps/specpulse-hosted-move/move-job.yaml:16`, `activeDeadlineSeconds: 6600` |
| the same pages in COMPARE, from PostgreSQL alone | 28 minutes, at which the script ends itself, two below the Job's deadline of 30 | `kubernetes/apps/specpulse-hosted-move/compare-job.yaml:16`, `activeDeadlineSeconds: 1800` |
| and once more in RESUME, before it lets the writes in | 28 minutes, at which the script ends itself, two below the Job's deadline of 30 | `kubernetes/apps/specpulse-hosted-move/resume-job.yaml:17`, `activeDeadlineSeconds: 1800` |

As each of them ends, the reviewer reads how long it took:

```sh
k get jobs -o custom-columns=NAME:.metadata.name,START:.status.startTime,END:.status.completionTime,FAILED:.status.failed,WHY:.status.conditions[*].reason
k get pods -l job-name=specpulse-hosted-move-r1 -o jsonpath='{..terminated.startedAt} {..terminated.finishedAt}'
k logs job/specpulse-hosted-move-r1 | grep -E '^step [a-z]+: done seconds='
```

**Good:** `END` is before `START` and the bound, nothing is under `FAILED`, and the log has the seconds of every step.
A Job that failed has no `END`: the second command has the times of its pod. The worker writes the seconds on the
issue: the stop rule of a later workspace is made from them.

**`step schema` over 300 s: the move goes on, it is under its limit of 900 s;** its figure goes to the owner with the
others. The step empties every table in one statement, and the time of that is the storage's, not the rows': the
product gives the statement 900 seconds. The line to read is `step schema: done seconds=<n>`, in the same output. Over
the limit the move ends with `MOVE_FAILED step=schema`, and `QueryCanceled` in `the look at the seeds`: the storage was
too slow for the emptying. The one rule: BACK BEFORE SWITCH, and the figure goes to the owner.

| Over the bound | What is seen | Which gate fails, and the rule |
|---|---|---|
| MOVE | `MOVE_FAILED step=<name> exit=143` at 108 minutes, with the note that it ended itself | there is no `MOVE_OK`, so no SWITCH. The one rule: BACK BEFORE SWITCH, all three steps. Nothing is lost, and the target stays as it is |
| COMPARE | `COMPARE_FAILED step=<name> exit=143` at 28 minutes, with the note that it ended itself | there is no `COMPARE_OK`, so no RESUME. The site shows its pages behind the maintenance page and nothing is lost. A longer deadline is a pull request with the next number, or BACK AFTER SWITCH: the owner decides, since the site stays closed meanwhile |
| RESUME, before it lets the writes in | `RESUME_FAILED step=<name> exit=143`, with another step than `resume` | work stays stopped. "When COMPARE or RESUME fails" of the private runbook: the next number. At `step=resume` the writes are in: its row there |

## What to merge when

| What you see | Merge |
|---|---|
| `OFFLINE_SET_FAILED`, `PREFLIGHT_FAILED`, or the backup does not pass | nothing further: the site runs. Correct it, with the next number |
| `MOVE_OK` | SWITCH |
| `MOVE_FAILED`, whatever the step | BACK BEFORE SWITCH: step 1, after `BACK_OK` step 2, then step 3. "When MOVE fails" of the private runbook has the rule, and what each last line means for the search afterwards |
| `MOVE_FAILED step=preflight`, "the window .. is over" | the same. A new start is a new pull request, in a new window |
| the move hangs, or the stop rule is reached | the same, once the move Job has ended: "A move that still runs" of the private runbook |
| `COMPARE_OK` and the owner's word | RESUME |
| `COMPARE_FAILED` or `RESUME_FAILED` | the table "When COMPARE or RESUME fails" of the private runbook |
| the owner says no | BACK AFTER SWITCH: step 1, after `BACK_OK` step 2, then step 3 |
| `LOSS <n>` with a number above 0, and `BACK_FAILED step=loss exit=3` | nothing yet. Nothing was changed. PostgreSQL holds writes: the owner decides |
| `LOSS unknown` and `BACK_FAILED step=loss exit=3`, and RESUME is not merged | nothing was changed: the server did not answer, so the count could not be had. If it will answer soon, wait: the same Job with the next number, in a reviewed pull request, can count then. If it is lost: "BACK when the server is lost" |
| the same, and RESUME is merged | **never the pull request for a lost server**: `unknown` can hide real writes then. The owner decides |

**Two ways back are prepared, each of three pull requests.** Which one depends only on whether SWITCH was merged:

| | From | Step 1, the file | Step 2, the site | Step 3 |
|---|---|---|---|---|
| **BACK BEFORE SWITCH** | every point between MOVE and SWITCH: `MOVE_FAILED` at any step, a comparison that differs, the stop rule | the site is on SQLite at 0 replicas already. `specpulse-hosted-back-r1` takes the place of the Jobs of the move; the gate and the layer of the copy go | 1 replica | maintenance off |
| **BACK AFTER SWITCH** | after SWITCH and before RESUME: `COMPARE_FAILED`, the owner's no | the site on SQLite again, at 0 replicas, and `specpulse-hosted-back-r1` in place of the Jobs of the move | 1 replica | maintenance off |

Each step of the one leaves the same files as that step of the other. Only the state they start from differs.

**Step 1** leaves the site at 0 replicas and puts the old file back to `app.db`, if the move had set it aside; it does
not wait for the gate. Merge it once the move Job has ended. The script's test takes this way back after each command
of the move that fails, after each comparison that differs, and after the deadline or a kill in each step.
**Step 2** starts the site on it. **Never before `BACK_OK`. Merged earlier, the pod can keep the back Job from ever
running; the way out is a reviewed pull request that sets 0 replicas again.** Why: the site's pod takes the claim
`customers`, which is `ReadWriteOnce`, on its node. A back pod that is not yet there cannot come: its anti-affinity
keeps it off the node of the site's pod (`back-job.yaml`, `podAntiAffinity` by `kubernetes.io/hostname`), and the claim
keeps it off every other node. It waits unscheduled; set back to 0 replicas in time it runs, and after the Job's
deadline of 30 minutes there is no pod and no last line, and the way back is the same Job with the next number. A back
pod that has the volume already goes on. No init container holds this site's pod back, as one does at the private
site: the site starts, and once the old file was set aside it refuses the workspace, because the application makes no
file beside `before-postgresql/`; it opens it after `BACK_OK`. While the old file is still in its place (a move that
failed before its last step) the site opens that file, in which work is stopped until the Job has lifted the stop.
Before RESUME nothing is lost (`LOSS 0`). After it the Job refuses with `BACK_FAILED step=loss exit=3` until a pull
request names the number as `ACCEPT_LOSS`: the owner decides. **Step 3** empties the maintenance page again: a new
commit, never a revert, and only after `BACK_OK` and one signed-in page of the workspace. The Flux objects are Ready
and `/healthz` answers after a failed way back too, so neither says that the site can be opened. The site is not back
for its customers before it. **The target database stays as the move left it**: neither way back empties or removes it.

**A second window after BACK** needs a new `MOVE_ID` (`m2`), a new empty database (a `Database` object
`workspace_a_m2` in `specpulse-hosted/data`) with the generation 2, and the backup under `-m2`. The private runbook, "The ways back" ("A second window
after BACK"), has the reasons. These pull requests are not prepared. The test in the data layer that counts databases must
be told of `_m2` first.

**No Job deletes the old file or drops a database.** The old file lies in `before-postgresql/m1/specpulse-live.db`
until the owner decides.

**Never revert MOVE while `specpulse-hosted-move-r1` runs: wait for its last line. And a revert is no way back at any
time.** In one commit it takes the Job out of Git, gives the site its replica and takes the maintenance page away.
Nothing keeps the site's pod off the node of a move pod that still runs: the anti-affinity is the Job's, and it is asked
only when the Job's pod is scheduled. What happens then depends on the step the Job is at, and no check of this set
covers it. Before SWITCH the way back is BACK BEFORE SWITCH, all three steps, never a revert.

### BACK when the server is lost

**Only when `sp-data-pg` does not answer and will not soon, the move had come to its step `open`, and RESUME is not
merged.** Then step 1 of either way back ends with `LOSS unknown` and `BACK_FAILED step=loss exit=3`, with nothing
changed: the old file is whole, in its place or in `before-postgresql/m1/`, and the site stays closed. A server that was
lost before `open` needs nothing of this: step 1 ends with `LOSS 0` and `BACK_OK` without it.

The pull request is prepared, and **never merged unless the server is lost, and then only on the operator's word**. It is
step 1 with the Job `specpulse-hosted-back-r2` and `ACCEPT_LOSS` `unknown`. Its description says on which state it merges and
which step 2 follows.

- **`unknown` accepts only a count that cannot be had** (`kubernetes/apps/specpulse-hosted-move/move.sh:801`). If the
  server answers after all, 0 goes on, and any other number stops the Job again. The question is asked once, with 15
  seconds to connect: a server that is up and refuses that one session reads as `unknown` too.
- **Before RESUME it gives up no write of the site.** The move makes the application's role read-only before it opens the
  database (`move.sh:450-460`), and only RESUME ends that (`move.sh:751`). It is a default and no privilege: a write by
  something else would not be seen, and that is what is accepted.
- **Nobody deletes the server's `Cluster` before `BACK_OK`.** The Job mounts the Secrets `sp-data-pg-app` and
  `sp-data-pg-ca`, and does not start without them.
- The Jobs' layer waits for the site's layer and not for the server's (`specpulse-hosted-data`), so the Job is made
  without the server. The site's layer has to get Ready at that revision, at 0 replicas; it comes after the layers of
  the installer and of the identity provider, which have to be Ready too.

## After the move

1. The nightly dump (20:00 UTC) of the same day holds the workspace, and Velero and the off-site copy have taken it.
2. The restore rehearsal, on the worker, as in the private runbook. Its record goes into TIDY as `REHEARSAL`.
3. **The off-site sync of 04:00 UTC has carried the copy off the volume.** It is the first run of the CronJob
   `rclone-offsite` in `backup-offsite` that began after the backup's `COMPLETED`, and it must have succeeded. Its time
   goes into TIDY. Until then nobody deletes the old volume or its PV, or gives the volume free for something else. No
   pull request of this set does either, at any step, and a test keeps it so.
4. TIDY, after 1 to 3. Its Job only reads. **From MOVE until TIDY has taken the Jobs of the move out of Git, the image
   pin, `move.sh` and `checks.py` are not changed**: the image and the name of the generated ConfigMap are in every
   Job's template, and Flux runs a Job again whose template has changed. "A pin during the move" of the private
   runbook has the rule, and what a second run of each Job does: after its good end it changes nothing.
5. **Last**, a pull request takes away `kubernetes/apps/specpulse-hosted-move/`, its Flux file, its tests and their
   step, and its entry in `test_manifest_paths.py`. Whichever of the two sets goes last takes
   `scripts/tests/test-specpulse-move.sh` with it: the step of each needs it.

**These tools refuse the workspace after the move**: the offline backup, which says so
(`workspace-missing-at-capture`, after the site was stopped: do not start it), the clone tool, and the commands
`secret-set` and `secret-check` of `specpulse.hosted`, which only say `error: the command failed (UnsupportedSQL)` and
end with exit 2 (seen in a run on a made-up workspace, 2026-12-26).
The registry in `/control` has no fresh backup from then on.

## A later workspace

The same Jobs, with other values. A workspace that is not in `SP_PG_TARGETS` stays on its file and works beside a
moved one, so there is no hurry.

**What must be true first:** the move above is tidied up. The nightly dump is encrypted, or somebody has decided
that a second customer's data may be in the readable one; a test in the data layer stops the second database until
then. The server has room and connections for both (80 for the application's role, together). The offline set can no
longer be made once a workspace has moved, so **the gate has to ask for something else**: decide which backup of the
registry and of the files counts before this is planned. And the copy off the volume takes the whole of `customers`, so
**it holds the files of every workspace**, not only of the one that moves.

**What changes in the pull requests:**

| Where | The first workspace | A later one |
|---|---|---|
| every Job, the site, the backup's hook | the key `workspace-a` of the Secret | a new key `workspace-b` |
| `specpulse-hosted/data` | made with the server: `workspace_a` | a `Database` object `workspace_b`, owner `specpulse_owner`, retained |
| the Jobs' `PG_DATABASE`, the `migrate` init container | `workspace_a` | `workspace_b`; the site needs one `migrate` for each database |
| the Jobs' and the backup's names | `-r1`, `-m1` | numbers and an id that were not used yet |
| `SP_PG_TARGETS`, `TENANT` | one entry, `<realm>:1=..` | a second entry, after a space, with its own realm and `:1` |

The whole site is down for the window, the first customer too. A small file takes minutes: the deadline can be as
low as 45 minutes and the window one hour.
