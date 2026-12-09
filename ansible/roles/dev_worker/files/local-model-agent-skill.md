---
name: local-model-agent
description: >-
  Run a mechanical, fully specified task as an agent on the estate's local model (qwen-27b) through the LLM
  router, and collect its answer. Use when the user asks to spawn, start, run or delegate an agent "on qwen",
  "using qwen-27b" or "on a local model". Claude's own sub-agents (the Task tool) cannot do this: they run on
  Claude models only. Not for debugging, investigation, design, or work that needs broad context or judgment.
---

# Agent on the local model

This worker's router key reaches `qwen-27b` (Qwen3.8-27B, vLLM on cloud1, cloud2 and cloud3). It costs no
subscription quota, is weaker than Claude, is text only (no images), and has no web search or sub-agents.
`flash-next` was retired on 2026-11-05.

## Run it

`local-agent` is a script that probes the router itself (do not probe first), runs the agent with deadlines, and
prints the agent's final message on stdout and one summary line on stderr. Use the Bash tool with
`run_in_background: true`:

```bash
out=/tmp/agent-$(date +%s)-$RANDOM
local-agent qwen-27b [-r] -C "$PWD" "<the brief>" > "$out.answer" 2> "$out.err"; echo "exit $? answer $out.answer err $out.err"
```

- `-C <dir>`: the agent's working directory. Without `-r` it writes only there and in temp. The router key is
  readable by the agent, as before. No secrets in the brief.
- `-r`: read-only, for review or analysis; the agent cannot write. Inside a Codex session it exits 14 while the harness
  is `codex` (a nested Codex sandbox cannot enforce it). Never drop `-r` to get past that: do the read-only task
  yourself and say that the local model did not do it.
- At most 2 agents at once. This is enforced: a third waits up to 2 minutes for a slot (it says so on stderr), then
  exits 15 (busy).
- Deadlines: 60 minutes in total, 15 minutes without progress (no file written and no agent output).
- `$out.err` names the transcript and session (kept 3 days).

## The brief

Self-contained: the agent sees only the brief and the directory, not this conversation. State the goal, the files
to write (by name), what done means, and that it ends with a short summary of what it changed. Keep it small and
mechanical; prefer several small agents (2 at a time) over one large one.

## After it

Verify the result yourself (`git diff`, run the tests) before building on it. Per exit code:

| exit | meaning | do |
|---|---|---|
| 0 | ok | read `$out.answer`, verify |
| 10 | router unavailable (machines off, overloaded, unreachable) | hand the task to a Haiku or Sonnet sub-agent and tell the user |
| 11 | no progress for 15 minutes | same |
| 12 | 60-minute deadline | same |
| 13 | the agent itself failed (or hit its output limit) | same |
| 14 | misconfigured: key or route refused, or confinement unavailable | stop and report it; do not work around it |
| 15 | busy: both slots stayed taken for 2 minutes | retry later, or hand the task to a Haiku or Sonnet sub-agent and say so |

Never switch to another model silently: say that the local model did not do it.
