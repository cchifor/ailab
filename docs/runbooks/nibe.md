# nibe: backups, restore, a suspended release and the probe-host policy's rollback

The NIBE heat-pump app at nibe.chifor.me: Flux units `nibe-operator`, `nibe-git-auth` and `nibe`
(`kubernetes/apps/clusters/ai/nibe*.yaml`), the namespace's guards in
`kubernetes/apps/infrastructure/nibe-operator/admission-guards.yaml`.

Every command here names its context: `kubectl --context admin@ai`, `flux --context admin@ai`,
`velero --kubecontext admin@ai`. The default context of the workstation's kubeconfig is another cluster.

## What the backups hold

Both nightly Velero schedules (`kubernetes/apps/backup/velero/helmrelease.yaml`) take namespace `nibe` with filesystem
backup:

- **In them:** the volume `nibe-data` (the app's history and its settings, where the heat pump's credential is kept
  encrypted with `NIBE_SETTINGS_ENCRYPTION_KEY`) and the namespace's objects.
- **Not in them:** the Secret `nibe-auth` (`NIBE_SETTINGS_ENCRYPTION_KEY`, `NIBE_SESSION_SECRET`,
  `NIBE_OIDC_CLIENT_SECRET`). It carries `velero.io/exclude-from-backup: "true"`, set in
  `kubernetes/apps/nibe-bootstrap/nibe-auth.sops.yaml` before encryption. Flux's unit `nibe-git-auth` applies it from
  git. Two checks hold it:
  - **in the cluster, admission** holds the label: `nibe-fence-objects` refuses a create or update of `nibe-auth`, from
    any writer and a metadata-only update included, that drops the label or changes its value;
  - **in git, the test** holds the three keys: `scripts/tests/test_nibe_manifests.py` refuses a `nibe-auth` without
    any of the three keys or without the label (`Backups`), and one not encrypted by SOPS: no `sops` block with a MAC
    and an `age1...` recipient in each age entry, or a value that is not an `ENC[...]` leaf (`KeycloakRealm`).

## After a restore

- While `nibe-auth` in git is unchanged, the restored volume's credential opens with the key Flux applies. Nothing to do.
- If `NIBE_SETTINGS_ENCRYPTION_KEY` was changed since the backup, or the restore goes to a cluster without this repo's
  `nibe-auth`, the restored credential cannot be read: the owner enters the heat pump's password again in the app's
  settings.

## Suspending a Flux object so that it stays suspended, and its controller is idle

`nibe-operator` and the unit `nibe` are applied by `flux-system` (`kubernetes/apps/clusters/ai/nibe-operator.yaml`,
`nibe.yaml`), and the HelmRelease `nibe/nibe` by the unit `nibe`. A `flux suspend` or a `kubectl patch` of
`spec.suspend` sets the field under a manager that the parent's next apply takes over and drops, within minutes
(recorded in `docs/runbooks/relay-researcher-qualification-campaign.md`, "Suspending a Kustomization"). And a suspend
stops the runs that follow it, not one already started (the CRDs' description of `spec.suspend`). So, for each
object, in this order:

1. annotate it `kustomize.toolkit.fluxcd.io/reconcile=disabled`: its parent then leaves it alone;
2. suspend it;
3. run the parent, then `held`: the object reads `true disabled`. The parent's run can fail for a reason of its own (a
   failing health check of the app being restored, for example); `held` reads what the run left, so that failure
   alone is no STOP. A run that did not happen at all (the CLI could not reach the API, say) is accepted on the
   strength of the annotation alone: the parent's apply leaves an object annotated `reconcile=disabled` alone. A run
   that started before the annotation and outlasts the CLI's `--timeout` can still take the suspend back after
   `held`: step 5 reads every hold again. A STOP for every failed run would stop each restore of an app whose health
   check fails, which is when a restore is needed;
4. `idle`: request a run of the object itself (`reconcile.fluxcd.io/requestedAt`, a new value to the nanosecond), and
   wait until its `status.lastHandledReconcileAt` reads that value. The controller never runs one object twice at the
   same time, and it records the request as the run ends, a run of a suspended object included, which returns at
   once. So from that value on, no run that started before the suspend is still going, and none starts after it. The
   Ready condition is left as it was on a suspended object, so its `observedGeneration` is not the marker. The wait
   lasts at most the object's `spec.timeout` (`nibe-operator` 5m, `nibe` 10m, the HelmRelease 10m). It stops at the
   deadline, even if the read at that moment matches, when a read fails (the clock's included: a failed or empty read
   of the time), or when `lastHandledReconcileAt` changes to another value (another request was handled);
