# qwen-subagent: delegate small tasks to the local Qwen without the 12-05 failure

A Claude Code skill plus a wrapper that runs [opencode](https://opencode.ai) on `qwen3.8-27b` through the LLM router
(`https://router.chifor.me/v1`, OpenAI-compatible). Plan: `plans/2026-12-07-qwen-cloud-only-plan.md`, item B2.

On 2026-12-05 a Claude Code session delegated tasks to Qwen via opencode and failed for 2.5 h: a slow on-prem model,
wrong opencode limits (output 8192 below the model's thinking; context 32000, so constant compaction), and nothing
telling it to give up. Haiku then did the work in 5 minutes. This recipe fixes each of the three.

| File | Purpose |
|---|---|
| `SKILL.md` | the skill: when to use Qwen, the probe, briefs, concurrency, deadlines |
| `opencode.json.template` | opencode config; `__ROUTER_KEY_FILE__` becomes the path of your key file |
| `run-qwen-agent.sh` | probe, render config, run opencode, enforce deadlines, write outcome |
| `install.sh` / `install.ps1` | copy the three files above into `~/.claude/skills/qwen-subagent/` |
| `test-qwen-subagent.sh` | tests with a fake opencode (`bash scripts/qwen-subagent/test-qwen-subagent.sh`; needs `jq`) |

## Install

```bash
bash scripts/qwen-subagent/install.sh          # Git Bash / Linux / macOS
powershell -File scripts\qwen-subagent\install.ps1
```

Idempotent: it reports `installed` or `unchanged` per file. Then put your router key in a file outside any repo and
`export QWEN_ROUTER_KEY_FILE=<path>`. The key is never in this repo: the config only holds `{file:<path>}`.

## Usage

```bash
bash ~/.claude/skills/qwen-subagent/run-qwen-agent.sh -C <worktree> -f brief.md -k "$QWEN_ROUTER_KEY_FILE" -o <outdir>
```

Writes `<outdir>/transcript.log` and `<outdir>/outcome.txt` (one line: `outcome=ok|unavailable|no-progress|deadline|failed`).
Exit codes: 0 ok, 10 unavailable (503/429/CAPACITY_UNAVAILABLE/connection error), 11 no-progress, 12 deadline, 13 failed,
14 misconfigured (probe got 400/401/403/404; the response body is appended to `transcript.log`, never the key), 130 interrupted, 2 usage.
On a deadline or a signal (INT, TERM, HUP) the whole agent process tree is killed. As a backstop that survives SIGKILL of
the wrapper, opencode also runs under `timeout` (total deadline + 5 s) where `timeout` exists (not stock macOS). `-k` and `-o` may be relative; a `-o` inside the
worktree is ignored by the progress check. Tunables (env):
`QWEN_TOTAL_DEADLINE_S` (2700), `QWEN_NOPROGRESS_S` (900), `QWEN_POLL_S` (10), `QWEN_OUTPUT_TOKEN_MAX` (49152).

## The numbers

JSON has no comments, so they are explained here.

- `limit.context = 245760` = 262144 (the model's window) - 16384 margin.
- `limit.output = 49152` = the estate's output reserve convention (LiteLLM `max_input_tokens` 212992 = 262144 - 49152), and
  above the worst observed single turn (43,965 tokens of thinking plus answer).
- opencode compacts when the last turn's input+output exceeds `context - output`, i.e. near 196,608 tokens; a request
  then stays under 262,144 unless one turn adds more than about 16k.
- `OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX=49152`: opencode 1.18.30 caps output at `OUTPUT_TOKEN_MAX = 32000` unless this
  is set, which would truncate long thinking.
- Deadlines 45 min total / 15 min without any file change: a task that is going to work writes files early; Haiku
  finished the 12-05 tasks in 5 minutes, so waiting longer is the expensive choice.
- At most 2 concurrent agents per orchestrating session; the router's placement and queue bound the rest.

Wire-verified on 2026-12-07 (live): opencode with this template and the env var sends `max_tokens` 49152 and `tool_choice` "auto".
The compaction point is still derived from opencode's code.

**The rest of the limits are hypotheses until wire-verified** by a local logging proxy that records the `max_tokens` actually
sent and the compaction point, plus a boundary test with a large tool result (plan B2, acceptance: rerun the 12-05
`polling2` and `runbook2` briefs, 3 runs each).

## The night-time rule

The three cloud vLLM hosts are powered off about 20:00-06:00Z. Requests then fail fast with 503/429
`CAPACITY_UNAVAILABLE`. The probe detects this at any hour (it replaces a clock rule): when it fails, use Haiku.
