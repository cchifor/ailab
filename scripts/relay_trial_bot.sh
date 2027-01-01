#!/usr/bin/env bash
# relay_trial_bot.sh [--bot-exists | --rotate | --revoke] [--execute] - the forge side of the trial of Relay's agents
# (relay#1051): one repository, its bot, and the bot's token in OpenBao. Runbook: docs/runbooks/relay-trial.md.
#
# THE OPERATOR RUNS IT: it creates an account and a credential. A DRY RUN BY DEFAULT: without --execute it checks the
# presets, prints the plan and calls neither kubectl nor bao nor the forge.
#
#   (nothing)      creates the bot (restricted: it sees only what it is given), then the private repository with Actions
#                  off and `main` protected, gives the bot write there, and stores a token. The repository must not exist
#   --bot-exists   the same after a run that stopped half-way, with the account and the repository of that run. Say it only
#                  when the runbook's check holds: nothing of somebody else's is taken over
#   --rotate       a new token, checked before the old one is deleted
#   --revoke       deletes every token of the bot: from that moment nobody can use the account. The stop button: it needs
#                  nothing but the database, and it works in every state of the account that has the address given here
#
# WHAT THE TOKEN IS FOR: relay's scripts/report-to-pr.mjs, which makes a pull request of an agent's report. It reads the
# repository, its branches and its pull requests, fetches and pushes with git, and opens a pull request. Gitea 28.4.0
# wants the scope of repositories for each of these, and the one of issues for none (routers/api/v1/api.go, and
# CheckRepoScopedToken in services/context/permission.go). So the token has that one scope.
#
# TWO RUNS AT THE SAME TIME: each reads the version of the document before it makes its token, and stores only over that
# version. So of two that overlap, the one that stores later stops and takes its own token back. A rotation deletes only
# tokens that were there before its own. So the token that is stored is never one that another rotation deletes.
#
# With --execute it needs the cluster-admin context admin@ai and, but for --revoke, an admin login of `bao` (BAO_TOKEN).
# The token goes from the forge's own command line through this shell into `bao` on stdin: never printed, in no argument,
# no file and no environment. If it does not pass or is not stored, it is deleted again. Once OpenBao took it, it stays.
#
# Exit: 0 done; 1 a step failed (the message says what is left); 2 wrong use or a state that a person has to look at.
set -euo pipefail
set +x; set +a
unset TOKEN # the caller may have exported one: then the value that this script gives it would be in every program's environment
# The admin login is for `bao` alone, by either name that it knows, and for the `timeout` that ends it when OpenBao does not answer.
# Without one `bao` uses the login that it keeps itself.
export -n BAO_TOKEN VAULT_TOKEN
BAO_TOKEN=${BAO_TOKEN:-${VAULT_TOKEN-}}
bao() { BAO_TOKEN=$BAO_TOKEN timeout -k 5 60 bao "$@"; }
cd "$(dirname "${BASH_SOURCE[0]}")/.."

# The same names stand in the presets and in two pages (scripts/tests/test_relay_trial_bot.py compares them).
BOT=relay-trial-bot REPO=cchifor/relay-trial DOC=relay-agents/forge-relay-trial FIELD=token
SCOPES=write:repository
ADDRESS=$BOT@noreply.git.chifor.me # name and address together say that an account is the one of this script
FOREIGN=cchifor/ailab # a repository that the bot must not see
API=https://git.chifor.me/api/v1
CREATE=scripts/owner-ops/relay-trial-create.ops # makes the repository, and stops at one that is there
PRESET=scripts/owner-ops/relay-trial.ops        # its settings, and the access of the bot. It makes no repository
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
    create) say "  if there is no $REPO: create the forge account $BOT (restricted, no password that anybody knows)" ;;
    bot-exists) say "  go on with the forge account $BOT, if it is as this script makes it" ;;
    rotate) say "  mint a new token of $BOT ($SCOPES), check it, store it in OpenBao af/$DOC, delete the old one" ;;
    revoke) say "  delete every token of $BOT, if the account has the address that this script gives it" ;;
  esac
  if [ "$MODE" = create ] || [ "$MODE" = bot-exists ]; then
    say "  if there is no $REPO: make it"
    scripts/gitea-owner-op.sh "$CREATE"
    say "  bring it to the recorded state, and give $BOT write there"
    scripts/gitea-owner-op.sh "$PRESET"
    say "  mint a token of $BOT ($SCOPES), check it, store it in OpenBao af/$DOC (only if there is none)"
  fi
  exit 0