5. just before the deletion, `held` again for every object the procedure holds: a hold that changed since its own
   `held` is a STOP. Only then, and only if no step said STOP, do what needed the suspend (delete a binding, restore).

Before its first hold, each procedure checks everything it needs (its step 0): the helpers below and the tools it
calls, and whatever it reads before it acts. The restore and the rollback also check that neither `nibe-operator` nor
`nibe` is still held by an earlier procedure (below). A STOP there holds nothing and releases nothing. Each release
block first checks that the helpers are defined: without them it releases nothing (a WAIT). After a hold, on a STOP,
nothing is deleted: check what the message names (for a wait, the controller's pod and its log). Each procedure still
releases what it holds, in the reverse order (resume, then remove the annotation). Start again once the cause is fixed.

**An earlier hold.** The restore's step 0 and the rollback read the `reconcile` annotation of `nibe-operator` and
`nibe` before any hold. One that reads `disabled` is still held by an earlier procedure, and the block is a STOP.
Release that hold first, by what holds it:

- `nibe` is held (with `nibe-operator`, or alone): a restore's. Run `release_restore`, with `R`, `HR` and `UNSURE` as
  its block printed them ("Restoring into nibe" says how to set them in a new shell). It releases nothing (a WAIT)
  while that restore, or any restore named `nibe-restore-*`, has not ended, so it can be run at once, and again until
  it releases.
- Only `nibe-operator` is held: a rollback's, if one was run. Release it with the rollback's release block, once the
  revert is in the source (at once after the rollback's STOP). No rollback was run: it is what a restore's release
  left when it said CHECK, once that restore had ended (or none was created). Run `release_restore` again.

A failed read of an annotation is a STOP as well, but it shows no hold: release nothing, and paste the block again once
the read works. The check is a read at one moment: it does not keep two procedures pasted at the same time apart, so
run one at a time.

Paste each block into bash or dash (zsh does not split `$K`), on a system with GNU coreutils (`date +%N`, `timeout`)
and awk, with no option, with `set -e`, or with `set -eo pipefail` in a shell that has it (Ubuntu's dash has not):
under each, no line of a block ends the shell. A failed step of a hold sets `STOP`, and nothing is deleted or restored
after it. A failed step of a release, or a readback other than the one it expects, sets `LEFT`; the release goes on,
then says to run it again. A release that cannot run yet (a restore that has not ended, a failed read of the time, or
a shell without the helpers) is a WAIT, and releases nothing. Each `kubectl` call is bounded by
`--request-timeout=20s`, each `flux` call by its own `--timeout` (5m unless given).

<!-- procedure: helpers -->
```sh
K="kubectl --context admin@ai --request-timeout=20s"
# secs: sets SECS to the time in seconds. Fails if the clock cannot be read, or reads other than digits.
secs() {
  SECS=$(date +%s) && case "$SECS" in "" | *[!0-9]*) false ;; esac
}
# held KIND NAME NS: the suspend and the annotation are both in place. Fails otherwise.
held() {
  got=$($K -n "$3" get "$1" "$2" \
    -o jsonpath='{.spec.suspend} {.metadata.annotations.kustomize\.toolkit\.fluxcd\.io/reconcile}') || got="(no read)"
  [ "$got" = "true disabled" ] || { echo "STOP: $1 $2 reads '$got', not 'true disabled'"; return 1; }
}
# idle KIND NAME NS SECONDS CONTROLLER: a new reconcile request, and the wait, at most SECONDS, until the controller
# has handled it. Fails when the time is up, when a read fails (the clock's included), or when another request was
# handled.
idle() {
  was=$($K -n "$3" get "$1" "$2" -o jsonpath='{.status.lastHandledReconcileAt}') \
    || { echo "STOP: $1 $2 could not be read"; return 1; }
  T=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ) && [ -n "$T" ] && secs \
    || { echo "STOP: the clock could not be read"; return 1; }
  end=$((SECS + $4))
  $K -n "$3" annotate --overwrite "$1" "$2" reconcile.fluxcd.io/requestedAt="$T" >/dev/null \
    || { echo "STOP: $1 $2 could not be annotated"; return 1; }
  while :; do
    now=$($K -n "$3" get "$1" "$2" -o jsonpath='{.status.lastHandledReconcileAt}') \
      || { echo "STOP: $1 $2 could not be read"; return 1; }
    secs || { echo "STOP: the clock could not be read"; return 1; }
    if [ "$SECS" -ge "$end" ]; then
      echo "STOP: $1 $2 has not handled $T in $4 s. Check the $5 pod and its log:"
      echo "  $K -n flux-system get pods -l app=$5; $K -n flux-system logs deploy/$5 --since=20m | grep $2"
      return 1
    fi
    [ "$now" != "$T" ] || return 0
    [ "$now" = "$was" ] || { echo "STOP: $1 $2 handled another request ($now), not $T"; return 1; }
    sleep 5
  done
}
# ended RESTORE SECONDS: the wait, at most SECONDS, until the Velero restore RESTORE has ended. One that does not exist
# has nothing to wait for (a CHECK), unless UNSURE is set (its create did not return): then it is a WAIT. An end other
# than Completed is a CHECK. Fails (a WAIT) if it has not ended in time, or if the clock cannot be read.
ended() {
  secs || { echo "WAIT: the clock could not be read"; return 1; }
  end=$((SECS + $2))
  while :; do
    got=$($K -n velero get restores.velero.io "$1" --ignore-not-found \
      -o jsonpath='{.metadata.name} {.status.phase}') || got="(no read)"
    case "$got" in
      "") [ -n "$UNSURE" ] || { echo "CHECK: there is no restore $1"; return 0; }
        echo "WAIT: there is no restore $1 (yet?), and its create did not return"; return 1 ;;
      "$1 Completed") return 0 ;;
      "$1 PartiallyFailed" | "$1 Failed" | "$1 FailedValidation")
        echo "CHECK: restore $1 ended ${got#* }: velero --kubecontext admin@ai restore describe $1 --details"
        return 0 ;;
    esac
    secs || { echo "WAIT: the clock could not be read"; return 1; }
    [ "$SECS" -lt "$end" ] || { echo "WAIT: restore $1 reads '$got' after $2 s"; return 1; }
    sleep 10
  done
}
# quiet: every restore named nibe-restore-* has ended. Fails (a WAIT) otherwise, or if the restores cannot be listed
# or filtered.
quiet() {
  got=$($K -n velero get restores.velero.io \
    -o jsonpath='{range .items[*]}{.metadata.name} {.status.phase}{"\n"}{end}') \
    || { echo "WAIT: the restores could not be listed"; return 1; }
  got=$(printf '%s\n' "$got" \
    | awk '$1 ~ /^nibe-restore-/ && $2 !~ /^(Completed|PartiallyFailed|Failed|FailedValidation)$/') \
    || { echo "WAIT: the restores could not be filtered"; return 1; }
  [ -z "$got" ] || { echo "WAIT: a restore has not ended: $got"; return 1; }
}
# resumed: the HelmRelease nibe reads spec.suspend empty or false. Fails otherwise, with a CHECK.
resumed() {
  sus=$($K -n nibe get helmrelease nibe -o jsonpath='{.spec.suspend}') || sus="(no read)"
  case "$sus" in "" | false) return 0 ;; esac
  echo "CHECK: the HelmRelease reads suspend '$sus'; the fix in git: 'A HelmRelease suspended by hand'"; return 1
}
# release_restore: the release of "Restoring into nibe", in the reverse order of its holds, once the restore R (if set)
# and every restore named nibe-restore-* have ended. HR set: the HelmRelease was held too. A WAIT releases nothing.
release_restore() {
  LEFT=
  if [ -n "$R" ] && ! ended "$R" 0 || ! quiet; then
    echo "WAIT: nothing released; run release_restore again once the restore has ended. In a new shell: paste the"
    echo "  helpers, then R=$R; HR=$HR; UNSURE=$UNSURE; release_restore"
    return 0
  fi
  flux --context admin@ai resume kustomization nibe-operator || LEFT=1
  $K -n flux-system annotate kustomization nibe-operator kustomize.toolkit.fluxcd.io/reconcile- || LEFT=1
  if got=$($K get validatingadmissionpolicybinding -l app.kubernetes.io/part-of=nibe -o name) \
    && n=$(printf '%s\n' "$got" | awk 'NF { n++ } END { print n + 0 }'); then
    [ "$n" -eq 10 ] || { echo "CHECK: $n bindings of nibe, not 10"; LEFT=1; }
  else echo "CHECK: the bindings of nibe could not be listed or counted"; LEFT=1; fi
  $K -n flux-system annotate kustomization nibe kustomize.toolkit.fluxcd.io/reconcile- || LEFT=1
  flux --context admin@ai reconcile kustomization flux-system -n flux-system || LEFT=1
  $K -n flux-system get kustomization nibe -o jsonpath='{.spec.suspend}{"\n"}' || LEFT=1   # as nibe.yaml declares it
  if [ -n "$HR" ]; then
    $K -n nibe annotate helmrelease nibe kustomize.toolkit.fluxcd.io/reconcile- || LEFT=1
    flux --context admin@ai reconcile kustomization nibe -n flux-system || LEFT=1
    resumed || LEFT=1
  fi
  [ -z "$LEFT" ] || echo "CHECK: a step of the release failed (above); once its cause is fixed, run it again"
}
```

`scripts/tests/test_nibe_manifests.py` (`Runbook`) holds these and each procedure below, line by line, by the
`procedure` marker before each block.

## Restoring into nibe (break-glass)

`nibe-helmrelease-scope`, `nibe-fence-workloads` and `nibe-fence-objects` admit only the writers they name, and
`velero-server` is not one of them; `nibe-fence-workloads` also refuses the helper container that Velero adds to a pod
whose volume it restores. So a restore lifts those three bindings for its duration.

Step 0 reads, before any hold, all that the procedure needs: the helpers and the tools; that neither `nibe-operator`
nor `nibe` is still held (annotated `reconcile`) by an earlier restore or rollback ("An earlier hold"); the
backup `BACKUP`, which
reads `Completed` and comes from the schedule `velero-daily` or `velero-weekly` (they take every namespace but those
they exclude, and `nibe` is not one of them; a backup of `velero-specpulse-identity`, for example, holds no `nibe`);
that every restore named `nibe-restore-*` has ended; the HelmRelease's lookup (only a read that succeeds and finds
nothing, `--ignore-not-found`, counts as absent; a failed read is a STOP); and the restore's name, `nibe-restore-` and
the time. Then, held in this order:

1. the HelmRelease `nibe/nibe`, when step 0 found it, so that helm-controller neither installs nor upgrades the
   release mid-restore. It goes first because a run of its parent, the unit `nibe`, depends on `nibe-operator`;
2. the unit `nibe`, whether the HelmRelease exists or not, so that no run of `nibe` creates or changes it
   mid-restore (it can be absent while `nibe` is active, after a namespace recovery, for example);
3. a check that the HelmRelease is as step 1 left it: held, or still absent (a failed read is a STOP);
4. the unit `nibe-operator`, which applies the bindings;
5. each hold read again (`held`), just before the deletion.

The restore leaves HelmReleases out: a live one stays as it is (suspended here), and with none live, a backup's copy
would come back without the suspend. The procedure waits until it has ended, at most Velero's `fsBackupTimeout` (150m,
`kubernetes/apps/backup/velero/helmrelease.yaml`), the time Velero gives a filesystem restore. Only then does the
release start (`release_restore`, one of the helpers): `nibe-operator`, which applies the three bindings again; then
`nibe` (removing its annotation lets `flux-system`'s next apply take the hand-set field back, so `nibe` reads what
`nibe.yaml` declares: `true` before activation, empty after); then the HelmRelease, if step 1 held it. A restore that
ends other than `Completed` writes nothing more: it is a CHECK, and the release goes on. One that has not ended in
that time is a WAIT, and nothing is released: run `release_restore` again once it has ended.

First set `BACKUP` in the same shell to the name of such a backup (`velero --kubecontext admin@ai backup get`); step 0
is a STOP for any other. Then:

<!-- procedure: restore -->
```sh
STOP=
# 0. Before any hold: the helpers and the tools; no earlier hold of nibe-operator or nibe; BACKUP, Completed, of a
#    schedule that takes nibe; every restore named nibe-restore-* ended; the HelmRelease's lookup; the restore's name
#    (a read of the time). A STOP here leaves R, HR and UNSURE as an earlier paste set them.
[ -n "$K" ] && type secs held idle ended quiet resumed release_restore flux velero timeout awk >/dev/null 2>&1 \
  || { echo "STOP: the helpers above (K among them), flux, velero, timeout or awk are missing"; STOP=1; }
for u in nibe-operator nibe; do
  if got=$($K -n flux-system get kustomization "$u" \
    -o jsonpath='{.metadata.annotations.kustomize\.toolkit\.fluxcd\.io/reconcile}'); then
    [ -z "$got" ] || { echo "STOP: kustomization $u is held (reconcile '$got'): see 'An earlier hold'"; STOP=1; }
  else echo "STOP: kustomization $u could not be read; it shows no hold: release nothing, paste again"; STOP=1; fi
done
got=$($K -n velero get backups.velero.io "$BACKUP" \
  -o jsonpath='{.status.phase} {.metadata.labels.velero\.io/schedule-name}') || got="(no read)"
case "$got" in
  "Completed velero-daily" | "Completed velero-weekly") ;;
  *) echo "STOP: backup '$BACKUP' reads '$got', not Completed of velero-daily or velero-weekly"; STOP=1 ;;
esac
quiet || STOP=1
hr=$($K -n nibe get helmrelease nibe --ignore-not-found -o name) \
  || { echo "STOP: the HelmRelease could not be read"; STOP=1; }
r=nibe-restore-$(date -u +%Y%m%d-%H%M%S) && [ "$r" != nibe-restore- ] \
  || { echo "STOP: the clock could not be read"; STOP=1; }
if [ -n "$STOP" ]; then
  echo "STOPPED before any hold: this paste held nothing and released nothing"
else
  R=$r; HR=$hr; UNSURE=
  # 1. The HelmRelease, if step 0 found it, through its parent, the unit nibe.
  if [ -n "$HR" ]; then
    $K -n nibe annotate --overwrite helmrelease nibe kustomize.toolkit.fluxcd.io/reconcile=disabled || STOP=1
    flux --context admin@ai suspend helmrelease nibe -n nibe || STOP=1
    flux --context admin@ai reconcile kustomization nibe -n flux-system || true
    held helmrelease nibe nibe || STOP=1
    idle helmrelease nibe nibe 600 helm-controller || STOP=1
  fi
  # 2. The unit nibe, through its parent, flux-system.
  $K -n flux-system annotate --overwrite kustomization nibe kustomize.toolkit.fluxcd.io/reconcile=disabled || STOP=1
  flux --context admin@ai suspend kustomization nibe || STOP=1
  flux --context admin@ai reconcile kustomization flux-system -n flux-system || true
  held kustomization nibe flux-system || STOP=1
  idle kustomization nibe flux-system 600 kustomize-controller || STOP=1
  # 3. The HelmRelease as step 1 left it: held, or still absent.
  now=$($K -n nibe get helmrelease nibe --ignore-not-found -o jsonpath='{.metadata.name} {.spec.suspend}') \
    || now="(no read)"
  [ "$now" = "${HR:+nibe true}" ] || { echo "STOP: the HelmRelease reads '$now' after step 1"; STOP=1; }
  # 4. The unit nibe-operator, through flux-system.
  $K -n flux-system annotate --overwrite kustomization nibe-operator kustomize.toolkit.fluxcd.io/reconcile=disabled \
    || STOP=1
  flux --context admin@ai suspend kustomization nibe-operator || STOP=1
  flux --context admin@ai reconcile kustomization flux-system -n flux-system || true
  held kustomization nibe-operator flux-system || STOP=1
  idle kustomization nibe-operator flux-system 300 kustomize-controller || STOP=1
  # 5. Each hold again, just before the deletion. With no STOP: lift the three bindings, restore without
  #    HelmReleases (a create that fails or does not return sets UNSURE), and wait until the restore has ended.
  if [ -z "$STOP" ]; then
    if [ -n "$HR" ]; then held helmrelease nibe nibe || STOP=1; fi
    held kustomization nibe flux-system || STOP=1
    held kustomization nibe-operator flux-system || STOP=1
  fi
  if [ -z "$STOP" ]; then
    $K delete validatingadmissionpolicybinding nibe-helmrelease-scope nibe-fence-workloads nibe-fence-objects || STOP=1
  fi
  if [ -z "$STOP" ]; then
    echo "RESTORE: R=$R; HR=$HR (for a release from a new shell)"
    timeout 60 velero --kubecontext admin@ai restore create "$R" --from-backup "$BACKUP" --include-namespaces nibe \
      --exclude-resources helmreleases.helm.toolkit.fluxcd.io || UNSURE=1
    ended "$R" 9000 || STOP=1
  else R=; echo "STOPPED: nothing restored; step 6 releases what is held"; fi
  # 6. Once the restore has ended (at once if none was created), whatever stopped above: the reverse order.
  release_restore
fi
```

A create that fails, or does not return within its 60 s, may still have made the restore. `UNSURE` is then set, and
while there is no restore `$R`, `ended` is a WAIT: nothing is released. List the restores
(`velero --kubecontext admin@ai restore get`). Once `$R` is listed, run `release_restore` again: it releases once the
restore has ended. If `$R` is still not listed five minutes after the create, it was not made: run
`UNSURE=; release_restore`.

In a new shell (the one that ran the block is gone), paste the helpers and set `R`, `HR` and `UNSURE` as the WAIT line
printed them. Without that line: `R` is the name the block printed before the create (`RESTORE: ...`), or the one
`velero --kubecontext admin@ai restore get` lists; `HR` is `helmrelease.helm.toolkit.fluxcd.io/nibe` if step 1 held
the HelmRelease (its annotation `kustomize.toolkit.fluxcd.io/reconcile` reads `disabled`), empty otherwise; and
`UNSURE=1` unless the create is known to have returned, so that a restore not listed yet is a WAIT (the five-minute
rule above ends it). Then run only `release_restore`. While any restore named `nibe-restore-*` has not ended, it
releases nothing (a WAIT). In this shell or a new one, step 0 of a second paste of the block above is a STOP while
the first paste's holds are in place (its create not yet listed included) or a restore has not ended: that paste
holds nothing, releases nothing, and leaves `R`, `HR` and `UNSURE` as they were.

If `nibe` reads `true` there after activation (`nibe.yaml` without `suspend`), the release's run of `nibe` fails
(`LEFT`). Resume `nibe`, then run the HelmRelease's part of the release again:

```sh
LEFT=
if [ -z "$K" ] || ! type resumed >/dev/null 2>&1; then
  echo "WAIT: the helpers are not defined; nothing released: paste the helpers block, then this block again"
else
  flux --context admin@ai resume kustomization nibe || LEFT=1
  if [ -n "$HR" ]; then
    flux --context admin@ai reconcile kustomization nibe -n flux-system || LEFT=1
    resumed || LEFT=1   # empty or false
  fi
  [ -z "$LEFT" ] || echo "CHECK: a step of the release failed (above); once its cause is fixed, run it again"
fi
```

The other bindings stay throughout, among them `nibe-heat-pump-probe-hosts`, which holds every namespace.

## Lifting nibe-heat-pump-probe-hosts (its rollback)

The policy holds every namespace. Flux's unit `nibe-operator` applies a deleted binding again at its next run, so
deleting the binding alone does not last, and neither does a suspend that `flux-system` takes back.

Like the restore's step 0, the block first checks that neither `nibe-operator` nor `nibe` is still held (annotated
`reconcile`). While one is, a restore (or an earlier rollback) has not been released, and it is a STOP: this
rollback's release would resume `nibe-operator`, which applies the three bindings a restore lifts while the restore is
still writing. "An earlier hold" (above) says which release comes first; then paste this block again. The order:

<!-- procedure: rollback -->
```sh
STOP=; [ -n "$K" ] && type secs held idle flux >/dev/null 2>&1 \
  || { echo "STOP: the helpers above (K among them) or flux are missing"; STOP=1; }
for u in nibe-operator nibe; do
  if got=$($K -n flux-system get kustomization "$u" \
    -o jsonpath='{.metadata.annotations.kustomize\.toolkit\.fluxcd\.io/reconcile}'); then
    [ -z "$got" ] || { echo "STOP: kustomization $u is held (reconcile '$got'): see 'An earlier hold'"; STOP=1; }
  else echo "STOP: kustomization $u could not be read; it shows no hold: release nothing, paste again"; STOP=1; fi
done
if [ -n "$STOP" ]; then
  echo "STOPPED before any hold: this paste held nothing and released nothing"
else
  $K -n flux-system annotate --overwrite kustomization nibe-operator kustomize.toolkit.fluxcd.io/reconcile=disabled \
    || STOP=1
  flux --context admin@ai suspend kustomization nibe-operator || STOP=1
  flux --context admin@ai reconcile kustomization flux-system -n flux-system || true
  held kustomization nibe-operator flux-system || STOP=1
  idle kustomization nibe-operator flux-system 300 kustomize-controller || STOP=1
  if [ -z "$STOP" ]; then held kustomization nibe-operator flux-system || STOP=1; fi   # again, just before the deletion
  if [ -z "$STOP" ]; then
    $K delete validatingadmissionpolicybinding nibe-heat-pump-probe-hosts || STOP=1   # the policy stops refusing at once
  fi
  [ -z "$STOP" ] || echo "STOPPED: the binding stays; release the unit now with the block below, without a revert"
fi
```

