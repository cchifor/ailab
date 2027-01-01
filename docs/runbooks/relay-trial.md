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

It needs an up-to-date `main` of this repository, the context `admin@ai` and, with `--execute`, an admin login of `bao`. That stands in
front of the one command and is not exported, as in [openbao-estate-credentials.md](openbao-estate-credentials.md), "Reading a value":
`BAO_TOKEN="$(...)" scripts/relay_trial_bot.sh --execute`. The script hands it to `bao` and to the `timeout` that ends it, and to no other program.

```bash
scripts/relay_trial_bot.sh             # prints what it would do, and calls nothing
scripts/relay_trial_bot.sh --execute   # with the login in front of it
```

It is done when the last line says that the bot `has this one token`. Before it stores the token, the script reads with it what
came of the settings: the bot can write, is no administrator, and gets 404 for `cchifor/ailab`; the repository is private with
Actions off and merges only by squash; `main` takes no push and no merge from the bot. Then it reads the token back from OpenBao.

It makes the repository with one owner operation and brings it to its state with a second one, so the forge makes two owner tokens, one
after the other. Each is deleted at the end of its operation.

**When it stops.** It always says why. What is left, and what to do:

| It stopped | What is left | Do |
| --- | --- | --- |
| with `DELETE THE TOKEN ... by hand` | A token that it could not delete, and perhaps more | `--revoke --execute`, before anything else. Then the line below that fits |
| because `cchifor/relay-trial is there already` | Nothing was changed | Look at the check below. An earlier run made it: `--bot-exists --execute`. Else it is somebody else's: change nothing, tell the owner |
| because `the step that makes cchifor/relay-trial ended` | The account. With `HTTP 409`: also a repository that somebody else made in this minute, as they made it | With 409: change nothing, tell the owner. Else the check below, then `--bot-exists --execute` |
| before `created relay-trial-bot` | Nothing, or the account alone, when the forge was slow to answer | The check below. No account: run it again. An account of this run: as in the next line |
| after that, and before `stored in OpenBao`, and no line below fits | The account, perhaps the repository. The bot gets its access last, and a token that is not stored is deleted again | The check below, then `--revoke --execute`, then `--bot-exists --execute` |
| because `OpenBao does not give back the new token`, or with `OpenBao ... can hold it` | The same, and perhaps the document, with a token that is deleted | `--rotate --execute`. It says so when there is no document: then as in the line above |
| because `OpenBao took the new token, but does not give it back` | Everything. Neither this token nor an older one is deleted | `--rotate --execute` |
| because `af/relay-agents/forge-relay-trial exists already` | A document of an earlier run | `--rotate --execute` |
| after `stored in OpenBao` | Everything. Perhaps one token too many | `--rotate --execute` |

When it names **exit 5 of the owner operation**, a token of `chifor` may still exist. Delete that first, by the name in the output:
[owner-credentials.md](owner-credentials.md), the alert `GiteaOwnerTokenStanding`.

The four calls of `relay-trial.ops` may run again at any time; they bring the repository back to the recorded state.

### The check before `--bot-exists`

`--bot-exists` says: this account, and the repository if there is one, are of an earlier run of this script. That is for a person to
know. The run printed `created relay-trial-bot at ...`, or it stopped in that step, and then the times of this read-out are those of the
run. After an answer `HTTP 409` the repository is not of that run. The read-out changes nothing:

```bash
db=$(kubectl --context admin@ai -n databases get pod -l cnpg.io/cluster=infra-pg,cnpg.io/instanceRole=primary -o name)
kubectl --context admin@ai -n databases exec -i "$db" -c postgres -- psql -U postgres -d gitea -tA -v ON_ERROR_STOP=1 -f - <<'SQL'
select 'account', u.lower_name, to_timestamp(u.created_unix) at time zone 'UTC' from "user" u where u.lower_name = 'relay-trial-bot'
union all
select 'repository', o.lower_name || '/' || r.lower_name, to_timestamp(r.created_unix) at time zone 'UTC'
from repository r join "user" o on o.id = r.owner_id where o.lower_name = 'cchifor' and r.lower_name = 'relay-trial';
SQL
```

The rest the script looks at itself, here and before each `--rotate`, and it goes on only when all of it holds: the account has the
address `relay-trial-bot@noreply.git.chifor.me`, is restricted, active and no administrator, is in no team, owns no repository, has no SSH
key, no access to another repository than `cchifor/relay-trial` and no more than write there, and no token whose name does not begin with
`relay-trial-`; the repository is not older than the account.

If one of this does not hold, it can be somebody else's. Change nothing on it: no access, no token, no deletion. Tell the owner.
Another name is a reviewed change of the script, the preset, its test and this page.

## 2. Make a pull request of a report

In a checkout of `cchifor/relay` (`main` from `a9531a93c` on), on Linux. What the input file holds is written at the top of the program.
First without a login; it reads the patch and stops before the forge:

```bash
REPORT=$HOME/relay-trial/report.json
(unset BAO_TOKEN VAULT_TOKEN; node scripts/report-to-pr.mjs --input "$REPORT" --directory restore-check \
  --title "restore-check, as the agent sent it" --check)
```

Then with it. The program wants the login in a file. This one is in memory (`/dev/shm`), only this user can read it, and it is gone
when the brackets end, also after an error or Ctrl+C. The admin login of `bao` stands on a line of its own before them,
`BAO_TOKEN="$(...)"` without `export`, and `unset BAO_TOKEN` after them:

```bash
(
  set +x; set -eu; umask 077; login=""; export -n BAO_TOKEN VAULT_TOKEN   # only `bao` gets it
  trap 'rm -f "$login"' EXIT; trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP
  login=$(mktemp -p /dev/shm relay-trial.XXXXXX)
  BAO_TOKEN=${BAO_TOKEN:-${VAULT_TOKEN-}} bao kv get -mount=af -field=token relay-agents/forge-relay-trial >"$login"
  node scripts/report-to-pr.mjs --input "$REPORT" --directory restore-check \
    --title "restore-check, as the agent sent it" --repository cchifor/relay-trial \
    --api https://git.chifor.me/api/v1 --login-file "$login" --relay https://relay.chifor.me
)
```

Exit 0: the pull request is open, or was there already. 1: the report is refused, with one word for the reason. 2: the forge or git
did not do it; the same command again goes on where it stopped. The program never merges. `chifor` does, in the web UI.

After a `kill -9`, `ls /dev/shm/relay-trial.*` can still name the file: then delete it by hand. Not in Git Bash on Windows, where
`/dev/shm` is a directory on the disk.

**Why one scope is enough.** The program reads the repository, its branches and its pull requests, fetches and pushes over HTTPS, and
opens a pull request. Gitea 28.4.0 wants `repository` for each of these and `issue` for none. A program that also writes comments or
labels would need `write:issue`: that is a reviewed change of `SCOPES` in the script, then `--rotate`.

From here on every command is run in the checkout of this repository again, as in section 1, and not in the one of relay.

## 3. A new token

When the old one may be known to somebody, or at any time:

```bash
scripts/relay_trial_bot.sh --rotate             # prints what it would do
scripts/relay_trial_bot.sh --rotate --execute   # with the login in front of it, as in section 1
```

The new one is checked, stored and read back first. Then the ones that were there before it are deleted. Stopped before `stored in
OpenBao`: the old one is still good, and the new one is deleted again, unless OpenBao said that it took it. When the script says so,
OpenBao can hold the new one. Stopped after it: the new one is good, and perhaps the old one too. In each of these cases run the same
command again, but after `DELETE THE TOKEN ... by hand` run `--revoke --execute` first. While OpenBao stores the token and gives it
back, Ctrl+C does nothing, for 130 seconds at most. When two run at the same time, the one that stores later stops and takes its own
token back.

After OpenBao was lost and came back empty, there is nothing to rotate: `--revoke --execute`, then `--bot-exists --execute`.

## 4. Stop

```bash
scripts/relay_trial_bot.sh --revoke --execute
```

It deletes every token of the bot, also one of another name, and its next use of the forge is refused. It needs the cluster and not
OpenBao. Another run of this script that has not ended can still make a token after it: then run it once more when that one has ended.
Branches and pull requests stay. `--rotate --execute` gives the bot a new token.

It asks for one thing: that the account has the address `relay-trial-bot@noreply.git.chifor.me`. With another address it can be
somebody else's. Then it stops with 2, deletes nothing, and prints the one command that deletes the tokens of that account all the
same. That is for a person who has looked whose account it is. Nothing else about the account is asked: blocked, with more rights or
in a team, its tokens go.

`there is no account relay-trial-bot` is exit 2 too. Look for that address in the forge's list of accounts: an account that was only
renamed keeps its tokens. If it is there, give it its name back and run the command again.

## 5. The way back

1. `scripts/relay_trial_bot.sh --revoke --execute`.
2. `bao kv metadata delete -mount=af relay-agents/forge-relay-trial`. Not `bao kv delete`: that leaves the document's name, and the
   script takes it for a document that is there.
3. Delete the account, which also ends its access to the repository:

   ```bash
   forge=$(kubectl --context admin@ai -n gitea get pod -l app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea \
     --field-selector=status.phase=Running -o name | head -1)
   kubectl --context admin@ai -n gitea exec "$forge" -c gitea -- gitea admin user delete --username relay-trial-bot
   ```

4. The repository stays as the record of the trial, so the script does not start again with it. Whether it is deleted is a decision of
   the owner, and there is no ops file for it on purpose.
5. Take the two rows out of [owner-credentials.md](owner-credentials.md), and with them the files that this page names.
