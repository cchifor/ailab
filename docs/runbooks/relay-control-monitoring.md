# Relay control-plane monitoring

`kubernetes/components/relay-control-monitoring` is opt-in. The Relay overlay
(`kubernetes/apps/apps/relay`) selects it since hub upgrade step H6
([relay-researcher-hub-upgrade.md](relay-researcher-hub-upgrade.md)), together with
the agent control plane, which Relay requires for a metrics file. Activate it only with a
reviewed Relay release containing the complete control/worker metric catalog and
that release's full migration set. This document does not assert the currently
deployed image.

## Credential and network boundaries

Provision two Secrets through the existing OpenBao/SOPS route, for one explicitly
approved Relay tenant:

| Namespace / Secret | Keys | Consumer |
|---|---|---|
| `relay/relay-control-metrics` | `tenant-id`, `token-sha256`, `expires-at` | Relay verifier initializer |
| `monitoring/relay-control-collector` | `token` | Prometheus ServiceMonitor |

Generate an independent random 32-byte base64url token. `token-sha256` is its
lowercase SHA-256 hex digest. `expires-at` is a future UTC RFC3339 timestamp ending
in `Z`; `tenant-id` must be the real approved tenant, which Relay verifies at
startup. Keep raw credentials in the secret-management route, never in command
arguments, environment dumps, PRs or this document. No credential is committed.

Relay receives only the verifier metadata. Its pinned Node initializer reads the
kubelet projection, validates bounded inputs, and writes an atomic regular 0600
configuration file under a private 0700 directory in a 1 MiB memory-backed volume.
It runs as UID/GID 1000 with a read-only root filesystem and no Linux capabilities.
The base Relay pod's `fsGroup: 1000` makes the 0440 projected Secret readable;
the integration test asserts this prerequisite in both base and rendered pods.
The application mounts only that completed volume read-only, not the input Secret
or collector token. Invalid input prevents startup without printing values.

The ServiceMonitor lives in `monitoring`, reads its separate token Secret there,
and selects only the labelled Relay Service in namespace `relay`. It scrapes
`/metrics/agent-control-plane` every 30 seconds with a 10-second timeout and a
200-sample ceiling. Redirects are disabled. A fixed `job="relay-control-plane"`
label connects the scrape and rules. No tenant or agent labels come from Relay.
Exceeding the sample ceiling rejects the entire scrape and fires
`RelayControlCollectorUnavailable`, rather than the incomplete-schema alert.

The additional ingress policy admits only the kube-prometheus-stack Prometheus
pods in the monitoring namespace to Relay's port 8788. Existing ingress and
egress policies remain in place. The bearer credential travels over the private
cluster HTTP service network, as configured here; this is not an Internet scrape
or a claim of transport encryption. Environments requiring encrypted pod traffic
need a reviewed TLS/network design before activation. Network access does not
grant Relay API authority; the collector credential works only at the metrics path.

## Activation and verification

1. Complete Relay's new-release, database/artifact backup, restore and OIDC gates.
   Select a reviewed image containing the complete current metric catalog and all
   of that release's migrations, and explicitly enable its agent-control-plane feature in that rollout.
   This component does not change the image or enable agent launches.
2. Provision both Secrets and validate their relationship without exposing values.
   Check Prometheus discovery/RBAC for ServiceMonitors and Secrets in `monitoring`.
3. In a separate reviewed rollout, include this component in
   `kubernetes/apps/apps/relay/kustomization.yaml`:
   `components: [../../../components/relay-control-monitoring]`.
   The resources have explicit Relay/monitoring namespaces. Do not add a namespace
   transformer to that Kustomization. The notification component can coexist.
   Update the integration test's explicit not-yet-activated assertion in that
   same rollout PR; it deliberately guards the currently disabled deployment.