Then merge the PR that reverts the policy and its binding in `admission-guards.yaml`, and wait until the unit's
source holds the revert: `flux --context admin@ai get sources git flux-system` shows its commit, or a later one.
Resume only then (at once after a STOP): resumed earlier, the unit applies the binding again.

```sh
LEFT=
if [ -z "$K" ] || ! type resumed >/dev/null 2>&1; then
  echo "WAIT: the helpers are not defined; nothing released: paste the helpers block, then this block again"
else
  flux --context admin@ai resume kustomization nibe-operator || LEFT=1   # applies the revert, which prunes the policy
  $K -n flux-system annotate kustomization nibe-operator kustomize.toolkit.fluxcd.io/reconcile- || LEFT=1
  gone=$($K get validatingadmissionpolicy nibe-heat-pump-probe-hosts --ignore-not-found -o name) || gone="(no read)"
  [ -z "$gone" ] || echo "CHECK: the policy reads '$gone', not NotFound (as expected only after a STOP)"
  [ -z "$LEFT" ] || echo "CHECK: a step of the release failed (above); once its cause is fixed, run it again"
fi
```

## A HelmRelease suspended by hand

Outside Flux's unit `nibe`, the HelmRelease `nibe/nibe` can be suspended and not resumed: `nibe-helmrelease-scope`
admits a metadata change and setting `spec.suspend: true` from anybody, and refuses clearing `spec.suspend` from
anybody but the unit. The unit's next apply takes a hand-set `spec.suspend` back, so annotate first:

