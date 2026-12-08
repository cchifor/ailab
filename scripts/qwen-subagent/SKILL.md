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

1. **Probe first.** `run-qwen-agent.sh` sends a 1-token chat request to `qwen3.8-27b`. On HTTP 503/429,
   `CAPACITY_UNAVAILABLE`, a timeout or a connection error it exits 10 with `outcome=unavailable`. Then do NOT use
   Qwen: give the task to Haiku (or another Claude sub-agent). Do not retry in a loop, and do not wait for the night to end.
2. **Self-contained brief.** Qwen sees only the brief and the worktree. State the goal, the context it needs, the
   exact files to WRITE FIRST (paths), what "done" means, and the commands that check it. Keep the task small;
   prefer two small agents to one large one. No secrets in the brief.
3. **At most 2 concurrent Qwen agents** per orchestrating session.
4. **Deadlines (enforced by the script):** 45 min total; 15 min with no file created or modified in the worktree.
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
0 ok, 10 unavailable (no capacity: use Haiku), 11 no-progress, 12 deadline, 13 pi failed (an error, or the final
answer stopped at the output limit), 14 misconfigured
(the probe got 400/401/403/404: a wrong key or setup, not a capacity problem; read `transcript.log`, fix it, do not just switch
to Haiku silently and report it), 130 interrupted (the agent tree is killed), 2 usage.

What the script does for you, if you must run Pi by hand: put `pi-settings.json` and the rendered
`pi-models.json.template` (as `models.json`; the key is `"!cat '<key file>'"`, never inline) in a private directory, then

```bash
pi -p --offline --no-approve --no-extensions --no-skills --no-prompt-templates --no-mcp   --agent-dir <that dir> --session-dir <outdir>/session --provider router --model qwen3.8-27b < brief.md
```

Pi must be `@earendil-works/pi-coding-agent` 1.8.0. The deprecated `@mariozechner/pi-coding-agent` caps output at
32000 tokens whatever `maxTokens` says, below what Qwen's thinking can use in one turn. Never print or paste the router key.
