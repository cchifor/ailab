# Runbook: owner credentials on the Gitea forge (`git.chifor.me`)

Who holds which Gitea credential, how owner-only operations run without a standing owner credential, how to
get in when the normal paths fail, and which alerts watch for credentials piling up again. Written for step B8
of the 2026-10-07 auth-hardening plan (`plans/2026-10-07-auth-hardening-and-ops-plan.md`, Item 2).

Target state: the workstation holds ONE non-admin routine credential (`workstation-bot`); the org account
`cchifor` holds no token; the owner `chifor` holds no standing token and no OAuth grant; owner operations mint a
token for one operation and delete it at once; break-glass is documented and tested; the alerts below fire on
any re-accumulation. Until B6 (below) the old credentials still exist and four alerts are silenced.

## Identities

| Identity | What it is | Credential and where it lives | Can |
| --- | --- | --- | --- |
| `workstation-bot` (uid 90) | The owner workstation's routine identity (B1, D10). Non-admin, team `automation` (id 37, write, never admin). | Token `ws-20270101` (`write:repository,write:issue,read:organization,read:user`) in the workstation's git credential helper. It replaced `ws-20261007` on 2027-01-01 (§ "Rotating the workstation token", below the table). Used through `scripts/gitea-api.sh`, which refuses any identity but a non-admin `workstation-bot`, and which appends a `<!-- worker: workstation run: <id> -->` line to comment and review bodies when the session exports `AILAB_RUN_ID`. Second token `ws-converge-20261011` (`read:repository` only), used solely by the daily converge clone in WSL (`~/.ailab-converge/repo`) through a get-only credential helper in that clone's `.git/config`. It replaced the clone's `store` credential, which git erased on a 401 during a Gitea database blip on 2026-10-09 (as in #1199), so the converge had hung silently every day since. | Push branches, open and comment on PRs in every org repo. It is a merge author (`pr_reviewer_merge_authors`), so its PRs automerge on both bots' approval. It cannot push `main`, merge owner-protected files (405 "Changed protected files"), or call admin APIs (403). `ws-converge-20261011` can only read. |
| `dev-worker-bot` | The dev workers' SHARED identity (2026-10-06, D1). Non-admin, team `automation`. Being replaced by the per-slot bots below; retired in Phase 5 of `plans/2026-10-11-worker-identities-plan.md`. | Three tokens, `dev-workers-20261006`, `dev-workers-repo-create-20261006` and `dev-workers-package-20261006`, in OpenBao `af/dev-workers/common` (`gitea_pat`, `gitea_repo_pat`, `gitea_package_pat`), seeded from `devworker-seeds.sops.yaml`. Each worker's bao agent renders `gitea_pat` into `~/.git-credentials` (`openbao-dev-workers.md`). The second copy of `gitea_pat` in `ansible/secrets/dev-worker.sops.yaml` (`dev_worker_gitea_token`) and the SOPS git-credential path that read it are removed by the companion dev_worker PR (`feat/worker-identities-dev-worker`): `git_forge.yml` now only asserts `dev_worker_enable_openbao: true`. | As `workstation-bot`. It is also in platform's `OWNER_ACK_USERS` (the owner's 2026-10-05 delegation), so it may post `approve-pin` under the timing and hold rules in platform `docs/runbooks/owner-ack.md` § "When the automation acknowledges, and when it holds". It stays a merge author until no open PR is authored by it. |
| `dev-worker-1-bot` … `dev-worker-4-bot` (ids 91–94) | One identity per dev-worker slot (2026-10-11, `plans/2026-10-11-worker-identities-plan.md`). Non-admin, team `automation` only; email `<login>@noreply.git.chifor.me`. | Per slot, three tokens `dw<N>-git-20261011`, `dw<N>-repo-20261011` and `dw<N>-pkg-20261011` (same scopes as the shared three) in OpenBao `af/dev-workers/dev-worker-N`, seeded from `dev-worker-N.json` (#1248). Unused until the slot's cut-over (plan Phase 4). | As `dev-worker-bot`, per slot. Merge authors since 2026-10-11. Platform's `OWNER_ACK_USERS` is changed outside this repository (plan Phase 3, D3). Unlike `dev-worker-bot` they hold **no** admin collaboration on `dsh-acp-plus` (see the note below the table). |
| `org-ops-bot` | Org automation. Non-admin member of the org Owners team. | Three tokens: `org-ops-watchdog-20261006` (read), `org-ops-cloud-power-20261006` (`write:organization`), `org-ops-hookcheck-20261006` (`read:organization`). See `s2s-identity.md` § D2. | Org metadata; `write:organization` can also manage teams (accepted residual). |
| `release-bot` | The forge repo's release publisher. Team `release` (`cchifor/forge` only). | Token `forge-release-20261006` as the forge repo secret `FORGE_RELEASE_TOKEN`. | Read code and releases, write packages, in `cchifor/forge`. |
| `mirror-reader-bot` (id 95) | CI's read-only identity for the toolchain mirror (2026-11-12, workbricks `docs/specs/features/toolchain-mirror` FR-14 / plan P4). Restricted, private, non-admin; only team `package-readers` (id 39), which grants Packages: read and no repository. Exists because Gitea 1.27.3 gives the Actions job token no access to a private org's packages (`determineAccessMode` has only a TODO for it; linking a package to a repository does not help). **Retire it** once the job token can read the org's packages: point the workflow at the job token, then delete the secret, the token, team `package-readers` and the user. | Token `workbricks-mirror-read-20261112` (`read:package` only), minted in the Gitea pod and stored as the `cchifor/workbricks` Actions secret `MIRROR_READ_TOKEN`; held nowhere else. Rotation, in this order: (1) mint a new token in-pod under a new dated name, `gitea admin user generate-access-token --username mirror-reader-bot --token-name workbricks-mirror-read-<YYYYMMDD> --scopes read:package --raw` (names are unique per user, so the CLI's default name `gitea` would make the second rotation fail); (2) `PUT` it over the secret with an owner operation; (3) check that the new token works, with a package listing answering 200 as at creation; (4) only then delete the old token by name on the infra-pg primary (`delete from access_token where uid=95 and name='<old name>'`, the path § "Break-glass (B0)" step 2 and `gitea-owner-op.sh` use) and confirm that its next use answers 401. Gitea re-reads a cached token's row on every use, so the delete takes effect at once. | Read every `cchifor` package (13 generic, 5 container on 2026-11-12), nothing else: a repository read answers 403, a package write 401 (checked at creation). Any same-repository pull request can read the secret; that adds nothing, since team `automation` already writes these packages. |
| `platform-release-reader` (id 161) | The read-only identity of platform's reviewed-release build guard (2026-11-30, platform#3113, owner decision in the operator session). Restricted, public visibility (the default; it owns nothing), non-admin, random password discarded in the Gitea pod at creation (it signs in only with its token); only team `platform-readers` (id 40), which grants read on Code and Pull requests of `cchifor/platform` and no other repository. Why a dedicated token and not the Actions job token: platform's guard (`scripts/ci/reviewed-release-build.py`, `build.yml` step "Verify and check out the reviewed release source") reads the secret `RELEASE_BOT_TOKEN`, which `build.yml` exposes to that step as the environment variable `RELEASE_FORGE_TOKEN` (`RELEASE_FORGE_TOKEN: ${{ secrets.RELEASE_BOT_TOKEN }}`), and platform `docs/runbooks/app-runner-template-pin.md` § "Build a reviewed ancestor during a staged rollout" specifies a dedicated `read:repository` token; neither records why the job token is not used. **Retire it** when platform's guard stops reading `RELEASE_BOT_TOKEN` (it moves to the job token, or the reviewed-release path is removed): delete the secret, the token, team `platform-readers` and the user, in that order. | Token `platform-release-read-20261130` (`read:repository` only), minted in the Gitea pod and stored as the `cchifor/platform` Actions secret `RELEASE_BOT_TOKEN` (read by `build.yml` and `release-build-access.yml`); held nowhere else. The value went from the mint to the secret in shell variables and a curl config on stdin only. Rotation, as for `mirror-reader-bot`: mint a new dated token in-pod (`gitea admin user generate-access-token --username platform-release-reader --token-name platform-release-read-<YYYYMMDD> --scopes read:repository --raw`), `PUT` it over the secret with an owner operation, check it with a `/release-check` comment, then delete the old token by name on the infra-pg primary and confirm its next use answers 401. | Read `cchifor/platform`: repository metadata, pull requests, reviews and commit status (each answered 200 at creation); another private repository answers 404. No write anywhere. Revoking release access is removing an operator from platform's protected-main allowlist, not this account (platform `docs/runbooks/app-runner-template-pin.md`). Any same-repository pull-request workflow in `cchifor/platform` can read the secret; that adds nothing, since it only reads what platform's collaborators (team `automation`, write) can already read. |
| `relay-trial-bot` | The account that opens the pull requests of the trial of Relay's agents (relay#1051; owner decision 2027-01-01). Restricted, non-admin, in no team; email `<login>@noreply.git.chifor.me`, random password discarded in the Gitea pod at creation. It exists once the operator has run `scripts/relay_trial_bot.sh` (`docs/runbooks/relay-trial.md`). **Retire it** with the trial: "The way back" there. | One token, `relay-trial-<utc>-<number>` (`write:repository` only), in OpenBao `af/relay-agents/forge-relay-trial` field `token`. No workload reads it. The same script rotates and revokes it. | Push branches and open pull requests in `cchifor/relay-trial`. It cannot push to or merge into `main` there, and sees no other repository. |
| `renovate-bot` | Renovate. | Gitea PAT (`write:repository,write:issue,read:user`) as `RENOVATE_TOKEN` in Secret `renovate/renovate-credentials` (SOPS). | Open PRs; a merge author, same gate as everyone. |
| `gitea_admin` | **Break-glass** site admin. | Password login. The password is in Secret `gitea/gitea-admin` (`kubernetes/apps/apps/gitea/gitea-admin.sops.yaml`). One allowlisted token, held by automation: `flux-ailab-read` (`read:repository`). It holds no other token (checked 2026-10-31, when `af-ci-scaler-2941` was deleted with AgentForge, ADR 0041). | Everything. |
| `chifor` | **The owner**, site admin. Web login at git.chifor.me through Authelia. | **No standing token** (target). Owner operations use a token minted for one operation (next section). Until B6 it still has `cc-admin-20260913` and a Git Credential Manager OAuth grant. | Everything; the only merger of owner-protected files. Since 2026-10-31 also in the `main` merge whitelist of every reviewer-protected repository, so it merges a PR that already meets the rule from the web UI with no token (`relay-reviewer-onboarding.md` § "The owner in the merge whitelist"). Since 2026-11-06 it can also override branch protection (§ "The owner's merge override"). |
| `cchifor` | The organization account (a converted user, uid 2). | Should hold **nothing**. Holds 26 tokens until B6, and stays in `pr_reviewer_merge_authors` until B7. | Acts with the org's identity. |

