---
name: qwen-subagent
description: >-
  Hand a self-contained, well-specified, low-risk task to the estate's local Qwen model (qwen3.8-27b on the LLM
  router) through the Pi coding agent, with an availability check and hard deadlines. Use ONLY when the user explicitly asks to
  give a task to Qwen or "the local model" and the task is mechanical and fully described: write named files,
  apply a known edit, produce a doc from given facts. Do NOT use for debugging, investigation, design, or any task
  that needs broad repository context or judgment; do those yourself or with a Claude sub-agent.
---

# Qwen sub-agent (Pi on the router)

Qwen is cheap and runs outside your subscription quota, but it is slower and weaker than Claude, and the machines
behind it are powered off about 20:00-06:00Z. On 2026-12-05 a session spent 2.5 h on Qwen tasks that Haiku then did in
5 minutes. So: probe first, brief precisely, enforce deadlines, hand over to Haiku early, verify everything.

## Rules

1. **Probe first.** `run-qwen-agent.sh` sends a 1-token chat request to `qwen3.8-27b`. On HTTP 503,
   `CAPACITY_UNAVAILABLE`, a timeout, a connection error or a 429 that persists after one retry it exits 10 with `outcome=unavailable`. Then do NOT use
   Qwen: give the task to Haiku (or another Claude sub-agent). Do not retry in a loop, and do not wait for the night to end.
2. **Self-contained brief.** Qwen sees only the brief and the worktree. State the goal, the context it needs, the
   exact files to WRITE FIRST (paths), what "done" means, and the commands that check it. Keep the task small;
   prefer two small agents to one large one. No secrets in the brief.
3. **At most 2 concurrent Qwen agents** per orchestrating session.
4. **Deadlines (enforced by the script):** 45 min total; 15 min with no file created or modified in the worktree and no growth of Pi's session; and 30 min (`QWEN_NOFILE_S`, 2x that) with no file change at all, even if the session grows.
   Either one kills the run (`outcome=deadline` / `no-progress`). Then hand the task to Haiku with the same brief,
   and record the outcome (which task, outcome, minutes) in your report to the user.
5. **Verify yourself.** Read the diff and run the checks. Qwen's own "done" is not evidence. The agent does not
   commit, so run `git add -N <new files>` before any check that uses `git ls-files` (a docs linter, for one):
   otherwise the check never sees the new files.

## Run

Use a separate worktree or directory per agent. Run with Git Bash on Windows.

```bash
bash ~/.claude/skills/qwen-subagent/run-qwen-agent.sh -C "$WORKTREE" -f brief.md -k "$QWEN_ROUTER_KEY_FILE" -o "$OUT"
echo "exit $?"; cat "$OUT/outcome.txt"; tail -50 "$OUT/transcript.log"
```

Run it with `run_in_background: true` when you have other work; it can take up to 45 minutes. Exit codes:
- 0 ok.
- 10 unavailable (probe: 5xx, `CAPACITY_UNAVAILABLE`, connection error, timeout; a 429 is retried once after `Retry-After`, at most 30 s, then 10): use Haiku.
- 15 busy (no free slot within `QWEN_SLOT_WAIT_S`): use Haiku, or retry later.
- 11 no-progress; 12 deadline.
- 13 harness failed (an error, or the final answer stopped at the output limit).
- 14 misconfigured (the probe got 400/401/403/404, the key is missing or empty, the key command failed, confinement was required but is impossible, or `-r` on the codex harness inside a sandboxed Codex parent): not a capacity
  problem. Read `transcript.log`, fix it, and do not switch to Haiku silently: report it.
- 130 interrupted (the agent tree is killed); 2 usage (also: a nested agent, `QWEN_AGENT_DEPTH` already set).

Outputs in `<outdir>`: `answer.txt` (the agent's final answer), `transcript.log` (probe lines and harness stderr),
`outcome.txt`, and `session/` (Pi's session). Read `answer.txt` first.

**Read-only mode** (`-r`, or `QWEN_READONLY=1`): for review and analysis briefs. Pi runs with `--tools read,grep,find,ls`,
so the agent cannot write at all, and the no-progress deadline is off (only the session grows). Codex runs with `-s read-only`.

Environment (all optional): `QWEN_MODEL` (qwen3.8-27b), `QWEN_ROUTER_URL`, `QWEN_KEY_CMD` (a command that prints the key,
instead of `-k`), `QWEN_HARNESS` (pi or codex), `QWEN_NOPROGRESS_S` (0 = off), `QWEN_NOFILE_S` (no worktree change; 0 = off), `QWEN_TOTAL_DEADLINE_S`,
`QWEN_CONFINE` (auto, bwrap, required or none), `QWEN_SLOTS` (at most N at once; 0 = unlimited) with `QWEN_SLOT_WAIT_S` (wait for one), `QWEN_OUTCOME_TO` (stdout or stderr).
The agent runs with `QWEN_AGENT_DEPTH=1`: it cannot start another qwen agent.

What the script does for you, if you must run Pi by hand: put `pi-settings.json` and the rendered
`pi-models.json.template` (as `models.json`, with `__MODEL_ID__` and `__BASE_URL__` filled in, and `__MODEL_ID__` in `pi-settings.json` too; the key is `"!cat '<key file>'"`, never inline) in a private directory, then

```bash
pi -p --offline --no-approve --no-extensions --no-skills --no-prompt-templates --no-mcp   --agent-dir <that dir> --session-dir <outdir>/session --provider router --model qwen3.8-27b < brief.md > answer.txt
```

Pi must be `@earendil-works/pi-coding-agent` 1.8.0. The deprecated `@mariozechner/pi-coding-agent` caps output at
32000 tokens whatever `maxTokens` says, below what Qwen's thinking can use in one turn. Never print or paste the router key.
