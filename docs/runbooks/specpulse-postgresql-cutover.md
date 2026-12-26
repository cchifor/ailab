# Runbook: move specpulse.chifor.me from SQLite to PostgreSQL

The private site keeps its data in one SQLite file, `/data/specpulse.db`. This is how the data goes to the PostgreSQL
server `specpulse-pg` (application issue #168; the server is in `docs/runbooks/specpulse.md`, "PostgreSQL instance").

**Nobody types a command into a pod or a database.** Every step is a Job in `kubernetes/apps/specpulse-move/` that Flux
applies after a reviewed pull request, a second try and the way back included. The people merge, read and look.

The site is down from the merge of MOVE until SWITCH has rolled: an estimate of 60 to 110 minutes. The edge answers its
503 page meanwhile. At the end of the move the old file leaves its place, so that nothing opens it by accident, and
waits untouched in `/data/before-postgresql/m1/`. **From SWITCH until RESUME nothing can write to the new
database**: the server refuses it. So until RESUME the way back loses nothing.

## The pull requests, in order

Every one carries the label `no-automerge`, so no bot merges it. The review bots review each one as any other pull
request, and so none is held by a `WIP: ` title: that would keep the review away too. **The operator merges each one,
by the owner's merge at the head that was reviewed**, one at a time, and reads the last line of the Job's log before
the next. A push after the review needs a new review.

**Prepared, reviewed and green before the window:** PIN, COPY OFF, MOVE, SWITCH, REHEARSAL, REHEARSAL AWAY, RESUME,
and both ways back with their two steps each: BACK BEFORE SWITCH and BACK AFTER SWITCH. **Nothing else is prepared.**
A second try of a step, a new copy, a second window, COPY TRIAL and TIDY are each a pull request that is written and
reviewed when it is needed, never in the window that failed.

**One rule before SWITCH: any failure means BACK BEFORE SWITCH.** `SOURCE_FAILED`, a copy that does not pass its gate,
`MOVE_FAILED` at any step, a comparison that says `DIFFERENT`, a move that hangs, the stop rule: none of them is
repaired in the window. The site goes back to its untouched file, and a second try is a new reviewed pull request in a
new window.

| # | Name | What it changes | Merged | Next only after |
|---|---|---|---|---|
| 1 | PIN | the image that can do both; the site stays on SQLite. The scripts, the network rules, `specpulse-preflight-r1` for the target and `specpulse-source-r1` for the file | a day or more before | `PREFLIGHT_OK`, `SOURCE_OK`, and a day of normal runs |
| 2 | COPY TRIAL | a Velero backup of the site's volume, to measure it. The site runs on | days before | both `Completed`, and the figures are known |
| 3 | COPY OFF | the same under the name that counts, `specpulse-before-postgresql-m1`, and `specpulse-source-r2`, the look at the file once more. **The gate of the move** | about T-45 min | the gate, "The copy off the volume", and `SOURCE_OK` |
| 4 | MOVE | the site to 0 replicas, and `specpulse-move-r1` | T0 | `MOVE_OK id=m1 sha256=<copy>` |
| 5 | SWITCH | the site on PostgreSQL, 1 replica, work still stopped; `specpulse-compare-r1` | after `MOVE_OK` | `COMPARE_OK` |
| 5a | REHEARSAL | the scratch database `specpulse_rehearsal_r1` and `specpulse-pg-rehearsal-r1`: a dump of the new database, restored into the scratch and compared | after `COMPARE_OK` | `REHEARSAL_OK`, whose line goes into the pull request of RESUME |
| 5b | REHEARSAL AWAY | both go again: the server's operator removes the scratch database with its object | after `REHEARSAL_OK` is written down | the scratch database is gone, and **the owner's word** |
| 6 | RESUME | `specpulse-resume-r1`, and `specpulse-pg-dump-once-r1`: the nightly dump, once, now | after the word | `RESUME_OK`: the running site writes. `DUMP_ONCE_OK`: the first recovery point |
| 7 | TIDY | the other Jobs go; `specpulse-tidy-r1` checks the old file and its copy once more. It holds the record of the restore rehearsal off the cluster | days later | `TIDY_OK` |

COPY TRIAL and TIDY are in this table for their place in time. They are not in the prepared set.

**RESUME is the point of no return.** From the application's first write on, the way back loses data.

### What to merge when

| What you see | Merge |
|---|---|
| the copy off the volume passes its gate, `specpulse-source-r2` says `SOURCE_OK`, and the volume has room | MOVE |
| `SOURCE_FAILED` | nothing: no MOVE, and the window is over. The site was not touched. "The look at the file" says what each step refuses |
| the weekly backup of the day is not `Completed` (a Sunday) | nothing: no MOVE until it is |
| the volume has no room | nothing: no MOVE. "Room on the volume" |
| the copy failed, or it is older than `COPY_MAX_AGE` | nothing: no MOVE, and the window is over. A new copy is a new pull request |
| no such copy | nothing: no MOVE |
| `MOVE_OK` | SWITCH |
| `MOVE_FAILED`, whatever the step | BACK BEFORE SWITCH 1, and after `BACK_OK` its step 2. "When MOVE fails" |
| the move Job hangs, or two hours have passed without `MOVE_OK` | the same, **once the move Job has ended**: it ends itself after 110 minutes. "A move that still runs" |
| `COMPARE_OK` | REHEARSAL |
| `COMPARE_FAILED` | "When COMPARE or RESUME fails". Not RESUME |
| `REHEARSAL_OK` | write the line into the pull request of RESUME, then REHEARSAL AWAY |
| `REHEARSAL_FAILED` | REHEARSAL AWAY, and **no RESUME**: "The restore rehearsal". The owner decides between BACK AFTER SWITCH and a new rehearsal |
| the scratch database is gone, and the owner's word | RESUME |
| `RESUME_OK` and `DUMP_ONCE_OK` | nothing: the site works. TIDY days later |
| `RESUME_FAILED` | "When COMPARE or RESUME fails" |
| the owner says no, after SWITCH | REHEARSAL AWAY if the scratch database is there, then BACK AFTER SWITCH 1, and after `BACK_OK` its step 2 |
| `BACK_FAILED step=loss exit=3` | nothing yet. The log says how many transactions would be lost: the owner decides |

## Read a Job

```sh
k() { kubectl --context admin@ai -n specpulse "$@"; }
k get jobs -l app.kubernetes.io/part-of=specpulse
k logs job/specpulse-move-r1 --tail=60
```

The last line is `<MODE>_OK ..` or `<MODE>_FAILED step=<name> exit=<n>`, and the pod keeps it as its termination message
(`k get pods -l job-name=specpulse-move-r1 -o jsonpath='{..terminated.message}'`). The log holds step names, seconds,
counts and digests, and no value of the site's data. A Job tries once. If a pod was killed from outside there may be no
last line: treat that as a failure of the step that began last.

| Job | Good last line | It does |
|---|---|---|
| `specpulse-preflight-r1` | `PREFLIGHT_OK` | reads only, and has no volume: names, DNS, TLS with the cause if it is refused, both logins, server version, roles, the image's SQLite, the empty database |
| `specpulse-source-r1`, and `-r2` in the window | `SOURCE_OK restore_point=<name> sha256=<digest> bytes=<n>` | reads only, beside the running site, with `/data` mounted read-only, no Secret and no network: "The look at the file" |
| `specpulse-move-r1` | `MOVE_OK id=m1 sha256=<copy>` | stop, copy, schema, load, post, index, verify, open (for reading only), figures, pages, proof, aside (the old file leaves its place) |
| `specpulse-compare-r1` | `COMPARE_OK id=m1` | that the application may not write yet, the rights of the server's own roles, and the data of the menu's pages from PostgreSQL against the digests that the move noted; reads only |
| `specpulse-resume-r1` | `RESUME_OK` | makes the same comparison itself and proves that nobody wrote yet; only then the application may write. It ends the sessions that the site holds open, since each keeps the right it began with, and work goes on |
| `specpulse-tidy-r1` | `TIDY_OK id=m1` | the digests of the old file, `/data/before-postgresql/m1/specpulse-live.db`, and of its copy; reads only |
| `specpulse-pg-rehearsal-r1` | `REHEARSAL_OK dump=<time> sha256=<digest> bytes=<n> tables=<n> rows=<n> figures=<digest> scratch=specpulse_rehearsal_r1` | the nightly dump once, then its restore into the empty scratch database and the comparison: "The restore rehearsal". It writes to the scratch database alone |
| `specpulse-pg-dump-once-r1` | `DUMP_ONCE_OK dump=<time> sha256=<digest> bytes=<n>` | the nightly dump once, at RESUME: "The first recovery point" |
| `specpulse-back-r1` | `BACK_OK` | the way back, with the site at 0 replicas: tells what PostgreSQL would lose, puts the old file back to `/data/specpulse.db` after its digest fits, and lifts the stop in it |

## Days before

1. Merge PIN. The site rolls as with any release (`docs/runbooks/specpulse.md`, "Update to a new specpulse release").
   Its new first init container, `data-file-in-place`, refuses a start on SQLite while the old file is set aside. That
   is what keeps a revert, or step 2 of a way back merged too early, from making an empty site.
2. `PREFLIGHT_OK`. Any `check <name>: FAILED` line names what is wrong. The fix is a pull request that also names the
   preflight `-r2`, since a Job runs once. `check tls session: FAILED` says why: no TLS, another CA than the mounted
   one, another host name, or expired. The application itself would say only "no connection, run it again in two
   minutes": repeating never helps against a certificate. No password is sent before that check passes.
3. `SOURCE_OK` of `specpulse-source-r1`: "The look at the file", below. It is the same Job that runs again in the
   window, so what it would refuse then is known days before. It is also the first time that the volume is mounted
   beside the running site: live check 1, in "Live checks", is read at this step.
4. What no Job can see, the operator reads: free space on the server's volume (the dry run needed 5.0 GB for a file of
   4.1 GB: have 8 GB). The room on `/data` is checked by the look at the file, and over a week by the operator: "Room
   on the volume", below.