<!-- procedure: helmrelease-by-hand -->
```sh
STOP=; [ -n "$K" ] && type secs held idle flux >/dev/null 2>&1 \
  || { echo "STOP: the helpers above (K among them) or flux are missing"; STOP=1; }
if [ -n "$STOP" ]; then
  echo "STOPPED before any hold: this paste held nothing and released nothing"
else
  $K -n nibe annotate --overwrite helmrelease nibe kustomize.toolkit.fluxcd.io/reconcile=disabled || STOP=1
  flux --context admin@ai suspend helmrelease nibe -n nibe || STOP=1
  flux --context admin@ai reconcile kustomization nibe -n flux-system || true   # a run of the unit, now
  held helmrelease nibe nibe || STOP=1
  idle helmrelease nibe nibe 600 helm-controller || STOP=1
  [ -z "$STOP" ] || echo "STOPPED: the HelmRelease may not be held; release it with the block below"
fi
```

To resume it, remove the annotation (a metadata change, admitted from anybody); the unit's next apply then takes the
hand-set field back, and admission admits that from the unit:

```sh
LEFT=
if [ -z "$K" ] || ! type resumed >/dev/null 2>&1; then
  echo "WAIT: the helpers are not defined; nothing released: paste the helpers block, then this block again"
else
  $K -n nibe annotate helmrelease nibe kustomize.toolkit.fluxcd.io/reconcile- || LEFT=1
  flux --context admin@ai reconcile kustomization nibe -n flux-system || LEFT=1
  resumed || LEFT=1   # empty or false
  [ -z "$LEFT" ] || echo "CHECK: a step of the release failed (above); once its cause is fixed, run it again"
fi
```

