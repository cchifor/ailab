# Dev-workers: every qwen sub-agent runs through one recipe, on Pi

Date: 2026-12-08. Status: PLAN v2, revised after independent reviews by Codex and Fable. Nothing is built yet.

Owner request: "provide a plan for moving dev-workers to the Pi recipe so anytime when running qwen subagents from
other harnesses the Pi recipe is used."

## Goal

On every dev-worker, any harness that delegates a task to qwen goes through ONE recipe, the workstation's
`scripts/qwen-subagent/` (#2212), with Pi 1.8.0 as the agent harness. That covers Claude Code, Codex, and anything
that runs a shell command. The recipe:
- probes availability;
- enforces a total deadline and a no-progress deadline, and kills the whole process tree when one fires;
- confines the agent's writes;
- returns clear exit codes, so the caller hands over to a Claude model when qwen fails.

There is one implementation in the repo, shared by the workstation and the dev-workers. This closes the gap left by
this session's fixes: on a dev-worker, nothing ends a qwen task that wanders, so a caller can wait over an hour for
nothing.

## Non-goals

- **`codex -p qwen-27b`** (Codex itself on qwen, the B3 profile) is unchanged.
- **No router or key changes.** The dev-worker keys allow the `qwen-27b` alias, whose target is the cloud
  `qwen3.8-27b` pool.

## Current state (verified 2026-12-08)

- **Entry point.** `/usr/local/bin/local-agent qwen-27b [-C dir] "<task>"` (`ansible/roles/dev_worker/files/local-agent`)
  runs `codex exec -p qwen-27b` with a private `CODEX_HOME`. It prints the answer on stdout and the transcript path on
  stderr.
  - Its sandbox is `-s workspace-write`. Inside a Codex tool call it bypasses its own sandbox and relies on the
    parent's (`:48-52`).
  - It has no probe and no deadlines.
- **Callers.**
  - The Claude `local-model-agent` skill, plus managed blocks in `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md`
    (`tasks/codex.yml` around 285-480).
  - Relay and herdr callers live outside this repo and are not checked.
  - Claude Code on the workers runs with `bypassPermissions`.
- **Runtime.**
  - System Node 20 (`defaults/main.yml:68`). Pi 1.8.0 needs Node >= 22.19.
  - A precedent exists: `/opt/relay-pi/releases/<sha>/`, which has its own Node 22.23.2 and `bin/pi` (Pi 1.1.0,
    `relay_holder` role).
  - `bwrap` is installed. `setsid` and `timeout` (coreutils 9.4) are present.
- **Key.** `~/.config/llm-router/codex.key` is a last-good cache, written by `/usr/local/bin/codex-router-key` from
  OpenBao (mode 600).
- **Route.** The keys allow `qwen-27b` (target `qwen3.8-27b`: 3 cloud backends, `forwardReasoning`, queue 80 s/4) and
  not `qwen3.8-27b`.
- **Network.** Codex's sandbox has `network_access = true`.
- **Temp.** `TMPDIR=/workspace/c4/.tmp`, swept after 8 h.
- **Baseline, 7 days.** dev-worker-1: 797 qwen calls, 794 complete. dev-worker-4: 267 calls, 262 complete. Failures:
  3 from the pre-#2206 tool cap, 4 open `include` rejections.

## Design

1. **One recipe with a harness switch.**
   - `run-qwen-agent.sh` gains `QWEN_HARNESS=pi|codex`.
   - Both harnesses share everything around the agent: the probe, the deadlines and watcher, process-tree kill, exit
     codes, the output contract, run dirs and confinement.
   - `codex` is today's `codex exec -p <model>` with a private `CODEX_HOME` (ported from `local-agent`).
   - The switch is also the A/B variable and the rollback. Rollback never removes the deadlines.
2. **One entry point: keep `local-agent`.** It becomes a thin shim:
   `local-agent qwen-27b [-C dir] "<task>"` → `run-qwen-agent.sh`.
   - Inputs: `QWEN_MODEL=qwen-27b`, `QWEN_HARNESS={{ dev_worker_qwen_agent_harness }}`, the key source (item 6), and a
     persistent run dir (item 8).
   - Contract kept: only the answer on stdout; the outcome line and the transcript/session path on stderr.
   - Existence check: the key source, not the Codex profile.
   - Recursion guard: `QWEN_AGENT_DEPTH`. A nested `local-agent` refuses with exit 2.
   - Every existing caller (skill, managed blocks, Relay, herdr, scripts) gets the recipe with no change on its side.
3. **Model parameterised end to end.** Today the template hardcodes the model id and `baseUrl`, and the settings
   hardcode `modelOverrides["router/qwen3.8-27b"]`. Under `qwen-27b`, the compaction reserve would silently fall back
   to 16384. Changes:
   - `__MODEL_ID__` and `__BASE_URL__` in the template;
   - a settings key that follows the model;
   - the probe and `--model` from the same variable;
   - tests in which the fake `pi` fails if `--model` is absent from the rendered `models.json`, or if the
     `modelOverrides` key does not match.
4. **Confinement for Pi.** Pi has no sandbox, and the recipe runs it with `--no-approve` and bash/write tools. Outside
   a sandboxed parent, the shim runs Pi under `bwrap`:
   - read-only root;
   - writable `-C` dir, run dir and `$TMPDIR`;
   - shared network;
   - `--die-with-parent`.
   - Inside a Codex tool call (parent sandbox, read-only `~/.codex`) it skips `bwrap`, because nesting fails, and
     relies on the parent's sandbox. That is the same rule as `local-agent` today.
   - **Key visibility is unchanged from today.** The agent's tools can read the worker's router key, exactly as a
     `codex exec` agent can now: the workspace-write sandbox is read-anywhere. The key is scoped to that worker's
     routes. This is recorded, not changed.
5. **Output and exit contract.**
   - Pi's `-p` stdout goes to `$run/answer.txt`.
   - The commands qwen ran are in `$run/session/*.jsonl`, and the shim's stderr names that path.
   - The outcome line goes to stderr in shim mode.
   - Codes:
     - 0: ok;
     - 10: unavailable, meaning machines off, 503, `CAPACITY_UNAVAILABLE`, or a connection error;
     - 11: no-progress;
     - 12: deadline;
     - 13: harness failure. Pi `-p` exits non-zero on an error or a final answer cut at the output limit. A stub test
       verifies the length case in phase 1;
     - 14: misconfigured, including a missing or empty key;
     - 15: busy. No free slot within the slot wait (default 2 min on the dev-workers; the total deadline starts
       once a slot is taken).
     - 130: interrupted;
     - 2: usage.
   - The instructions give an action for every code. 10/11/12/13/15: hand to a Claude model and report (15 may
     also retry later). 14: stop and report; never switch silently.
6. **Key source.** The key command is `/usr/local/bin/codex-router-key`, a fresh read from OpenBao, which falls back to
   the cached `codex.key`. So a rotated key is picked up without waiting for a Codex run. The recipe's self-check
   runs that command.
7. **Queue-aware probe.**
   - Probe timeout 100 s, longer than the router queue's `maxWaitMs` of 80 s.
   - One retry on 429, honouring `Retry-After`.
   - Only 503, `CAPACITY_UNAVAILABLE` or a connection error means "unavailable". A busy-but-up pool is not handed to
     Claude by mistake.
8. **Run dirs and retention.**
   - Location: `/workspace/<user>/.local/state/qwen-agent/runs/`, outside the 8 h `$TMPDIR` sweep.
   - Kept 3 days; pruned by the next run.
   - The probe's header file is removed on every exit path.
9. **No-progress that works for real tasks.**
   - Progress means a file changed in the worktree, OR the Pi session file grew. Session growth covers read-only
     tasks.
   - The watcher prunes `.git`, `node_modules`, `target`, `dist`, `build`, `.venv` and `__pycache__`, so build output
     does not mask a stall.
   - `QWEN_NOPROGRESS_S=0` disables it, for briefs that are expected to think long.
   - **Read-only mode.** `QWEN_READONLY=1` (shim flag `-r`) runs Pi with `--tools read,grep,find,ls`: an allowlist,
     confirmed in Pi 1.8.0's `--help`. The no-progress deadline is off, since only the session grows. Use it for
     review and analysis briefs. The agent cannot write at all.
   - Note: Pi's `--no-approve` only ignores project-local files. It is not an approval gate and gives no confinement,
     hence item 4.
10. **Concurrency.** A per-worker slot limit in the shim: `flock` over 2 slots.
    - A third run waits up to `QWEN_SLOT_WAIT_S` (dev-worker default **120 s**) and prints
      `qwen-agent: waiting up to N s for a free slot` to stderr and to the transcript, so the caller is not silent.
    - If no slot frees, it exits **15** (busy): retry later, or hand off. It is not 10, which stays "router
      unavailable".
    - The total deadline starts once the slot is taken. Worst case: 2 min wait + 100 s probe + 60 min.
11. **Runtime install, mirroring `relay_holder`.**
    - Layout: `/opt/qwen-pi/releases/<pi-version>-node<ver>/` with a checksum-verified Node 22 tarball and
      `npm --prefix ... --ignore-scripts @earendil-works/pi-coding-agent@1.8.0`. Pi's package has no install script.
    - A version stamp guards it, so a converge with the release present needs no network.
    - A `current` symlink; old releases removed after a switch.
    - System Node and Claude/Codex are untouched.
12. **Instructions from one source.** The recipe's SKILL.md is the source for the workstation `qwen-subagent` skill,
    and also for the dev-worker `local-model-agent` skill and the managed blocks. The dev-worker name is kept so
    existing triggers still match. Corrections:
    - text only (`input: ["text"]`, no images);
    - the confinement statement;
    - "the script probes", not "probe first";
    - the at-most-2 limit.
13. **Workstation parity.** `install.sh` also writes a managed block into the workstation `~/.codex/AGENTS.md`, if
    present, pointing Codex at the recipe.
14. **Docs.** Fix the runbook: `qwen-27b` is served by cloud1, cloud2 and cloud3. Wire `test-qwen-subagent.sh` and a
    `shellcheck` of the shim into the `script-tests` CI job (new; not there today).

## Phases (short tests only, owner rule)

| # | Phase | Change | Verification |
|---|---|---|---|
| 1 | Recipe | items 1, 3, 5-10 in `scripts/qwen-subagent/`, tests, CI wiring | suite on Linux (compose) and Git Bash; shellcheck; stub tests: length exit, model/override match, no-progress on session growth, slot limit, recursion guard |
| 2 | Role, default `codex` | `dev_worker`: `/opt/qwen-pi` install, the shim, managed blocks and skill from one source, var `dev_worker_qwen_agent_harness` (default **`codex`**) | ansible-lint, syntax check, `--check --diff` |
| 3 | Fleet on `codex` harness | normal converge | **Closes the hour-long hang immediately** (deadlines, probe, exit codes), with the same harness as today. Router journal unchanged in shape. |
| 4 | Canary Pi on dw1 | `host_vars/dev-worker-1.yml: dev_worker_qwen_agent_harness: pi` | the canary checks below |
| 5 | On-device A/B gate | dw1, the shim itself, `pi` vs `codex` | the gate below |
| 6 | Flip default | second PR: default `pi` | converge, journal, spot checks on dw2-4 |
| 7 | Record | plan record, runbook § Local models, memory | — |

**Canary checks on dw1, Pi:**
- **Happy path:** happy-path write task, a read-only task, and `-C` different from the caller's cwd.
- **Output contract:** stdout is exactly the answer; stderr names the outcome and session path.
- **Every caller:** from a shell, from a Codex tool call (parent sandbox), and from the Claude skill.
- **Confinement:** a brief that writes outside `-C` is refused. Under `bwrap`, the parent-sandbox case follows today's
  rule.
- **Deadlines:** a forced total deadline (12) and a forced no-progress (11), with the tree gone afterwards (no `pi` or
  `node` left).
- **Two concurrent runs, plus a third that waits, prints the waiting line, and gets 15 "busy".**
- **Configuration:**
  - a wrong key gives 14;
  - the compaction reserve is 77824 under the `qwen-27b` id;
  - `max_tokens` is 49152 on the wire, checked with a logging proxy on a 1-token prompt.
- **Regressions:** `codex -p qwen-27b` still works; the Node on PATH is unchanged for Claude and Codex.
- **Lifecycle:**
  - a rollback flip to `codex` and back;
  - a second converge reports no changes;
  - the real User-Agent string is recorded before it is used as an acceptance signal.

**Gate (phase 5): short, on the device, with the shim and real routes.**
- **Briefs:** `polling2`, `runbook2` and one read-only review brief.
- **Runs:** 2 per brief per harness, a 10-minute cap for both harnesses, at most 2 at once. That is 12 runs, about
  30-40 minutes. The owner approves the duration before it runs.
- **Measure:** completion, strict guards, wall time, and total prompt tokens per completed brief.
- **Flip to Pi if:** Pi completes at least as many briefs as Codex, and is not worse on time or tokens for briefs both
  complete.
- **Otherwise:** stay on `codex`. The deadlines and probe from phase 3 remain either way.

## Risks

- **Converge = rollout.** Any merge touching `scripts/qwen-subagent/` reaches the fleet at the next 06:35 converge.
  Mitigation: the harness default stays `codex` until phase 6, and the wrapper changes are covered by the CI suite.
- **Node 22 beside Node 20.** A private prefix used only by `/opt/qwen-pi/current/bin/pi`.
- **Pi version churn.** Exact pin and a versioned release dir. Upgrades re-run the wire check and the canary.
- **Exit-code change for callers.** Codes go from Codex's rc to 0/10-14. The only in-repo callers are instruction text,
  updated in the same apply. External Relay and herdr callers are unverified: listed for the owner.
- **Busy pool.** A queue-aware probe; the slot limit waits at most 2 minutes with a visible notice, then exits 15. A
  busy run hands off or retries rather than hangs.
- **The `include` rejections** (dev-worker-4, open). The Pi harness uses chat completions, so it avoids them. The cause
  stays a separate follow-up.

## Effort

- Phase 1: about half a day.
- Phase 2: about half a day.
- Phase 3: a converge.
- Phases 4-5: about 2 hours, the gate included.
- Phase 6: a converge.
- Phase 7: about 1 hour.

## Acceptance

- Every qwen sub-agent call on every dev-worker goes through `run-qwen-agent.sh`: the shim, with the deadlines and
  exit codes live, from phase 3.
- From phase 6, the harness is Pi, unless the gate says otherwise.
- The canary checks pass.
- No qwen sub-agent run can exceed the total deadline, and a stalled one ends at the no-progress deadline.

## Review round 2 (PR #2227), resolved with evidence

Approved by the owner ("approved, implement the plan"). These resolutions are built into the implementation PRs
(recipe #2229 and the dev_worker role PR):
- **Deadline defaults, derived from data.**
  - 14 days of dev-worker qwen sessions (router journal, requests less than 10 minutes apart): n=32, p50 4.3 min,
    p90 25 min, longest real session 32 min. A 53-minute outlier was this session's forced-compaction test.
  - Dev-worker defaults: **60 minutes total, 15 minutes no-progress**. The workstation keeps 45/15.
- **Progress signal per harness.** For Pi: worktree writes or session growth. For Codex: worktree writes or growth of
  its transcript, the event output. A thinking or reading agent is therefore not cut.
- **Exit 13 for a truncated reply.** Verified with the real Pi 1.8.0 against a stub. A reply cut at the output limit
  makes `pi -p` exit 1 ("Response was truncated: the model reached its output token limit", stopReason `length`); a
  normal reply exits 0. The recipe maps non-zero to 13, so no extra truncation detection is needed.
- **Busy has its own code.**
  - A third concurrent agent waits up to 2 minutes for a slot (`flock -w`), with a stderr notice, then exits **15**
    (busy): retry later or hand off. The total deadline starts once a slot is taken.
  - Exit 10 stays "router unavailable" only.
- **Parent-sandbox detection fails closed.**
  - "Sandboxed parent" requires CODEX_TOOL_CALL_ID, an existing `~/.codex`, AND a failed real write probe into
    `$HOME`.
  - `required` tries bwrap first. It falls back to the parent's sandbox only under that strict rule; otherwise it exits
    14.
  - Codex read-only inside a sandboxed parent exits 14: a nested sandbox cannot enforce it. Pi read-only, a tool
    allowlist, works everywhere.
- **Git worktrees under bwrap.** The repo's git dir and common dir are bound writable when they lie outside `-C`, so
  commit, stash and branch work.
- **Probe classification:**
  - a timeout → 10;
  - 400, 401, 403 or 404 → 14;
  - 429 → one retry, with Retry-After capped at 30 s, then 10.
- **Exit-code callers checked.** Every checkout on the workstation and dev-worker-1 was searched for `local-agent`
  callers. The only callers are the role's own instruction text and runbooks, updated in the same change; no Relay or
  herdr code calls it.
- **`--ignore-scripts`.** Across Pi 1.8.0's whole dependency tree, only `protobufjs` declares an install script, and
  Pi runs fine without it.

## Record (2026-12-09): what was done and what the gate showed

### Phases

- Phase 1, recipe: #2229, merged 2026-12-08 22:40Z.
- Phase 2, role with default harness `codex`: #2233, merged 2026-12-09 about
  08:23Z.
- Phase 3, all four dev-workers converged on the `codex` harness on
  2026-12-09 08:24-08:28Z with `-t qwen-agent`, one at a time, with an
  in-flight check and a toolchain fingerprint before and after; every
  fingerprint was identical (system node v20.20.2, npm 10.8.2, PATH, claude
  and codex versions unchanged). A second converge on dev-worker-1 reported
  no changes.
- Phase 4, Pi canary on dev-worker-1 from 08:29Z (`host_vars` PR #2239, later
  closed as redundant after the flip).
- Phase 5, gate on dev-worker-1, owner-approved, 1 run per brief per harness,
  then `polling2` re-run twice more per harness at the owner's request.
- Phase 6, default harness `pi`: #2244.
- Phase 7, this record and the runbook update in `docs/runbooks/dev-workers.md`
  § "Local models" (#2240).

### Canary on dev-worker-1 (Pi)

Eleven of the twelve checks passed on the first pass; the twelfth passed after #2241 (below), and 12b passed
later the same day:

- A read-only run left the directory unchanged, and a read-only brief asked to
  create a file created nothing.
- `-C` different from the caller's cwd wrote only in the `-C` directory.
- stdout equals the run's `answer.txt`; stderr carries the outcome and
  session line.
- A write outside `-C` (to `$HOME`) failed with EROFS under `bwrap`.
- A forced total deadline gave exit 12, and a forced no-progress gave exit 11,
  with no process left afterwards.
- Two concurrent runs plus a third with a 20 s slot wait: the third printed
  the waiting line and exited 15.
- A wrong key gave exit 14 (run once only, probe HTTP 401).
- `pi-settings.json` sets `reserveTokens` 77824 for the model id; on the wire
  the Pi request carried `max_tokens` 49152 and User-Agent
  `pi/1.8.0 (linux; node/v22.23.5; x64)`. The probe's User-Agent is
  `curl/8.5.0`.
- `codex -p qwen-27b` still answered; the system node on PATH was unchanged.
- The failed check: `local-agent` called from inside a Codex tool call
  (sandboxed) exited 1.

### Regression found and fixed

- Since the phase-3 converge, `local-agent` started from inside a Codex
  `workspace-write` sandbox exited 1 on all four dev-workers: the shim created
  its run directory under `~/.local/state`, which that sandbox makes read-only
  (also `/run/user`); `/tmp` and `$TMPDIR` stay writable. The old shim used
  `$TMPDIR`, so this was new.
- Fix #2241 (merged 09:27Z): runs and slots share one per-user directory
  `/tmp/qwen-agent-<uid>/` (mode 0700), passed to the recipe as
  `QWEN_SLOT_DIR`; a caller's `XDG_STATE_HOME` or `QWEN_SLOT_DIR` is ignored,
  so the 2-slot limit cannot split; a symlinked or foreign directory exits 14;
  `/etc/tmpfiles.d/qwen-agent.conf` (`x /tmp/qwen-agent-*`) keeps it out of
  the role's 8 h `/tmp` aging.
- Live proof on dev-worker-1: a plain-shell run and a run from inside
  `codex exec -s workspace-write` held both slots (`confine=bwrap` and
  `confine=parent`); a third run got exit 15.
- Rolled out to all four workers the same day; each passed a plain-shell smoke
  and a sandboxed-Codex smoke (exit 0).

### Gate (phase 5)

- Briefs: `polling2` and `runbook2` (write tasks with strict guards) and a
  read-only review brief. Each brief's Pi and codex runs ran at the same time
  as a pair; a 10-minute cap per run; a capacity guard read the vLLM queue
  every 20 s and would pause the driver between pairs if anything queued. The
  queue stayed at 0.
- All 10 runs completed and passed their strict guards.
- Token accounting: the driver first compared Pi's total (cached input
  included) with codex's "tokens used", which excludes cached input, and
  printed "stay on codex". The router journal (`trajectories.usage`) gave a
  like-for-like count: each pair window minus Pi's calls (which match Pi's
  session usage one to one) and the probes reproduces codex's "tokens used"
  exactly for all 5 codex runs. Per brief (median where n=3):

| brief | runs per harness | Pi prompt tokens | codex prompt tokens | Pi wall | codex wall |
|---|---|---|---|---|---|
| `polling2` | 3 | 138,827 | 301,955 | 91 s | 111 s |
| `runbook2` | 1 | 210,352 | 271,098 | 161 s | 292 s |
| `review` | 1 | 17,191 | 73,830 | 20 s | 31 s |
| sum | 5 | 366,370 | 646,883 | 272 s | 434 s |

- Sum: Pi used 43% fewer prompt tokens and 37% less wall time than codex.
- Uncached input plus output, summed over the same medians: Pi 118,535,
  codex 119,101 (even).
- Pi's first `polling2` run was an outlier: 16 calls and about 3 times the
  cost of its two re-runs (6 and 8 calls).

### Decision

- By the plan's rule (Pi completes at least as many briefs and is not worse on
  time or tokens) the gate passes. The owner chose to flip the fleet to Pi on
  2026-12-09 (#2244).
- Rollback: `dev_worker_qwen_agent_harness: codex` and a `-t qwen-agent`
  converge.
- In the review of #2240 the `-r` exit-14 case (codex harness inside a Codex
  session) was made fail-closed: the recipe message, the Claude skill, the
  Codex `AGENTS.md` block and the runbook now say never to drop `-r`; the
  caller does the read-only task itself.

### Follow-ups

- `runbook2` and `review` are n=1; compare real-task router-journal numbers
  per worker after a week of Pi.
- The gate driver should take the real shared slots or check backend capacity
  before each pair, and its summariser must count tokens the same way for both
  harnesses (the router journal).
- Add a canary check that no agent session runs under a systemd unit with
  `PrivateTmp=yes` (the shared slots assume the host `/tmp`).
- Canary check 12b (calling through the Claude Code skill) passed on 2026-12-09 13:43Z on dev-worker-1: a
  headless `claude -p` session followed the `local-model-agent` skill, ran `local-agent` in the background, waited
  for it and reported exit 0 (`harness pi`, `confine=bwrap`); the local model wrote the file, no process was left.