5. Merge COPY TRIAL, and **measure before a day is announced**. These only read:
   - the last seven nights of this volume, the start, the end and the bytes:

     ```sh
     kubectl --context admin@ai -n velero get podvolumebackups.velero.io --sort-by=.status.startTimestamp \
       -o custom-columns=NS:.spec.pod.namespace,VOLUME:.spec.volume,START:.status.startTimestamp,END:.status.completionTimestamp,DONE:.status.progress.bytesDone,TOTAL:.status.progress.totalBytes,PHASE:.status.phase \
       | grep -E '^(NS|specpulse) +(VOLUME|data) '
     ```

   - the hook's seconds: in the trial, the start of the Backup to the start of its PodVolumeBackup. It was 4.3 minutes
     at 2.5 GB, so count about 7 at 4.1 GB; over 600 seconds it fails;
   - the room, over a week and not at one moment: `kubelet_volume_stats_used_bytes` and
     `kubelet_volume_stats_available_bytes` with `namespace="specpulse", persistentvolumeclaim="specpulse-data"`;
   - the trial itself: exactly one volume, and the time of the whole.
6. Announce three hours of a morning. **Keep clear of 22:30 to 05:00 UTC.** The times that are taken, all UTC, as the
   repository has them: the hosted site's dump at 22:30, this site's dump at 23:00, on a Sunday the hosted site's
   restore check at 23:30, Velero's backup of the hosted identity at 01:30, Velero's daily backup at 02:00, **on a
   Sunday Velero's weekly backup at 03:00**, and the off-site copy at 04:00. The hosted site's prune Job keeps clear
   of 02:00 to 03:00 by itself. The site's own weekly analysis begins on Sundays at 04:00. In the window the look at
   the file refuses by itself from 02:00 to 05:00 UTC on a Sunday (its step `window`), and whenever an analysis still
   runs (its step `idle`).

### The look at the file

`specpulse-source-r1` runs with PIN, days before, and `specpulse-source-r2` with COPY OFF, in the window. It is the
one Job that sees the file **before the site goes to 0 replicas**. It runs beside the site's pod with `/data` mounted
read-only, and it has no Secret and no network, so it can change nothing. It ends with
`SOURCE_OK restore_point=<name> sha256=<digest> bytes=<n>`, or with `SOURCE_FAILED step=<name> exit=<n>`:

| Step | It refuses |
|---|---|
| `window` | from `WEEKLY_BEFORE` minutes before the time of Velero's weekly backup (`WEEKLY_SCHEDULE`, `0 3 * * 0`: Sundays 03:00 UTC) until `WEEKLY_AFTER` minutes after it. The script's own values are 60 and 180: 02:00 to 06:00 UTC on a Sunday. **`specpulse-source-r2` sets `WEEKLY_AFTER` to 120, so in the window it refuses from 02:00 to 05:00 UTC on a Sunday**. **It reads the clock, not Velero**: no Job of this set may ask the cluster. So the time alone proves nothing: that the weekly backup of the day is `Completed` is a required gate line of MOVE, read by the operator |
| `file` | no file at `/data/specpulse.db`; a file that is not of the image's schema (0038); no administrator in it; less free room on `/data` than twice the file with its `-wal`. The line `volume: <free> bytes free, <need> needed` has the figures |
| `idle` | the product's own `specpulse work status`, of the file: the lease is held, an analysis runs, a request for an analysis or a validation waits or has begun, an occurrence of the schedule waits, a backfill is unfinished or failed, or the triggers of the work switch are not intact. The line names kinds and counts, and no value. Quality jobs that wait are told and not refused, as in the product's own `drained` |
| `restore-point` | no copy of the site's own backup in `/data/backups`, or the newest is older than 26 hours (`RESTORE_POINT_MAX_AGE`). It prints the name of the newest copy, its SHA-256 and its bytes. `-r2` first waits, up to `HOOK_WAIT` seconds, for the copy that the hook of COPY OFF writes, and refuses if it sees no hook end and no copy newer than its own start |

Its limits. It looks at one moment: an analysis that somebody starts after it is not seen, which is why MOVE stops
work first and waits for the lease. While no connection of the site is open the file has no journal beside it, and
the product's command cannot open it on a read-only volume: the Job then reads the same status from the main file as
it stands, which holds all of the data at that moment, and says so in its log. If the hook's copy is the same as the
newest one, the hook keeps none, and the newest one is named: it holds the same bytes.

## The window