If it still reads `true` (`resumed` says so, a CHECK), merge a PR that sets `spec.suspend: false` in
`kubernetes/apps/nibe/helmrelease.yaml`; the unit's server-side apply takes the field over.

## What the owner accepts at activation

**(b, c)** In effect since the merge of PR #3034: `nibe-heat-pump-probe-hosts` (every namespace, `tofu-controller` and
`tofu-controller-proof` included, `failurePolicy: Fail`; a probe or lifecycle-hook host is unset, `localhost` or an IP
address, never the heat pump) and the heat-pump egress deny. Resuming the app's units (the activation PRs) adds these,
which the owner accepts then:

- **(a)** Host-network pods and the agent nodes' own processes (the kubelet, containerd and its image pulls, Talos)
  connect with a node's address, which no pod policy selects: they are cluster-administrator trust. No credential of
  the heat pump goes with such a connection: the heat pump's API asks for its own.
- **(d)** The egress rule (`oidc-egress.yaml`) allows TCP 443 to the addresses `id.chifor.me` resolves to, Cloudflare's
  shared front. A layer-4 rule allows every name served at those addresses; TLS and the app's certificate check name
  the host.
- **(e)** helm-controller renders the chart as `nibe-helm`, whose Role reads Secrets in `nibe`: the chart can read
  `nibe-auth` at render time. The control is the review of each `ref.commit` bump and its render step
  (`kubernetes/apps/clusters/ai/nibe.yaml`).
