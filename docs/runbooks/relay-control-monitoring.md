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
label connects the scrape and rules. No tenant label comes from Relay. From Relay
v0.27.0 the per-recipient acknowledgement ages carry the recipient's session kind
and, for an agent key, its key name (at most 10 series, 9 from the release that adds the omitted-recipient
age; see "Who has not acknowledged").
Exceeding the sample ceiling rejects the entire scrape and fires
`RelayControlCollectorUnavailable`, rather than the incomplete-schema alert.
With Relay v0.27.0 the collector exposition is at most 160 samples (134 fixed, plus
at most 16 installation series and 10 recipient series; from the release that adds the omitted-recipient age,
135 fixed and 9 recipient series), under the ServiceMonitor's
`sampleLimit: 200`. That is Relay's own test ceiling, enforced by
`tests/control-metrics.test.ts` in the Relay repository.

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
revocation/escrow cleanup, queued controls, old unacknowledged messages per recipient,
collector expiration and scheduled backup freshness. Thresholds are conservative initial
values and need live qualification. A history-gap alert never authorizes replay;
an unknown-outcome alert never proves an action completed. Message age does not
authorize a wake, permission approval or an access grant. Journal quotas are not
whole-filesystem/native-home usage.

### Who has not acknowledged

`RelayMessageAcknowledgementDelayed` fires when a message has waited over 15 minutes (then 10 minutes pending), once
per recipient. From Relay v0.27.0 it reads `relay_control_message_recipient_oldest_unacknowledged_seconds`, the age of
the oldest unacknowledged message per recipient: an agent key is an alert labelled `session_kind="key"` and its
`key_name`, and all holder recipients share one alert labelled `session_kind="holder"` (tmux likewise). So an abandoned
inbox is one alert of its own, and a new delay of a working recipient fires beside it. The metric keeps the oldest
series (10 in v0.27.0, 9 from the release that adds the omitted-recipient age).
`relay_control_message_recipient_ages_omitted` counts the recipients of the others, and any whose key name or
session kind cannot be a label. `RelayMessageRecipientAgesOmitted` (info: shown in Alertmanager and Grafana, sent to no
receiver) reports a count above 0 that lasts 30 minutes. On hubs exporting the omitted-recipient age, their delays
alert through `RelayMessageRecipientDelayedOutsideSeries` (warning) while per-recipient series exist.
On v0.27.0 hubs without that gauge, omitted delays have no warning while per-recipient series exist;
use the query below.

A `RelayMessageAcknowledgementDelayed` without `session_kind` is the fallback on the tenant-wide
`relay_control_message_oldest_unacknowledged_seconds`.
It is one alert labelled by `job` alone, however many hub instances are scraped. It counts only while the hub has
exported no per-recipient series at all for 10 minutes: a hub before v0.27.0, or one whose remaining recipients all
have unusable labels. It names nobody, and before v0.27.0 one abandoned inbox kept it on for 15 days and hid every
new delay. The fallback cannot fire beside either the per-recipient leg or `RelayMessageRecipientDelayedOutsideSeries`:
their presence and absence guards are complementary. The per-recipient and omitted-recipient legs cover different
recipients, so a delay never triggers two of the three legs at the same time.
During the v0.27.0 roll, a resolved `RelayMessageAcknowledgementDelayed` without recipient labels
does not mean the message was acknowledged: the fallback stops counting as soon as the upgraded hub exports a
per-recipient series, and the per-recipient alert follows within about 10 minutes, after its own pending period.

The gap for omitted recipients is covered by `RelayMessageRecipientDelayedOutsideSeries` (warning) once the hub
exports the omitted-recipient age (the Relay release after v0.27.0). It reads
`relay_control_message_recipient_omitted_oldest_seconds`, the age of the oldest
unacknowledged message among recipients left out of the per-recipient series or with an unusable label.
The gauge is 0 when none is omitted. Above 900 s for 10 minutes it fires only while per-recipient series have been
present within the last 10 minutes, beside their alerts even when long-abandoned inboxes hold all the series.
Without any such series the tenant-wide fallback covers the delay, since its age is at least the omitted age.
Hub instances are merged by `job` on both sides of the presence check, so it raises one warning without
recipient labels; use the read-only query below to find the recipient. The series is absent on older hubs, so this
warning stays silent there. `RelayMessageRecipientAgesOmitted` stays info because its count includes
recipients whose messages are only seconds old, which is normal under load.

Pending follow-up: once the minimum hub version exports the gauge, add it to
`RelayControlMetricSchemaIncomplete` so its absence alerts. It remains optional while v0.27.0 hubs are supported.