| When | Who | What | Way back |
|---|---|---|---|
| T-60 min | operator | Flux `apps` Ready, `specpulse-pg` healthy, no analysis on the page Runs; hold other merges into `kubernetes/apps/**` | none needed |
| about T-45 min | operator | merges COPY OFF. The site runs on. Plan 15 minutes: the hook, then the volume (46 to 91 seconds in the last three nights). `specpulse-source-r2` runs beside it. **On a Sunday COPY OFF is not merged before 05:00 UTC**: the look refuses until then | none needed |
| just before T0 | operator | the gate of COPY OFF and `SOURCE_OK` of `specpulse-source-r2`, whose lines go into the pull request of MOVE, and **the room on the volume**. **On a Sunday MOVE is not merged before the weekly backup of the day is seen `Completed`.** If the copy or the look does not pass: no MOVE, and the window is over | none needed |
| T0 | operator | merges MOVE | BACK BEFORE SWITCH |
| to about T+75 | the Job | the move: plan an hour. The dry run on the real data took 26 minutes on a busy machine, the storage here is slower, and `figures` and `pages` come on top | BACK BEFORE SWITCH |
| `MOVE_OK` | operator | merges SWITCH | BACK AFTER SWITCH |
| about T+90 | operator | reads "After SWITCH" below, and after `COMPARE_OK` merges REHEARSAL. Plan 30 minutes for it: it is not timed on the real data | BACK AFTER SWITCH |
| meanwhile | owner | signs in and **looks, without saving anything** | BACK AFTER SWITCH |
| `REHEARSAL_OK` | operator | writes its line into the pull request of RESUME and merges REHEARSAL AWAY | BACK AFTER SWITCH |
| the owner's word | operator | merges RESUME, with the word and the line of the rehearsal in the pull request | LATE only, with loss |
| `RESUME_OK` | operator | reads `DUMP_ONCE_OK` and writes its line on the issue: "The first recovery point" | |

**Stop rule: no `MOVE_OK` two hours after T0 means BACK BEFORE SWITCH.** The Job ends itself after 110 minutes of its
own time (`activeDeadlineSeconds: 6600`), so at the stop rule it has ended.

`KubeJobFailed` after a failed Job is expected, and so is an alert that the site is down during the window.

### The copy off the volume

The checked copy that the move makes at T0, in `/data/before-postgresql/m1/`, is on the same volume as the original. It
does not survive the loss of that volume. So **before** T0, with the site running, COPY OFF puts the volume into
Velero's store, as every night, but under a name of its own and for 30 days.

**`COPY_MAX_AGE` is 2 hours.** (The one place that says so.)

**The gate: no MOVE unless this copy is complete, not older than `COPY_MAX_AGE` at T0, and named by its digest.** The
operator reads:

```sh
kubectl --context admin@ai -n velero get backups.velero.io specpulse-before-postgresql-m1 \
  -o custom-columns=NAME:.metadata.name,PHASE:.status.phase,ERRORS:.status.errors,START:.status.startTimestamp,COMPLETED:.status.completionTimestamp,EXPIRES:.status.expiration
kubectl --context admin@ai -n velero get podvolumebackups.velero.io -l velero.io/backup-name=specpulse-before-postgresql-m1 \
  -o custom-columns=POD:.spec.pod.name,VOLUME:.spec.volume,PHASE:.status.phase,START:.status.startTimestamp,DONE:.status.progress.bytesDone,TOTAL:.status.progress.totalBytes,SNAPSHOT:.status.snapshotID
kubectl --context admin@ai -n specpulse logs job/specpulse-source-r2 --tail=3
kubectl --context admin@ai -n velero get backups.velero.io -l velero.io/schedule-name=velero-weekly \
  --sort-by=.status.startTimestamp -o custom-columns=NAME:.metadata.name,PHASE:.status.phase,START:.status.startTimestamp,COMPLETED:.status.completionTimestamp
```

1. The name is this window's own, `specpulse-before-postgresql-m1` or its last number. Not the trial, not a nightly one.
2. The first line has the phase `Completed` and no errors (`<none>` or 0).
3. The second command gives **exactly one line**: the site's pod, the volume `data`, `Completed`, as many bytes done
   as in total, and a `SNAPSHOT` that is not `<none>`. No line means that no volume was copied, whatever the first
   command says.
4. From `COMPLETED` to T0 it is not longer than `COPY_MAX_AGE`.
5. The third command ends with `SOURCE_OK restore_point=<name> sha256=<digest> bytes=<n>`: the copy that the hook of
   this backup wrote into `/data/backups`. If the time in its name is older than the start of the Backup, the hook
   found nothing changed and kept no new copy: the named one holds the same bytes, and the Job's log has `the backup
   that was at work has ended`.
6. **On a Sunday:** the last line of the fourth command is the weekly backup of this day, `velero-weekly-<stamp>`, and
   its phase is `Completed`. While it is `InProgress`, or there is none of this day yet: no MOVE.

**The gate lines of MOVE.** Its pull request carries them, filled in, before it is merged, so that the restore point of
this window can be named by anyone afterwards:

| Line | Read from |
|---|---|
| `copy off the volume: <name> Completed at <time>, errors <n>` | the first command: `NAME`, `PHASE`, `COMPLETED`, `ERRORS` |
| `volume: <bytes done> of <total>, snapshot <snapshotID>` | the second command: `DONE`, `TOTAL`, `SNAPSHOT`. With the snapshot's ID the copy is found in Velero's store even without the Backup object |
| `restore point: <name of the hook's copy> sha256 <digest> bytes <n>` | the last line of `specpulse-source-r2` |
| `weekly backup: velero-weekly-<stamp> Completed at <time>` | the fourth command; **required on a Sunday**, and `not a Sunday` on another day |
| `room on the volume: <bytes free>` | "Room on the volume", below, and the line `volume:` of `specpulse-source-r2` |

A fresh copy is cheap, so it is taken **as late as convenient**. In the last three nights the volume took 55, 91 and 46
seconds for 22.6, 25.1 and 18.2 GiB, and each whole daily backup 16 to 17 minutes. The hook comes before that.

**If the window slips, take a new copy, and never stretch the age.** A new copy is not prepared: it is a pull request
of its own, reviewed as the first, with the same object as `specpulse-before-postgresql-m1-r2`, since a Backup runs
once, and the look at the file with its next number beside it. After it the commands name `-r2`.

- **What is in it:** the volume as it is, and in `/data/backups` a checked copy of the database. Velero first runs the
  hook of the site's pod (`pre.hook.backup.velero.io/command`), for this Backup as for the nightly one. It copies the
  database with SQLite's own backup, checks it with `PRAGMA quick_check`, and keeps the three newest. The checked copy
  is the file to use, not `specpulse.db`, which was read while the site wrote. A hook that fails counts as an error, so
  the phase is not `Completed`.
- **What it does not have: accepted.** If the volume is lost inside the window, the site begins again from this copy,
  and **the writes between it and T0 are lost**. After `MOVE_OK` PostgreSQL holds every row on another volume, and going
  on loses nothing; only a way back would begin from this copy.
- **The old file** stays untouched on the volume, and the move makes its own checked copy at T0 as well. They are what
  BACK uses. The first nightly Velero backup after SWITCH (02:00) takes both off the volume too, for 7 days.
- **It stays**, whatever follows, BACK included: only its 30 days end it. No nightly or weekly rotation counts it. To
  use it is a restore into a new claim, in a reviewed pull request of its own.

### Room on the volume

