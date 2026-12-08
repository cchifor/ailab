#!/usr/bin/env bash
# Installs the qwen-subagent skill and helper into ~/.claude/skills/qwen-subagent/. Idempotent: re-run to update.
#   bash scripts/qwen-subagent/install.sh [--dest <dir>]        (--dest is for tests)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
dest="${HOME}/.claude/skills/qwen-subagent"
if [ "${1:-}" = "--dest" ]; then dest=${2:?--dest needs a directory}; fi
mkdir -p "$dest"
for f in SKILL.md opencode.json.template run-qwen-agent.sh; do
  if [ -f "$dest/$f" ] && cmp -s "$HERE/$f" "$dest/$f"; then echo "unchanged: $dest/$f"
  else install -m 0644 "$HERE/$f" "$dest/$f"; echo "installed: $dest/$f"; fi
done
chmod 0755 "$dest/run-qwen-agent.sh"
echo "Next: put your router key in a file (outside any repo) and export QWEN_ROUTER_KEY_FILE=<that path>."
