#!/usr/bin/env bash
# relay_trial_bot.sh [--bot-exists | --rotate | --revoke] [--execute] - the forge side of the trial of Relay's agents
# (relay#1051): one repository, its bot, and the bot's token in OpenBao. Runbook: docs/runbooks/relay-trial.md.
#
# THE OPERATOR RUNS IT: it creates an account and a credential. A DRY RUN BY DEFAULT: without --execute it checks the
# preset, prints the plan and calls neither kubectl nor bao nor the forge.
#
#   (nothing)      creates the bot (restricted: it sees only what it is given), then the private repository with Actions
#                  off and `main` protected, gives the bot write there, and stores a token
#   --bot-exists   the same after a run that stopped half-way. An account that somebody else made is never taken over:
#                  say this only when the runbook's check of the account holds
#   --rotate       a new token, checked before the old one is deleted
#   --revoke       deletes every token of the bot: from that moment nobody can use the account. The stop button, and it
#                  needs nothing but the database
#
# WHAT THE TOKEN IS FOR: relay's scripts/report-to-pr.mjs, which makes a pull request of an agent's report. It reads the
# repository, its branches and its pull requests, fetches and pushes with git, and opens a pull request. Gitea 28.4.0
# wants the scope of repositories for each of these, and the one of issues for none (routers/api/v1/api.go, and
# CheckRepoScopedToken in services/context/permission.go). So the token has that one scope.
#
# With --execute it needs the cluster-admin context admin@ai and, but for --revoke, an admin `bao` login in this shell.
# The token goes from the forge's own command line through this shell into `bao` on stdin: never
# printed, in no argument, no file and no environment. If it cannot be stored or does not pass, it is deleted again.
#
# Exit: 0 done; 1 a step failed (the message says what is left); 2 wrong use or a state that a person has to look at.
set -euo pipefail
set +x; set +a
cd "$(dirname "${BASH_SOURCE[0]}")/.."

# The same names stand in the preset and in two pages (scripts/tests/test_relay_trial_bot.py compares them).
BOT=relay-trial-bot REPO=cchifor/relay-trial DOC=relay-agents/forge-relay-trial FIELD=token
SCOPES=write:repository
FOREIGN=cchifor/ailab # a repository that the bot must not see
API=https://git.chifor.me/api/v1
PRESET=scripts/owner-ops/relay-trial.ops
KCTX=admin@ai # as in gitea-owner-op.sh

say() { echo "$*"; }
stop() { local code=$1; shift; echo "STOP: $*" >&2; exit "$code"; }

MODE=create EXECUTE=""
for arg in "$@"; do
  case $arg in
    --bot-exists | --rotate | --revoke) [ "$MODE" = create ] || stop 2 "one of --bot-exists, --rotate and --revoke"; MODE=${arg#--} ;;
    --execute) EXECUTE=1 ;;
    *) stop 2 "usage: relay_trial_bot.sh [--bot-exists | --rotate | --revoke] [--execute]" ;;
  esac
done

if [ -z "$EXECUTE" ]; then
  say "DRY RUN. With --execute, on $KCTX:"
  case $MODE in
    create) say "  create the forge account $BOT (restricted, no password that anybody knows)" ;;
    bot-exists) say "  go on with the forge account $BOT" ;;
    rotate) say "  mint a new token of $BOT ($SCOPES), check it, store it in OpenBao af/$DOC, delete the old one" ;;
    revoke) say "  delete every token of $BOT" ;;
  esac
  if [ "$MODE" = create ] || [ "$MODE" = bot-exists ]; then
    scripts/gitea-owner-op.sh "$PRESET"
    say "  mint a token of $BOT ($SCOPES), check it, store it in OpenBao af/$DOC (only if there is none)"
  fi
  exit 0
fi

kube() { timeout -k 5 60 kubectl --context "$KCTX" "$@"; }
pod() { kube -n "$1" get pod -l "$2" --field-selector=status.phase=Running -o name </dev/null | head -1 | sed 's|^pod/||'; }
sql() { # one statement on stdin, on today's primary
  local db; db=$(pod databases cnpg.io/cluster=infra-pg,cnpg.io/instanceRole=primary)
  [ -n "$db" ] || { echo "no running primary of the forge's database" >&2; return 1; }
  kube -n databases exec -i "$db" -c postgres -- psql -U postgres -d gitea -tA -v ON_ERROR_STOP=1 -f - | tr -d '\r'
}
TOKENS="uid=(select id from \"user\" where lower_name='$BOT')"
tokens() { printf 'select name from access_token where %s order by id;\n' "$TOKENS" | sql; }
drop() { # SQL condition over the bot's tokens
  printf 'delete from access_token where %s and %s;\n' "$TOKENS" "$1" | sql >/dev/null
}

if [ "$MODE" = revoke ]; then
  drop true || stop 1 "the tokens of $BOT were not deleted"
  left=$(tokens) || stop 1 "the tokens of $BOT could not be read back"
  [ -z "$left" ] || stop 1 "still there: $left"
  say "$BOT has no token left. What OpenBao af/$DOC holds, if anything, is dead; --rotate stores a new one."
  exit 0
fi