`/data` has 50 GiB since 2026-12-26 (`docs/runbooks/specpulse.md`, "The data volume grows to 50Gi"). In December 2026
19.6 GiB were in use, and the peak of seven days was **29.9 GiB**, from the SQLite copies in `/data/backups`. On the
volume of that time, which was smaller, that peak left about 5.1 GiB free, and the move would have refused: that is
why the volume grew first. At 50 GiB the same peak leaves about 19 GiB free. That is an estimate: the filesystem keeps
a part of the volume for itself, about 2 % before the growth, and it is not measured at this size.

- **What the move needs free at its start:** twice the bytes of `/data/specpulse.db` with its `-wal`. For 4.14 GB that
  is **8.28 GB (7.7 GiB)**, so not more than about 41 GiB in use. It writes one of the two: the checked copy. The other
  is for step 2 of a way back, whose init container `backup` copies the file once more before it removes the oldest. Setting the old
  file aside is a rename and takes no room. A second try that has its copy asks for a quarter of the file.
- **The operator checks it just before T0, while the site still runs**, after the hook of COPY OFF has ended:

  ```promql
  kubelet_volume_stats_available_bytes{namespace="specpulse", persistentvolumeclaim="specpulse-data"} > 10e9
  ```

  One series: there is room, with some to spare. **An empty answer: no MOVE.** If the file has grown over 5 GB, use
  twice its size. Room is made by growing the claim in a reviewed pull request, or by removing old copies, which the
  owner decides.
- **The Job checks again, exactly, and refuses**: `volume: <free> bytes free, <need> needed`, then `not enough free
  space on the volume` and `MOVE_FAILED step=preflight exit=1`. That is before work is stopped and before anything is
  written, but **the site is at 0 replicas by then**. That is why the check before T0 is the one that counts. The way on
  is BACK.

**After SWITCH nobody writes SQLite copies any more.** Three places ran `backup.sh`: the init container `backup`,
Velero's hook on the pod, and a run by hand. The first two are not in the site on PostgreSQL, so nothing looks for the
file that is gone, and nothing fills the volume. The nightly dumps are on a volume of their own. During the window there
is no pod, so no hook. What stays on `/data`:

| What | About | Until |
|---|---|---|
| `/data/before-postgresql/m1/`: the old file and its checked copy | 8.3 GB | a later decision of the owner; no Job removes it |
| `/data/backups`: the last three copies, and the ones made by hand | 12.4 GB for the three | the same. Nothing rotates them any more |
| clones and workspaces | as before; these do grow | |

After step 2 of a way back the init container and the hook are there again, with their three copies.

### After SWITCH, before the owner's word

1. The pod is Ready. The log of its init container `migrate` says that the database is up to date, and the one of
   `github-token` that the stored token is kept. **Expected until `RESUME_OK`:** every few seconds the server's log has
   `scheduler: PgOperationalError`, and a save on a page ends with an error (500): the theme, a setting, a password, a
   review. Both are the refused writes. Anything else that fails is a finding. Agents get their answers, and the last
   use of their key is not noted.
2. `COMPARE_OK`. This is the first time that pages of the real data are read from PostgreSQL. **Without it do not merge
   RESUME**; RESUME would make the same comparison and stop as well, and work stays stopped. It asks for the page for
   signing in, which is an error (500, while the pod is Ready) if the site has another `secret-key` than the one its
   stored secrets were made with. Then it compares by digest the data of every page of the menu in its default view:
   Dashboard, Changes, Iterations, Validation, Quality, Contributors and Runs, and Iterations a second time with all
   its sets (`?show=all`). It is the data that the application gives to its own interface for the first administrator,
   at the moment that the move noted: `/api/v1/pages/<name>`. One line of the log for each: the name, the status, a
   digest and the bytes, and never a value. **Its limit:** it calls the application's code beside the site's pod, not
   the running server, the edge or a browser, and it does not see other filters, another period, or the details of one
   run, set or change. A page that is switched off in the site's settings answers 404 on both sides. How long the
   pages took, here and in MOVE, is live check 4.
3. The operator compares the same pages as they are shown, just before MOVE and now. Only times and the notice that
   work is stopped may differ.
4. **The operator reads in Prometheus** that the server's metrics are still collected, over 10 minutes. No alert watches
   this, and the exporter skips a database in silence if it may not connect to it. Both must hold:

   ```promql
   max_over_time(cnpg_collector_last_collection_error{namespace="specpulse"}[10m]) == 0
   cnpg_pg_extensions_update_available{namespace="specpulse", datname="specpulse"}
   ```

   The first gives a series (its value 0), and so does the second, whatever its value. An empty answer to either is a
   failure. In a second window the database is `specpulse_m2`. The Jobs cannot ask this: their network rule admits the
   database alone. What a Job can see, `specpulse-compare-r1` checks: `check role cnpg_metrics_exporter (connect): ok`,
   the right to connect after the site's own `migrate`, and nothing beyond it.
5. The owner signs in and looks at the same pages and at one run in detail. Signing in writes nothing. A save
   is refused and changes nothing, a theme included.

There is no dump at this point. The last SQLite state is the copy in `/data/before-postgresql/m1/`. Off
the volume there is the copy of before T0. The rehearsal, next, makes the first dump.

### The restore rehearsal

**RESUME is the point of no return, and after it the only way back from a lost server is a dump.** So before RESUME,
with the site still closed to writes, one dump is made and read back. REHEARSAL adds two objects, applied by a Flux
Kustomization of their own (`specpulse-pg-recovery`, which waits for nothing):

- the scratch database `specpulse_rehearsal_r1`, as an object of the server's operator (kind `Database`), empty, of
  the server's own encoding, owned by `specpulse_owner`;
- `specpulse-pg-rehearsal-r1`, in the server's own image, with the label, the credentials and the volume of the
  nightly dump. It runs `pg-recovery.sh rehearse`:

  1. **the nightly dump, once**: the script of `pg-dump-cronjob.yaml`, word for word. It leaves a complete dump in
     `/dumps/<time>`, as every night, with `SHA256SUMS`; the line `RECOVERY_POINT dump=<time> sha256=<digest>
     bytes=<n>` names the file of `specpulse` in it;
  2. **the restore**: `pg_restore` of that file into the scratch database, in one transaction. The database must be
     this role's own and hold nothing, or the Job refuses. Only its owner may connect to it;
  3. **the comparison**: for every table of `specpulse`, the number of its rows and a sum of a hash over the text of
     every row, against the same of the restored table; for every sequence its last value. The line before the last
     says how many tables, rows and sequences. A name that differs is told, and never a value.

**What `REHEARSAL_OK` proves:** that the dump which this server writes every night can be read back whole by its own
tools, and that every row of every table came back as it was. **What it does not prove:** the restore is on the same
server, so it proves the path of dump and restore, **not the case that the whole server is lost**. It did not go
through Velero or the off-site copy, and no application ran on the restored database. It is enough for the first days
only together with the first recovery point at RESUME (below) and the kept SQLite file. The real answer stays the
archive of the server's log with recovery to a point in time: infrastructure issue #2735.

**The script never writes to a database of the site, and removes none.** `SCRATCH` must be `specpulse_rehearsal_r<n>`:
`specpulse`, a database of a move, or any other name is refused before the server is asked anything. Every session is
read-only but the two that fill the scratch database. **The rule stays: no Job of this set removes a database.** The
scratch database goes when REHEARSAL AWAY takes its object out of Git: the object says `databaseReclaimPolicy: delete`,
so the server's operator removes it. A test keeps that policy from every database but a scratch one.