**`dsh-acp-plus`: the slot bots deliberately do not copy `dev-worker-bot`'s grant there.** `dev-worker-bot` was an
explicit collaborator on `cchifor/dsh-acp-plus` with mode 3 (**admin**). The worker-identities plan said to copy
that grant to each slot bot; it was not copied (2026-10-11), because a repository admin can edit that repository's
reviewer-only branch protection, and team `automation` already gives the slot bots write there. That follow-up
is done: `dev-worker-bot` is no longer a collaborator on `dsh-acp-plus` (checked 2026-11-06).

### Rotating the workstation token

The workstation holds one routine token, the one the `workstation-bot` row names. Replace it only with the owner's
yes, in this order, and print no token: each value goes from the command into a variable or a file, and only its
length or an HTTP status is shown.

1. Mint the new token in the Gitea pod (cluster-admin `kubectl exec`, as in § "Break-glass (B0)" step 2) under a
   new dated name, with the same four scopes: `gitea admin user generate-access-token --username workstation-bot
   --token-name ws-<YYYYMMDD> --scopes write:repository,write:issue,read:organization,read:user --raw`. Check
   that `GET /api/v1/user` answers 200 with it.
2. First keep the old token: read it with `git credential fill` into a shell variable (not printed), and check that
   it is not empty and that `GET /api/v1/user` answers 200 with it. `git credential approve` replaces the stored
   entry for the host and user, and Gitea never shows a token again, so this variable is the only copy for steps 3
   and 4. Then store the new token with `git credential approve`. Check that `git credential fill` returns the new
   value (compare it, do not print it) and that `scripts/gitea-api.sh GET /user` answers 200 as `workstation-bot`.
3. If a check in step 1 fails, nothing was stored: delete the new token as in step 4 and stop. If a check in step 2
   fails, put the old token back from the variable with `git credential approve`, check that
   `scripts/gitea-api.sh GET /user` answers 200 again, delete the new one as in step 4, `unset` the variable and stop:
   the old token is still valid.
4. Only then delete the old token by its id and name on the infra-pg primary, database `gitea`: select it first
   (`select id, name from access_token where uid=90 and name='<old name>'`), then
   `delete from access_token where id=<id> and name='<old name>'`. Check with the variable that the old token's next
   use answers 401, then `unset` the variable. Gitea re-reads a token's row on every use, so the delete takes effect
   at once.
5. Change the name in the `workstation-bot` row. Other runbooks point at that row and do not name the token.

The read-only `ws-converge-*` token of the WSL converge clone is separate and not part of this. The last rotation:
`ws-20261007` to `ws-20270101` on 2027-01-01, with the owner's yes.

## The owner's merge override

Since 2026-11-06 the owner can merge a PR that branch protection is holding, at any time, from the web UI, with no
token. The API equivalent is `"force_merge": true`. A plain merge still obeys the rule, and so does everyone else.

Gitea has no per-user bypass. It checks two things, in this order: the merge whitelist, if the rule has one, and then
repository admin with `block_admin_merge_override: false`. The whitelist is what keeps the override to the owner: a
repository admin outside it is refused. That also covers the site admin `gitea_admin`, though no test ran as that
account. In Gitea 1.26.1, `CheckPullMergeable` (`services/pull/check.go`) calls `IsUserAllowedToMerge` before it
considers `force_merge`. That goes through `isUserAllowedToMergeInRepoBranch` (`services/pull/merge.go`) to
`IsUserMergeWhitelisted` (`models/git/protected_branch.go`), and none of the three has a site-admin path. The owner, also
a site admin, was refused the same way on 2026-10-31 until it joined the whitelist (`relay-reviewer-onboarding.md`
§ "The owner in the merge whitelist").

| Repositories | `block_admin_merge_override` | Who can override |
| --- | --- | --- |
| `relay`, `llm-router`, `dsh-acp-plus`, `forge`, `workbricks`, `workbricks-apps`, `workbricks-old` | `false` since 2026-11-06 | `chifor` only. The whitelist is `chifor` and the two reviewers, and the reviewers have write, not admin. |
| `trueswarm-admin` | `false` | `chifor` only: it is the whole whitelist. |
| `ailab`, `platform` | `false`, with no merge whitelist | Every repository admin: `chifor`, `gitea_admin` and `org-ops-bot` (Owners team). This predates the change. `org-ops-bot` holds no token with `write:repository`. For `ailab` this ends with the merge rule below: then `chifor` only. |
| `dsh-team-conductor` | `false` since 2026-11-06 | `chifor` only. `dsh` is a repository admin here but is outside the whitelist. See the note below the table. |
| `forge`, branch `quality/probe-base` | `true`, on purpose | Nobody. A leftover probe branch with no merge whitelist, so clearing the flag would open the override to every repository admin. |

**Before re-activating the conductor, put this flag back or change its check.** `verifyProtection` in `dsh-team-conductor`'s
`src/protection.ts` refuses to start or publish with the flag off, and `conductor.runtime.json` points the conductor at that
repository. The owner accepted this on 2026-11-06. The conductor was not running then: the service opens its database in the
constructor and holds it until disposal, the live `dsh` process had no handle on it, and its files were last written on
2026-10-19. So a plain restart should not reach the preflight, but that rests on this evidence, not on a restart test.
Whether a failed preflight at init would stop `dsh` from booting is also untested: `assertEntriesActivated` makes a failed
entry fatal, but the conductor mounts as a nested plugin under one. If `dsh` fails to boot on any restart, restoring the
flag is the first thing to try.

The ten other active repositories have no protection rule, so any writer can merge there. The six archived ones are
read-only.

The override skips branch protection only. Gitea still refuses a PR with conflicts, a `WIP:` title or an open
dependency.

The override stays with the owner only while all three of these hold. Recheck them when protecting a new repository,
and before giving any account admin on a repository that has this rule:

- `chifor` is in the merge whitelist.
- `block_admin_merge_override` is `false`.
- No other account in the merge whitelist holds repository admin. Making a reviewer an admin, or adding an admin to
  the whitelist, gives that account the override too.

How it was applied (2026-11-06 07:54Z): one run with one one-shot `chifor` token (`write:repository,write:user`). It
first tested a throwaway private repository with the rule shape of `relay`. With the flag on, the owner's `force_merge`
got 405. With it off, a whitelisted non-admin's `force_merge`, a non-whitelisted writer's `force_merge` and the
owner's plain merge each got 405, and the owner's `force_merge` got 200. A second fixture the same day tested the check
order: a repository admin outside the whitelist got 405 on `force_merge`, and with only the whitelist changed the same
admin got 200. The first run then sent seven `PATCH`es holding only
`block_admin_merge_override` and read every rule back: nothing else had changed. `dsh-team-conductor` followed at 08:28Z with one more `PATCH`.
That run read back that repository's rule alone, and only the flag had changed. The fixture was deleted, and the token
was deleted and then answered 401. Snapshots of the rules of all 14 repositories that have any (the 11 above and the
archived `agentforge`, `agentforge-platform` and `agentforge-playground`), before and after, are in
`kubernetes/infra/_out/gitea-protection-20261106/` (gitignored, on the workstation only). The `after` file for `dsh-team-conductor` is
from 08:28Z, with the flag off. To undo it on one repository,
`PATCH` `{"block_admin_merge_override": true}` to `branch_protections/main` with a one-shot token.

## The merge rule of `cchifor/ailab` `main`

**Owner decisions, 2026-12-26: only the owner and the two review bots merge, and only with green tests. Only the owner pushes
to `main` directly. Prepared, not applied yet.** One part was proposed after those decisions, so the question to the owner names
it by itself: only an approval of these three accounts counts.

Record the run (time, token name, the diff of step 4) here when it is done, and correct every place that still gives the push
whitelist of ailab `main` as `chifor` and `gitea_admin`. `git grep -n 'push whitelist' -- docs ansible` finds them. On 2026-12-26
they were `dsh.md` and a comment in `ansible/roles/pr_reviewer/defaults/main.yml`; ADR 0019 records an older time and stays.

"Before" was read from Gitea's database on 2026-12-26, 09:08Z. The rule had not changed since 2026-09-01.

| | Before | After `scripts/owner-ops/ailab-main-merge-rule.ops` |
| --- | --- | --- |
| Who may merge a pull request | every account with write access (merge whitelist off) | `reviewer-claude`, `reviewer-codex`, `chifor` |
| Who may push to `main` directly, with no approval and no test | `chifor` and `gitea_admin` | `chifor` |
| Required checks | none | `manifests`, `rules-lint` and `script-tests` must have reported and passed; every other pull-request check that reported must have passed too |
| Who may merge over the rule (`block_admin_merge_override` `false`) | every repository admin: `chifor`, `gitea_admin`, `org-ops-bot` | `chifor` |
| Whose approval counts | that of every account with write access | that of `reviewer-claude`, `reviewer-codex` or `chifor` |
| One approval is enough, a new push dismisses it, no protected file patterns, no bypass list | | not in the call, so unchanged |

**When it runs.** On the owner's go, and only when two things are on `main`:

- **The tests of the applier path:** `test_tofu_controller.py`, `test_relay_agent_iac_manifests.py` and
  `test_relay_agent_plan_review.py`. "Green tests" says no more than the tests on `main` do.
