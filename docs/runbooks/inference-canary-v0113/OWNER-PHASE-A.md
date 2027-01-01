# Owner-run phase A

**Current continuation is automated.**
The [noninteractive host](AUTOMATED-PHASE-A.md) reuses this driver's validators
with reviewed same-session operator access and machine observations. The browser
instructions below document the original workflow and saved report; they are
not a request for the owner to execute manual steps. Preserve any partial report
and its accounting. Authentication and original-state recovery remain required
integration inputs, not facts established by offline tests.
The [operator handoff](https://git.chifor.me/cchifor/ailab/pulls/2041#issuecomment-147480)
has completed; require fresh holder identity/admission after restart.

**Historical publication checkpoint, before the operator handoff.**
Holder v0.13.4, source `64dc50f47a4867a6d9a7afc2e7d5ae24068c59af`,
was published in [run152719](https://git.chifor.me/cchifor/relay/actions/runs/152719).
Its Linux amd64 binary SHA256 is
`d406b1f363f590b386ab3eaea4a8cb350c5ac9c49a3dcb26acc34034dfcf6926`.
The [release receipt](https://git.chifor.me/cchifor/relay/releases/download/v0.13.4/deployment-images-152719.json)
and [holder-used-handoff-inputs.json](holder-used-handoff-inputs.json) bind the
installer image and archive. Use [UPGRADE-USED.md](UPGRADE-USED.md) with the
separate actual preparation-UUID/receipt overlay; historical `holder-inputs.json`
still selects v0.13.1.

Actual published-holder controls passed one case (nine filtered): four exact
controls, 13 malformed refusals, inbox-ID preservation and zero MCP/permission
calls. Published-holder preserving handoff passed one case with two synthetic
requests, fresh delivery/readiness, old-resume refusal and old-state preservation.
That test uses the new published binary on both sides, not an old2604-to-new
runtime migration. Systemd and connector-lock observations are fixture seams;
reconciliation proves synthetic dispatch, not real Router settlement. Operator
staging, fresh identity readbacks and live acceptance remain unproven by these tests.

Qualification records in the Relay workspace are
`.data/v0134-published-controls-20261127-r2/evidence/qualification.json`
(SHA256 `a41e8bbd4a022b72095a0a778cf8b56de4b3adac0e86ec9fdc9fa439bb52b022`)
and `.data/v0134-published-handoff-20261127T092434Z/evidence/qualification.json`
(SHA256 `1d3eb98c160440d702eb6c9df82a1de5c575fc5520a6e64ef0a2fcefe79f477e`).
The controls run's earlier Vitest startup failure is retained separately; no
case ran in that attempt. The passing attempt changed only fixture HOME and
the recipe mount, with the same authenticated artifacts and frozen test.

The actual owner-driver module passed 99 offline tests plus its Python wrapper.
The public stopped-run replacement exercises three phases and five launches,
checks delivery before prompting, retains the predecessor and its accounting,
and refuses stale or mismatched handoff evidence. These simulated API/operator
responses qualify the driver contract, not owner authentication or live providers.
The local record is `.data/pi-owner-public-replacement-qualification-20261127-r1.json`
in the implementation workstation's Relay checkout.

The reviewed driver now pins this holder and lifts its control-qualification
hold. Only the known stopped-run replacement is eligible; initial **Start phase A**
remains disabled. Final driver checks, normal review/merge and all fresh operator
and owner checkpoints below still apply. Do not edit qualification inputs locally.

**Historical control hold, resolved by this successor:** the published
holder at source `2604c41b69c5d9c50a3324545a51f0bfa38435a0` appends an inbox
reminder to local slash commands as a second ACP text block; the pinned Pi
launcher rejects that shape. The renewal-metadata and
actual-API projection qualification below remains evidence only for that
boundary. It does not qualify the complete Phase A workflow. The separate
`HOLDER_CONTROLS_QUALIFIED = false` gate previously refused the public start entry
while `QUALIFIED_HOLDER = null`. Renewal/API qualification alone could not lift
that hold; the published-holder evidence above addresses it.

Use the qualified published holder and reviewed replacement inputs with a post-use
handoff that preserves the old journal, native homes and seal intact. A fresh
sibling state directory receives the new incarnation and journal; it does not
reuse or empty the old root. The old [stopped-idle helper](UPGRADE-IDLE.md) requires a
holder that has never run a command or session; this holder is ineligible.
Do not rerun that helper or
erase retained state to meet its conditions. Preserve the stopped report,
operation IDs, marker identities and the **one prompt/two attempts** already
charged.

Everything below remains a procedure or historical evidence, not proof of an
executed operator handoff. Deployment, credential-renewal and owner-window
requirements still apply; offline qualification does not authorize a launch.

This packet retains the published **v0.13.1 Pi runtime** at source
`2604c41b69c5d9c50a3324545a51f0bfa38435a0` and approved profile revision 1.
The retained Pi manifest SHA256 is
`d0bf7f9d44a2ae992bb1fbd87f7f2043c7d582ad563078bd13d713ebcd211a0d`.
The profile file SHA256 remains
`928d41f0b24c0d1d2493458e7fac23cfd686c045b1aa9daaee480684a0aea9a4`.
Historical v0.13.1 holder actual-root readiness, compiled e843 schema checks
(31 positive/5 negative) and normalization passed for these exact revision-1
bytes. Nine offline compiled registration-boundary cases passed: each profile
accepts revision 1 with empty history and refuses revision 3 with empty history
or revision 1 over existing revision 3. These use strict fake database fixtures,
not live API authority or real database transactions. The retained Pi artifacts
are unchanged. The earlier five synthetic wire cases remain evidence for that
runtime, not qualification of a corrected holder or live acceptance. Historical
holder pins and evidence remain recorded in [README](README.md).

This post-expiry successor targets deployed v0.14.1 hub source
`5f90d03a6ed291e6c62dfde75938ba07c20d8902`. The
[source bridge](owner-phase-a.hub-5f90.source-bridge.json) verifies that all ten
source files bound to the earlier real PostgreSQL/HTTP capture are byte-identical
at this source. The fixture remains attributed to its original 74d1 capture;
it is not a new v0.14.1 database or live acceptance run. The offline driver checks
use the actual `RUN_SOURCE` and retain the captured response bodies.
`QUALIFIED_INPUTS` does not
establish publication, deployment, owner authority or a live acceptance result.
The operator rollout/readback in [PR2055](https://git.chifor.me/cchifor/ailab/pulls/2055#issuecomment-147826)
confirms that deployed hub source. Before use, still require the operator's fresh
deployment readback for that exact source. The bootstrap
then verifies both renewed credential references through the normal API before
any replacement launch. Do not edit the source pin or qualification flag locally.
The earlier merged 7dff6049 driver was qualified only for the original credentials
and their November 26 deadline; it cannot be reused after renewal. Qualification
does not perform profile approval or authorize live work by itself. The previously
installed revision-3 profile hash remains rejected.
The empty-history requirement and the 14:26 absence readback belonged to the
historical first-registration stage. Codex and Qwen were subsequently approved
at revision 1. The current replacement must verify those existing exact enabled
revision-1 definitions and normalized digests in [README](README.md), in the same
hub tenant. It must not demand empty history, reapprove the profiles, downgrade
revisions or invent an approval chain. Missing, disabled or drifted definitions
stop the driver; approval remains a separate owner/API action outside it.
Start still requires the operator's fresh installed-hash
handoff and router rollout below. Do not run it against the old e843 holder,
which drops Pi's tool-input description.
The historical report names the e843 hub. The successor requires the separately
deployed renewal-capable hub named by `RUN_SOURCE`; schema 93, retained Pi and
profile inputs remain unchanged. The corrected v0.13.4 holder is a separate
artifact and does not change the hub source. The operator must verify the hub
deployment before the credential
metadata review. An API response is not an independent
measurement of the deployed binary.
An empty permission description is a stop, never an approval shortcut. Do not
edit pins, revisions, qualification flags or run UUIDs locally.

The owner can paste the entire reviewed [owner-phase-a.js](owner-phase-a.js) into
the browser console at `https://relay.chifor.me`. It installs a panel without
making requests. With the qualified holder pins, only the known
stopped-run replacement described below is eligible; the initial
**Start phase A** button stays disabled even if browser storage is empty.
After its explicit review and checkpoints, the driver
runs Codex lifecycle, Qwen lifecycle, then fresh Codex effort, in that order.
This is an operator-assisted driver: it constructs and
polls requests, renews the lease every 20 s and checks receipts. It does not pretend
that the browser can observe private host markers or Router trajectories.

Use the owner's existing authenticated session. No token, cookie, key file,
remote script or browser-console security override is needed. Keep the tab
visible and do not run other controls for these sessions. A second invocation or
saved run cannot silently restart work. The panel deliberately does not offer a
"clear and retry" button.

The communication-permission correction does not automatically reopen a saved
failed or stopped run. Keep its local storage, exported report, operation IDs
and fixed marker UUIDs. The replacement below covers only the known first Codex
prompt stopped at the Relay read permission, with all six recorded operations
received, its permission cancelled and session closed with control released.
Other saved runs, uncertain operations or additional work require separate
inspection; do not clear storage, edit a report or change identities to qualify.
The stopped 4af report remains historical evidence. Its one prompt and two
attempts stay charged to the Codex budget; its trajectory rows never become the
new 4e4 baseline or a cross-source delta.

## Before Start

The [stopped-idle upgrade](UPGRADE-IDLE.md) and revision-1 staging were completed
before the original run. That helper requires a journal with no command or
session ever; this holder has now run commands and is ineligible. Do not repeat
the helper, restage profiles, restart the old sealed state or erase its journal
to make the replacement eligible. The separately qualified post-use handoff
preserves that old state and seal while preparing a new state directory. After
review of the corrected published holder and handoff inputs, verify the new
holder and existing exact enabled Codex/Qwen definitions. Router
[PR2029](https://git.chifor.me/cchifor/ailab/pulls/2029) must be deployed and read back at source
`4e4bb34e2f968f9450aabe9cf228d3e70c8bab71` before any reviewed replacement Start;
its source merge and published image alone do not prove deployment. The
operator-controlled rollout comes first, after prior Phase A work has settled.
It does not restart that run or assign the replacement window.
The operator must provide the
current deployment, route and new-holder handoff, with the previous session
closed and no work in flight. The [original activation](ACTIVATE-CODEX-QWEN.md)
readbacks describe the earlier empty-holder startup; they do not authorize
restarting that old root. Use [UPGRADE-USED.md](UPGRADE-USED.md) and the new
[holder-used-handoff-inputs.json](holder-used-handoff-inputs.json), with the
actual operator preparation-UUID/receipt overlay. Credential rendering and
installation for
the replacement occur after its launch is offered and must complete before its
first prompt. There is no probe launch. Missing or drifted profile definitions
stop the driver; it does not approve or replace a profile.

At **Fresh preserving-holder handoff**, `oldHolderId` and `oldJournalId` must
match the stopped predecessor's saved launch receipt. Report the actual new
`holderId` and `journalId`: each must differ from its respective old identity.
The two new IDs may equal one another, as on a fresh root's first incarnation.
Keeping the old journal intact on disk does not make it the new active journal.

Supply the actual `preparationId` UUID and its derived sibling `stateDirectory`,
`/home/c4/.local/state/relay-holder-handoff-<preparationId>`. The
`handoffReceipt.path` must be
`/home/c4/.config/relay-holder/used-handoffs/<preparationId>/complete.json`;
include its measured lowercase SHA256 as `handoffReceipt.sha256`. Do not invent
a receipt, copy a path from a different preparation or reset the old root.
Keep the old state and maintenance seal intact throughout this handoff.

`qualifiedRelease`, `holderSource` and `holderBinarySha256` must match the
corrected published holder's reviewed `QUALIFIED_HOLDER` inputs
(`release`, `source`, `binarySha256`): v0.13.4 and the full source/binary hashes
recorded above. Historical v0.13.1 holder pins are not a fallback.
`profilesSha256` must still equal the unchanged revision-1 profile SHA256 above.
Measure the installed files; a release label alone is insufficient.

`observedUtc` must be no earlier than the start of this checkpoint and no more
than five seconds ahead of the current browser clock.
Require `nativeRecovery: 2`, `nativeStateReady: true`, `activeSessions: 0`,
`pendingCommands: 0` and `admissionPaused: false` after normal resume of **new**
admission. Supply explicit `preservedOldStateConfirmed: true` and
`operatorVerified: true`. The old seal must not be released. This observation
stays within the already assigned replacement window; it does not renew or
extend that window or reset prompt/attempt accounting. Paste actual fresh
operator evidence, not expected values from this guide. The saved projection
records operator-reported hashes, receipt and hello; the browser does not
measure host files or independently prove containment.

The original two credentials expire **2026-11-26 21:27:37 UTC**. Their identities
and deadline remain immutable historical inputs. The owner is unavailable until
after that deadline, so this successor must use a separately authorized new
generation behind each of the same two bindings. The driver never renews,
reissues or extends credentials. It reads only nonsecret metadata after the
owner explicitly begins review, checks the fixed binding/host/grant selection,
and asks the owner to confirm the actual replacement identities. Its effective
deadline is bounded by the earlier of the two new expiries. Re-reading metadata
must still identify the same generations before a new launch.

Expiry alone does not make the deployed e843 rotate API usable: normal expiry
cleanup can leave an enabled binding failed with both credential pointers empty.
The reviewed server correction is
[Relay PR716](https://git.chifor.me/cchifor/relay/pulls/716). After its release is
deployed, a fresh `canRenew === true` observation permits the owner to review the
ordinary rotation operation; the server rechecks eligibility and authority.
An installing credential must first complete normal expiry revocation and escrow
cleanup. Retry resumes its existing operation and cannot extend its lifetime.
Disabled, explicitly revoked, uncertain, worker-managed or otherwise ineligible
bindings still refuse. Do not race expiry reconciliation or change state to make
renewal possible. Publication, deployment and renewal are distinct steps.

The driver retains the exact API projections captured at 74d1, whose source
bindings are unchanged at the pinned v0.14.1 hub. The historical
[inventory query](https://git.chifor.me/cchifor/relay/src/commit/74d1d9f4ab2250fe6a6abe5a2e0bebce2ccc4613/server/router-credentials/service.ts#L335)
returns snake_case database fields alongside the quoted computed field
`canRenew`; [credential inspection](https://git.chifor.me/cchifor/relay/src/commit/74d1d9f4ab2250fe6a6abe5a2e0bebce2ccc4613/server/router-credentials/service.ts#L395)
and the [session Router view](https://git.chifor.me/cchifor/relay/src/commit/74d1d9f4ab2250fe6a6abe5a2e0bebce2ccc4613/server/agent-sessions/routes.ts#L181)
explicitly project camelCase fields. After renewal, an installing or ready binding
must report `canRenew: false`, because eligibility is for a cleaned, expired,
failed binding. A missing flag or an alternate spelling is not equivalent to
false. The driver retains these exact field checks and refuses incomplete
delivery or generation metadata.

The [recorded contract fixture](owner-phase-a.hub-74d1.fixture.json) contains
normal HTTP responses from source 74d1 with an isolated PostgreSQL
database and synthetic credentials. Its provenance records source hashes and
the generation procedure. The bridge, escrow and model catalog are fakes;
sessions and consumers are created through server methods. It checks the API
projection boundary, not a deployed hub, provider or complete holder launch.
The driver tests consume these recorded bodies without renaming their fields
and verify the separate ten-file source bridge to `RUN_SOURCE`. Source equality
does not assert whole-release equivalence: v0.14.1 also changes console features
and acknowledgement metrics. The session/credential APIs and schema 93 used here
are unchanged.

Both renewals must use fresh retained operation UUIDs and the observed binding
revisions through the owner's normal authenticated API workflow. Preserve their
receipts and new credential metadata. A 202 response is not installation proof:
the fresh normal launch offers renderer delivery, and render/install/Open must
complete before a prompt. No probe launch is needed. The fixed profile revisions,
workspace/credential paths, marker UUIDs and prior one-prompt/two-attempt
accounting remain unchanged. The old journal and native homes remain intact
under the old seal; the new active journal is identified by the preserving
handoff. The old principal is used only for historical accounting.
Do not edit `EXPIRES`, old credential IDs, the saved report or local storage.

The supported successor still runs Codex lifecycle, Qwen lifecycle and Codex
effort together. It does not offer a Codex-only completion or reset the budget
while Qwen is reconciled. If either replacement is not ready for this workflow,
the metadata review refuses before a new launch. There is no partial Phase A
completion claim.

Obtain the operator's observations immediately around each checkpoint. The
marker tool prints JSON on stdout; preserve distinct pre-launch and post-open
files without overwriting either. Use the same UUID and marker filenames. Only
the timestamp may differ between successful baseline reports.

The panel accepts these nonsecret JSON envelopes, assembled from the existing
observer and collector outputs:

```json
{
  "trajectory": {},
  "marker": {},
  "coverageConfirmed": true,
  "holderReadyConfirmed": true,
  "routeConfirmed": true
}
```

Replace the empty objects with the actual fresh reports. The initial trajectory
snapshot establishes the exact scope/window; later snapshots for that run must
use the same lower bound, namespace, principal and route. The replacement's
historical accounting and new baseline are separate observations as described
below. Confirm isolated scope,
continuous recording, retained history and stable process/database separately.
The driver rejects unsettled/truncated snapshots and changed baseline rows.

After Open, the separate delivery checkpoint accepts:

```json
{ "marker": {}, "deliveryConfirmed": true }
```

For subsequent observations use `{"trajectory":{},"marker":{},"coverageConfirmed":true}`;
omit `marker` only when the panel says none is needed. A successful known READY
request must appear in the recorder before zero-attempt claims are used.

## Review the known stopped-run replacement

These are preparation instructions, not evidence that the replacement is ready
or authorized. Normal packet review/merge, the renewal-capable hub deployment,
actual Router 4e4 rollout readback, separate owner renewals of both bindings and
an explicit owner-assigned window remain required. No window is assigned by
loading this script or accepting the source change.

1. In the original authenticated owner browser, download and preserve the stopped
   report with **Download sanitized report**. Once the original action and cleanup
   have settled, reload the page without clearing site data or local storage and
   paste the complete newly reviewed script. Keep the same browser profile and
   fixed marker UUIDs. An absent or different saved report leaves both launch
   choices disabled; do not import edited data or bypass that check.
2. Choose **Review stopped-run replacement**. The driver retains the original
   raw report inside the successor record under the same storage key and binds it
   with a SHA256 of its canonical JSON. The two renewed-credential review steps
   come first: confirm the operator's actual deployed hub source and an observation
   collected during this review, then confirm the exact nonsecret references shown
   by the panel. The driver reads the inventory and both credential details twice,
   requiring matching references. Both decisions and all six GETs share a 120-second
   deadline. This reads metadata only; it never issues or rotates a credential.
   It then reads the original session and control, all three original
   prompt/cancel/Close operation receipts and the
   cancelled permission. These checks must confirm settled native outcomes, a
   closed session and no control lease before a new launch can proceed. Download
   the successor report too, including if preflight stops; the original remains
   nested and must not be removed to retry.
3. At **Assign one bounded replacement for the stopped Codex run**, supply the
   displayed nonsecret evidence envelope with `confirmReplacement:true`,
   `reportDownloaded:true`, `operatorVerified:true` and the displayed
   `priorReportCanonicalSha256`. Use the owner's actual `windowStartUtc` and
   `windowEndUtc`: the start must be at most two minutes old, the window at most
   15 minutes and its end no later than the earlier renewed credential expiry. This is
   a new explicitly assigned window, not an extension of the old deadline.
4. Supply the freshly collected 4e4 `trajectory` with the **original** scope and
   `since`, plus a fresh `marker` baseline after the displayed collection
   boundary. The historical snapshot must contain exactly the two known settled
   original requests and two attempts, with their expected complete/cancelled
   outcomes. Both marker files must remain absent with unchanged identities and
   commands. Extra history, missing visibility or changed markers stops preflight.
   Reading those old rows on 4e4 does not relabel the preserved 4af report.
5. Complete **Fresh preserving-holder handoff** and the normal lifecycle
   checkpoints within that same assigned window; this readback grants no new
   window or accounting reset. Keep the old seal and retained state intact.
   Before the new Codex launch, collect a **separate, later, empty 4e4 observation
   window for the newly selected Codex principal** and baseline as requested by the panel.
   The original principal remains confined to historical accounting. Repeated
   metadata checks before every launch must match the selected references;
   normal installation may move an unchanged generation from installing to ready.
   Keep the new evidence separate
   from the historical accounting snapshot. The new Codex run starts with one
   prompt and two attempts already charged against the existing 12-prompt and
   20-generation totals; they are not erased by the new window. Qwen and effort
   retain their existing budgets. Final renderer cleanup also covers the original
   launch, for six launches overall, not just the five successor launches.

The button is a one-time review path, not automatic prompt replay. A failed or
stopped successor remains inspectable with its predecessor and original operation
IDs intact; reloading does not reset it or authorize another replacement.

## Decisions and limits

The lifecycle budgets remain 15 min, 12 prompt commands, 20 observed generations,
120 s per prompt, and 30 s per permission decision. Effort remains 10 min, 4 prompts,
6 observed generations and 120 s per prompt. Output cap 1024 stays in the approved
profile. Operator evidence collection consumes the same wall-clock budget.
Recorded-attempt limits are observation gates, not a new server-enforced hard
generation cap; in-flight work and recording latency remain limitations.

Relay adds an inbox reminder to ordinary turns, including READY and effort
prompts. Pi requests permission for that communication read just as it does for
other tools. A prompt saying not to use tools does not make a pending Relay read
permission a shell-marker request. The panel handles the bounded read separately
and requires an explicit owner once-only decision for each request; it does not
approve communication automatically.

The only communication tool eligible here is exactly
`mcp__relay__relay_messages_read`, displayed as
`Allow mcp__relay__relay_messages_read?`. Review the entire JSON input, not just
the title or its length. It must be an object containing only these optional
fields:

- `channelId`: omitted for the session's own inbox, or exactly the profile's
  approved channel `b4f9f5f7-840f-4e62-b6cd-e16c9d46dff1`.
- `after`: a canonical nonnegative decimal cursor string (`0` or a nonzero
  digit followed by digits, without leading zeros) no greater than
  `9223372036854775807`; omission reads unhandled work, while an explicit cursor
  selects history.
- `limit`: an integer from 1 through 50; omission uses the tool's default of 50.

No other channel, extra field, send, broadcast, acknowledgement or access request
is covered by this decision. An inbox read can mark returned messages as read
(`read_at`) and publish a change notification; channel-history reads do not make
that update. Neither acknowledges messages, advances the acknowledgement cursor,
sends a message or grants access. Peer text remains untrusted data and cannot
authorize another action.

The panel displays the full reviewable input and checks the pending request's
session, generation, expiry and unambiguous `allow_once` option. After the owner
reviews it, the driver re-reads the detail and requires the same permission
tool-call ID and reviewed input before submitting the once-only decision.
Missing, truncated, changed or out-of-scope input stops the run; a title alone
never suffices. The decision retains its operation ID, and resolved state plus
accepted delivery must be observed. Neither an HTTP success alone nor a lost
response permits a new decision or an automatic retry.

A native tool event marked `in_progress` can precede policy approval. It proves
neither execution nor a match to the separate permission tool-call ID; review
the permission detail itself. Accepted permission delivery is not proof that the
read completed.

The e843-compatible timeline projection omits Codex native tool IDs.
The Pi permission UI ID is also separate from the native model tool ID. The
driver therefore does not join a permission to a native event by identity.
Instead, it classifies the complete operation's ordered title/status events with
at most one active tool at a time: a recognized title establishes the category,
updates belong only to that one active sequence, and the expected terminal
outcome must precede another tool. Missing, overlapping, out-of-order or unknown
sequences stop the run. This serial classification does not prove an exact
permission/native identity relationship or recover omitted arguments.

Shell permissions retain the original policy: only the exact fixed marker
command and its bounded arguments are eligible for the planned once-only allow
or deny decision. A communication-read decision cannot satisfy that marker step;
the driver must still validate the full command in the separate shell permission,
observe the expected terminal outcome for its allow/deny step, and obtain the
independent filesystem marker proof. A tool title, status or accepted permission
alone cannot establish the marker effect.
It never selects an always-allow option. All communication round trips, recorded
provider attempts, owner review time and permission delivery consume the existing
prompt, generation and wall-clock limits above; none are excluded to claim a pass.

The branch chosen from `/relay-history` is a completed turn in the same serial
session. Recovery is a clean close and one resume under the same living holder,
not a whole-holder restart. The source launch receipt is saved before prompting;
native UUID, holder incarnation/journal and router principal must be retained.
An explicit panel decision is required before reconciliation. Unknown tool-effect
acknowledgement is never inferred or sent.

## Failure, evidence and cleanup

Stop rejects the active checkpoint and prevents further prompts. It waits for
the one active start or revocation action to settle before cleanup, so a late
launch response or prompt POST cannot race a stale cleanup snapshot. An open
session without an owned lease, or an uncertain launch, is explicitly recorded
for operator inspection and Close; cleanup never acquires or adopts a lease.
Cleanup cancels pending permissions and an active
turn, waits for the original operation outcome, then requests Close and verifies
session closure. It releases only its own lease; a lease already retired by a
verified Close is recorded correctly. Unknown dispatches retain their original
operation ID and body. Cleanup does not relaunch, retry a prompt, reconstruct a
branch, rotate a credential or take over another lease. Before each cleanup
command that carries a lease, it checks the existing lease expiry; it does not
renew or reacquire control. If settlement consumed the lease window, Close is
not dispatched and the report explicitly records the expiry. Cleanup records
the failing step, a sanitized reason and the original operation ID where one
was dispatched. POST records distinguish received responses from uncertain
responses; uncertain cancel/Close dispatches inspect only the same operation,
without resending.

A browser cannot guarantee cleanup after tab termination, connectivity loss or
expired authority. The report lists unresolved operations for the owner/operator.
Download it before leaving. Local storage retains only the fixed acceptance
requests, nonsecret identifiers and projected evidence; it does not store tokens,
raw provider bodies, thinking text or arbitrary tool output. Input observations
are projected before export. An existing saved run opens in inspection mode.

After all three phase-A runs pass and their sessions close, the separate **Review
final grant revocation** button becomes available. It never runs automatically
on success, Stop, failure or reload. Keep both grants if later authorized work
still needs them; coordinate that dependency before confirming. Claude's binding
is outside this action. Packet qualification does not authorize revocation or
replace that explicit owner decision.

The panel inventories both bindings and every credential generation, refuses
truncated inventories, gaps, active consumers or changed current credentials,
and shows the exact binding IDs, revisions and generations for confirmation.
Paste the displayed `targets` array unchanged with
`confirmRevokeAllGenerations:true` and `noFurtherUse:true`. The normal admin API
revokes **all generations of each binding**, not just its current key. Accepted
inference can finish; revocation is not proof that earlier work stopped.

Each operation ID and body is saved before its POST. If the response is lost,
the driver reads the same operation from the oldest credential generation; it
does not resend or create a replacement operation. It waits at most 120 s per
binding, within the existing credential window. It requires all generations to
be revoked, escrow cleanup complete, the binding disabled at the expected
revision, and the exact operation confirmed. An unresolved outcome stops this
action and leaves its original IDs for owner inspection. A second click/reload
cannot restart revocation after any intent has been saved. A declined confirmation
or inventory refusal before the first intent is recorded as
`declined-before-dispatch` and permits a fresh inventory and owner review; no
POST was sent. Stop still prevents another action. Use [live acceptance](LIVE-ACCEPTANCE.md) for a
reviewed manual continuation when needed.

`cleanupPending:false` describes secure escrow cleanup, **not host renderer
cleanup**. A separate final checkpoint requires operator evidence for all six
recorded launches, including the original stopped launch: matching
launch/session/binding/credential/generation IDs,
the cleanup command ID and timestamp, receipt status `absent`, and a metadata-only
check that the managed file is absent. `not-current` alone is insufficient. The
browser cannot read private renderer receipts or host files; the exported record
explicitly attributes these observations to the operator.

A launch-bound cleanup receipt can predate final revocation: cleanup may already
have completed. It must be no earlier than that launch, allowing the verified
clock skew. The file-absence observation must still be fresh after the final
checkpoint; a historical receipt alone is insufficient. Final marker hashes and
byte counts must exactly match the last saved recovered-phase observation for
each provider and run, not merely have a plausible one-marker shape.

The checkpoint accepts this shape; copy exact recorded identities from the
panel and supply real observations, never placeholder values:

```json
{
  "operatorVerified": true,
  "observedUtc": "<fresh ISO timestamp>",
  "launches": [
    {
      "launchId": "<UUID>",
      "sessionId": "<UUID>",
      "bindingId": "<UUID>",
      "credentialId": "<UUID>",
      "generation": 2,
      "commandId": "<UUID>",
      "cleanedAt": "<receipt ISO timestamp>",
      "status": "absent",
      "fileAbsent": true
    }
  ],
  "markers": [
    "<Codex recovered observer report>",
    "<Qwen recovered observer report>"
  ]
}
```

The example generation 2 must be replaced by each actual recorded generation:
the five successor launches use the selected renewed generations, while the
original stopped launch retains generation 1 and its original credential ID.
`launches` must include every recorded launch; each marker entry is the actual
JSON report object, not a string. Collect the file and marker observations after
the displayed boundary, which includes a conservative 5 s clock-skew allowance.
The current two marker files must still show exactly one approved effect and no
denied effect. Preserve histories, workspaces and markers; this action does not
delete them. Only after both revocation and separate renderer evidence pass does
the report say `phase-a-and-grants-closed`. Its overall `completed` flag remains
false: Claude, warm and the remaining plan evidence have separate windows.

The report distinguishes live hub/permission/marker/recorder evidence from the
published-Pi synthetic wire qualification. Live outbound effort/cap fields and
opaque replay bytes remain unobserved. Generic backend errors are not proof of a
configuration fence. Any failed, blocked or unexercised step prevents a phase-A
pass and the overall plan remains incomplete.

Offline checks run through `python -m unittest scripts.tests.test_pi_owner_phase_a scripts.tests.test_pi_owner_phase_a_proxy`
or `node --test docs/runbooks/inference-canary-v0113/owner-phase-a.test.cjs`.
They use injected fetch/time and never contact Relay, a provider or the host.