**The gates.**

- Before REHEARSAL: `COMPARE_OK`, and room on the server's volume for a second copy of the database. One series, or no
  REHEARSAL:

  ```promql
  kubelet_volume_stats_available_bytes{namespace="specpulse", persistentvolumeclaim="specpulse-pg-1"} > 12e9
  ```

- Before REHEARSAL AWAY: the line `REHEARSAL_OK ..` is written into the pull request of RESUME. The Job and its log go
  with this step.
- Before RESUME: that line, the owner's word, and the scratch database gone:

  ```sh
  kubectl --context admin@ai -n specpulse get databases.postgresql.cnpg.io
  ```

  It does not list `specpulse-rehearsal-r1` any more. Otherwise the nightly dump would hold the scratch database too.
  Live check 2 has the whole read, and what it means if the object stays. How long the rehearsal took is live check 4.

**`REHEARSAL_FAILED`.** The line `FATAL:` above it says why. Merge REHEARSAL AWAY in every case, and **do not merge
RESUME**. A refused name, a scratch database that is not empty or did not come within 5 minutes, or a restore that
failed: the next rehearsal is a new pull request with `-r2` in the three names. `the restored database is not its
source`: either something wrote to `specpulse` after the dump, which nothing may before RESUME, or the dump does not
hold everything. Both are findings, and the owner decides between BACK AFTER SWITCH and waiting for the cause.

**BACK AFTER SWITCH while the scratch database is there:** REHEARSAL AWAY first. The two pull requests of that way
back are made for the state without it.

## Live checks: what could not be tried before the move

Four things were built and tested against stand-ins, and could not be tried on the cluster before the move. Each is
checked live, at the first step that meets it. **Every command here only reads.** The reviewer runs them. The worker
who holds the pull requests watches the pull request and fills its gate lines with what the reviewer read. The operator
merges, as everywhere here. **Nobody runs anything by hand that changes the cluster**: another answer than the good one
never means a repair by hand, it means the step that the last column names. `k` is the function of "Read a Job".

| # | What was not tried | When, and who | The good answer | Another answer |
|---|---|---|---|---|
| 1 | the read-only mount beside the running site: `specpulse-source-r1` mounts `/data` read-only while the site's pod has it | at the merge of PIN, days before, once the site has rolled; the reviewer | the Job's pod ran on the site's node and ended with `SOURCE_OK ..`; the site's pod is the same one, Ready, with no restart | no window is announced: "Live check 1" |
| 2 | the server's operator removes the scratch database when its object leaves Git | after the merge of REHEARSAL AWAY and before RESUME; the reviewer | the object `specpulse-rehearsal-r1` is gone, the server lists no `specpulse_rehearsal_r1`, and `specpulse` is there as before | RESUME waits: "Live check 2" |
| 3 | BACK BEFORE SWITCH merged while the move Job still runs | only if that way back is taken, before its step 1 is merged; the reviewer | the move Job is not active any more and has its last line, `MOVE_FAILED step=<name> exit=<n>` | the move still runs: wait for its deadline. "Live check 3" |
| 4 | how long the restore rehearsal and the comparison of the pages take on the real data | in the window, as MOVE, COMPARE and REHEARSAL end; the reviewer | each ended inside its bound, and its seconds are on the issue | over a bound the Job fails, and the rule of its step holds: "Live check 4" |

### Live check 1: the read-only mount beside the running site

`specpulse-source-r1` is made with PIN. PIN also rolls the site, and the Job's pod waits for the site's new pod, since it
runs only beside it. The reviewer reads the site's pod when the roll has ended, and all four once the Job has ended:

```sh
k get pods -l app.kubernetes.io/name=specpulse,app.kubernetes.io/instance=specpulse \
  -o custom-columns=NAME:.metadata.name,STARTED:.status.startTime,READY:.status.containerStatuses[*].ready,RESTARTS:.status.containerStatuses[*].restartCount,NODE:.spec.nodeName
k get pods -l job-name=specpulse-source-r1 -o custom-columns=NAME:.metadata.name,PHASE:.status.phase,NODE:.spec.nodeName
k logs job/specpulse-source-r1 --tail=3
k get events --field-selector type=Warning --sort-by=.lastTimestamp
```

**Good:** the Job's pod is `Succeeded`, on the node of the site's pod, and its last line is `SOURCE_OK restore_point=<name>
sha256=<digest> bytes=<n>`. The site's pod has the name and the `STARTED` that it had after the roll, every `READY` is
`true` and every `RESTARTS` is `0`. No warning names a mount of either pod.

| Another answer | What it means | Way on |
|---|---|---|
| the Job's pod stays `Pending` or `ContainerCreating`, and a warning says `FailedScheduling`, `FailedMount` or `Multi-Attach` | the volume cannot be mounted a second time as it was built. The site is not touched; the Job ends itself after 15 minutes | no window is announced. The fix is a reviewed pull request with the next number for this Job, and COPY OFF's Job gets the one after it |
| `SOURCE_FAILED step=<name>` | the mount works, and the look refuses something: "The look at the file" | correct what it names; the Job runs again under the next number |
| the site's pod has another name or `STARTED`, a `RESTARTS` above 0, or is not Ready | the second mount disturbed the site | **no window is announced, and no COPY OFF**: its Job mounts the volume in the same way. A reviewed pull request takes `source-job.yaml` out of the list again; then find the cause |

### Live check 2: the scratch database goes with its object

No Job removes a database. The scratch database goes because its object says so, in
`kubernetes/apps/specpulse-move/recovery/scratch-database.yaml:21`: `databaseReclaimPolicy: delete`. REHEARSAL AWAY takes the
object and its Flux Kustomization out of Git, Flux deletes the object, and the server's operator removes the database
`specpulse_rehearsal_r1` from the server before it lets the object go. That last part is the operator's documented
behaviour for this policy and was not tried here. After the merge of REHEARSAL AWAY the reviewer reads:

```sh
k get databases.postgresql.cnpg.io \
  -o custom-columns=NAME:.metadata.name,DATABASE:.spec.name,POLICY:.spec.databaseReclaimPolicy,DELETING:.metadata.deletionTimestamp,FINALIZERS:.metadata.finalizers
k get clusters.postgresql.cnpg.io specpulse-pg
kubectl --context admin@ai -n flux-system get kustomizations.kustomize.toolkit.fluxcd.io specpulse-pg-recovery
```

and, in Prometheus, the server's own list of its databases, one series for each:

```promql
cnpg_pg_database_size_bytes{namespace="specpulse"}
```

**Good:** the first command does not list `specpulse-rehearsal-r1` (with no other object of this kind it says that it
found none). The server is healthy. The third answers `NotFound`. The query has a series with `datname="specpulse"`,
with about the bytes that it had before REHEARSAL, and within five minutes none with
`datname="specpulse_rehearsal_r1"`. The
site's pod is Ready as before: the first command of live check 1. The worker writes the first answer into the gate line
of RESUME, "the scratch database is gone".