- **(f)** No Cloudflare Access in front of `nibe.chifor.me` (the owner, 2027-01-01, relayed: "remove Cloudflare Access
  login for nibe. use teh same approach like specpulse"). From the internet, through the tunnel, and from the LAN tier,
  on the edge proxy's direct listener, the app's own Keycloak login (realm nibe) is the only sign-in. The edge serves
  only the app's paths, an anchored allowlist in `kubernetes/edge/hostnames.yaml` (`nibe`), and answers 404 to
  everything else, `/api/health` included (the kubelet probes the pod directly).
- **(g)** The firewall rule's source list is a control: it admits the agent nodes' addresses, `192.168.2.47`, `.48`
  and `.49`, and never the control planes' (`.41`-`.43`), because a control-plane source would admit connections that
  no pod policy governs.

Accepted by the owner on 2027-01-01, relayed: "unblock teh nibe agent, I approve all!" (about 12:59Z), for (a), (d),
(e), (f) and (g), and (f) as worded above the same day. (f) together with hardware writes on from the first start
was confirmed first-hand the same day ("Hardware writes" below).

## Hardware writes

On from the app's activation (PR #3070): `kubernetes/apps/nibe/helmrelease.yaml` sets the chart's server-side write
switch, `config.allowWrites: true` (env `NIBE_ALLOW_WRITES`), over the app's two values files, which both ship `false`.
Everything else that holds a write is the app's, as it ships it: only the realm role `admin` writes, with CSRF; only
the registers in the app's allowlist, within their bounds; at most `config.writeRateLimitPerMin` (10) a minute; every
attempt in the app's JSON audit log on stdout (`kubectl --context admin@ai -n nibe logs deploy/nibe`). The heat pump's
credential is entered by the owner in the app's settings and kept there (encrypted on the app's volume), not in SOPS
or OpenBao.