fi

kube() { timeout -k 5 60 kubectl --context "$KCTX" "$@"; }
pod() { kube -n "$1" get pod -l "$2" --field-selector=status.phase=Running -o name </dev/null | head -1 | sed 's|^pod/||'; }
primary() { pod databases cnpg.io/cluster=infra-pg,cnpg.io/instanceRole=primary; }
sql() { # one statement, on today's primary
  local db; db=$(primary)
  [ -n "$db" ] || { echo "no running primary of the forge's database" >&2; return 1; }
  printf '%s;\n' "$1" | kube -n databases exec -i "$db" -c postgres -- psql -U postgres -d gitea -tA -v ON_ERROR_STOP=1 -f - | tr -d '\r'
}
tokens() { sql "select name from access_token where $TOKENS order by id"; }
drop() { sql "delete from access_token where $TOKENS and $1" >/dev/null; } # SQL condition. TOKENS: those of the account that was looked at

if [ "$MODE" = revoke ]; then
  # The address says whose account it is, and nothing else about it is asked: the button has to work in every state that it can be in.
  who=$(sql "select id || ' ' || email from \"user\" where lower_name='$BOT'") ||
    stop 1 "the forge's database does not say whose account $BOT is. Nothing was deleted"
  [ -n "$who" ] || stop 2 "there is no account $BOT. Nothing was deleted"
  [ "${who#* }" = "$ADDRESS" ] || stop 2 "the account $BOT has the address '${who#* }' and not $ADDRESS, so it can be somebody else's. Nothing was deleted.
  Who has looked, and wants every token of it gone all the same:
  kubectl --context $KCTX -n databases exec $(primary) -c postgres -- psql -U postgres -d gitea -c 'delete from access_token where uid=${who%% *}'"
  TOKENS="uid=${who%% *}" # its number: the address can change meanwhile
  drop true || stop 1 "the tokens of $BOT were not deleted"
  left=$(tokens) || stop 1 "the tokens of $BOT could not be read back"
  [ -z "$left" ] || stop 1 "still there: $left"
  say "$BOT has no token left. What OpenBao af/$DOC holds, if anything, is dead; --rotate stores a new one."
  exit 0
fi

type -P bao >/dev/null || stop 2 "no bao here"
bao token lookup >/dev/null 2>&1 || stop 2 "no login of bao in this shell"
PY="" # as in gitea-owner-op.sh: on Windows `python3` can be a stub that runs nothing
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import json' >/dev/null 2>&1; then PY=$c; break; fi
done
[ -n "$PY" ] || stop 2 "no working python3 or python"

version() { # the document's current version; 0: it is not there
  local out rc=0
  out=$(bao kv metadata get -mount=af -format=json "$DOC" 2>&1) || rc=$?
  if [ "$rc" -eq 2 ] && [[ "$out" == *"No value found"* ]]; then echo 0; return; fi
  [ "$rc" -eq 0 ] && sed -n 's/.*"current_version": *\([0-9][0-9]*\).*/\1/p' <<<"$out"
}
# The order from here on is what "TWO RUNS" above rests on: this version, the tokens that are there, the new one, the store.
VERSION=$(version) && [[ "$VERSION" =~ ^[0-9]+$ ]] || stop 1 "OpenBao does not say whether af/$DOC exists"
if [ "$MODE" = rotate ]; then
  [ "$VERSION" -gt 0 ] || stop 2 "af/$DOC does not exist, so there is nothing to rotate. The runbook says how to go on."
elif [ "$VERSION" -gt 0 ]; then
  stop 2 "af/$DOC exists already. For a new token use --rotate."
