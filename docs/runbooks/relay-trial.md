# Runbook: the trial repository `cchifor/relay-trial` and its bot

Relay's agents get small, real pieces of work in a trial (relay#1051). This page is the forge side of it. The owner said yes to
the repository and to the account on 1 January 2027.

In project 1 the agent works in a VM and has no login for the forge. Its answer is a patch, as text. The operator makes a pull
request of it with relay's `scripts/report-to-pr.mjs`, and that program acts as `relay-trial-bot`.

| What | How it is |
| --- | --- |
| `cchifor/relay-trial` | Private. Actions off. Nobody pushes to `main`, and only `chifor` merges, by squash |
| `relay-trial-bot` | Restricted, no administrator, in no team. Write access to this one repository. Nobody knows its password |
| Its token | One, with the scope `write:repository` and no other. OpenBao `af/relay-agents/forge-relay-trial`, field `token`. No workload reads it |

**Everything here is an act of the operator.** Merging these files creates nothing.

## 1. Create all three, once

It needs an up-to-date `main` of this repository, the context `admin@ai`, and an admin login of `bao` in the shell
([openbao-estate-credentials.md](openbao-estate-credentials.md), "Reading a value").

```bash
scripts/relay_trial_bot.sh             # prints what it would do, and calls nothing
scripts/relay_trial_bot.sh --execute
```

It is done when the last line says that the bot `has this one token`. Before it stores the token, the script reads with it what
came of the settings: the bot can write, is no administrator, and gets 404 for `cchifor/ailab`; the repository is private with
Actions off; `main` takes no push and no merge from the bot.

**When it stops.** It always says why. What is left, and what to do:

| It stopped | What is left | Do |
| --- | --- | --- |
| before `created relay-trial-bot` | Nothing, or the account alone, when the forge was slow to answer | Look with the check below. No account: run it again. An account: as in the next line |
| after that, and before `stored in OpenBao` | The account, perhaps the repository. The bot gets its access last, and a token that is not stored is deleted again | The check below, then `--revoke --execute`, then `--bot-exists --execute` |
| because `af/relay-agents/forge-relay-trial exists already` | A document of an earlier run | `--rotate --execute` |
| after `stored in OpenBao` | Everything. Perhaps one token too many | `--rotate --execute` |

The repository's five calls may run again at any time; they bring it back to the recorded state.

### The check before `--bot-exists`

`--bot-exists` says: this account is ours. Say it only when both hold.

1. **An earlier run of this script made it.** That run printed `created relay-trial-bot at ...`, or stopped in that step. The
   time below is the time of that run.
2. **It is as the script makes it.** This reads one line and changes nothing:

```bash
db=$(kubectl --context admin@ai -n databases get pod -l cnpg.io/cluster=infra-pg,cnpg.io/instanceRole=primary -o name)
kubectl --context admin@ai -n databases exec -i "$db" -c postgres -- psql -U postgres -d gitea -tA -v ON_ERROR_STOP=1 -f - <<'SQL'
select concat('made ', to_char(to_timestamp(u.created_unix) at time zone 'UTC', 'YYYY-MM-DD HH24:MI:SS'), 'Z, ', u.email,
  ', restricted ', u.is_restricted, ', admin ', u.is_admin, ', active ', u.is_active, ', sign-in refused ', u.prohibit_login,
  ', teams ', (select count(*) from team_user t where t.uid = u.id),
  ', ssh keys ', (select count(*) from public_key k where k.owner_id = u.id),
  ', repositories ', coalesce((select string_agg(concat(r.lower_name, ' mode ', c.mode), ' ') from collaboration c
      join repository r on r.id = c.repo_id where c.user_id = u.id), 'none'),
  ', tokens ', coalesce((select string_agg(k.name, ' ') from access_token k where k.uid = u.id), 'none'))
from "user" u where u.lower_name = 'relay-trial-bot';
SQL
```