- **The start of the checks for the automation's own pull requests,** in `scripts/gitea-owner-merge.sh`. Without it, that script
  would wait for checks that never start (see "A job's own status" below).

The first file is there since #2693. The rest comes with the agent-VM automation (relay#1051). This checks it:

```bash
git fetch origin
for t in test_tofu_controller test_relay_agent_iac_manifests test_relay_agent_plan_review; do
  git cat-file -e "origin/main:scripts/tests/$t.py" 2>/dev/null && echo "there: $t"
done
git grep -q '^start_checks() {' origin/main -- scripts/gitea-owner-merge.sh && echo "there: the start of the checks"
```

**It must print four lines. With fewer, do not run the act.** On 2026-12-26 it printed one, `there: test_tofu_controller`.

**Why these checks.** Gitea waits without end for a required check that nothing reports.

- The three named workflows have no path filter. They reported on each of the last 225 pull requests merged into `main`
  (2026-12-18 to 2026-12-26). A pull request with a skip mark in its title or in its last commit message (`[skip ci]`,
  `[ci skip]`, `[no ci]`, `[skip actions]` or `[actions skip]`) gets none of them (`services/actions/notifier_helper.go`,
  line 280): take the mark away and push a commit without it. One that a job token opened gets none either (below).
- Eleven more workflows run only when their paths change; 40 of those 225 pull requests had one or more of them. They are
  covered by the fourth entry, the pattern `* (pull_request)`: Gitea takes every check it matches, and all of them must be
  green. The three named checks match it on every pull request, so it never waits by itself.
- A summary job would do the same for more. `needs:` works only inside one workflow, so the job would hold a runner while it
  polls the others, for as long as `script-tests` takes (median 32 minutes). The pattern costs no runner time.
- Gitea 28.4.0 posts `skipped` for a workflow that a path filter left out when its check is required, so after the act a pull
  request also lists the eleven as skipped. Skipped counts as passed for Gitea, for `gitea-owner-merge.sh` and for the
  packaged reviewers (0.3.5).

**A job's own status is never a required check.** The agent-VM automation (relay#1051) will open pull requests with its job
token. Gitea starts no workflow for those (`services/actions/notifier_helper.go`, line 120), so the job tests its change first and
then posts one status itself: `relay-agent-automation / checks run before this commit was proposed`.

- **That name matches none of the four entries,** because it does not end in ` (pull_request)`. Gitea's rule neither waits for it
  nor counts it, green or red.
- **So such a pull request waits:** its three named checks are missing. They start when an account that is not the job's closes
  and reopens it, or pushes to it. `gitea-owner-merge.sh --execute` will close and reopen it by itself (see "When it runs"); who
  merges in the web UI does it there. That is wanted: a job must not vouch for its own change. Do not add its status to the
  rule or to `required-contexts-ailab.txt`, and let no job post a name that ends in ` (pull_request)`.
- **A test holds a copy of the name above.** As soon as `scripts/relay_agent_forge.py`, which posts the status, is on `main`, the
  same test compares the copy with the name in that file.
- **The pattern can hold a pull request, never pass one.** A red or pending status under a name that ends in ` (pull_request)`
  makes Gitea refuse the merge, until it turns green or the owner merges over the rule. A green one stands in for none of the
  three. For the review bots and for `gitea-owner-merge.sh` any red or pending status holds the pull request, whatever its
  name, the job's own too. That is so today, with or without this rule.
- **Open the three runs behind the checks before you approve or merge a pull request of the automation.** The green marks alone
  are no proof.

**What changes for whom.** Of the 225 merges, the review bots made 136, `chifor` 83 and `workstation-bot` 6.

- **The review bots:** nothing. They already wait for every reported check.
- **Renovate:** nothing. It does not merge by itself; the bots merged 32 of its 37 pull requests and the owner 5.
- **`workstation-bot`, the dev-worker bots and every other writer** can no longer merge. A session on the workstation uses
  `scripts/gitea-owner-merge.sh`, which merges as `chifor`.
- **`gitea_admin` and `org-ops-bot`** lose the merge, the merge over the rule and, for `gitea_admin`, the direct push. No commit had
  reached `main` outside a pull request since 2026-09-26, so nothing is known to use that push.
- **The owner** merges a green, approved pull request as before. In an emergency (CI down, a red check, no approval) the
  owner merges from the web UI over the rule, or with `"force_merge": true`: `chifor` is on the whitelist and
  `block_admin_merge_override` is `false`. `gitea-owner-merge.sh` is not the emergency path: it wants both bots' approval
  and green checks. The override is `chifor`'s alone only while neither review bot is a repository admin; step 1 checks it.
- **If `chifor` cannot log in,** run the rollback below; it does not depend on that login. If it cannot run either:
  § "Break-glass (B0)".
- **Approvals:** one from another account stays visible as a review and no longer counts for the merge.
  - Gitea marks an approval as official when it is written (`models/issues/review.go`, line 485), and later counts the marks
    (`models/issues/pull.go`, line 770). So one from before the act keeps counting until a push dismisses it, the pull request
    gets another target branch, or the same account reviews again. After the rollback the same holds the other way round.
  - Gitea's own signing of merges with `MERGES: approved` counts the same marks (`services/asymkey/sign.go`, line 327).
  - Nothing is known to rest on another account's approval. Read on 2026-12-26: 20 pull requests, among them all 11 that
    `workstation-bot` merged since 2026-11-28. Only the two review bots had approved them, and nobody else had written a review.

**What the call sends, and what it must not touch.** Nine fields. Three of them are the push rule: `push_whitelist_usernames`
is the new list, and `enable_push` and `enable_push_whitelist` go along with the value they already have. So the call cannot
leave `main` open to every writer, even if one of the two was changed after the read-out. Gitea leaves a field alone that is
not sent, with the exceptions below. The first five rows do not apply to these nine fields. The last five do, and are
covered: step 1 wants the bypass lists empty and shows the lists that are replaced, step 4 looks for a dropped name, in step 3
nobody else edits the rule, and a test holds the names of the fields. Read the table before you add a field or write another
`PATCH` (Gitea 28.4.0; the lines are of `EditBranchProtection` in `routers/api/v1/repo/branch.go`, the fields of
`EditBranchProtectionOption` in `modules/structs/repo_branch.go`, line 119):

| Sent | What it also changes, without an error | Where |
| --- | --- | --- |
| `enable_push: false` | `enable_push_whitelist` and `push_whitelist_deploy_keys` become `false` | 895 to 898 |
| `enable_push: true` with `enable_push_whitelist: false` | `push_whitelist_deploy_keys` becomes `false`, and every writer may push | 902 to 904 |
| `enable_push_whitelist` or `push_whitelist_deploy_keys` without `enable_push: true` (the second also without `enable_push_whitelist: true`) | Nothing at all: the field is ignored, and the answer is still 200 | 894, 901, 907 |
| `enable_force_push: false` | `enable_force_push_allowlist` and `force_push_allowlist_deploy_keys` become `false` | 916 to 919 |
| `enable_force_push: true` with `enable_force_push_allowlist: false` | `force_push_allowlist_deploy_keys` becomes `false` | 923 to 925 |
| `enable_bypass_allowlist: false`, or anything while it is off | `bypass_allowlist_usernames` and `bypass_allowlist_teams` become empty | 1139 to 1142 |
| any list | The list is replaced whole. `[]` empties it; `null` counts as not sent | 952, 1005 and on |
| a list of users that differs from today's | A name without write access is dropped; from `approvals_whitelist_username`, a name that cannot read pull requests. A name that does not exist is refused (422) | `models/git/protected_branch.go`, 497 to 545 |
| anything | The whole row is written back as it was read at the start of the call, so a second change at the same moment is lost | the same file, 470 |
| a field that Gitea does not know, such as `approvals_whitelist_usernames` with an `s` | Nothing at all: it is ignored, and the answer is still 200. With `enable_approvals_whitelist` on and an empty list, no approval counts | `modules/structs/repo_branch.go`, 141 |

For a repository that a user owns, and not an organization, every `PATCH` also empties the team lists (line 1072). `cchifor` is an
organization.

**1. Before the act: read the rule again.** The API shows it to repository admins only, so read it from the database. From the
main checkout on the workstation (Git Bash or WSL), on an up-to-date `main`:

```bash
OUT=kubernetes/infra/_out/ailab-merge-rule; mkdir -p "$OUT"      # gitignored
readout() {
  local db; db=$(kubectl --context admin@ai -n databases get pod -l cnpg.io/cluster=infra-pg,cnpg.io/instanceRole=primary -o name)
  kubectl --context admin@ai -n databases exec -i "$db" -c postgres -- psql -U postgres -d gitea -tA -v ON_ERROR_STOP=1 -f - \
    < scripts/owner-ops/ailab-branch-rules-readout.sql
}
readout > "$OUT/before.txt" && cat "$OUT/before.txt"
```

Empty means that nothing follows the second `|`. **If a line differs, stop and tell the owner:** the rule is not the one this
act was written for. The lines marked * are not named in the record of 2026-12-26; look at them for the first time here. A line
that is not in the table serves only the comparison of step 4.

