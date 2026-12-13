# pi-web live browser suite

Playwright tests against the real **pi-web** (<https://pi.chifor.me>, namespace `pi-web`) that replace the manual
"owner checks in the browser" of `docs/runbooks/pi-web.md`. Run it after a change to the Claude path, the Pi packages,
the seed, or a pi-web / Pi upgrade. It sends a handful of small prompts on subscription seats and removes everything
it created.

## How it reaches the app without bypassing anything

```
Chromium ─ http://pi.chifor.me ─▶ (host-resolver-rules: pi.chifor.me → forward) ─▶ kubectl port-forward ─▶ Service pi-web:80 ─▶ pod
```

- Production reaches pi-web through Cloudflare Access (owner-only login, cannot be automated) and `cloudflared`. The
  suite joins the path **after** that gate: `compose.yaml` runs `kubectl port-forward svc/pi-web 80:80` (the
  `forward` service, pinned `registry.k8s.io/kubectl:v1.35.0`, kubeconfig mounted read-only, `restart: unless-stopped`
  so it re-binds after a pod restart), and Chromium maps the single name `pi.chifor.me` to that service.
- pi-web's own checks stay fully on: it sees `Host: pi.chifor.me` and an `Origin` of `http://pi.chifor.me`
  (`PI_WEB_ALLOWED_HOSTS` and the same-origin check pass honestly). No header is rewritten, no check is switched off,
  nothing in the cluster is changed for the test.
- Compose pins its network to `10.251.73.0/24` (Docker's default pool overlaps the LAN).
- `kubectl` is always `--context admin@ai`. The kubeconfig is `kubernetes/infra/_out/kubeconfig` of the main checkout
  (gitignored; `run.sh` resolves it from a worktree). It is mounted read-only and never copied or printed.
- No browser storage or cookies are persisted (in-memory contexts), no trace or video; screenshots go to the ignored
  `test-results/`. Nothing signs in a subscription or opens the Models sign-in flows.

## Run

```sh
# Needs docker, and kubectl access to the ailab cluster in the kubeconfig above.
PI_WEB_RUN_LIVE_UI_TEST=1 ./run.sh                          # tests 1-8b, test 9 skipped
PI_WEB_RUN_LIVE_UI_TEST=1 PI_WEB_ALLOW_RESTART=1 ./run.sh   # also the restart test
# or directly:
PI_WEB_KUBECONFIG=/path/to/kubeconfig PI_WEB_RUN_LIVE_UI_TEST=1 docker compose run --build --rm tests
```

The suite refuses to run unless `PI_WEB_RUN_LIVE_UI_TEST=1`. `PI_WEB_ONLY` is a regex on the test title, e.g.
`PI_WEB_ONLY='\b[34] [A-Z]'`; tests 5 and 9 need the session test 3 creates, so run them together with it.
Run on Git Bash for Windows with `MSYS_NO_PATHCONV=1` (`run.sh` sets it).

It uses `docker compose run`, not `up --abort-on-container-exit`: the port-forward service ends when the pod restarts
(test 9), and `up --abort-on-container-exit` would stop the tests with it.

## Tests

Every prompt and name carries a per-run id (`pw-<RUN>`); the working directory is `~/pi-cwd/pw-<RUN>` in the pod
(on the PVC, so it survives the restart test), picked in the UI through "Custom path…".

| # | Checks |
|---|---|
| 1 | Access gate: an anonymous `GET https://pi.chifor.me/` over real public DNS, no redirect followed, answers a redirect to `*.cloudflareaccess.com`. |
| 2 | The app loads as `pi.chifor.me`; the model picker lists LLM Router (Claude) with Opus, Sonnet, Haiku, Fable, LLM Router (Codex) with GPT-6 Astra, and LLM Router (Local). |
| 3 | Long streamed turn on `llm-router-claude/sonnet` (60 numbered lines): the visible text grows over several observations before the turn ends, the reply holds line 60, no "Model backend unavailable"; the provider/model recorded in the session are the expected ones. A second turn in the same session answers from the first (multi-turn on the native Claude path). |
| 4 | Tool call on `llm-router-claude/haiku`: `echo pw-<RUN>` through the bash tool; the tool call is rendered and its output carries the marker. |
| 5 | `/compact` in the test-3 session. A short session answers "Nothing to compact", so the test first gives it history with three turns that each read a ~28 KB file (pi cuts only between messages), then asserts a compaction entry is written with no error, and that a follow-up turn still works. |
| 6 | `llm-router-codex/gpt-6-astra` answers "Reply with exactly: ok". |
| 7 | Packages: `/plan` is offered by the slash-command list; the `todo` tool adds `pw-<RUN>` and lists it (haiku). |
| 8a | Subagent, the default path (ADR 0048): haiku is asked plainly to "use a subagent" to list the directory. It must call pi-web's built-in `Agent`, and neither `subagents_enable` nor `subagent`; the results are not errors; each child named in an `Agent` result is a session of its own whose `pi-web:subagent` entry names the test session as its parent (its file lands in the run's session folder); the answer names the run's marker file. Then, with no model turn, pi-web's `get_tools` command shows `Agent` and `subagents_enable` active and `subagent`, `bg_wait` not. |
| 8b | Subagent on request: haiku is asked for pi-subagents' `scout` agent. The first prompt must call `subagents_enable` and not `subagent` (on our models the loader's tool appears only from the next prompt, as its own reply says), after which `get_tools` lists `subagent`; a second prompt must call `subagent` with agent `scout`, the results are not errors, and the answer names the marker file. Its mission record must exist under `~/.pi/agent/missions/projects/<sha256(cwd)>`, with a global-index pointer named `<sha256(cwd + NUL + mission id)>.json`: the names the cleanup removes, so a change in pi-subagents' store layout fails here instead of leaving records behind. pi-subagents' `subagent-artifacts` and `<timestamp>_<session id>` directories sit next to the session file. |
| 9 | Restart and resume (`PI_WEB_ALLOW_RESTART=1`): if any other session file under `~/.pi/agent/sessions` was modified in the last 15 minutes the test **skips** and says why. Otherwise it restarts as the runbook's "Restart" says (scale to 0, wait for delete, scale to 1; never `delete pod` or `rollout restart`), waits for Ready, reopens the test-3 session from the sidebar and asks "What was line 7 again?"; the answer must come from the history. |