fi
FORGE=$(pod gitea app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea) || FORGE=""
[ -n "$FORGE" ] || stop 1 "no running pod of the forge"
# The inner limit ends the program in the forge's pod before the outer one cuts kubectl off.
forge() { kube -n gitea exec "$FORGE" -c gitea -- timeout -k 5 30 gitea admin user "$@" </dev/null; }

OURS="select r.id from repository r join \"user\" o on o.id=r.owner_id where o.lower_name='${REPO%/*}' and r.lower_name='${REPO#*/}'"
if [ "$MODE" != rotate ]; then
  there=$(sql "select count(*) from repository where id in ($OURS)") || stop 1 "the forge's database does not say whether $REPO exists"
fi
if [ "$MODE" = create ]; then # one that is there can be somebody else's, and what follows would change it
  [ "$there" = 0 ] || stop 2 "$REPO is there already. Nothing was changed. The runbook says when --bot-exists may go on with it."
  # On stdout it prints the password that it made up: nobody reads it, and the account never signs in with it.
  forge create --username "$BOT" --email "$ADDRESS" --random-password --must-change-password=false \
    --restricted >/dev/null ||
    stop 2 "the forge did not say that it created $BOT. If the account is there, read the runbook before --bot-exists."
  say "created $BOT at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
fi

# Before it gets access or a token: the account has to be what a run of this script makes and leaves, and nothing more.
found=$(sql "select u.id || ' ' || u.email || ', restricted ' || u.is_restricted || ', admin ' || u.is_admin || ', active ' || u.is_active
  || ', sign-in refused ' || u.prohibit_login
  || ', teams ' || (select count(*) from team_user t where t.uid=u.id)
  || ', ssh keys ' || (select count(*) from public_key k where k.owner_id=u.id)
  || ', other access ' || (select count(*) from collaboration c where c.user_id=u.id and not (c.mode=2 and c.repo_id in ($OURS)))
  || ', other tokens ' || (select count(*) from access_token k where k.uid=u.id and k.name not like 'relay-trial-%')
  || ', own repositories ' || (select count(*) from repository s where s.owner_id=u.id)
  || ', older repository ' || (select count(*) from repository s where s.id in ($OURS) and s.created_unix<u.created_unix)
  from \"user\" u where u.lower_name='$BOT'") || stop 1 "the forge's database does not say how the account $BOT is"
wanted="$ADDRESS, restricted true, admin false, active true, sign-in refused false, teams 0, ssh keys 0"
wanted+=", other access 0, other tokens 0, own repositories 0, older repository 0"
[ "${found#* }" = "$wanted" ] || stop 2 "the account $BOT gets nothing, because it is not as this script makes it. The runbook says what to do.
  is:     ${found:-there is no such account}
  wanted: $wanted"
TOKENS="uid=${found%% *}"

if [ "$MODE" != rotate ]; then
  # `there` was read before the account was looked at. Who made a repository since then keeps it as it is: the first file takes no 409.
  [ "$there" != 0 ] || scripts/gitea-owner-op.sh "$CREATE" --execute ||
    stop 1 "the step that makes $REPO ended (exit $? of the owner operation; its reason is above). After HTTP 409 somebody else made one: change nothing, tell the owner. Else the runbook's check, then --bot-exists."
  scripts/gitea-owner-op.sh "$PRESET" --execute ||
    stop 1 "the repository is not ready (exit $? of the owner operation; its reason is above). Then run again with --bot-exists."
fi

NAME="relay-trial-$(date -u +%Y%m%d%H%M%S)-$RANDOM$RANDOM" TOKEN="" KEEP="" ASKED="" MINTING=""
# The newest token that is there; nothing, when one has this name: `undo` would delete that one.
LAST=$(sql "select case when count(case when name='$NAME' then 1 end)=0 then coalesce(max(id),0) end from access_token where $TOKENS") &&
  [[ "$LAST" =~ ^[0-9]+$ ]] || stop 1 "the tokens of $BOT could not be read, or one is named $NAME already. Run it again."