| Line | Must show | Why |
| --- | --- | --- |
| `branch_name` | `main`, and no second rule with a pattern that matches `main` * | The call names the rule `main`, and Gitea applies only the first rule that matches |
| `enable_merge_whitelist`, `merge_whitelist_user_i_ds` | `false`, empty | The rollback restores exactly this |
| `merge_whitelist_team_i_ds` | empty * | The call does not send it. A team listed there could merge as soon as the whitelist is on |
| `enable_status_check`, `status_check_contexts` | `false`, empty | The call replaces the list whole |
| `can_push`, `enable_whitelist`, `whitelist_user_i_ds` | `true`, `true`, the ids of `chifor` (3) and `gitea_admin` (its `account` line), in any order | The rollback restores exactly this |
| `whitelist_team_i_ds`, `whitelist_deploy_keys`, `can_force_push` | empty, `false`, `false` * | More ways to push directly. The call does not send them, so with another value "only the owner pushes" would not be true after it |
| `unprotected_file_patterns`, `protected_file_patterns` | empty, empty | The first lets every writer push a file that matches it |
| `block_admin_merge_override` | `false` | With `true` the owner could not merge past a missing or red check |
| `enable_bypass_allowlist`, `bypass_allowlist_user_i_ds`, `bypass_allowlist_team_i_ds` | `false`, empty, empty | An account on that list which may merge could skip the checks. While it is off, any `PATCH` clears both lists |
| `required_approvals`, `dismiss_stale_approvals` | `1`, `true` | As read on 2026-12-26 |
| `enable_approvals_whitelist`, `approvals_whitelist_user_i_ds` | `false`, empty * | The rollback restores exactly this. The switch was read on 2026-12-26, the list was not |
| `approvals_whitelist_team_i_ds` | empty * | The call does not send it. The approvals of a team listed there would count too |
| `block_on_rejected_reviews`, `block_on_official_review_requests`, `block_on_codeowner_reviews`, `block_on_outdated_branch`, `require_signed_commits` | `false` | As read on 2026-12-26 |
| `account` lines of `reviewer-claude` and `reviewer-codex` | `access 2` (write), no `site admin` * | With 3 (admin) or more, that bot could merge past a red check, as the owner can. The other `account` lines are the accounts with admin, which can change the rule itself: `chifor`, `gitea_admin` and `org-ops-bot`, and no other |

**2. Dry run.** It checks the files and prints the plan; it calls nothing:

```bash
scripts/gitea-owner-op.sh scripts/owner-ops/ailab-main-merge-rule.ops
```