| Another answer | What it means | Way on |
|---|---|---|
| the object is listed, with a time under `DELETING` and an entry under `FINALIZERS` | Flux has deleted it, and the operator holds it until it could remove the database on the server. **This is what is seen for as long as the server cannot be reached**: the object keeps its finalizer, and goes by itself once the server answers and the database is removed | **RESUME waits for it.** Read the second command for the server's state. Nobody takes the finalizer off: the database would stay on the server, and every dump would hold it |
| the object is listed, with nothing under `DELETING` | Flux has not deleted it yet: the third command still shows `specpulse-pg-recovery` | wait for Flux; RESUME waits |
| the object is gone, and the query still has `specpulse_rehearsal_r1` after ten minutes | the database is still on the server, against the policy | no RESUME. A finding for the owner: the way to remove it is a reviewed pull request, never a command |
| the query has no series at all | this server does not publish the list, and nothing here reads it in another way | the first command counts alone, and the owner hears that before the word. At RESUME the log of `specpulse-pg-dump-once-r1` has one line for each database that it wrote: `specpulse: <n> bytes, <n> entries`, and no other |
| no series for `specpulse`, while there is one for another database, or the site's pod is not Ready | the site's database is not as it was | no RESUME: "When COMPARE or RESUME fails". BACK AFTER SWITCH is still open |

### Live check 3: BACK BEFORE SWITCH and a move Job that still runs

**The rule: BACK BEFORE SWITCH is merged once the move Job has ended**, by its last line or by its deadline, which is
110 minutes after its start (`kubernetes/apps/specpulse-move/move-job.yaml:15`, `activeDeadlineSeconds: 6600`) and so
before the stop rule. The script's test kills the move first and takes the way back after it; the two beside each other
were never run. Before step 1 of that way back is merged, the reviewer reads:

```sh
k get job specpulse-move-r1 -o custom-columns=NAME:.metadata.name,START:.status.startTime,ACTIVE:.status.active,FAILED:.status.failed,SUCCEEDED:.status.succeeded
k logs job/specpulse-move-r1 --tail=5
k get pods -l job-name=specpulse-move-r1 -o jsonpath='{..terminated.message}'
```

**Good:** nothing under `ACTIVE`, `1` under `FAILED`, and the last line is `MOVE_FAILED step=<name> exit=<n>`, with
`exit=143` if the deadline ended it. Then step 1 is merged, and the reviewer reads the way back itself:

```sh
k logs job/specpulse-back-r1 --tail=5
```

It ends with `LOSS 0` and `BACK_OK`.

| Another answer | What it means | Way on |
|---|---|---|
| `1` under `ACTIVE` | the move runs | wait: it ends at `START` and 110 minutes at the latest. That is the rule |
| nothing under `ACTIVE`, and no last line | the pod was killed from outside | a failure of the step that began last ("Read a Job"): step 1 may be merged |
| `1` under `SUCCEEDED`, `MOVE_OK` | the move is complete | it is not a failure: SWITCH, or, if the owner goes back all the same, BACK BEFORE SWITCH as it is |
| the owner will not wait, and step 1 is merged while `ACTIVE` is `1` | Flux removes the move Job, and its pod gets SIGTERM and 30 seconds. `specpulse-back-r1` waits up to 120 seconds for the lock that the move holds (`kubernetes/apps/specpulse-move/move.sh:193`) | with the lock it goes on as after any kill. Without it its log has `error: another Job of the move is at work` and `BACK_FAILED`, and it has changed nothing: the same Job with the next number, in a reviewed pull request |
| `BACK_FAILED step=loss exit=3` | PostgreSQL holds writes | "The ways back": the owner decides |

### Live check 4: the times of the rehearsal and of the pages

Neither was timed on the real data. The bounds, and what holds them:

| What | Its bound | Where |
|---|---|---|
| the restore rehearsal: the dump, the restore and the comparison together. Planned: 30 minutes | 90 minutes, the Job's deadline. In it the script waits at most 5 minutes for the scratch database; the dump, the restore and the comparison have no limit of their own | `kubernetes/apps/specpulse-move/recovery/rehearsal-job.yaml:16`, `activeDeadlineSeconds: 5400` |
| the pages in MOVE, its steps `figures` and `pages`: every page of the menu from the copy and from PostgreSQL | no limit of their own: the Job's 110 minutes for all of its steps, and the stop rule of two hours | `kubernetes/apps/specpulse-move/move-job.yaml:15`, `activeDeadlineSeconds: 6600` |
| the same pages in COMPARE, from PostgreSQL alone | 30 minutes, the Job's deadline | `kubernetes/apps/specpulse-move/compare-job.yaml:16`, `activeDeadlineSeconds: 1800` |
| and once more in RESUME, before it lets the writes in | 30 minutes, the Job's deadline | `kubernetes/apps/specpulse-move/resume-job.yaml:17`, `activeDeadlineSeconds: 1800` |

As each of them ends, the reviewer reads how long it took:

```sh
k get jobs -o custom-columns=NAME:.metadata.name,START:.status.startTime,END:.status.completionTime,FAILED:.status.failed,WHY:.status.conditions[*].reason
k get pods -l job-name=specpulse-pg-rehearsal-r1 -o jsonpath='{..terminated.startedAt} {..terminated.finishedAt}'
k logs job/specpulse-move-r1 | grep -E '^step [a-z]+: done seconds='
k logs job/specpulse-pg-rehearsal-r1 | grep -E 'restored in|compared in|^RECOVERY_POINT|^REHEARSAL_'
```

**Good:** `END` is before `START` and the bound, nothing is under `FAILED`, and the log has the seconds: `step figures:
done seconds=<n>` and `step pages: done seconds=<n>` of the move, `restored in <n> s` and `compared in <n> s` of the
rehearsal. A Job that failed has no `END`: the second command has the times of its pod. The worker writes the seconds on
the issue. They are the figures for a second window and for the hosted workspace's move.

| Over the bound | What is seen | Which gate fails, and the rule |
|---|---|---|
| MOVE, in `figures` or `pages` or before | `MOVE_FAILED step=<name> exit=143` at 110 minutes | there is no `MOVE_OK`, so no SWITCH. The one rule: BACK BEFORE SWITCH. Nothing is lost, and the target stays as it is |
| COMPARE | `COMPARE_FAILED step=<name> exit=143`, `WHY` is `DeadlineExceeded` | there is no `COMPARE_OK`, so no REHEARSAL and no RESUME. "When COMPARE or RESUME fails": the site shows its pages and nothing is urgent. A longer deadline is a pull request with the next number, or BACK AFTER SWITCH |
| REHEARSAL | `WHY` is `DeadlineExceeded`. The last line is `REHEARSAL_FAILED exit=<n>`, or there is none: this script does not answer the signal itself | the gate line of RESUME, "the restore rehearsal", cannot be filled: no RESUME. "The restore rehearsal": REHEARSAL AWAY is merged in every case. The next rehearsal is a new pull request with `-r2` in its three names and the deadline that the time now seen asks for. The owner decides between waiting for it, with the site closed to writes, and BACK AFTER SWITCH |
| RESUME, before it lets the writes in | `RESUME_FAILED step=<name> exit=143` | work stays stopped. "When COMPARE or RESUME fails": the next number |

## When MOVE fails

**BACK BEFORE SWITCH, whatever the step.** It is the one prepared way on from every failure between the stop of the
site and SWITCH. Nothing is repaired in the window, and no second try is merged in it. The script's test takes this way
back after each command of the move that fails, after each comparison that differs, and after the deadline or a kill
in each step: each time `BACK_OK`, the old file as it was, work going on, and the target as the move left it.

