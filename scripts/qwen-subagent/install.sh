#!/usr/bin/env bash
# Installs the qwen-subagent skill and helper into ~/.claude/skills/qwen-subagent/. Idempotent: re-run to update.
#   bash scripts/qwen-subagent/install.sh [--dest <dir>]        (--dest is for tests)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
dest="${HOME}/.claude/skills/qwen-subagent"
if [ "${1:-}" = "--dest" ]; then dest=${2:?--dest needs a directory}; fi
mkdir -p "$dest"
for f in SKILL.md pi-models.json.template pi-settings.json run-qwen-agent.sh; do
  if [ -f "$dest/$f" ] && cmp -s "$HERE/$f" "$dest/$f"; then echo "unchanged: $dest/$f"
  else install -m 0644 "$HERE/$f" "$dest/$f"; echo "installed: $dest/$f"; fi
done
chmod 0755 "$dest/run-qwen-agent.sh"
# The recipe ran opencode until 2026-12-08; its template is dead weight now.
if [ -f "$dest/opencode.json.template" ]; then rm -f "$dest/opencode.json.template"; echo "removed: $dest/opencode.json.template"; fi
echo "Needs Pi: npm i -g @earendil-works/pi-coding-agent@1.8.0 (not the deprecated @mariozechner package)."
echo "Next: put your router key in a file (outside any repo) and export QWEN_ROUTER_KEY_FILE=<that path>."