undo() { # a token that is not in use must not stay
  local rc=$? gone=1
  trap '' INT TERM HUP PIPE; set +e # nor does a message that cannot be written end it: the terminal is gone, or a `tee` that Ctrl+C ended
  TOKEN=""
  [ -z "$KEEP" ] || exit "$rc"
  drop "name='$NAME'" || gone=""
  if [ -n "$MINTING" ]; then # 30 s and 5 s, as in `forge`, from now: when it began is not known here
    echo "the program in the forge's pod did not say that it ended, and can still make $NAME. Its time is over in 35 s: waiting, then deleting once more" >&2
    gone=""; sleep 35 && gone=1 # without the whole time it can still come after the second deletion
    drop "name='$NAME'" || gone=""
  fi
  if [ -n "$gone" ]; then echo "the new token $NAME is deleted again" >&2
  else echo "DELETE THE TOKEN $NAME of $BOT by hand, or run --revoke --execute" >&2; fi
  [ -z "$ASKED" ] || echo "but OpenBao af/$DOC can hold it. Unless another run stored one after it: run --rotate --execute" >&2
  exit "$rc"
}
signals() { trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP; trap - PIPE; }
trap undo EXIT; signals
MINTING=1
TOKEN=$(forge generate-access-token --username "$BOT" --token-name "$NAME" --scopes "$SCOPES" --raw 2>/dev/null | tr -d '\r\n') ||
  stop 1 "the forge made no token"
MINTING=""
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
expect() { # PATH STATUS KEY=VALUE...: Gitea answers 200 also for a field that it does not know, so this reads what came of it
  local path=$1 found=""; shift
  found=$(ask "$path" $(printf '%s\n' "${@:2}" | cut -d= -f1)) && [ "$found" = "$*" ] ||
    stop 1 "the bot gets '${found:-no answer}' for $path and not '$*'"
}
expect "/repos/$REPO" 200 admin=False push=True private=True has_actions=False allow_merge_commits=False allow_rebase=False \
  allow_rebase_explicit=False allow_fast_forward_only_merge=False allow_squash_merge=True
expect "/repos/$REPO/branches/main" 200 protected=True user_can_push=False user_can_merge=False
expect "/repos/$FOREIGN" 404

# printf and [ are the shell's own: the value is in no process's arguments. -cas: only over the version that was read above, 0 is none.
# Once OpenBao said that it took the token, nothing here deletes it. Without that answer, which can be lost, what it gives back decides.
ASKED=1
trap '' INT TERM HUP PIPE # until it is decided which token lives, a signal does nothing. Each `bao` ends after 65 s at most
if printf %s "$TOKEN" | bao kv put -cas="$VERSION" -mount=af "$DOC" "$FIELD=-" >/dev/null; then KEEP=1
else echo "OpenBao did not say that it took the token. Reading what it holds" >&2 || :; fi
if [ "$(bao kv get -mount=af -field="$FIELD" "$DOC")" != "$TOKEN" ]; then
  [ -z "$KEEP" ] || stop 1 "OpenBao took the new token, but does not give it back. Nothing is deleted: run --rotate --execute"
  stop 1 "OpenBao does not give back the new token. After an error about check-and-set another run was first, and the token of that one is good"
fi
KEEP=1 TOKEN=""
signals
say "stored in OpenBao af/$DOC, field $FIELD: write in $REPO but not to its main, nothing in $FOREIGN"
if [ "$MODE" = rotate ]; then
  drop "id<=$LAST" || stop 1 "the new token is in use, but the OLD ONES ARE NOT DELETED: run --rotate again"
fi
left=$(tokens) || stop 1 "the tokens of $BOT could not be read back"
grep -qxF "$NAME" <<<"$left" ||
  stop 1 "$NAME is deleted already: a --revoke or another --rotate ran beside this one. After a --revoke the bot has no token until the next --rotate."
[ "$left" = "$NAME" ] ||
  stop 1 "$BOT has other tokens too: $(echo "$left" | tr '\n' ' '). Another run has one until it ends. If nobody can account for them, run --rotate."
say "$BOT has this one token, $NAME"