Each finished step leaves `/data/before-postgresql/m1/<step>.done`. What the last line tells is for the search of the
cause afterwards, and for the pull request of the second try:

| State left | The last line | What it means |
|---|---|---|
| 1. nothing done | `step=preflight` | the lines above it name the check |
| 2. stopped, no whole copy | `step=stop` or `step=copy` | `not drained` twice: an unfinished backfill holds the work. After BACK, let it end |
| 3. schema, no rows | `step=schema` or `step=load` | the load is one transaction. Broken off in the middle it leaves no row |
| 4. loaded | `step=post`, `step=index` | the rows are there, not verified |
| 5. loaded, not equal | `step=verify exit=1`, and the log counts differences | the target is not the copy. Find the cause before any second try |
| 6. verified, not open | `step=open` | |
| 7. open, not proven | `step=figures`, `step=pages` or `step=proof` | a command broke off, or `DIFFERENT`: find the cause |
| 8. an earlier window's rows | `step=preflight`: this move did not fill the target, or the live file has changed since its copy | "A second try", below |

`step=preflight exit=2` with "has ended already" means that the move is complete and the Job ran once more. Nothing was
changed: go on with SWITCH.

**What BACK BEFORE SWITCH leaves:** the site on its untouched file, as before the window; the copy in Velero and the
one on the volume; and **the target database as the move left it**, with whatever schema and rows it has. No Job
empties or removes it.

### A second try

**It is a new reviewed pull request in a new window, never in the one that failed.** The script can do it, and its test
does it in every step: a move Job with the next number checks everything again and goes on at the first step without a
mark, and with `RESET` it first empties a target that was loaded and never verified. But the site has run again since
BACK, so its file has changed, and the copy of the failed move is not the file any more: the script then refuses that
target (state 8). So the second try is a second window, with a new copy off the volume, a new `MOVE_ID`, and a new,
empty database: "A second window after BACK", below. None of its pull requests is prepared.

**The index is never built again after `verify`.** On a verified target that forces a new load, and on an opened one it
counts as the first write, after which there is no way back. The script refuses it. Nobody does it by hand either.

### A move that still runs

**BACK BEFORE SWITCH is merged once the move Job has ended.** It ends itself: after 110 minutes of its own time the
pod gets SIGTERM and 30 seconds, and its last line is `MOVE_FAILED step=<name> exit=143`. That is before the stop rule.
A move that hangs is waited for in the same way. No pull request that only stops the Job is prepared. Live check 3 has
the read that shows that the Job has ended.

If the owner will not wait: BACK BEFORE SWITCH 1 takes the move Job out of `kubernetes/apps/specpulse-move/` itself.
Flux removes it within minutes, its pod gets SIGTERM and 30 seconds, and the last line goes with the pod: follow the
log while you merge. `specpulse-back-r1` starts at the same time and waits up to 120 seconds for the lock that the move
holds; if it does not get it, it ends with `BACK_FAILED` and has changed nothing, and the way on is the same Job with
the next number. **The two beside each other were not rehearsed**: the script's test kills the move first and takes
the way back after it.

What each step leaves when it is killed, by SIGTERM or, after the 30 seconds, by SIGKILL. The script's test does both in
every step, and takes the way back after it:

| Killed in | Work in the old file | PostgreSQL | BACK |
|---|---|---|---|
| preflight | goes on | empty | nothing to undo |
| stop | goes on, or stopped | empty | lifts the stop |
| copy | stopped | empty; an unfinished copy in the directory, up to 4 GB | lifts the stop |
| schema | stopped | empty, or a schema without rows | lifts the stop |
| load | stopped | no row: the load is one transaction | lifts the stop |
| post, index | stopped | all rows, not verified | lifts the stop |
| verify | stopped | the same, or verified | lifts the stop |
| open | stopped | verified, or open for reading | lifts the stop, `LOSS 0` |
| figures, pages, proof | stopped | open for reading, nothing written | lifts the stop, `LOSS 0` |
| aside | stopped; a part of the old file, or all of it, is in the move's directory | the same | puts every part back, `LOSS 0` |

In no case is a decision lost: BACK is always possible, and it never leaves a file that differs from the one before.

## When COMPARE or RESUME fails

Work stays stopped, the site shows its pages, and nothing is lost. Nothing here is urgent.

| The last line | What it means | Way on |
|---|---|---|
| `COMPARE_FAILED step=writes` | the application may write already | BACK AFTER SWITCH. Find out who gave it the right |
| `.. step=roles` | a role of the server has other rights than its kind | the fix is a pull request; then COMPARE or RESUME with the next number |
| `.. step=pages` | a page differs, or could not be read; or the way back was taken | read the lines `PAGES`. A broken connection: the next number. A difference: BACK AFTER SWITCH |
| `RESUME_FAILED step=status` | the server does not answer, or the database is not open | the next number once it answers |
| `RESUME_FAILED step=unwritten exit=4` | something wrote after the move, which should not be possible. The log says how many transactions. **Every repeat ends the same way** | find out what wrote. Then either BACK AFTER SWITCH, or, since going on loses nothing, the next number of RESUME with `ACCEPT_WRITTEN` and that number: the owner decides |
| `RESUME_FAILED step=resume` | the step itself broke off, a session of the site did not end, or a new one could not write; the right to write is taken back again | the next number |

## The ways back

**Two ways back are prepared, each of two pull requests**, because the site may start only once its file is in its
place. Which one depends only on whether SWITCH was merged:

| | From | Step 1 | Step 2 |
|---|---|---|---|
| **BACK BEFORE SWITCH** | every point between MOVE and SWITCH: `MOVE_FAILED` at any step, a comparison that differs, the stop rule | the site is on SQLite at 0 replicas already. `specpulse-back-r1` takes the place of the move Job, of the copy's object and of the look at the file | 1 replica |
| **BACK AFTER SWITCH** | after SWITCH and before RESUME: `COMPARE_FAILED`, a rehearsal that failed, the owner's no | the site on SQLite again, at 0 replicas, and `specpulse-back-r1` in place of the move's Jobs | 1 replica |

1. **Step 1.** Read `LOSS <n>` and `BACK_OK`. Merge it once the move Job has ended ("A move that still runs").
2. **Step 2**, after `BACK_OK`: 1 replica, and nothing else. Its init container `backup` copies the file first, which
   took 7 minutes at 3.6 GB: count 8 to 10 until the site answers. Merged too early, the pod waits in
   `data-file-in-place` and starts by itself after `BACK_OK`.

The copy in Velero stays through both, until its 30 days are over. **The target database stays as it is, with its
rows**: neither way back empties or removes it.

**What BACK loses** is the number after `LOSS`: the transactions that wrote to PostgreSQL since it was opened. Before
RESUME it is 0. With any other number the Job changes nothing and ends with `BACK_FAILED step=loss exit=3`. Then the
owner decides, and the pull request with the next number carries that very number as `ACCEPT_LOSS`. `LOSS unknown` means
that the server could not be asked; the value is then `unknown`. If a command made a new file in the old place
meanwhile, the Job keeps it as `made-anew-<time>.db` and says so.

**A second window after BACK.** The site changes its file, so the next move makes a new copy under a new `MOVE_ID`. The
rows of the first one stay where they are, and the new ones go into a new, empty database: nothing empties a verified
one. **None of its pull requests is prepared**: they are written after BACK and reviewed as the first ones, all with
`m2` and `specpulse_m2`:

1. NEW DATABASE: the object `specpulse-m2` (kind `Database`, `databases.postgresql.cnpg.io/v1`, `ensure: present`, owner
   `specpulse_owner`, `databaseReclaimPolicy: retain`; the server's operator makes it) and `specpulse-preflight-r2` for
   it. Beside the running site, days before. If the preflight came before the database, it fails at the login: `-r3`.
2. COPY OFF AGAIN, `specpulse-before-postgresql-m2`, with the same gate and the look at the file beside it. Then MOVE
   AGAIN: the site to 0 replicas, and `specpulse-move-r4` with `MOVE_ID: m2` and `PG_DATABASE: specpulse_m2`.
3. SWITCH AGAIN, the rehearsal, RESUME AGAIN, TIDY AGAIN: as the first ones, with the database `specpulse_m2`.

The new database gets exactly the rights of the first: the move revokes PUBLIC's right to connect and names the same
roles with the same kinds. The nightly dump finds it by itself: `pg-dump-cronjob.yaml` asks for every database that the
owner's role owns. Two databases need room, on the server's volume as for the first move and in the dumps: with two,
about 4 nights are kept and not 7. If the first move ended before `verify`, the same database can be used, with `RESET:
m1`.

**No Job here drops a database.** Dropping the first one, or a second one whose move failed, is the owner's act, in a
later reviewed pull request of its own. The scratch database of the rehearsal is no exception: no Job removes it, it
goes with its object ("The restore rehearsal").

**LATE, after RESUME**, loses everything since the copy: runs, reviews, settings, passwords. Revoked keys are valid
again and spending is forgotten. The owner decides, and a fix forward comes first. It is not prepared: its two pull
requests are those of BACK AFTER SWITCH, written anew for the state after RESUME, with the number of `LOSS` accepted,
as above. PostgreSQL keeps what was written. After its step 2 the owner lowers the spending limit
and changes the passwords on the pages.

**The site never starts on SQLite in another way.** A revert brings a pod that waits in `data-file-in-place`: the old
file is not in its place.

## A pin during the move

The site and the Jobs share one image, in `kubernetes/components/specpulse-image/`. A new digest changes the Jobs, and
Flux runs a changed Job again. The script makes that harmless: a move that has ended refuses at once (`step=preflight
exit=2`), and a second resume, compare or tidy changes nothing. It is noise all the same, and a compare after RESUME
rightly fails, since the application may write. So **no pin between MOVE and TIDY**; if one cannot wait, the same pull
request takes the finished Jobs out of `kubernetes/apps/specpulse-move/kustomization.yaml`.

On PostgreSQL there is no copy before `migrate`: a release with a migration waits for a nightly dump that ended with
`DUMP_OK` after the last work that matters. If it cannot wait for the night, a reviewed pull request sets
`spec.schedule` of `pg-dump-cronjob.yaml` to a time of that day (UTC), and a second one sets `0 23 * * *` again.

## After RESUME

### The first recovery point

`specpulse-pg` has one instance and no archive of its log. **Its recovery point is the last complete dump, and nothing
newer.** If the server or its volume is lost between two dumps, **everything written since the last dump is lost**: up
to a day of runs, reviews, settings and passwords. Until infrastructure issue #2735 brings the archive of the log with
recovery to a point in time, that is the accepted risk, and these are what there is:

| What | From when | Good for |
|---|---|---|
| the dump of the rehearsal, `/dumps/<time>` in `REHEARSAL_OK` | before RESUME | the data as it was moved. It was read back and compared |
| the dump of `specpulse-pg-dump-once-r1`, in `DUMP_ONCE_OK` | at RESUME | the same data, minutes later: **the named recovery point of the first day**, until the first nightly dump |
| the nightly dump | 23:00 UTC, every night | everything up to that night |
| the kept SQLite file and its copy, `/data/before-postgresql/m1/` | T0 | **a fallback only until the site wrote again, at RESUME.** After that it is the state before the move, and going back to it loses everything since: LATE, below |

`specpulse-pg-dump-once-r1` is the pod of the nightly dump with the same script, run once: RESUME lists it, so it
starts when RESUME is merged, beside `specpulse-resume-r1`. It reads only, and the resume ends the application's
sessions and not this one. Its last line, `DUMP_ONCE_OK dump=<time> sha256=<digest> bytes=<n>`, names the dump and the
digest of the file of `specpulse` in it. **The operator writes that line on the issue.** The dumps leave the cluster as
every night: Velero's daily backup at 02:00 copies their volume, and the off-site copy follows at 04:00. Until then
this dump is on one volume of the same storage as the server. `DUMP_ONCE_FAILED`: the same Job with the next number,
in a pull request; the dump of the rehearsal stands until then.

To use a dump is "Restore a dump into a new database" in `docs/runbooks/specpulse.md`, and after the loss of the
server "If the whole server is lost" there. **The second was never rehearsed**: the rehearsal before RESUME restored
on the same server.

### The days after

1. **The first nightly dump**, 23:00 UTC of the same day. By 07:00 UTC the next morning the operator reads: the last
   line `DUMP_OK /dumps/<time>`, the line with the bytes and entries of `specpulse`, `free after`, no alert
   `SpecpulsePgDumpFailed`, and that Velero (02:00) and the off-site copy (04:00) completed. That Velero backup is also
   the first to hold the copy of T0 and the old file. Size, entries and result go on the issue. Without `DUMP_OK`, TIDY
   waits.
2. **The restore rehearsal off the cluster, within 7 days, on the worker and not in production.** It is the second
   one, and the one that goes through the off-site copy. The first real nightly dump, taken
   from its off-site copy, goes into a scratch database of a local PostgreSQL 17 that has nothing else. There count the
   rows of each table and compare them with the lines of the step `verify` in the log of the move: a table that only
   grows has at least as many, and every other difference is explained by the work since. Then the local copy is
   deleted, since it holds password hashes. The time of the dump, the tables, the rows and every explained difference go
   on the issue as a comment. Nothing is typed into the cluster for this.
3. **TIDY**, when nobody expects to go back, not before 1 and 2, and within 30 days of the move: then the backup in
   Velero expires, and Flux would make another of its name as long as its file is here. **Its pull request holds the
   record of the rehearsal**, as `REHEARSAL` in the Job: `dump=<time> tables=<n> rows=<n> result=fits record=<number of
   that comment>`. As long as the placeholder is there a test fails, so it cannot be merged. `TIDY_OK`, and its `sha256`
   lines go on the issue. If a digest differs, something used the old file: find out what, and change nothing.
4. **Last**, a pull request takes away what served the move alone: `kubernetes/apps/specpulse-move/`,
   `kubernetes/apps/clusters/ai/specpulse-move.yaml`, the rule for `specpulse-move` in `pg-networkpolicies.yaml`, the
   three tests with their workflow `.gitea/workflows/specpulse-move.yaml`, and the entry in `test_manifest_paths.py`.
   The image component can stay.

**What stays on `/data` until the owner decides otherwise:** `/data/before-postgresql/` (the copy, the old file, and
their `SHA256SUMS`; the rotation of `/data/backups` does not see it) and every `/data/.pre-roll-*` directory.
No Job here deletes them. Together the copy and the old file take twice the size of the database.
