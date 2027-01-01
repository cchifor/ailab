# Runbook: a Flux unit is not Ready

A unit is a Flux `Kustomization` or `HelmRelease`. While it is not Ready, the units that depend on it wait. What is in the cluster
depends on how far Flux came:

- **The build or a dry run failed, or the unit waits for a dependency:** the change is not applied, and the cluster stays as it was.
  Only when a dry run failed in a later stage, the stages before it are applied.
- **A health check, an install or an upgrade did not end well:** the change is applied already, wholly or in part, and may be what is
  broken. An install or an upgrade can also fail before Helm applies anything, for example while the chart or the values are loaded, the
  values are checked, or the chart is rendered. Then at most the CRDs of the chart's `crds/` directory have changed. Flux writes them
  before Helm begins, as `spec.install.crds` and `spec.upgrade.crds` of the release say. Where the field is not set, helm-controller
  v1.5.5 creates the CRDs that are missing and leaves the others as they are. It does so at an upgrade too, although the field's own
  description gives `Skip` as the default there.

| Alert | Says | Rule |
| --- | --- | --- |
| `FluxUnitNotReady` | A unit has not been Ready for 30 minutes | `kubernetes/apps/infrastructure/monitoring/flux-unit-rules.yaml` |
| `FluxUnitStateMissing` | Prometheus has no state of any unit of one kind, so the first alert cannot fire for them | the same file |

Both go to the operators' stream (`ntfy-low`). All units that are not Ready come in **one** message, which names at most eight of them
and counts the others. It goes out 15 minutes after the first alert fires, so 45 minutes after the unit stopped being Ready, and
changes go out at most once an hour. So the message that a unit is Ready again can take up to an hour as well.

A gap of up to 5 minutes in the metric, from a scrape that fails or a restart of kube-state-metrics, neither begins the 30 minutes
again nor ends an alert. So a unit that becomes Ready or is suspended during the gap counts until the next good scrape. After a longer
gap the 30 minutes begin again. A unit that was deleted counts for at most 5 minutes more.

## FluxUnitNotReady: what to look at first

```bash
flux --context admin@ai get kustomizations -A --status-selector ready=false
flux --context admin@ai get helmreleases -A --status-selector ready=false
```

**The cause is the unit whose message names no dependency.** One that says `dependency '…' is not ready` only waits, and goes on
by itself when the other one is Ready. Several units in one message are most often one cause.

`ready=false` lists only units that Flux calls failed. A unit that is still at work (`Unknown`), or of which Flux has reported nothing
yet, is missing there and counts for the alert. If both lists are empty, take `--status-selector` away and read the column READY.

| The message of the cause | Look at |
| --- | --- |
| a health check failed or timed out | the object that it names |
| a dry run failed, or an admission policy denied the request | the object and the policy that it names. Flux applies nothing of that stage while one object is refused |
| the build failed | the last merge that touched the unit's path |
| an install or upgrade failed, retries exhausted | `kubectl --context admin@ai -n <namespace> describe helmrelease <name>` |

Changes go through the repository. The unit takes the corrected commit by itself.

## What does not count

- **A suspended unit** (`spec.suspend: true`), whatever its last state was. One that was suspended before its first run has no Ready and
  no revision at all, and that is right so.
- **A unit excluded by name,** because by design it can be not Ready for longer than 30 minutes at any time, in its normal work. It is
  left out at any time, whatever its state is. The rule's first lines list each one with its reason, and say what to do in the same
  pull request that brings such a unit in, starts it or takes it away.
- **A source** (GitRepository, HelmRepository, OCIRepository). When one cannot be read, its units stay Ready at the old revision:
  `flux --context admin@ai get sources all -A` shows the sources. The verified source of the Relay agent units has an alert of its
  own, `RelayAgentSourceNotReady`. After an hour it fires for the units `relay-agent-source` and `relay-agent-guards` too: together
  with this alert that is one cause, not two.

**A restore that a person started is no exclusion.** While the Job of such a restore runs, its unit is not Ready:
`specpulse-hosted-data` for up to 2 hours, and `specpulse-hosted-registry-copy` for up to an hour (`docs/runbooks/specpulse-hosted.md`,
"Restore a dump of the data server" and "Restore a copy of the registry"). The unit counts then, although it is meant so. Judge the
restore by its Job and not by this alert, and add no name to the rule. A Job that failed is a real cause: its unit stays not Ready
until the pull request that corrects or ends the restore.

**The annotation `kustomize.toolkit.fluxcd.io/reconcile: disabled` is no exclusion.** It only keeps kustomize-controller from changing
that one object, and the metric does not have it. A HelmRelease that carries it and is not Ready counts like every other one. The
emergency stop of the Relay agent applier sets it (`docs/runbooks/relay-agent-applier.md`, "The emergency stop"). The release stays
Ready during that stop, and `RelayAgentControllerStopped` is the alert that reminds of it.

## FluxUnitStateMissing

It speaks of a whole kind and never of a single unit: Prometheus has a series for every unit, also for one without a state. Until it is
over, ask Flux itself with the two commands above. Then look for the reason:

1. Does kube-state-metrics run? `kubectl --context admin@ai -n monitoring get pods -l app.kubernetes.io/name=kube-state-metrics`
2. Does Prometheus read it? `up{job="kube-state-metrics"}` is 1.
3. Both are fine: the last change of `customResourceState` in `kube-prometheus-stack.yaml`, or of Flux itself. The entry names the
   version of the kind, and an upgrade of Flux can stop serving that version.