The owner's decisions:

- Relayed: "2027-01-01, owner to networking: Allow writes now" (about 14:28Z, the owner's answer to networking's
  question on app writes).
- First-hand, owner, operator chat, 2027-01-01 about 15:30Z: "Nibe yes". It answers the operator's question of about
  15:17Z on the combination. It confirms both at once: `nibe.chifor.me` public without Cloudflare Access (the
  Keycloak sign-in, writes for the `admin` role only) AND hardware writes on from the first start, within the app's
  allowlist, value ranges, rate limit (10 a minute) and confirmations.

Writes off: a PR that sets `config.allowWrites: false` there, or removes `config`, and in the same PR sets
`NIBE_ALLOW_WRITES` to `"false"` in `CHART_POD` (`scripts/tests/test_nibe_manifests.py`, the copy of the chart's
render; `test_the_chart_copies_are_of_the_pinned_commit` holds the two together, and no other test changes).
`nibe-helmrelease-scope` admits both forms as it stands, and the Helm upgrade rolls the pod with the switch off.

## Stopping writes at once

That PR is the durable step. To stop writes at once, before it, take these steps in this order:

1. **The owner or the operator, in Keycloak:** take the realm role `admin` from every user of realm `nibe` who holds
   it, and end their Keycloak sessions (the `kc` wrapper of `docs/runbooks/keycloak.md`):
   ```sh
   kc get roles/admin/users -r nibe --fields id,username
   kc remove-roles -r nibe --uid <id> --rolename admin                  # each id above
   kc create users/<id>/logout -r nibe -s realm=nibe -s user=<id>
   ```
   The app checks each session with Keycloak again at least every 240 seconds (a refresh-token renewal,
   `backend/app/auth.py` at the pinned commit). It takes the role from the answer, and it ends the session when
   Keycloak refuses. Within 4 minutes no session is admin, and a new sign-in gets the viewer role at most.
2. **The owner or the operator, at once:** delete the app's pod. The app keeps its sessions in the pod's memory, so
   every session ends now. The ReplicaSet starts a new pod, in which step 1 leaves nobody admin. The nibe guards
   match deletes of the two CiliumNetworkPolicies alone, so this delete is admitted.
   ```sh
   kubectl --context admin@ai -n nibe delete pod -l app.kubernetes.io/name=nibe,app.kubernetes.io/instance=nibe
   ```
3. **Networking:** disable the firewall rule Infra -> IoT to `192.168.30.250` TCP 8443 (sources `192.168.2.47`,
   `.48` and `.49`). It stops the app's reads and writes alike, at once.

Then merge the writes-off PR above. Give the role back (`kc add-roles -r nibe --uid <id> --rolename admin`), and let
networking enable the rule again, once it has merged or the cause is understood.

## The heat pump's wired interface (an option)

The heat pump also has a wired interface, reserved at `192.168.30.10` on the IoT network (100 Mb/s). If its local
API answers there too, that path is steadier than its Wi-Fi at `192.168.30.250`. Moving to it is one change, with the
owner's yes, made together with networking's firewall rule (its destination). Here that is `heat-pump-egress.yaml`'s
CIDR, the heat pump's address in `admission-guards.yaml` (`nibe-fence-objects`' NetworkPolicy shape and
`nibe-heat-pump-probe-hosts`' CIDR) and their tests. In the app it is the chart's `networkPolicy.heatPumpCidr` (its
values files, a `ref.commit` bump with the render step) and the heat pump's address in the app's settings, which the
owner enters.