4. After Flux convergence, confirm initializer success and private output
   ownership. Confirm exactly the intended Relay target with the fixed job label,
   `up=1`, a fresh `relay_control_observed_timestamp_seconds`, and the expected
   collector credential expiration. The metrics must expose no private identifiers
   or text. Anonymous requests, browser cookies, wrong/expired tokens and tenant
   query parameters must fail. Use a dedicated isolated fixture for expiry checks;
   do not disrupt the production credential to prove a unit-tested boundary.
5. Verify alerts are loaded and routed by the existing Alertmanager receiver. Run
   an approved isolated fault/recovery drill and record both firing and resolution,
   with no prompts or tokens in evidence. Missing targets and a successful HTTP
   response without observation metrics must be detected, not silently green.
6. Verify the daily `relay-postgres-dump` job's last-success metric. A run publishes
   twice, each publication atomic on its own volume (one directory's rename). First the
   database generation (dump, plugin artifacts, checksums) goes onto
   `relay-postgres-dumps`. Then the matched archive set goes onto `relay-archive-backup`:
   its own copy of that generation plus the archive files the generation's `ready` rows
   name. The two are not atomic together. A run that fails in the archive step leaves
   its new generation published and the previous set in place. So restore Saved work
   only from one set and its own `db/`, never from a newer `relay-postgres-dumps`
   generation. `RelayBackupScheduleStale` tracks only the CronJob's last successful run.
   It fires 26 h 30 min after it (a 26 h threshold, then 30 min pending), or 30 min after
   the metric goes absent. A failed run alone does not fire it (`KubeJobFailed` does).
   This establishes scheduling visibility only: the archive restore drill (`relay.md`)
   proves recoverability.

The rules cover collector failure, stale/missing observations, an incomplete
critical metric schema, missing holder
measurements, journal history gaps and quota pressure, unknown delivery, router
revocation/escrow cleanup, queued controls, old unacknowledged messages, collector
expiration and scheduled backup freshness. Thresholds are conservative initial
values and need live qualification. A history-gap alert never authorizes replay;
an unknown-outcome alert never proves an action completed. Message age does not
authorize a wake, permission approval or an access grant. Journal quotas are not
whole-filesystem/native-home usage.

### Who has not acknowledged

`RelayMessageAcknowledgementDelayed` fires when a message has waited over 15 minutes (then 10 minutes pending). The
metric carries no names, and one abandoned inbox keeps the alert on and hides every new one. So ask the database who it
is. The query is read-only and reads no message text:

```bash
kubectl --context admin@ai -n relay exec -i relay-postgres-0 -- psql -U postgres -d relay -X <<'EOF'
BEGIN READ ONLY;
SELECT p.name, s.kind, count(*) AS open, count(r.read_at) AS read, min(m.created_at) AS oldest, max(m.expires_at) AS last_expiry,
  (SELECT max(k.last_used_at) FROM agent_keys k WHERE k.tenant_id=p.tenant_id AND k.principal_id=p.id) AS key_last_used
FROM agent_message_recipients r
JOIN agent_messages m ON m.tenant_id=r.tenant_id AND m.id=r.message_id
JOIN agent_principals p ON p.tenant_id=r.tenant_id AND p.id=r.principal_id
JOIN agent_sessions s ON s.tenant_id=p.tenant_id AND s.id=p.session_id
WHERE r.acknowledged_at IS NULL AND m.body IS NOT NULL AND m.expires_at>now() AND NOT p.revoked AND s.kind<>'person'
  AND m.created_at<now()-interval '15 minutes'
  AND (s.kind<>'key' OR EXISTS (SELECT 1 FROM agent_keys k
    WHERE k.tenant_id=p.tenant_id AND k.principal_id=p.id AND k.revoked_at IS NULL))
GROUP BY p.tenant_id, p.id, p.name, s.kind ORDER BY oldest;
COMMIT;
EOF
```

- **`kind` is `key`, `read` is 0 and `key_last_used` is old or empty:** the agent stopped reading its inbox, or never started, so its senders are talking to nobody.
  Prompt it in its own terminal; a bus message will not reach it. If the agent is gone for good, ask the owner whether
  to revoke its key: the messages of a revoked key stop counting at once.
- **`kind` is `holder`:** a session on a Relay holder. It has no key, so `key_last_used` means nothing: look at the
  session in the console instead, and revoke nothing.
- **`read` equals `open`:** it reads but does not acknowledge. Ask it to acknowledge what it has handled.
- Nobody can acknowledge for another agent. Unacknowledged messages stop counting when they expire, 7 days after sending.

### A holder that is parked on purpose

`RelayHolderObservationMissing` counts every approved host whose last holder report is older than 30 s. It cannot tell a
broken holder from one that was stopped on purpose. The dev-worker-1 test holder is the second kind: paused and disabled
since 2026-11-27, no open session, last report 2026-11-27 10:43Z. The alert fires until that holder is resumed or
retired, or until the hub stops counting parked holders, and until then it also hides a second, really broken one. So
check who it is, not only how many:

```bash
kubectl --context admin@ai -n relay exec -i relay-postgres-0 -- psql -U postgres -d relay -X <<'EOF'
BEGIN READ ONLY;
SELECT c.name AS host, h.holder_id, h.observed_at, h.admission_paused,
  (SELECT count(*) FROM agent_sessions s WHERE s.tenant_id=h.tenant_id AND s.connector_id=h.connector_id
    AND s.kind='holder' AND s.state='open') AS open_sessions
FROM agent_holder_health h JOIN connectors c ON c.tenant_id=h.tenant_id AND c.id=h.connector_id
WHERE NOT c.revoked AND h.observed_at<now()-interval '30 seconds' ORDER BY h.observed_at;
COMMIT;
EOF
```

Expected while it is parked: one row, host `dev-worker-1`, holder `bbb151f1-a615-4e42-a8ef-215134a72dc5`, paused, no open
session. Any other row is a real fault, and so is `relay_control_holders_unreported` or
`relay_control_holder_journal_reports_missing` above 0. Change this section when that holder is resumed or retired.

## Rotation, rollback and evidence

An expired verifier does not stop the initializer or application startup. It
loads normally and the metrics endpoint returns 401 until rotation. A missing
Secret or malformed/unreadable configured verifier still blocks startup as an
explicit opt-in deployment error; provision and validate it before activation.
Remove the component through GitOps if that configuration cannot be restored.

Relay reads verifier configuration at startup and checks expiration on every
scrape, including expiry during a query. Updating a projected Secret alone does
not change its in-memory verifier or regenerate the private file. Provision the
new token/digest/deadline, restart Relay via the normal GitOps deployment path and
update the collector's Secret. Expect a bounded failed-scrape interval. Verify
old-token rejection, new-token success and fresh timestamps afterward. Secret
deletion alone does not revoke an already loaded verifier; restart or wait for its
explicit deadline. The metric grants no permission to mutate Relay state.

To remove the feature, remove the component through a reviewed PR and converge
Flux, then remove its Secrets through the normal credential process. Remove the
collector and absence rules together so an intentionally removed endpoint does
not produce a permanent missing-target alert. Preserve existing notification,
backup, network and application resources. Confirm no stale ServiceMonitor or
PrometheusRule remains.

Local validation uses five isolated Node/container and rendered-resource tests
plus Prometheus fault, threshold, missing-series and recovery scenarios. Native
`promtool` evaluates the real rules; repository-wide rule lint discovers this
component even while it is opt-in; its unfiltered push/PR workflow runs separately
from the path-filtered native setup workflow. These tests do not establish deployed scrape
discovery, token provisioning, live alert delivery or restore acceptance. Record
operator results in the Relay handoff file without credential values.

## Bounded holder storage observations

After the matching Relay storage-observation release is reviewed, the collector
checks fresh filesystem block/inode capacity separately from journal retention.
Repeated reports of the same volume are deduplicated. Native-home measurements
are metadata-only, bounded scans; missing, incomplete or expired samples are
excluded from totals and produce an alert. No filesystem or native-home path
becomes a metric label.

`RelayHolderFilesystemNearCapacity` warns below ten percent available blocks or
inodes. `RelayHolderStorageObservationMissing` warns when bounded-volume or
complete native-home observations are unavailable, with a fixed `reason` label
(`filesystem_missing`, `native_home_missing`, or `native_home_incomplete`).
Expired native scans are included in `native_home_incomplete`; simultaneous
faults remain separate alerts. The critical schema check
requires these new series so an old/mismatched release cannot silently appear
healthy. Deploy this component with the matching reviewed Relay release; older
legacy holders need the bounded-volume policy to report filesystem capacity.
Use sealed maintenance and the storage-volume runbook before changing a volume;
never delete an uncertain journal or replay work in response to an alert.

This change adds no secret or live activation. The existing operator rollout
request still owns actual scrape, rotation, alert delivery and recovery evidence.

## Worker and independent-authority observations

See [worker monitoring operations](relay-worker-monitoring.md) for the optional
worker alert component, budget diagnostic semantics and separate candidate-journal
collector. The hub now exports 126 samples including all histogram buckets, with
a tested ceiling of 160 under the 200-sample limit. A successful application
database/artifact restore metric excludes independent budget ledger and candidate
journal recovery; each needs separate operator recovery evidence.

## A durable session whose final capture is unconfirmed

`RelayDurableSessionFinalUnconfirmed` fires while `relay_control_cluster_sessions_final_unconfirmed` is above
zero: a durable session's final suspend capture could not be confirmed. By the owner's decision (relay #987), such
a session is still deleted when its grace period ends. The hub records one Activity event,
`cluster.session.final-unconfirmed`, with the session, its deletion time and a reason (`cutoff_passed`,
`lease_lost`, `no_cutoff` or `marked_earlier`). `relay_control_cluster_sessions_final_unconfirmed_next_delete_seconds`
is the time to the earliest deletion, and 0 when none is pending or it is overdue. Read it together with the count.

Before the deletion time, inspect or export any retained checkpoints the session's owner needs. The alert is the
signal the owner asked for, not a fault: nothing needs repairing, and it clears when the session is deleted or
recovered. Both metrics need Relay v0.25.5 or later. The schema alert counts them, so this rule set must not be
applied before v0.25.5 is rolled.

## Worker end events kept past their retention period

Relay keeps each worker run's end events (the shutdown reports shown on the console's end record) for
`RELAY_END_EVENTS_RETENTION_DAYS` after the run ends. The default is 30 days, the minimum 7, and there is no
"disabled" setting; the ailab pin does not set it. An hourly sweep in the hub prunes older runs' events and keeps
a payload-free summary (received count, sequence ranges, whether a final report arrived), so the console shows
"Events pruned after N days" instead of "never received".

`relay_control_worker_end_events_oldest_retained_age_seconds` is the age past end time of the oldest run that still
holds end events (0 when none). With a working sweep it stays under 30 days plus about an hour.
`RelayEndEventsRetentionLagging` fires when it has been over 31 days for two hours: the sweep is not pruning.

1. Read the hub log for `end-events retention` warnings. Each names the tenant and, for a single failing run, the
   run; it never logs payloads. A run that fails is skipped and the sweep moves on, so a single bad run does not
   stall the rest.
2. A lock wait or statement timeout means a run is busy with a late delivery or the database is slow; the sweep
   resumes where it stopped on its next hourly pass.
3. Nothing is lost while it lags; the events table only grows. If the warnings persist, raise it as a Relay fault
   with the log lines.

If the pin ever sets a retention period, raise the alert's 31-day threshold with it. The metric needs Relay v0.26.0
or later, and the schema alert counts it, so this rule set must not be applied before v0.26.0 is rolled.
Before applying it, also check the gauge is under 31 days: an older backlog would fire the alert two hours later
and keep it up until the sweep drains it. On ailab it read 0 at 2026-12-20 22:34Z, after the v0.26.0 roll (end
events exist only for runs that end on v0.26.0 or later), so there was no backlog.
