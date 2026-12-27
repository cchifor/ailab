# Runbook: a Flux unit is not Ready

A unit is a Flux `Kustomization` or `HelmRelease`. While it is not Ready, what was merged for it may not be in the cluster, and
the units that depend on it wait. What is in the cluster stays as it is.

| Alert | Says | Rule |
| --- | --- | --- |
| `FluxUnitNotReady` | A unit has not been Ready for 30 minutes | `kubernetes/apps/infrastructure/monitoring/flux-unit-rules.yaml` |
| `FluxUnitStateMissing` | Prometheus has no state of any unit of one kind, so the first alert cannot fire for them | the same file |

Both go to the operators' stream (`ntfy-low`). All units that are not Ready come in **one** message, which names at most eight of them
and counts the others. It goes out 15 minutes after the first alert fires, so 45 minutes after the unit stopped being Ready, and
changes go out at most once an hour. So the message that a unit is Ready again can take up to an hour as well.

A gap of up to 5 minutes in the metric, from a scrape that fails or a restart of kube-state-metrics, changes nothing. After a longer
one the 30 minutes begin again. A unit that was deleted counts for at most 5 minutes more.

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

- **A suspended unit** (`spec.suspend: true`), whatever its last state was.
- **A unit excluded by name,** because it can be not Ready for longer than 30 minutes by design. The alert is silent about it at any
  time, whatever the cause. The rule's first lines list each one with its reason, and say what to do in the same pull request that brings
  such a unit in, starts it or takes it away.
- **A source** (GitRepository, HelmRepository, OCIRepository). When one cannot be read, its units stay Ready at the old revision.
  Only the verified source of the Relay agent units has an alert for that, `RelayAgentSourceNotReady`. After an hour it fires for the
  units `relay-agent-source` and `relay-agent-guards` too: together with this alert that is one cause, not two.

**The annotation `kustomize.toolkit.fluxcd.io/reconcile: disabled` is no exclusion.** It only keeps kustomize-controller from changing
that one object, and the metric does not have it. A HelmRelease that carries it and is not Ready counts like every other one. The
emergency stop of the Relay agent applier sets it (`docs/runbooks/relay-agent-applier.md`, "The emergency stop"; that page comes with
the applier). The release stays Ready during that stop, so this alert is silent, and `RelayAgentControllerStopped` is the one that
reminds of it.

## FluxUnitStateMissing

Until it is over, ask Flux itself with the two commands above. Then look for the reason:

1. Does kube-state-metrics run? `kubectl --context admin@ai -n monitoring get pods -l app.kubernetes.io/name=kube-state-metrics`
2. Does Prometheus read it? `up{job="kube-state-metrics"}` is 1.
3. Both are fine: the last change of `customResourceState` in `kube-prometheus-stack.yaml`, or of Flux itself. The entry names the
   version of the kind, and an upgrade of Flux can stop serving that version.