command -v bao >/dev/null || stop 2 "no bao here"
bao token lookup >/dev/null 2>&1 || stop 2 "no login of bao in this shell"
PY="" # as in gitea-owner-op.sh: on Windows `python3` can be a stub that runs nothing
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import json' >/dev/null 2>&1; then PY=$c; break; fi
done
[ -n "$PY" ] || stop 2 "no working python3 or python"
stored() { # 0: the document exists, 1: it does not
  local out rc=0
  out=$(bao kv metadata get -mount=af "$DOC" 2>&1) || rc=$?
  [ "$rc" -ne 0 ] || return 0
  if [ "$rc" -eq 2 ] && [[ "$out" == *"No value found"* ]]; then return 1; fi
  stop 1 "OpenBao does not say whether af/$DOC exists"
}
if [ "$MODE" = rotate ]; then
  stored || stop 2 "af/$DOC does not exist, so there is nothing to rotate. The runbook says how to go on."
  WRITE=(patch)
else
  if stored; then stop 2 "af/$DOC exists already. For a new token use --rotate."; fi
  WRITE=(put -cas=0)
fi
FORGE=$(pod gitea app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea) || FORGE=""
[ -n "$FORGE" ] || stop 1 "no running pod of the forge"
# The inner limit ends the program in the forge's pod before the outer one cuts kubectl off. Without it a program that
# nobody waits for any more could still make its token, after that name was deleted here.
forge() { kube -n gitea exec "$FORGE" -c gitea -- timeout -k 5 30 gitea admin user "$@" </dev/null; }

if [ "$MODE" = create ]; then
  # On stdout it prints the password that it made up: nobody reads it, and the account never signs in with it.
  forge create --username "$BOT" --email "$BOT@noreply.git.chifor.me" --random-password --must-change-password=false \
    --restricted >/dev/null ||
    stop 2 "the forge did not say that it created $BOT. If the account is there, read the runbook before --bot-exists."
  say "created $BOT at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
fi
if [ "$MODE" != rotate ]; then
  scripts/gitea-owner-op.sh "$PRESET" --execute ||
    stop 1 "the repository is not ready (exit $? of the owner operation; its reason is above). Then run again with --bot-exists."
fi

NAME="relay-trial-$(date -u +%Y%m%d%H%M%S)-$RANDOM" TOKEN="" KEEP=""
undo() { # a token that is not in use must not stay
  local rc=$?
  trap '' INT TERM HUP
  TOKEN=""
  if [ -z "$KEEP" ]; then
    if drop "name='$NAME'"; then echo "the new token $NAME is deleted again" >&2
    else echo "DELETE THE TOKEN $NAME of $BOT by hand, or run --revoke --execute" >&2; fi
  fi
  exit "$rc"
}
trap undo EXIT; trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP
TOKEN=$(forge generate-access-token --username "$BOT" --token-name "$NAME" --scopes "$SCOPES" --raw 2>/dev/null | tr -d '\r\n') ||
  stop 1 "the forge made no token. If it was only slow, $NAME may still come: the next run lists it"
[[ "$TOKEN" =~ ^[0-9a-f]{40}$ ]] || stop 1 "the forge answered something that is not a token"

ask() { # PATH KEY...: the status and what the answer says of each key, as the bot sees it. Never the token
  local path=$1; shift
  printf 'Authorization: token %s\n' "$TOKEN" | curl -q --proto '=https' --max-redirs 0 --connect-timeout 10 --max-time 60 \
    -sS -w '\n%{http_code}' -H @- "$API$path" | "$PY" -c '
import json, sys
*body, status = sys.stdin.read().split("\n")
said = json.loads("\n".join(body)) if status == "200" else {}
said.update(said.get("permissions") or {})
print(status, *(f"{key}={said.get(key)}" for key in sys.argv[1:]))' "$@" | tr -d '\r'
}
expect() { # WANTED PATH KEY...: Gitea answers 200 also for a field that it does not know, so this reads what came of it
  local wanted=$1 found=""; shift
  found=$(ask "$@") && [ "$found" = "$wanted" ] || stop 1 "the bot gets '${found:-no answer}' for $1 and not '$wanted'"
}
expect "200 admin=False push=True private=True has_actions=False" "/repos/$REPO" admin push private has_actions
expect "200 protected=True user_can_push=False user_can_merge=False" "/repos/$REPO/branches/main" protected user_can_push user_can_merge
expect 404 "/repos/$FOREIGN"

# printf is the shell's own: the value is in no process's arguments.
printf %s "$TOKEN" | bao kv "${WRITE[@]}" -mount=af "$DOC" "$FIELD=-" >/dev/null ||
  stop 1 "OpenBao did not say that it took the token. If af/$DOC is there afterwards, it can hold this one, which is dead: run --rotate"
KEEP=1
TOKEN=""
say "stored in OpenBao af/$DOC, field $FIELD: write in $REPO but not to its main, nothing in $FOREIGN"
if [ "$MODE" = rotate ]; then
  drop "name<>'$NAME'" || stop 1 "the new token is in use, but the OLD ONES ARE NOT DELETED: run --rotate again"
fi
left=$(tokens) || stop 1 "the tokens of $BOT could not be read back"
[ "$left" = "$NAME" ] || stop 1 "$BOT has other tokens too: $(echo "$left" | tr '\n' ' '). If nobody can account for them, run --rotate."
say "$BOT has this one token, $NAME"