Replies, tool calls and tool results are asserted from the session's JSONL file, read in the pod with `kubectl exec`
(the app's session API leaves out user and tool entries), as well as on screen, so a model that merely echoes the
prompt cannot satisfy them. Only `/api/agent/<id>` is used from the page: for the "is it streaming" flag, and in tests 8a
and 8b for pi-web's read-only `get_tools` command.

## What it cannot cover

- **The Cloudflare Access login itself** (the owner's one-time-code / SSO sign-in). Test 1 only proves the gate is
  there and redirects an anonymous request; keep the sign-in as a manual check.
- **Signing in a non-seat subscription** (Models → sign in). It needs the owner's own account and must never be an
  llm-router seat (`docs/runbooks/pi-web.md`), so it stays manual.

## Cost

A few small turns on subscription seats through the router: 3 Sonnet turns for tests 3 and 5 plus 3 more that each read a ~28 KB file (about 13k
tokens each; the prefix is cached), one `/compact` summary call, a handful of Haiku calls (bash, todo, the `Agent` turn
and its child, the two pi-subagents turns and the scout child), 1 Codex turn, and one Sonnet turn after the restart. No
pay-per-use route is selected.

## Cleanup

A `globalTeardown` (`teardown.mjs`, once, in the main process, also after failures) deletes every session of the run through the UI (`DELETE /api/sessions/<id>`, the
row's "Delete…"), removes the then empty folder `~/.pi/agent/sessions/--home-node-pi-cwd-pw-<RUN>--` (`rmdir --`),
and removes `~/pi-cwd/pw-<RUN>` with the marker files the run wrote. It touches only paths carrying this run's id and
fails the run (non-zero exit) if anything is left or cannot be verified. It is not an `afterAll`: Playwright re-runs `afterAll` in the worker that dies after a failed test, which would delete the test-3 session before tests 5 and 9. pi-web has no "remove project" action: the app keeps the cwd in `projectOrder` of
`~/.pi/agent/pi-web-session-state.json`, and the project disappears from the sidebar once it has no sessions. If a run
is killed, re-run with the id printed at its top and any one cheap test, e.g.
`PI_WEB_RUN_ID=<RUN> PI_WEB_ONLY='\b2 [A-Z]' PI_WEB_RUN_LIVE_UI_TEST=1 ./run.sh`: its teardown deletes that run's sessions
through the UI and removes the folders. The child session files written by `Agent` are deleted like any session of the run; files pi-subagents wrote for its children (`subagent-artifacts`, the
`<timestamp>_<session id>` directory) are removed with the run folder; the children's result archive under the
pod's `/tmp/pi-subagents-uid-1000` is ephemeral and left to the pod. pi-subagents' automatic mission record for the
run's cwd (`~/.pi/agent/missions/projects/<sha256(cwd)>` and its pointers in `missions/index/`, both named from the
cwd) is removed too, without reading any other record, and the project folder is verified gone like the cwd;
`check-guards.mjs` proves that script against a temporary tree.

## Self-test of the failure handling

`PI_WEB_INJECT_FAIL=<n>` makes test `<n>` fail at its start; `<n>` is the number that starts the test's title (`1` to
`7`, `8a`, `8b`, `9`). With `PI_WEB_ONLY='\b[345] '` and `PI_WEB_INJECT_FAIL=4`, test 4
fails, tests 3 and 5 still pass (the test-3 session survives a failure), and the teardown then cleans and verifies the
run. `PI_WEB_INJECT_FAIL=teardown` makes the teardown report a failure, to check that the run's exit code is non-zero.
`node check-guards.mjs` (`npm run check`) proves the fail-closed helpers offline with fake runners.