It must print one call: `PATCH /repos/cchifor/ailab/branch_protections/main` with the keys `enable_merge_whitelist`,
`merge_whitelist_usernames`, `enable_status_check`, `status_check_contexts`, `enable_push`, `enable_push_whitelist`,
`push_whitelist_usernames`, `enable_approvals_whitelist` and `approvals_whitelist_username` (without an `s`: Gitea's name).

**3. The act** (the owner's go, then the operator). Nobody else edits the rule in these minutes:

```bash
scripts/gitea-owner-op.sh scripts/owner-ops/ailab-main-merge-rule.ops --execute
```

HTTP 404 means that no rule is called `main`; nothing was changed.

**4. After the act.**

```bash
readout > "$OUT/after.txt" && diff "$OUT/before.txt" "$OUT/after.txt"
scripts/gitea-api.sh GET /repos/cchifor/ailab/branches/main
```

- The diff must hold eight lines and no other: `enable_merge_whitelist`, `merge_whitelist_user_i_ds`, `enable_status_check`,
  `status_check_contexts`, `whitelist_user_i_ds`, `enable_approvals_whitelist`, `approvals_whitelist_user_i_ds` and `updated_unix`.
  (`can_push` and `enable_whitelist` were sent with the value they had.)
- `merge_whitelist_user_i_ds` and `approvals_whitelist_user_i_ds` must have three ids each, 47 (`reviewer-claude`), 48
  (`reviewer-codex`) and 3 (`chifor`), and `whitelist_user_i_ds` only 3. Gitea drops a user without the access from a list
  without an error. If 3 is missing in one of them, roll back at once. If 47 or 48 is missing, that bot has lost its access and
  can no longer merge, or its approval no longer counts: give the access back and run the act again, or roll back.
- The second command runs as `workstation-bot`. It must show `enable_status_check` `true`, the four contexts,
  `required_approvals` still 1, `user_can_push` `false` and `user_can_merge` **`false`** (`true` before). Do not test a refusal
  with a real merge or push: if the rule were wrong, it would go through.
- Then watch the next bot merge and the next Renovate pull request go through.

**Rollback.** The same nine fields as they were: merge whitelist, checks and the list of approvers off and empty, `chifor` and
`gitea_admin` on the push whitelist. Then step 4 again: against `before.txt` only `updated_unix` may differ, and the order of the
two ids in `whitelist_user_i_ds`. For one stuck pull request, use the owner's override instead.

```bash
scripts/gitea-owner-op.sh scripts/owner-ops/ailab-main-merge-rule-rollback.ops             # dry run
scripts/gitea-owner-op.sh scripts/owner-ops/ailab-main-merge-rule-rollback.ops --execute
```

**Renaming, removing or splitting one of the three workflows or its job** needs this act again (a matrix gives every part its
own name). The old name never reports on that pull request, so the bots cannot merge it. Change `ailab-main-merge-rule.json`,
`required-contexts-ailab.txt` and the tests in the same pull request (the tests fail until you do), let the owner merge it with
the override, then run steps 1 to 4 from `main`. Step 1 then shows the lists of the first act. Pull requests opened before the
change must merge `main` in to report the new name. In that run step 4 shows two lines only, `status_check_contexts` and
`updated_unix`. To go back, do not use the rollback file, which takes the whole rule away: revert the pull request that renamed
the job, let the owner merge that with the override too (the live rule still wants the new name), and run the act again.

**What the rule does not do.** It stops mistakes. It replaces neither the review nor care about who gets write access.

- **The owner's direct push:** Gitea looks at the merge whitelist, the approvals and the checks only when an account may not push. So
  what `chifor` pushes to `main` meets none of them.
- **A repository admin can change the rule;** step 1 lists them.
- **A green mark is a result, not its proof.** The run behind it is. If in doubt, open it.
- **A pull request can change the tests that judge it.** The diff shows it, and the review has to catch it: look twice at a change
  of `.gitea/workflows/` or of a test.
- **One approval** of one of the three accounts is still enough for Gitea. The review bots and `gitea-owner-merge.sh` want both
  bots' approval, with or without this rule.

**What has been tried** (2026-12-26). Not on the forge: on a throwaway Gitea 28.4.0 with PostgreSQL 17, a rule like the one above
and test accounts of the same names.

- The act changed the eight columns above and no other, the rollback only `updated_unix`, by the read-out of step 1.
- On a second rule with everything on (teams, deploy keys, force push, bypass list), both bodies changed only what they send.
  The partial updates of the table did there what it says. Read from the source and not tried: a bypass list that is already
  off, a second change at the same moment, and the team lists of a repository that a user owns.
- After the act `gitea_admin`, `org-ops-bot` and a member of a team with write could not push, `chifor` could, and not by force. A
  green pull request was refused (405) to `workstation-bot`, `org-ops-bot` and `gitea_admin`, also with `force_merge`, and merged
  for a review bot. With a red check, `force_merge` was refused to a review bot and went through for `chifor`.
- The job's own status behaved as written above; it was posted by hand there, not by a job. The agent-VM work tried the rest on
  a throwaway Gitea 28.4.0 of its own: a pull request that a job token opened had no check; closed and reopened by another
  account with write access, its checks started at the same commit and the approval still counted; closed and reopened with
  the job's token, nothing started. Not yet seen on this forge.
- The names in the rule are the ones that Gitea made of the workflow files of this repository, and it posted `skipped` for
  two filtered ones once the rule was on.
- The pattern `* (pull_request)` matched names with a slash. With the three named checks green, a review bot's merge was refused
  (405) while `runner-scripts / runner-scripts (pull_request)` was pending or failed, and went through when it was skipped. A
  failed `script-tests / script unit tests (push)` did not count.
- The list of approvers, with green checks: an approval given after the act by `chifor` or a review bot counted, one by another
  writer, `org-ops-bot` or `gitea_admin` did not (405). One that another writer had given before the act still counted. It no longer
  did after a push, after another target branch and back, or after the same account had reviewed again.
- With Gitea's signing on (`MERGES: approved`), it signed the merges with a counted approval, the one from before the act too. It
  did not sign the merge that `chifor` forced without one.
- `GET` on the rule gives the list back as `approvals_whitelist_username`, and `[]` where there is no team. A `PATCH` with
  `approvals_whitelist_usernames` answered 200 and changed nothing. With the switch on and the list empty, no approval counted.

## Owner operations are automated (ruling R13)

The plan's default for owner actions (D11 (a): the owner acts in the web UI) was superseded on 2026-10-07 by the
owner's instruction: "The overall process must be automated, do not get me involved unless there is a complex
issue." Owner-only operations therefore run from the workstation's session, with a token for `chifor` minted
inside the Gitea pod through cluster-admin `kubectl exec`, used for one operation and deleted from the database
at once. What bounds it: both reviewer bots must approve the exact head, the gate below must pass before anything
is minted, the token lives for seconds, and `GiteaOwnerTokenStanding` fires if a `chifor` token survives 4 hours.

### Which operations

- **Merging a PR that touches owner-protected files.** The bots approve it, but their merge (and
  `workstation-bot`'s) is refused with HTTP 405 "Changed protected files".
- **Posting `approve-pin <head sha>`** on a platform PR whose `CI / owner-ack` check is red, then re-running it.
  `dev-worker-bot` may also acknowledge (see the identities table); the owner automation does it when the
  owner-ack rules in platform `docs/runbooks/owner-ack.md` say the worker must hold.
- **Other owner-only calls**: repository settings, collaborators (Renovate onboarding), topics, branch
  protection, Actions secrets. They run from an ops file through `scripts/gitea-owner-op.sh` (§ "Other owner
  operations" below).

### The procedure: `scripts/gitea-owner-merge.sh`

```bash
# from an ailab checkout on the workstation (kubectl context admin@ai, workstation-bot in the credential helper)
scripts/gitea-owner-merge.sh platform 2138 8f9c07439418a66197025f5685a51b948ef191af             # dry run
scripts/gitea-owner-merge.sh platform 2138 8f9c07439418a66197025f5685a51b948ef191af --execute
scripts/gitea-owner-merge.sh platform 2149 8a8daed88aa05197de65bfd2d97af00aa740f250 --approve-pin --execute
```

Give the PR's full 40-hex head sha, the one the bots approved: the script never merges anything else.
`--base <branch>` names the base the PR must target. It defaults to `main`; for `relay` only it may be a release
line `release/v<major>.<minor>` (see "Relay release PRs" below). A PR whose live base differs is refused, in a dry
run and an `--execute` run alike, so the two judge the same base when given the same arguments.

**It is a dry run unless `--execute` is given** (`--dry-run` says so explicitly). A dry run makes one pass of the
gate below, prints what it would do (mint, `approve-pin`, which run it would re-run, merge), and exits: no
kubectl call, no token, no comment, no re-run, no merge, no waiting. Always run the dry run first, and add
`--execute` only when the operation is due: inside its rollout window, with the `rollout-freeze` issue open
when platform `owner-ack.md` requires one.

1. **Gate, with no owner credential** (routine reads as `workstation-bot` through `scripts/gitea-api.sh`):
   - the PR is open, not merged, not a draft or `WIP`, its head is still the given sha, and its base is the
     `--base` (`main` unless given). This is checked on every gate pass;
   - `reviewer-claude`'s and `reviewer-codex`'s latest non-dismissed review at that head is `APPROVED`;
   - every pattern in `scripts/owner-ops/required-contexts-<repo>.txt` matches a context that passed (success or
     skipped) in the **combined** status (`/commits/<sha>/status`, read page by page; the raw `/statuses` list
     pages unreliably past 250 entries), and no context at the head failed or is pending. `force_merge`
     bypasses every branch-protection check, so this gate is the only check left;
   - the live protection of the `--base` branch (`GET /repos/cchifor/<repo>/branches/<base>`, readable without
     admin; the slash in `release/v0.26` goes as is) requires no context the file lacks. It is read once, before
     the first gate pass. A release line must also read `protected: true`, which the image signer requires
     (`scripts/relay-image-sign.py`). A repo without a contexts file is refused;
   - into a release line only: the PR is a release PR for it, and its release contexts succeeded (§ "Relay release
     PRs" below);
   - for `platform` only, the W8 fleet-pin hold (§ "The W8 fleet-pin hold" below).

   A head that a workflow pushed with its own token has no pull request check at all, because Gitea starts no workflow for
   that token: a pull request of the author `gitea-actions`, or a person's whose last commit a workflow made
   (`scripts/relay_agent_forge.py`). With `--execute` the script closes and reopens it once, as
   `workstation-bot`, which starts the real checks at the same head; the dry run only says so. If the pull request cannot be
   reopened after three tries, the script says that it is CLOSED. Look first for a newer pull request of the same branch: the
   automation opens one when it finds none open, and the forge then refuses to open the old one. Go on with the newer one;
   without one, reopen it by hand and start again.

   While contexts are pending or missing, it waits (default 120 polls of 30 s) and re-runs the whole gate on
   every poll, still with no credential. A failed read is retried on the next poll; three failures in a row
   stop the run.
   A bot's latest review at the head counts, whatever its type: a later COMMENT review (`verdict=findings`)
   refuses, exactly as it stops the bots' own merge (`reviewbot.py`, `persona_verdicts`).
2. **Owner operation**, with `--execute` only. Only then is a token minted (`owner-op-<repo>-<pr>-<purpose>-<utc>`, scopes
   `write:issue,write:repository`). It lives in a shell variable and reaches curl only on stdin
   (`curl -q --proto =https --max-redirs 0 -H @-`), so it is never in a process argument or the output.
   - Merge: a plain merge first; `force_merge` only after Gitea's "Changed protected files" refusal, and only
     when a fresh read of the PR says its base is `main`. Any other refusal stops (exit 4). Into a release line,
     never `force_merge`: that refusal stops too (exit 4).
   - **The merge is not bound to the base.** Gitea's merge API has no expected-base condition: `head_commit_id`
     pins only the head. A PR retargeted at the wrong moment could therefore be merged into another branch. The
     script narrows that window to one read and one POST. Right before each merge POST, the `force_merge` retry
     included, it reads the PR again and requires the expected base and the given head (into a release line, also
     a release PR); otherwise it stops (exit 4) with nothing merged. After the merge it reads the PR back and stops
     with exit 7 if the merge landed on another base or head. The same residual window has always existed on the
     `main` path.
   - **Reads after the mint have a deadline.** The re-reads and the read-back each run under `timeout(1)`,
     `OWNER_MERGE_HELD_READ_SECONDS` (default 60 s), so a stalled forge cannot hold back the revocation. A re-read
     with no answer refuses the POST (exit 4). A read-back with no answer, a failed read-back, or one that does not
     read as merged, leaves a merge that answered HTTP 200 unverified (exit 8). An `--execute` run refuses to start
     without a working `timeout(1)` (Git Bash and Linux ship the GNU coreutils one).
   - `--approve-pin`: if `CI / owner-ack` failed and nothing else did (`CI / ci-gate` aggregates it), token 1
     posts `approve-pin <head>`, re-runs the failed jobs of the owner-ack run, and is deleted. The script then
     waits with no token until every context passes; token 2 does the merge. If owner-ack fails again after
     the re-run, it stops. If owner-ack is already green, no pin is posted.
3. **Revocation.** A trap on EXIT, INT, TERM and HUP deletes the token by name on the infra-pg primary
   (found by label, not by pod name). Further signals are ignored while it does. The script then proves the token is dead: it is gone from the database,
   and its next use answers HTTP 401. It also prints the names of the tokens `chifor` still holds.

What an `--approve-pin` run prints. This is platform #2149 on 2026-10-07; that run was unintended (see the
incident below), but the output shows the real flow:

```
gate passed except owner-ack (run 71276): reviewer-claude=APPROVED reviewer-codex=APPROVED; required: CI / ci-gate*=failed, ... owner-ack=failed; 75 contexts
owner token owner-op-platform-2149-pin-20261007172108 minted
approve-pin 8a8daed88aa05197de65bfd2d97af00aa740f250 posted
re-ran the failed jobs of run 71276 -> HTTP 201
owner token owner-op-platform-2149-pin-20261007172108 deleted: next use -> HTTP 401; chifor tokens now: cc-admin-20260913
gate passed: ... CI / ci-gate*=ok, ...; owner-ack=ok; 75 contexts
owner token owner-op-platform-2149-merge-20261007172148 minted
plain merge -> HTTP 200
owner token owner-op-platform-2149-merge-20261007172148 deleted: next use -> HTTP 401; chifor tokens now: cc-admin-20260913
MERGED cchifor/platform#2149 as f6b487ccc9b7dc7edf35133f8a59443df2c0ddc0
```

| Exit | Meaning | Do |
| --- | --- | --- |
| 0 | Merged; the merge commit is printed. In a dry run: the gate passes now. | Verify the rollout the change drives. |
| 2 | Bad input, or no contexts file for the repo. | Fix the call, or add the file (below). |
| 3 | Refused by the gate. Nothing (more) was minted. | Read the reason: head moved, a bot did not approve, a check failed or never went green, or the contexts file is stale. Fix that, then run again. |
| 4 | The owner operation failed (mint, pin, re-run or merge refused). The token was deleted. | Read the HTTP status and body it printed. |
| 5 | **The deletion was not confirmed.** If the merge had answered HTTP 200, it also says plainly that the merge SUCCEEDED and its destination is UNVERIFIED (the read-back is skipped). | Delete the token now: on the infra-pg primary, `delete from access_token where name='<name>';` in database `gitea`. Then list the `chifor` tokens again. `GiteaOwnerTokenStanding` is silenced until B6 (see Alerts), so nothing else will flag it. After a SUCCEEDED merge, also check as for exit 8. |
| 6 | Dry run only: checks are still pending or missing. | Wait, or let an `--execute` run do the waiting. |
| 7 | **Merged, but the PR reads back with another base or head than expected** (it was retargeted between the last read and the merge POST). The token was deleted. | Inspect that merge now (the `MISMATCH` line names the merge commit and where it landed) and revert it if it is wrong. |
| 8 | **Merged (HTTP 200), destination UNVERIFIED**: the read-back failed, had no answer in time, or did not read as merged. The token was deleted. | Read the PR now (`scripts/gitea-api.sh GET /repos/cchifor/<repo>/pulls/<pr>`): check `merged`, `base.ref` and `merge_commit_sha`, and treat a wrong base as exit 7. |

Rules:

- **Never run the script against the live forge to test it.** A "read-only" check is the dry run and nothing
  else. Its no-mint guarantee is covered by `scripts/tests/test_gitea_owner_merge.py`. Those tests run against
  fakes, and they abort before the script starts unless `kubectl`, `curl` and `git` resolve to the fakes.

- Never hold an owner token across a wait. Never mint one by hand for an operation this script covers.
- Run one invocation per PR at a time. Stopping a task does not always kill its child processes: after you stop
  one, check for leftover `gitea-owner-merge.sh` processes and kill them. On 2026-10-07 a leftover loop minted
  a second token for an already merged PR. The gate now refuses merged PRs.
- Around rollout windows, follow platform `owner-ack.md` (a `rollout-freeze` issue before a window's first
  merge). One gatekeeper-rolling change per day.
- A contexts file lists the required status contexts of `main`, one glob per line (`#` comments). Update it in
  an ailab PR when the protection changes; the drift check refuses until you do. `ailab`'s file lists what its merge
  rule requires (§ "The merge rule of `cchifor/ailab` `main`"), also before that act has run. `relay`'s file also covers
  its release lines (the `release/*` rule, `scripts/owner-ops/relay-release-protection.json`): on 2026-12-21 `main` and
  `release/v0.26` both required only `Verify / verify (pull_request)`.

### Relay release PRs

Relay cuts a release as a PR from `prepare/vX.Y.Z` into the protected `release/vX.Y`. The image signer
(`docs/runbooks/relay-image-signing.md`) signs only a tag on the merge commit of such a PR: merged by a review bot
or the owner, both bots approving its final head, the head as the merge's second parent, and a real merge commit
(no squash or rebase).

Release PRs normally merge through the review bots. This script is the fallback when they have not: the operator
owner-merges the release PR with it. Name the release line with `--base`; it is allowed for `relay` only:

```bash
scripts/gitea-owner-merge.sh relay <pr> <full head sha> --base release/v0.26            # dry run
scripts/gitea-owner-merge.sh relay <pr> <full head sha> --base release/v0.26 --execute
```

Without `--base`, the expected base is `main` and a release PR is refused. Into a release line the gate checks
what it checks for `main`, and more:
- both bots approved the exact head, and no context at the head failed or is pending;
- the release line's own protection is checked against the contexts file, and it must read `protected: true`;
- the PR is a release PR for that line: its head ref is `prepare/vX.Y.<patch>` with the line's own `X.Y` (a
  `prepare/v0.27.1` PR into `release/v0.26` is refused, and so is any other branch). The re-read right before the
  merge POST checks this again;
- every pattern in `scripts/owner-ops/release-contexts-relay.txt` matches a context that is PRESENT at the head
  with status `success`. Today that is `Publish Relay release / release (pull_request)`, the release workflow's
  dry run. Branch protection does not require it, so this file does. While it is missing or pending the script
  waits (within the usual budget; a dry run exits 6). Skipped, failed or errored refuses (exit 3).

The merge is the same plain `Do: merge` merge commit, with the base re-read before the POST and read back after
it (see "The merge is not bound to the base" above). It never uses `force_merge` here: a release that changes the
rule's protected files (Relay's signing-key list and cosign verifier) stops with exit 4 and goes to the owner.

### The W8 fleet-pin hold (ailab#2191)

Platform program-cutover PCO-07 / W8-A3 (approved by the owner on 2026-12-07) requires an automatic fleet-pin
hold. It is active from before T15 merges through T29, the single W8 fleet pin. The script enforces it, because
the owner's `approve-pin` and the owner merge of a platform PR both run through it.

- **State:** `scripts/owner-ops/w8-fleet-pin-hold.json`, read from ailab `main` through the API and never from
  your checkout, so a stale checkout cannot miss an activation. It is read on every `platform` run, with or
  without `--approve-pin`, dry runs included: before the first gate pass and again right before each mint, so
  an activation that lands during a wait still stops the run. `armed` and `released` log one line
  (`fleet-pin hold: ailab#2191 is armed: no hold on fleet pins`) and change nothing.
- **While `active`:** every fleet pin line the PR changes or adds must carry its provenance,
  `# platform main @ sha-<40 hex>`. That covers `deploy/helm/values/providers/ailab.yaml` and every file under
  `deploy/components/`, diffed from the PR's merge base to its head. The commit must be `frozen_main` or an
  ancestor of it (`commits?sha=<sha>&not=<frozen_main>` answers an empty list), or be listed in `allow`. The PR
  numbered `fleet_pin_pr` is exempt from that commit rule only. A changed pin line without a full 40-hex
  provenance is refused, in that PR too.
  A fleet pin line is a platform image digest outside a comment: a `registry.chifor.me/strive/...@sha256:`
  reference, a `digest:` value in `ailab.yaml`, or a digest on a line with the provenance marker. Third-party
  digests (rclone, postgres, busybox, the hatchet chart) and pin lines the merge base already has do not count.
- **The digest must be the image its provenance names.** The comment alone is not trusted, because a new
  digest could keep an old comment. For each changed digest, the gate reads `registry.chifor.me` anonymously:
  the manifest (the linux/amd64 child of an index), then its config blob. Each answer must hash to the digest
  that names it. The config label `org.opencontainers.image.revision` must equal the line's provenance sha. A
  mismatch, a missing label, or a registry that does not answer refuses (fail closed). This applies to
  allow-listed commits and to the `fleet_pin_pr` PR too. A values digest's image is its `image:` block's `registry` and `repository` when
  set, else `registry.chifor.me/strive/<top-level key>` (`keycloakSync` is `keycloak-realm-sync`), as in
  platform's `pin_bump.py`.
- **A changed platform image reference must be a digest.** The gate refuses any of these:
  - a `<host>/strive/...` reference without `@sha256:`, such as a tag;
  - in `ailab.yaml`, an `image:` value other than `{ digest: "sha256:..." }`;
  - in `ailab.yaml`, an `image:` block's `tag`, `repository` or `registry`, or a `digest` that is not a digest;
  - digest pins of a repository removed without as many added, for example a pin replaced by
    `SET-BY-RENDERER` or deleted. A pin moved to another file is not a removal.

  A deleted file is not read, so the pins in it are not counted.

  A platform reference is `strive/<name>` after any registry host, or after none at all:
  - the host can be a dotted name or IP, `localhost`, or a name with a port, in any case;
  - with no host, the image comes from Docker Hub, so it never verifies;
  - the reference is seen in quoted values, list items, flow mappings, JSON strings and scalar continuations;
  - a `#` inside quotes is not a comment.

  A tag next to a digest (`:latest@sha256:...`) is a digest pin: it needs its provenance and the label match
  like any other.
- A refusal exits 3 with nothing minted, and names each held line as `file:line`, its sha and the rule. The
  rule's own tests are in `scripts/tests/test_fleet_pin_hold.py`; they run offline against a fake forge and a
  fake content-addressed registry.

Each change below is an ailab PR to the JSON file, reviewed and merged like any other. Record each one as a
comment on ailab#2191.

1. **Activate** when dev-worker-3 reports T15 (platform#3434) approved and green, before T15 merges. If an
   earlier W8 deletion PR would merge first, activate before that merge instead. Set `"state": "active"` and
   `"frozen_main"` to the head of platform `main` at that moment
   (`bash scripts/gitea-api.sh GET /repos/cchifor/platform/branches/main`, its `commit.id`). T15 merges only
   after the activation is on ailab `main`. Then dry-run an open pin PR to see the verdict.
   `fleet_pin_pr` and `allow` stay empty at activation: a pin whose images are built from `frozen_main` or an
   ancestor passes on that alone (fleet pin 31, platform#3468, built from `6aa450cb`, an ancestor of the
   2026-12-08 frozen point `595c281e`, with all 14 revision labels matching). `fleet_pin_pr` is set only for T29
   (step 3), and `allow` only for a reviewed exception (step 2).
2. **Allow an exception**, such as a W7-compatible fix built after the frozen point: add
   `{"sha": "<40-hex platform commit>", "reason": "...", "approved": "<date> <who>"}` to `allow`. The PR's review
   is the approval.
3. **Designate the W8 fleet pin:** set `"fleet_pin_pr"` to the T29 platform PR number, and `"fleet_pin_head"` to
   the 40-hex head the owner approved, or the head that meets the conditions the owner pre-authorized. Record on
   ailab#2191 which one it is: the owner's words, where they were given, and the evidence for each condition at
   that head. The PR may then pin images built after the frozen point, at that head only: a later push to it is
   judged like any other PR until a reviewed change moves `fleet_pin_head`. Each changed digest in it must still carry its provenance and match its image's
   revision label, and each changed reference must be a digest. Every other gate (both bots at the head, every
   required context) still applies to it.
4. **Release** at T29's merge: set `"state": "released"` and keep the other fields as the record. When the release is
   taken before T29 merges (2026-12-11, for #3538), also record `"release"`: `at`, `by`, `reason`, `for_pr` and
   `for_head`. The gate then still refuses `for_pr` at any other head; every other PR is OFF. Record the
   evidence on ailab#2191 and close it.

**The sweep (detective control).** `scripts/fleet-pin-sweep.sh [--since <sha>]` judges every platform PR merged
into platform `main` after the record's `frozen_main` (or `<sha>`) by the gate's own rule. It honours `allow`
and `fleet_pin_pr` the way the gate does, and prints one line per merge: `OK`, or `HELD` with `file:line`, the sha
and the rule. It judges what each merge put on `main`: its first parent against the merge commit, over the
commit's own changed files. A commit counts only when the PR it maps to is merged with exactly that commit as its
merge. A commit that changes a file its PR does not list is `HELD` (rule: commit changes files outside its PR),
and `fleet_pin_pr` does not cover it: Gitea's "mark as manually merged" can attach a directly pushed commit to
any PR. It reads the record from ailab `main` as the gate does. It makes only reads, as `workstation-bot` and
anonymously from the registry, and holds no owner token. If the record is not `active`, it prints that and exits 0.
Exit 1 means a merge is `HELD`, a `main` commit has no merged PR (`UNMAPPED`), or a read failed (fail closed).
Run it at every bus-watch re-arm while the hold is active. A `HELD` line means a pin got past the gate: revert
that PR's pin, or allow its commit explicitly (an `allow` entry through a reviewed ailab PR, recorded on
ailab#2191). Its tests: `scripts/tests/test_fleet_pin_sweep.py`.

What the hold does not cover: it binds only what runs through this script. Platform's `owner_ack.py` accepts
`approve-pin` from any `OWNER_ACK_USERS` login, `dev-worker-bot` included (platform `owner-ack.md`). The pin files
are not Gitea protected files, so a pin PR whose owner-ack is green can merge on the reviewers' approval without
this script. `owner_ack.py` also protects only `providers/*.yaml`, `components/workers/*.yaml` and
`components/keycloak-realm-seed/*.yaml`, one level deep. Pins under `deploy/components/workers/task-artifact-keyring/`
or `deploy/components/e2e/` need no acknowledgement at all. The operator's decision on ailab#2191 (2026-12-07)
closes these on the platform side; all three were in place before the 2026-12-08 activation:
- `OWNER_ACK_USERS` is `chifor` alone during the hold (set 2026-12-08 08:38:44Z; the value to restore at the
  release is `chifor,dev-worker-bot,dev-worker-1-bot,dev-worker-2-bot,dev-worker-3-bot,dev-worker-4-bot`);
- the owner-ack check and its workflow are protected files (`owner_ack.py`, `test_owner_ack.py`, `ci.yml`);
- owner-ack matches the pin directories recursively (platform#3452).
A `rollout-freeze` issue (platform#3469) is open for the whole hold, so the workers post no `approve-pin`.

### Incident 2026-10-07: platform #2149 merged by a "read-only" check

While writing this script, the agent ran an early version against live platform PRs. It intended a read-only
check, with a fake `kubectl` prepended to `PATH` to stop any mint. The fake's directory was written as
`C:/Users/...`, and bash split that `PATH` entry at the drive colon. The real `kubectl` ran, and that version had
no dry-run mode. Against #2149 (the AG1a gatekeeper pin, approved by both bots, planned for the 03:07Z window on
2026-10-08) with `--approve-pin`, the script did exactly what it is built for:
- 17:21:08Z: minted a token, posted `approve-pin`, re-ran run 71276, deleted the token (401);
- 17:21:52Z: minted a second token and merged #2149 as `f6b487cc`, then deleted it (401).

No token was left behind. The controller accepted the merge (ruling R15: it rolls at once, outside its window,
and the controller verifies AG1a itself). Changes made because of it:
- the dry run is the default, and the owner operation needs `--execute`;
- the tests prove that `kubectl`, `curl` and `git` resolve to fakes before every run, and abort otherwise;
- the rule above: the script is never "tested" against the live forge.

### Other owner operations: `scripts/gitea-owner-op.sh`

Owner-only calls that are not a merge (repository settings, collaborators, topics, branch-protection edits,
Actions secrets) run from an ops file, on the same pattern: validate first, then mint, use once, delete, and prove
the 401.

```bash
scripts/gitea-owner-op.sh scripts/owner-ops/renovate-onboard.ops --var REPO=relay             # dry run
scripts/gitea-owner-op.sh scripts/owner-ops/renovate-onboard.ops --var REPO=relay --execute
```

An ops file holds one call per line, `METHOD PATH BODY_FILE|-|stdin-secret EXPECTED_CODES` (a comma list), run in
order, with `#` comments. A `# scopes: write:repository[,...]` line before the first call is required and sets the
token's scopes: Gitea's scope names, the smallest set (`all`, a duplicate, and `read:X` next to `write:X` are
refused). `${NAME}` in a path or a body file is filled from `--var NAME=VALUE`, and `VALUE` must match
`^[A-Za-z0-9._-]+$`. A `# allow: NAME=VALUE[,VALUE...]` line before the first call lists the only values that
`--var` may have; any other is refused like bad input. Body files are JSON, relative to the ops file's directory.

**A secret value comes from stdin (`stdin-secret`).** Setting an Actions secret
(`PUT /repos/{owner}/{repo}/actions/secrets/{name}`, body `{"data": "<value>"}`) needs repository admin, so it is
an owner operation. The other forms cannot carry a secret safely: a body file is JSON on disk, a `--var` value
also goes into the token's name (which the run prints and the database keeps until the delete), and a `--var`
value allows only `[A-Za-z0-9._-]`. So the line's body field is `stdin-secret`:

- the body is `{"data": <value>}`, and the value is the script's stdin, read ONCE, after the ops file is validated
  and before the mint. One trailing newline is stripped. These are refused (exit 2, nothing called): an empty
  value; one over 64 KiB; one with a NUL, a CR or bytes that are not UTF-8; and one whose JSON body would need a curl
  config line over 100000 bytes. curl before 8.2.0 reads no longer line, and 7.88.1 fails the whole call on one.
  Plain characters fit up to 64 KiB; quotes, backslashes, control and non-ASCII characters take 4 to 7 bytes each.
  Only `PUT`, `POST` and `PATCH` take it, and at most one such line per ops file;
- the JSON body is built in memory and reaches curl in a config on its stdin (`-K -`), together with the token
  header: never a file, an argument or the environment. The script never exports: it runs `set +a` and unsets every
  name that holds the token or the value, since a plain assignment keeps an export attribute inherited from the
  caller. That call's response stays in memory too, bounded to 1 MiB (more counts as HTTP 000);
- an error snippet, for every call, has every copy of the token and then of the value (raw, or JSON-escaped)
  replaced (`<owner token>`, `<stdin secret>`) before it is cut to 300 bytes. Replacing the token first means a
  value that occurs inside the token cannot break the token's match;
- `--execute` refuses a terminal as stdin (typing would echo the value): pipe it in. A dry run reads and checks a
  piped value like `--execute` does and prints `stdin-secret: <N> bytes read`, so the dry run also proves the
  pipeline delivers a value (an empty one exits 2). From a terminal the dry run reads nothing, since a read would
  only wait for typing, and says so. Any other stdin is read to its end, like a filter's: to check an ops file
  without the real value, pipe a placeholder (`printf x | scripts/gitea-owner-op.sh ...`);
- `--var` still fills the path only: the repository and the secret's name.

The tests prove the value reaches the request body exactly and is never in an argument, an environment, stdout,
stderr or any file the script can write, by scanning the temp dir, the cwd and `/proc` from inside the fakes while
they run.

- **It is a dry run unless `--execute` is given.** The dry run validates everything and prints the plan: each
  call, its body file and top-level keys, the token's name and scopes. It never calls kubectl or curl.
- Bad input exits 2 before any call: an unknown method, a path outside `gitea-api.sh`'s character set or with
  `//` or `..`, an unreplaced `${NAME}`, an unused `--var` or a bad value, a missing or unknown scope, or a body
  that is not valid JSON after the substitution.
- With `--execute` it mints one token (`owner-op-<ops file>-<var values>-<utc>-<8 random hex>`; the random part
  keeps two runs in one second from sharing a name) in the Gitea pod and sends each call with the token only on
  curl's stdin. Each call is bounded (10 s to connect, 60 s in all), so a stalled server cannot hold the token, and
  every kubectl call runs under coreutils `timeout` (60 s; it refuses to mint without a working one). A mint that
  times out has an unknown outcome: the token is deleted by name and the run exits 5, so check the delete. It
  stops at the first status the line does not expect, prints that status and the first 300 bytes of the body
  (never the token: it is replaced before the cut), and makes no further call. Responses stay in a private temp
  directory that is removed on exit (a `stdin-secret` call's response stays in memory).
- Revocation is the same trap as in `gitea-owner-merge.sh`: delete by name on the infra-pg primary (looked up
  again at revocation, in case of a failover), prove the 401, and list the tokens `chifor` still holds.

Exit 0: every call answered as expected (in a dry run: the ops file is valid). 2: bad input, nothing called. 4:
the mint or a call failed, and the token was deleted. 5: the deletion was not confirmed. The script prints the
exact `delete from access_token ...` statement: run it on the infra-pg primary now, as for `gitea-owner-merge.sh`.

The rules above apply here too. Never run it against the live forge to test it:
`scripts/tests/test_gitea_owner_op.py` runs it against fakes and aborts unless `kubectl` and `curl` resolve to
them. Never mint a token by hand for a call an ops file can make.

| Preset in `scripts/owner-ops/` | What it does | Scopes |
| --- | --- | --- |
| `actions-secret-set.ops`, with `--var REPO=<repository> --var SECRET=<secret name>` and the value on stdin | **Creates or replaces ONE Actions secret** on `cchifor/<repository>`: one `PUT .../actions/secrets/<name>` with the `stdin-secret` body (above). Gitea 28 answers 201 when it creates the secret and 204 when it replaces the value; both count as success. Pipe the value in, for example `sops -d --extract '["key"]' file.sops.yaml \| scripts/gitea-owner-op.sh scripts/owner-ops/actions-secret-set.ops --var REPO=... --var SECRET=... --execute`. Nothing can read a secret back, so check it by the workflow run that uses it. First used for Workbricks OR-12 (`docs/runbooks/workbricks-cell.md`, ailab#1415). | `write:repository` |
| `renovate-onboard.ops`, with `--var REPO=<repository>` | **Onboards a repository for Renovate**: `renovate-bot` becomes a `write` collaborator (204), and the repository gets the `renovate` topic (204). Both need repository admin. With the repository's own `renovate.json`, that is the whole onboarding: Renovate discovers repositories by the `renovate` topic (`kubernetes/apps/apps/renovate/config-configmap.yaml`), and a repository generated from `cchifor/repository-template` already carries it. | `write:repository` |
| `reviewer-onboard.ops`, with `--var REPO=<repository>` | **Admits a repository to the review bots**: `reviewer-claude` and `reviewer-codex` become `write` collaborators (204 each), and `main` gets the bots-only rule of `cchifor/workbricks-apps` (201): no push or force push, 2 approvals whitelisted to the two reviewers, merge whitelist the two reviewers and `chifor`, stale approvals dismissed, rejected reviews and an outdated branch block the merge, admin override open for the owner, required context `CI / verify (pull_request)`. That context is fixed: a `--var` value allows only `[A-Za-z0-9._-]`, so it cannot carry `CI / verify (pull_request)`. The preset therefore fits only a repository whose CI is workflow `CI` with job `verify`, the repository template's layout; another layout needs its own body (relay's context is `Verify / verify (pull_request)`). The repository also needs that CI workflow, the `pr_reviewer_repos` entry and a reviewer-host converge (`docs/runbooks/specpulse-reviewer-onboarding.md`). | `write:repository` |
| `reviewer-onboard-check.ops`, with `--var REPO=<repository>` | **The same admission for a repository on repository template v2**: the same two `write` grants (204 each) and the same bots-only `main` rule (201), with the required context `CI / check (pull_request)`, the gate job of the template's template-owned `.gitea/workflows/ci.yml`. Only that context differs from `reviewer-onboard.ops`'s body (`scripts/tests/test_gitea_owner_op.py` holds them to it). First used for `cchifor/home` (`docs/runbooks/home-reviewer-onboarding.md`). | `write:repository` |
| `ailab-main-merge-rule.ops` | **Limits who merges into `cchifor/ailab` `main`, on what, and who pushes to it** (owner decisions 2026-12-26): one `PATCH` (200) that turns on the merge whitelist (`reviewer-claude`, `reviewer-codex`, `chifor`) and the required checks, leaves only `chifor` on the push whitelist, and counts only the approvals of the same three accounts (this last part was proposed later; the question to the owner names it). When it may run, and what to read first: § "The merge rule of `cchifor/ailab` `main`". | `write:repository` |
| `ailab-main-merge-rule-rollback.ops` | The inverse of the row above: the same nine fields back to what they were on 2026-12-26 (200). | `write:repository` |
| `reviewer-release-read.ops` | **Lets the reviewer hosts download their own release wheel** (owner-approved 2026-12-20): `reviewer-claude` and `reviewer-codex` become `read` collaborators of the private `cchifor/reviewer` (204 each), so the `pr_reviewer` role's wheel helper can fetch the release asset with each host's packaged PAT. Read only, on that repository only; no `--var`. It does not admit `cchifor/reviewer` for review (that is `pr_reviewer_repos`). | `write:repository` |
| `dsh-collaborator-remove.ops` | **dsh's access to the five repositories ends** (owner decision 2026-12-26: dsh is replaced and will be retired). One `DELETE .../collaborators/dsh` (204) for each, then a `GET` that must answer 404. A second run changes nothing. Run `dsh-collaborator-readout.sql` right before it and right after it; its header says what each must show. The account and its tokens stay; they are a later step. | `write:repository` |
| `reviewer-policy-put.ops`, run by `scripts/reviewer-policy-edit.py` and not by hand | **Writes a decided change of the review bots' `policy.json`** to `main` of the private `chifor/reviewer-coord`, in one commit, and its undo. The request holds the private policy, so it is not here: the tool builds it, shows the difference, and reads the live file before and after. First five `GET`s that must answer 404 (dsh is no collaborator any more), then one `PUT` (200) that names the blob id of the file it replaces; the forge answers 422 when another file is live. The whole procedure: `dev-workers.md`, "Protected files and the reviewer policy". | `write:repository` |
| `reviewer-list-branch.ops`, `reviewer-list-pull.ops`, `reviewer-list-merge.ops`, run by `scripts/reviewer-list-complete.py` and not by hand | **Completes the review bots' list, by a pull request in the private `chifor/reviewer-coord`**, and its undo. **Not before the owner's yes.** One call each: a commit with exactly two files on a new branch (201; each file that it replaces is named with its blob id), the pull request (201), and the merge of the reviewed commit with a merge commit (200; another head is refused). The tool reads the repository before and after each call. The whole procedure: `dev-workers.md`, "The act that completes the list". | `write:repository` |
| `specpulse-main-require-verify-pg.ops` | **Makes `cchifor/specpulse` `main` require `CI / verify-pg (pull_request)`** too (2026-12-25, specpulse #168): one `PATCH` of the rule's status checks (200), naming the two contexts already required as well, since Gitea replaces the list whole. `required-contexts-specpulse.txt` must list it on `main` before the run, and the live rule must still require exactly the other two (the header's pre-read). | `write:repository` |
| `ailab-old-accounts-remove.ops` | **Takes the write access to `cchifor/ailab` from nine unused accounts** (owner decision 2026-12-26): `conductor-bot` and the eight accounts of the AgentForge time that could still write. One `DELETE .../collaborators/<login>` (204) for each, then a `GET` that must answer 404. **Ran on 2026-12-26 at 12:05Z, 18 of 18 calls as expected**; afterwards the API listed none of the nine as a collaborator. The file is the record of that run, byte for byte (sha256 `68c423516d65409bf46a6914fc1784938284d30e749e7f5169b10cf9cc9d8952`): do not change it, comments included. Another run needs `ailab-old-accounts-readout.sql` right before it and right after it. Before: of `conductor-bot` and the accounts of the AgentForge time, exactly the nine names of the ops file have mode 2 or more; collaborators from elsewhere (`dsh`, `renovate-bot`, `reviewer-claude`, `reviewer-codex`) are listed too and are no reason to stop. After: each of the nine has `entry`, `team_code`, `team_pulls`, `access` and `approvals_open` 0. The removal does not touch approvals the nine gave earlier, and Gitea 28.4.0 still counts them: somebody must dismiss by hand any that is left on an open pull request. The accounts and their access to other repositories stay; open issues lose the assignee `planner-bot`. This also settles the ailab half of the later decision on `conductor-bot` in `plans/2026-10-30-retire-playground-plan.md`. The inverse, one account per run: `ailab-old-accounts-restore.ops`, with `--var ACCOUNT=<one of the nine>`; it refuses any other name. | `write:repository` |
| `repository-template-settings.ops` | The IaC record of `cchifor/repository-template`'s settings as applied on 2026-11-08: a public template, squash merges only, the branch deleted after the merge. One `PATCH` (200); re-run it to restore them. Its branch protection is recorded in that repository's `.gitea/branch-protection.json`, not here. | `write:repository` |
| `ailab-merge-styles.ops` | **`cchifor/ailab` merges by merge or squash only, and updates a branch by merge only**: one `PATCH` of the repository (200) that takes rebase, rebase-merge, fast-forward-only and "Update branch by rebase" away, for administrators too. The rule behind the forge's signature: Gitea also signs what a rebase writes, merged or not (`docs/runbooks/gitea-merge-signing.md`). When to run it, the check and the inverse are in its header. | `write:repository` |
| `relay-trial-create.ops`, then `relay-trial.ops`, run by `scripts/relay_trial_bot.sh` after it has created the bot | **Create `cchifor/relay-trial`**, the one repository of the trial of Relay's agents: private, Actions off (a workflow in an agent's branch would run on the estate's runners), `main` without direct pushes and merged only by `chifor`, `relay-trial-bot` as a `write` collaborator. The first file is one `POST` (201) and stops at a repository that is there (409). The second makes none; its four calls are safe to repeat on that repository. Only the script asks first whether one of this name is somebody else's. The order, and what is left after a stop: `docs/runbooks/relay-trial.md`. | `write:organization,write:repository`, then `write:repository` |

The re-apply in `s2s-identity.md` § "Re-apply procedure" is not an ops file yet: it reads the live rule and
merges the documented patterns into it, which a fixed body cannot do. That block still reads `$OWNER_TOKEN` from
the environment; moving it onto this pattern is open B8 work.

## Break-glass (B0)

Use break-glass when the normal paths are broken: Authelia or the owner's login is down, or the owner
automation cannot mint. Tested 2026-10-07: basic-auth `GET /api/v1/user` as `gitea_admin` answered 200 with
`is_admin=true`.

1. **`gitea_admin` password.** Read it from the Secret into a variable, and send it only on curl's stdin. Print
   only the status.

   ```bash
   P=$(kubectl --context admin@ai -n gitea get secret gitea-admin -o jsonpath='{.data.password}' | base64 -d)
   printf 'Authorization: Basic %s\n' "$(printf 'gitea_admin:%s' "$P" | base64 -w0)" \
     | curl -q -s -o /dev/null -w '%{http_code}\n' -H @- https://git.chifor.me/api/v1/user   # expect 200
   unset P
   ```

   The token API (`DELETE /api/v1/users/{username}/tokens/{id}`) needs basic auth like this; a token cannot
   delete tokens.
2. **Cluster-admin `kubectl exec` into the Gitea pod.** Mint a token there with
   `gitea admin user generate-access-token --username <user> --token-name <name> --scopes <smallest> --raw`, as
   `gitea-owner-merge.sh` does. Delete it after use (`delete from access_token where name='<name>'` on the
   infra-pg primary, database `gitea`), and check that its next use answers 401. A token minted for
   `gitea_admin` fires `GiteaAdminTokenNotAllowlisted`, which is intended.

If Gitea itself is down, Flux still bootstraps from the GitHub mirror (see the forge paragraph in `CLAUDE.md`).

## Alerts (B5)

Rules: `kubernetes/apps/infrastructure/monitoring/gitea-credential-rules.yaml`, with fixtures in
`gitea-credential-rules.test.yaml` (`scripts/rules-lint.sh`). They read counts and ages only, never a token
value, hash or name. The source is the custom CNPG exporter queries
(`kubernetes/apps/databases/infra-pg-gitea-credential-queries.yaml`) over the aggregate views in
`kubernetes/apps/databases/gitea-credential-inventory.sql`. Those views are applied by hand on the primary,
because the exporter runs as `pg_monitor`, which cannot read Gitea's tables.

| Alert | Fires when | Do |
| --- | --- | --- |
| `GiteaOrgAccountHasTokens` | `cchifor` holds any token. | Move the consumer to a bot identity, then delete the token. |
| `GiteaOwnerTokenStanding` | A `chifor` token is older than 4 h. | Find it by id and name (never `token_hash`) and delete it. An owner-operation token outlives its run only if the deletion failed (exit 5). |
| `GiteaAdminTokenNotAllowlisted` | `gitea_admin` holds a token outside its one documented consumer, `flux-ailab-read` (critical). | Delete it. To rotate a documented token, update its id in `gitea-credential-inventory.sql` and re-run that file in the same PR. |
| `GiteaOwnerOAuthGrant` | `chifor` has an OAuth2 grant. | Revoke it (Settings, Applications). |
| `GiteaAdminUserCountChanged` | The number of site admins is not 2 (critical). | Find out who gained or lost the flag. |
| `GiteaCredentialInventoryMissing` | An inventory series is absent for 30 min, per family and per owner. | Check the views, `cnpg_collector_last_collection_error` and the exporter target. |

**Silenced until 2026-10-14T12:00Z**, one silence per (alertname, owner): `GiteaOrgAccountHasTokens`/`cchifor`,
`GiteaOwnerTokenStanding`/`chifor`, `GiteaAdminTokenNotAllowlisted`/`gitea_admin`, `GiteaOwnerOAuthGrant`/`chifor`.
These cover the credentials B6 removes. The `chifor` silence also hides any other standing `chifor` token,
because the alert has no per-token label. Until B6, the token list that `gitea-owner-merge.sh` prints after
each run is the only check for a token left behind (ruling R7).

## Still to do: B6 and B7 (after the 7-day observation that ends 2026-10-14)

- **B6, observe then revoke.** Every token slated for deletion is checked daily for an `updated_unix` change:
  `cchifor`'s 26, `chifor`'s `cc-admin-20260913` and `gitea_admin`'s 39. First confirm that a use moves
  `updated_unix`. A token that moved needs its consumer found before revocation. Then:
  - take a fresh (id, name, scopes) snapshot to `_out/`;
  - delete `gitea_admin`'s 39 and `cchifor`'s 26 through the API with `gitea_admin`'s basic auth (break-glass
    path 1);
  - delete `cc-admin-20260913` and revoke the Git Credential Manager OAuth grant in the UI;
  - check that the local copies answer 401 (`~/.gitea_tok`, `~/.gitea_cred_tmp`), then delete them;
  - remove the four silences. The alerts must resolve.
- **B7.** Remove `cchifor` from `pr_reviewer_merge_authors` (keep `chifor`) and converge the reviewers.
- **Rest of B8.** Update `s2s-identity.md` (its token count, 26, and the closed items) and rewrite its
  branch-protection re-apply block onto the owner-operation pattern. Update the spec's F-30 and the stale
  auto-memory note about the trueswarm merge identity.