A resolved `RelayMessageRecipientDelayedOutsideSeries` does not mean the message was acknowledged. When an
abandoned inbox is cleared, a delayed recipient can move into the per-recipient series: this warning resolves,
and `RelayMessageAcknowledgementDelayed` for that recipient fires only after its own 10 minutes pending.
The reverse move restarts the 10-minute pending period here. Both rules assume one hub version at a time, which
holds because the hub runs one replica with a Recreate rollout (`kubernetes/apps/apps/relay/relay.yaml`). With
several replicas across versions, the tenth-oldest recipient could be a series on one hub and omitted on the other.

For a fallback alert, an omitted recipient, or to see what a `key_name` alert covers, ask the database. `key_name` is
the recipient's live key name. The query takes `max(k.name)` over the principal's unrevoked keys, but a principal has
at most one (Relay's unique index `agent_keys_live_principal`), so it is the name on the alert. The query is read-only
and reads no message text:

```bash
kubectl --context admin@ai -n relay exec -i relay-postgres-0 -- psql -U postgres -d relay -X <<'EOF'
BEGIN READ ONLY;
SELECT p.name, s.kind, count(*) AS open, count(r.read_at) AS read, min(m.created_at) AS oldest, max(m.expires_at) AS last_expiry,
  (SELECT max(k.name) FROM agent_keys k WHERE k.tenant_id=p.tenant_id AND k.principal_id=p.id AND k.revoked_at IS NULL) AS key_name,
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

### dev-worker-1 canary holder: retired 2026-12-20

Relay v0.25.6 retired the observation for holder `bbb151f1-a615-4e42-a8ef-215134a72dc5`, journal
`bbe0a6fb-25ea-44f8-8c21-5cba89f07aeb`, on connector `b3b1be1a-275c-4a2e-b515-428b39c43171`
at **2026-12-20T15:35:41Z**. Its last observation was `2026-11-27T10:43:19.291202Z`.
The audited action emitted `holder.observation.retired`, `events.id = 39601`, operation
`283e9b64-5fb9-47aa-8cec-e8c121430558`. In Phase 2, `relay-holder.service` and
`relay-holder-control-plane.service` were stopped, disabled and moved into the evidence.
The shared tmux connector is outside the holder retirement scope.

Evidence is at `/share/ailab-archive/evidence/dw1-holder-retire-20261219/` (one copy by owner decision).
Final `SHA256SUMS` SHA256: `475e0d21b52d301acdc5293ea53259d3d28d2e405619f551413f0900aed26997`
(the manifest lists 301 files; the NAS copy verifies 301/301 OK, `nas_ok(phase7)`). Evidence directory total
(`du -sb` on dev-worker-1, `SHA256SUMS` included): 939,823,090 bytes.
The former parked observation no longer masks a second broken holder. Do not treat a stale report as this
canary's expected background alert; identify the holder with the retained query:

```bash
kubectl --context admin@ai -n relay exec -i relay-postgres-0 -- psql -U postgres -d relay -X <<'EOF'
BEGIN READ ONLY;
SELECT c.name AS host, h.holder_id, h.observed_at, h.admission_paused,
  (SELECT count(*) FROM agent_sessions s WHERE s.tenant_id=h.tenant_id AND s.connector_id=h.connector_id
    AND s.kind='holder' AND s.state='open') AS open_sessions,
  h.admission_paused IS TRUE AND NOT EXISTS (SELECT 1 FROM agent_sessions s WHERE s.tenant_id=h.tenant_id
    AND s.connector_id=h.connector_id AND s.holder_id=h.holder_id AND s.kind='holder'
    AND s.state IN ('open','interrupted')) AS parked
FROM agent_holder_health h JOIN connectors c ON c.tenant_id=h.tenant_id AND c.id=h.connector_id
WHERE NOT c.revoked AND h.observed_at<now()-interval '30 seconds' ORDER BY h.observed_at;
COMMIT;
EOF
```

The retired observation must not appear. From Relay v0.27.0, `relay_control_holder_reports_stale` leaves out
**parked** holders: a stale report whose holder had admission paused and has no open or interrupted holder session (an
interrupted session is unfinished work, so its holder still counts as stale). `relay_control_holders_parked` counts them
and no alert reads it, so a holder paused on purpose no longer holds `RelayHolderObservationMissing` on or hides a
second holder that stops reporting. Before v0.27.0 the hub counted parked holders as stale too. A row with `parked`
true is such a holder: it needs action only if it should be running. Investigate every other returned row, and any
`relay_control_holders_unreported` or `relay_control_holder_journal_reports_missing` value above 0. The holder metrics
are `relay_control_holder_reports_stale`, `relay_control_holders_parked`, `relay_control_holders_unreported` and
`relay_control_holder_journal_reports_missing`.

Phase 4 follows procedure v3.3.3: the owner's **2026-12-20 ~15:25Z** directive, “Do not wait. we don't care about
downtime,” replaced the 24 h window with 30 minutes plus the no-restart inventory; it was not silently skipped.
Window: **2026-12-20 15:41:41Z to 16:11:41Z** (T0 written to the evidence as epoch 1797781301; T0 instant checks
passed 15:42:01Z). Hub roll in the window: **none** (the Relay pod had run since the v0.25.6 roll at 07:37:07Z with 0
restarts and no new ReplicaSet; Keycloak's ReplicaSet for ailab #2359 was created at 15:30:13Z, before T0).
Gate 4: **PASS**, run 16:12:04Z to 16:12:57Z. Over [T0, T1], `max_over_time` was 0 for
`relay_control_holder_reports_stale`, `relay_control_holders_unreported` and
`relay_control_holder_journal_reports_missing`; `relay_control_connectors_stale` max 0 (base 0); 60 samples for each
gauge (floor 57); `min up{relay-control-plane}` 1; no holder or connector alert fired. Database checks: no stale holder
rows; the connector approved, not revoked, no authority; holder sessions closed; orphan launch `4a49cdab` still open;
no launch in the range. The observation read null at T1, and on dev-worker-1 neither holder unit could load and no
holder process ran. Evidence: `phase4/operator/` (gate, database, log, T0 and T1 files); `SHA256SUMS` after the gate
139 lines, `70d9a0e564b7ae15e46e467807346625bab88967a899a54b67d6599711f4d8d7`, NAS 139/139 (`nas_ok(phase5)`
16:12:57Z).
Gate 4c (no-restart inventory, script sha256
`84810713ede3b6b9e46dcd2216fd378d6cec777f2251ec0ea1ae8246936fcca0`, checked before the run): **PASS** at 16:12Z.
Inventory: 55 user and 436 system unit files, 4 user and 30 system timer lines, 20 scan roots (15 absent inputs
recorded), 568 Exec lines, 242 cron lines, 810 launch lines, 256 named paths (211 files). References to the holder:
0 in files, 0 in named paths. The two scan errors and the two dangling-symlink entries are one path, hit once per
scan pass: `grep` could not open `/run/systemd/generator/multi-user.target.wants/systemd-networkd.service`, a
dangling symlink to `../systemd-networkd.service` that netplan's systemd generator writes at every boot to enable
networkd, and the script skipped it as a dangling symlink, by design. It cannot hide a restart mechanism: the symlink has no
content of its own, the unit it names (`systemd-networkd.service`, enabled and active from the system unit path) was
scanned in full through `systemctl cat` with every drop-in (0 holder references), and nothing holder-related writes
it. There were no other scan errors. Evidence: `phase4/no-restart/` (38 files).
Operator root check of every user's installed crontab (gate 4c step 5): **PASS**. `/var/spool/cron/crontabs` is
empty (no installed crontab for any user), 0 references and 0 errors; `/etc/crontab` and `/etc/cron.*` were in the
scanned cron lines with no reference.

Phase 5–6 dispositions, each recorded after its verification passed:
- **Reader AppRole, policy and SOPS entry: removed, not deferred.** [ailab #2546](https://git.chifor.me/cchifor/ailab/pulls/2546)
  merged 17:18:54Z (`eaea3fbc`) and Flux applied it by 17:20:04Z; dev-worker-1's `relay-router-auth` is disabled and its
  role-id and secret-id are deleted. Verified absent at 17:23Z (7 AppRole roles remain).
- **Reader tokens and SecretIDs: revoked.** SecretID accessor `2600514a` destroyed and 1 token revoked, then the role
  and policy deleted. The old login entity `entity_f3fbf36f` (no policy, no credential) was left as found.
- **Remnant `a8f6211c` (`canary-pi-claude`): removed.** It never had a hub row (Phase 0). Its renderer state dir,
  units, configs and unit files were removed in Phase 5 step 5 (~16:17Z), and `bindings.json` is `[]`.
- **Profiles and bindings: revoked** (16:14:24Z to 16:14:55Z). Profiles `1d9a7d6e` r1 and `f25c187b` r1 revoked;
  `fdb56ca5` had no row on any connector (recorded; nothing to revoke). Bindings `a0f57684` (operation `d145e3f0`) and
  `d2871eec` (operation `72432c99`) revoked (202). Gate 5a PASS 16:15:37Z.
- **Data: removed** (Phase 6, 19:46:38Z to 19:46:46Z, script `p6-rm-v2.sh` sha256 `af427c8a…`, every row re-verified
  right before removal; gate 6b PASS): the NEW state dir with its stale `control.sock`, native homes (8 files), the
  workspaces, profile-homes and tool-bindings dirs, the rest of the OLD state dir, the config dir's used-handoffs,
  `service.json`, `profiles.json`, idle-upgrades and restaging, the renderer state of `a0f57684` and `d2871eec`, the
  reader auth config (`agent.hcl`), and the 26 reviewed `/opt` targets (their four parent dirs kept, empty).
  **Deferred: `/opt/relay/router-worker/*`**, because `relay-router-auth.service` is still installed (disabled,
  inactive) and references `router-worker/4e7e04cc`. The shared tmux connector `b3b1be1a` and `/opt/relay/connector`
  are untouched.
- Range check after Phase 6, [19:46:46Z, 20:46:46Z]: the three holder gauges max 0 (120 samples each),
  `relay_control_connectors_stale` max 0 (base 0), `up` min 1, the alert never fired; no launch in the range.

Canary routes: Phase 7 removed `canary-pi-codex` and `canary-pi-claude` from the Router trust mapping after the
refreshed checks at 20:48:51Z were clear (no other host binds a canary route; all 64 Router keys that grant one are
revoked). `canary-pi-qwen` stays, because the Kubernetes Pi worker release
(`kubernetes/components/relay-cluster-release/release.json`) uses it.
The narrowed trust is live: ailab #2568 merged on 2026-12-20 at 23:45:22Z, and the Router restarted in place (SIGTERM
23:46:59Z, Ready 23:47:25Z; mounted trust sha256 `92e921b3…` before, `11cf7873…` after, equal to the Secret). The
Router configuration read at 23:36Z, before the merge, was revision 3008 and held neither `canary-pi-codex` nor
`canary-pi-claude`; the read after the restart showed the same revision 3008 (16 policies), so no route-catalog entry
remained to delete.

Keep the v3.2 orphan record: launch `4a49cdab` is left `open`, with its session `45724087` closed. Retirement does
not rewrite the launch. Relay v0.25.6's live-launch accounting fix is recorded in
[relay #996](https://git.chifor.me/cchifor/relay/pulls/996) and
[relay #998](https://git.chifor.me/cchifor/relay/pulls/998); the orphan is tracked in
[relay #995](https://git.chifor.me/cchifor/relay/issues/995).

Maintenance provenance is the Phase 1 archived journals at the NAS evidence path above and the
[ailab #2041 readback](https://git.chifor.me/cchifor/ailab/pulls/2041#issuecomment-147681)
(2026-11-27, ~10:46Z), with the
[handoff receipt](https://git.chifor.me/cchifor/ailab/pulls/2041#issuecomment-147480):

- **OLD:** original `/home/c4/.local/state/relay-holder/journal.jsonl`, journal
  `bbe0a6fb-25ea-44f8-8c21-5cba89f07aeb`, incarnation `bbb151f1-a615-4e42-a8ef-215134a72dc5`.
  Pause: sequence 39, `holder-admission` paused, revision 9, operation `83b9da38-120f-4256-b027-e8e4c83e7617`.
  Seal: sequence 40, `holder-maintenance-seal` sealed, revision 10, operation and seal ID
  `5047800f-d9fd-4db0-be86-3fee445b94d2`. Read from the Phase 1 archive `phase1/records.tar.gz`; the journal events
  carry no timestamps, so the time is the #2041 readback's.
- **NEW:** original `/home/c4/.local/state/relay-holder-handoff-256a052b-75a6-4701-96ad-8b12afeaa50f/journal.jsonl`,
  journal/incarnation `91e44418-a839-400a-a034-7172cf727f8e`; pause operation
  `9f64d2aa-292e-4ca4-a359-953802855daa`, revision 1, unsealed in the handoff readback.

The workstation operation log was lost to scratchpad cleanup; it is not the source for these records.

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
collector. With Relay v0.27.0 the hub exports 134 fixed samples including all
histogram buckets, plus at most 16 installation and 10 recipient series (135 and 9
from the release that adds the omitted-recipient age): at most 160, its tested
ceiling under the 200-sample limit. A successful application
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
