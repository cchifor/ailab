# qwen-subagent: delegate small tasks to the local Qwen without the 12-05 failure

A Claude Code skill plus a wrapper that runs the Pi coding agent (`@earendil-works/pi-coding-agent` 1.8.0, pinned) on
`qwen3.8-27b` through the LLM router (`https://router.chifor.me/v1`, OpenAI-compatible). Plan:
`plans/2026-12-07-qwen-cloud-only-plan.md`, item B2.

The recipe ran opencode until 2026-12-08. A short A/B on the 12-05 `polling2` brief changed it to Pi: 130 s against
324 s, with the same guard result, a third fewer prompt tokens (4 tools, about 0.9k tokens of schema, against 9 and
about 5.0k), and no side requests.

On 2026-12-05 a Claude Code session delegated tasks to Qwen via opencode and failed for 2.5 h: a slow on-prem model,
wrong opencode limits (output 8192 below the model's thinking; context 32000, so constant compaction), and nothing
telling it to give up. Haiku then did the work in 5 minutes. This recipe fixes each of the three.

| File | Purpose |
|---|---|
| `SKILL.md` | the skill: when to use Qwen, the probe, briefs, concurrency, deadlines |
| `pi-models.json.template` | Pi's `models.json`: the router provider and the model's limits; `__ROUTER_KEY_CMD__` becomes `!cat '<your key file>'` |
| `pi-settings.json` | Pi's `settings.json`: compaction for the model, no project trust |
| `run-qwen-agent.sh` | probe, render the config, run `pi -p`, enforce deadlines, write outcome |
| `install.sh` / `install.ps1` | copy the four files above into `~/.claude/skills/qwen-subagent/` |
| `test-qwen-subagent.sh` | tests with a fake pi (`bash scripts/qwen-subagent/test-qwen-subagent.sh`; needs `jq` and `node`) |

## Install

```bash
bash scripts/qwen-subagent/install.sh          # Git Bash / Linux / macOS
powershell -File scripts\qwen-subagent\install.ps1
```

Idempotent: it reports `installed` or `unchanged` per file, and removes the old `opencode.json.template`. Pi itself:
`npm i -g @earendil-works/pi-coding-agent@1.8.0` (Node 22.19 or later). Not `@mariozechner/pi-coding-agent`: that
package is deprecated and caps output at 32000 tokens. Then put your router key in a file outside any repo and
`export QWEN_ROUTER_KEY_FILE=<path>`. The key is never in this repo or on a command line: `models.json` only holds the
command `!cat '<path>'`, which Pi runs to read it.

## Usage

```bash
bash ~/.claude/skills/qwen-subagent/run-qwen-agent.sh -C <worktree> -f brief.md -k "$QWEN_ROUTER_KEY_FILE" -o <outdir>
```

Writes `<outdir>/transcript.log` and `<outdir>/outcome.txt` (one line: `outcome=ok|unavailable|no-progress|deadline|failed`).
Exit codes: 0 ok, 10 unavailable (503/429/CAPACITY_UNAVAILABLE/connection error), 11 no-progress, 12 deadline, 13 failed,
14 misconfigured (probe got 400/401/403/404; the response body is appended to `transcript.log`, never the key), 130 interrupted, 2 usage.
On a deadline or a signal (INT, TERM, HUP) the whole agent process tree is killed. As a backstop that survives SIGKILL of
the wrapper, Pi also runs under `timeout` (total deadline + 5 s) where `timeout` exists (not stock macOS). `-k` and `-o` may be relative; a `-o` inside the
worktree is ignored by the progress check. Tunables (env):
`QWEN_TOTAL_DEADLINE_S` (2700), `QWEN_NOPROGRESS_S` (900), `QWEN_POLL_S` (10), `QWEN_OUTPUT_TOKEN_MAX` (49152).

## The numbers

JSON has no comments, so they are explained here.

- `contextWindow = 262144`: the model's window.
- `maxTokens = 49152`: the estate's output reserve convention (LiteLLM `max_input_tokens` 212992 = 262144 - 49152), and
  above the worst observed single turn (43,965 tokens of thinking plus answer). Pi 1.8.0 sends it as `max_tokens`
  (`compat.maxTokensField`). Near a full window, it clamps the value to what still fits in the context.
- `compaction.reserveTokens = 77824` for `router/qwen3.8-27b`: compaction fires above 262144 - 77824 = 184,320 tokens,
  before Pi's clamp starts shrinking `max_tokens` (from about 185k of context). With Pi's default reserve (16384) it
  would wait until 245,760, and replies would shrink first, the truncated-thinking failure of 12-05.
  `keepRecentTokens = 20000` is Pi's default, stated.
- `compat`: the router's qwen route takes no `developer` role, `reasoning_effort` or `store`; `reasoning: false`
  keeps Pi from sending thinking parameters.
- Deadlines 45 min total / 15 min without any file change: a task that is going to work writes files early; Haiku
  finished the 12-05 tasks in 5 minutes, so waiting longer is the expensive choice.
- At most 2 concurrent agents per orchestrating session; the router's placement and queue bound the rest.

**Wire-verified on 2026-12-08** through a logging proxy:
- Pi 1.8.0 with this template sends `max_tokens` 49152.
- The deprecated 0.73.1 sends 32000.
- Print mode with `--offline` makes no network call besides the router.

**Live on Windows (Git Bash) on 12-08:** `outcome=ok` and the file was written. The key was not in the transcript,
the session or the worktree.

**Not yet measured:** the compaction point at 184,320 comes from Pi's own code, evaluated offline (no long test).

## The night-time rule

The three cloud vLLM hosts are powered off about 20:00-06:00Z. Requests then fail fast with 503/429
`CAPACITY_UNAVAILABLE`. The probe detects this at any hour (it replaces a clock rule): when it fails, use Haiku.
