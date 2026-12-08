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
| `pi-models.json.template` | Pi's `models.json`: the router provider and the model's limits; `__MODEL_ID__` and `__BASE_URL__` come from `QWEN_MODEL` and `QWEN_ROUTER_URL`; `__ROUTER_KEY_CMD__` becomes `!cat '<your key file>'` (or `!$QWEN_KEY_CMD`) |
| `pi-settings.json` | Pi's `settings.json`: compaction for the model (override key `router/__MODEL_ID__`), no project trust |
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

Writes, in `<outdir>`: `answer.txt` (Pi's stdout, or codex's last message), `transcript.log` (probe lines and the harness's
stderr), `outcome.txt` and `session/` (Pi's session dir). One line is printed on stdout (stderr with `QWEN_OUTCOME_TO=stderr`):
`outcome=ok|unavailable|busy|no-progress|deadline|failed|misconfigured exit=N model=... worktree=... transcript=... answer=... session=... confine=bwrap|parent|codex|none`. `confine` is what confined the agent: `bwrap`, the sandboxed Codex `parent`, the `codex` harness's own sandbox, or `none` (also for runs that never started); it is also logged in `transcript.log`.

Exit codes:
- 0 ok.
- 10 unavailable, from the probe: 5xx, `CAPACITY_UNAVAILABLE`, connection error, timeout (`QWEN_PROBE_TIMEOUT_S`), or a 429 that
  persists after one retry (the retry honours `Retry-After`, capped at 30 s).
- 11 no-progress; 12 deadline; 13 harness failed (Pi or codex exited non-zero, including a final answer cut at the output limit).
- 15 busy: no free `QWEN_SLOTS` slot within `QWEN_SLOT_WAIT_S`.
- 14 misconfigured: the probe got 400/401/403/404, the key file is missing or empty, `QWEN_KEY_CMD` failed or printed nothing,
  or the key self-check failed; confinement was required but is impossible; `-r` on the codex harness inside a sandboxed Codex parent. The response body goes to `transcript.log`, never the key.
- 130 interrupted; 2 usage, including a nested agent (`QWEN_AGENT_DEPTH` already set; the agent itself runs with it set to 1).

Progress is a file created or modified in the worktree, or growth of `<outdir>/session` (Pi) or of `transcript.log` (codex). In write mode a hard ceiling applies on top: `QWEN_NOFILE_S` (default 2 x `QWEN_NOPROGRESS_S`, 1800 s; 0 = off; never in read-only mode) ends the run as `no-progress` (exit 11) when no worktree file has changed for that long, even while the session keeps growing (a model looping on tool calls). The watcher skips `.git`,
`node_modules`, `target`, `dist`, `build`, `.venv`, `__pycache__` and the output and config dirs, so a `-o` inside the worktree is
ignored too. On a deadline or a signal (INT, TERM, HUP) the whole agent process tree is killed. As a backstop that survives
SIGKILL of the wrapper, the harness also runs under `timeout` (total deadline + 5 s) where `timeout` exists (not stock macOS).
`-k` and `-o` may be relative. A *sandboxed Codex parent* is detected from the kernel, and every condition must hold: `CODEX_TOOL_CALL_ID` set (scope only); a non-initial user namespace (`/proc/self/uid_map` is not the identity map); `/` and `$HOME` read-only *per mount* (`findmnt -T <path> -no VFS-OPTIONS`; not `OPTIONS`, which merges superblock options); the worktree writable per mount; `NoNewPrivs: 1` and an empty `CapEff`; and a test write into `$HOME` that does not succeed (a write that succeeds vetoes; a failure alone proves nothing). A missing tool, a parse error or a non-Linux host counts as not sandboxed, so the run falls to bwrap or exit 14. There is no override: the agent cannot assert its own confinement. `confine=parent` means the parent Codex sandbox's own boundary (on the dev-workers: read-only `/` and `$HOME`, the workspace writable, network on), not the recipe's narrower bwrap boundary; the orchestrating Codex agent already runs inside that same boundary, so the recipe adds none and removes none. It applies only when bwrap cannot start. Only then does the codex harness use `--dangerously-bypass-approvals-and-sandbox`, and `-r` on the codex harness is refused there (exit 14: use the pi harness, whose tool allowlist works anywhere). On the codex harness, growth of `transcript.log` counts as progress.

Verified 2026-12-08 with the real Pi 1.8.0 against a stub: a reply cut at the output limit makes `pi -p` exit 1 ('Response was truncated...', stopReason length), which the recipe reports as 13.

The probe's header file (it holds the key) is removed on every exit path.

**Options.** `-r` or `QWEN_READONLY=1`: read-only. Pi runs with `--tools read,grep,find,ls`, codex with `-s read-only`, and
the no-progress deadline is off. `-k` is optional when `QWEN_KEY_CMD` is set.

| Env | Default | Meaning |
|---|---|---|
| `QWEN_HARNESS` | `pi` | `pi` or `codex` (`codex exec -p $QWEN_CODEX_PROFILE`, private `CODEX_HOME` seeded from `~/.codex`) |
| `QWEN_MODEL` | `qwen3.8-27b` | model id for the probe, `--model`, `models.json` and the `modelOverrides` key |
| `QWEN_CODEX_PROFILE` | `$QWEN_MODEL` | codex profile (`~/.codex/<profile>.config.toml`) |
| `QWEN_ROUTER_URL` | `https://router.chifor.me/v1` | the probe's URL and `models.json` `baseUrl` |
| `QWEN_KEY_CMD` | unset | prints the key on stdout; Pi gets `!<cmd>`; wins over `-k` / `QWEN_ROUTER_KEY_FILE` |
| `QWEN_TOTAL_DEADLINE_S` / `QWEN_NOPROGRESS_S` / `QWEN_POLL_S` | 2700 / 900 / 10 | deadlines and watcher interval; `QWEN_NOPROGRESS_S=0` = off |
| `QWEN_NOFILE_S` | 2 x `QWEN_NOPROGRESS_S` | write mode: no worktree change for this long = no-progress (11), whatever the session does; 0 = off |
| `QWEN_PROBE_TIMEOUT_S` | 100 | above the router queue's 80 s |
| `QWEN_OUTPUT_TOKEN_MAX` | 49152 | Pi `maxTokens`; the compaction reserve follows |
| `QWEN_SKIP_PROBE` | 0 | skip the probe |
| `QWEN_CONFINE` | `auto` | Pi only. bwrap (read-only root; writable worktree, outdir, config dir, `$TMPDIR`, and the git dir and common dir of a `git worktree` checkout, minus their `hooks`, `config`, `config.worktree` and `info`, which stay read-only (git runs them unconfined later); network shared) is tried first in every mode but `none`. If it cannot start: `bwrap` and `required` exit 14, except that `required` runs inside a *sandboxed Codex parent* (that sandbox applies, noted in `transcript.log`); `auto` does the same, or runs unconfined with a note |
| `QWEN_OUTCOME_TO` | `stdout` | where the outcome line is printed; `outcome.txt` is always written |
| `QWEN_SLOTS` / `QWEN_SLOT_WAIT_S` / `QWEN_SLOT_DIR` | 0 / 0 / `~/.local/state/qwen-agent/slots` | at most N concurrent runs (flock); wait up to `QWEN_SLOT_WAIT_S` s for one; none then is `busy`, exit 15. A wait is announced once (stderr and `transcript.log`: `qwen-agent: waiting up to N s for a free slot (u/N in use)`). The total deadline starts after the slot is acquired. Without `flock`: warned, unlimited |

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