It must say `relay-trial-bot@noreply.git.chifor.me, restricted t, admin f, active t, sign-in refused f, teams 0, ssh keys 0`, then
`repositories none` or `repositories relay-trial mode 2`, then `tokens none` or only names that begin with `relay-trial-`. No line at
all means that there is no such account.

If one of the two does not hold, it can be somebody else's account. Change nothing on it: no access, no token, no deletion. Tell the
owner. Another name for the bot is a reviewed change of the script, the preset, its test and this page.

## 2. Make a pull request of a report

In a checkout of `cchifor/relay` (`main` from `a9531a93c` on), on Linux, in a shell with the admin login of `bao`. What the input file
holds is written at the top of the program. First without a login; it reads the patch and stops before the forge:

```bash
REPORT=$HOME/relay-trial/report.json
node scripts/report-to-pr.mjs --input "$REPORT" --directory restore-check --title "restore-check, as the agent sent it" --check
```

Then with it. The program wants the login in a file. This one is in memory (`/dev/shm`), only this user can read it, and it is gone
when the brackets end, also after an error or Ctrl+C:

```bash
(
  set -eu; umask 077
  login=$(mktemp -p /dev/shm relay-trial.XXXXXX)
  trap 'rm -f "$login"' EXIT; trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP
  bao kv get -mount=af -field=token relay-agents/forge-relay-trial >"$login"
  env -u BAO_TOKEN node scripts/report-to-pr.mjs --input "$REPORT" --directory restore-check \
    --title "restore-check, as the agent sent it" --repository cchifor/relay-trial \
    --api https://git.chifor.me/api/v1 --login-file "$login" --relay https://relay.chifor.me
)
ls /dev/shm/relay-trial.* 2>/dev/null   # prints nothing
```

Only `kill -9` leaves the file: then delete it by hand. Not in Git Bash on Windows, where `/dev/shm` is a directory on the disk.

Exit 0: the pull request is open, or was there already. 1: the report is refused, with one word for the reason. 2: the forge or git
did not do it; the same command again goes on where it stopped. The program never merges. `chifor` does, in the web UI.

**Why one scope is enough.** The program reads the repository, its branches and its pull requests, fetches and pushes over HTTPS, and
opens a pull request. Gitea 28.4.0 wants `repository` for each of these and `issue` for none. A program that also writes comments or
labels would need `write:issue`: that is a reviewed change of `SCOPES` in the script, then `--rotate`.

## 3. A new token

When the old one may be known to somebody, or at any time:

```bash
scripts/relay_trial_bot.sh --rotate             # prints what it would do
scripts/relay_trial_bot.sh --rotate --execute
```

The new one is checked and stored first, then every other one is deleted. Stopped before `stored in OpenBao`: the new one is deleted
again and the old one is still good. Stopped after it: both are good. When OpenBao did not answer the write, it can hold the new one,
which is dead. In each of these cases run the same command again.

After OpenBao was lost and came back empty, there is nothing to rotate: `--revoke --execute`, then `--bot-exists --execute`.

## 4. Stop

```bash
scripts/relay_trial_bot.sh --revoke --execute
```

It deletes every token of the bot, and its next use of the forge is refused. It needs the cluster and not OpenBao. Branches and pull
requests stay. `--rotate --execute` gives the bot a new token.

## 5. The way back

1. `scripts/relay_trial_bot.sh --revoke --execute`.
2. `bao kv metadata delete -mount=af relay-agents/forge-relay-trial`. Not `bao kv delete`: that leaves the document's name, the script
   takes it for a document that is there, and `--rotate` cannot write to it.
3. Delete the account, which also ends its access to the repository:

   ```bash
   forge=$(kubectl --context admin@ai -n gitea get pod -l app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea \
     --field-selector=status.phase=Running -o name | head -1)
   kubectl --context admin@ai -n gitea exec "$forge" -c gitea -- gitea admin user delete --username relay-trial-bot
   ```

4. The repository stays as the record of the trial. Whether it is deleted is a decision of the owner, and there is no ops file for it
   on purpose.
5. Take the two rows out of [owner-credentials.md](owner-credentials.md), and with them the files that this page names.
