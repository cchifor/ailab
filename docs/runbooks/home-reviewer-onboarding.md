# Home reviewer onboarding

The owner asked on 2026-12-20 for the two review bots (`reviewer-claude`, `reviewer-codex`) to review
`cchifor/home`: "add https://git.chifor.me/cchifor/home repository to reviewer's list so they can review it". It
gets the same loop as the other admitted repositories:
- both personas review the current head;
- CI is green;
- the author is allowed;
- `no-automerge` holds a pull request.

The packaged reviewers take the merge rules from the coordination policy, not from the role: its global `automerge`
switch, its merge authors and its owner-only paths. On 2026-12-20 the switch was on: `reviewer-claude` merged
`workstation-bot`'s specpulse#155 at 19:15Z, and `reviewer-codex` merged its ailab#2550 at 18:34Z.

## Choices

The owner's request covers review. The choices below were made at onboarding by the operator, who directed this
onboarding to mirror the latest one. They fall under the owner's standing approval of ailab changes. Any pull request
can still be held with `no-automerge`.

- **Review and bot merge**, as for `cchifor/repository-template` (2026-12-13), the latest onboarding.
- **The bots-only `main` rule** that `cchifor/specpulse` got at its onboarding (2026-11-25), the rule of
  `cchifor/workbricks-apps`. Home's `main` was unprotected, so any writer could merge a pull request nobody reviewed.
  `cchifor/repository-template` kept its own rule for a template-only reason: Gitea's template generation, with
  protected branches selected, copies a template's rule into every generated repository. `cchifor/home` is not a
  template (`template=false`).
- **No coordination-policy change.** The policy has no repository allowlist, only per-repository additions. The rule
  sets no `protected_file_patterns`, so nothing needs mirroring into `owner_approval_paths_by_repo`. Home's pull
  requests come from `workstation-bot`, a merge author that the bots already merge (above). There is no new persona,
  author exception or merge-gate exception.

## State before (2026-12-20, read as `workstation-bot` at about 19:05Z)

- **Repository:**
  - private, created 2026-12-20 at 14:32Z, `template=false`;
  - default branch `main`, Actions enabled;
  - on repository template v2.1.0 through Copier (`.copier-answers.yml`, `_commit: v2.1.0`; home#2);
  - merge commits, squash, rebase and fast-forward allowed; default style merge, so the reviewers' merge commits work.
- **Protection and access:** `main` was unprotected (`protected=false`, `user_can_merge=true` for
  `workstation-bot`). There were no collaborators, labels or topics.
- **CI:** one workflow, the template-owned `.gitea/workflows/ci.yml`: workflow `CI`, job `check`.
  - It reports `CI / check (pull_request)` on pull-request heads and `CI / check (push)` on `main`.
  - It never reports `CI / verify (pull_request)`.
  - The heads of #8 and #9, and `main` at `3218735`, were green at 19:05Z.
- **Pull requests:**
  - `workstation-bot` opened #1 to #9.
  - #1 to #7 were merged by hand, from 17:17Z to 18:31Z.
  - #8 and #9 targeted `main`, were not drafts, and had no labels and no reviews.
  - By 19:45Z #8 was merged (19:30Z) and #9 was closed unmerged. No pull request was open.

## Activation

**Access and protection come before the allowlist entry merges**, as for `cchifor/specpulse`. The entry takes effect
on ANY reviewer-host converge after this change merges, not only the one in step 4. The repository is private, so if
the entry is live before the reviewers have access, both personas poll a repository they cannot see.

This change carries `no-automerge` from its creation, so the bots cannot merge it before step 1, whatever the policy's
owner-only paths say.

1. **Access and protection**, before this change merges. An owner operation from the workstation, from a checkout of
   this change's reviewed head:

   ```bash
   scripts/gitea-owner-op.sh scripts/owner-ops/reviewer-onboard-check.ops --var REPO=home             # dry run
   scripts/gitea-owner-op.sh scripts/owner-ops/reviewer-onboard-check.ops --var REPO=home --execute
   ```

   - `reviewer-onboard.ops` does not fit. Its rule requires `CI / verify (pull_request)`, so nothing could merge.
     `reviewer-onboard-check.ops` makes the same three calls with the same rule, and requires
     `CI / check (pull_request)`.
   - The collaborators come first: Gitea silently drops a whitelisted user without write access.
   - Read the rule back with `GET /repos/cchifor/home/branches/main`, as `workstation-bot`. Expect `protected=true`,
     `enable_status_check=true`, `status_check_contexts=["CI / check (pull_request)"]`, `required_approvals=2`,
     `user_can_push=false` and `user_can_merge=false`.
   - Read the `protected_branch` row as an admin (read-only, on the infra-pg primary). Compare it field for field
     with `cchifor/workbricks-apps`'s. Only `id`, `repo_id`, the timestamps and `status_check_contexts` may differ.
     Both whitelists must hold `reviewer-claude` (47) and `reviewer-codex` (48), and the merge whitelist also
     `chifor` (3).
   - Read the access back with `GET /repos/cchifor/home/collaborators`: `reviewer-claude` and `reviewer-codex`, with
     write, and no one else.
2. **The `no-automerge` label**, as `workstation-bot` (write is enough): `POST /repos/cchifor/home/labels` with
   `cchifor/repository-template`'s name, colour and description. Without it nothing can hold a pull request.
3. **The allowlist entry** (this change). The owner merges it, from a checkout of current `gitea/main`:

   ```bash
   scripts/gitea-owner-merge.sh ailab <PR> <full head sha>             # dry run
   scripts/gitea-owner-merge.sh ailab <PR> <full head sha> --execute
   ```

   Then check that the PR is merged, and that the converge in step 4 runs from a `gitea/main` that holds the merge.
4. **A converge of both reviewer hosts**, from `ansible/`, through the container controller:
   `ansible-playbook reviewers.yml -t reviewbot`, both hosts in one batch, without `--limit`.
   - Afterwards, confirm on both hosts that the rendered configuration lists the repository, by its presence only:
     `sudo grep -c '"gitea:cchifor/home"' /etc/reviewer/config.toml` answers `1`.
   - Each host now discovers twelve repositories. The full-cutover section of `dev-workers.md` counts eleven: that
     was the set on 2026-12-19.

**Between steps 1 and 4** home's pull requests need two reviewer approvals that cannot exist yet.
- That window runs from the owner operation to the first converge of both reviewer hosts from a `main` that holds
  this change. It has no fixed length. The planned converge is the operator's reviewer 0.3.1 window (ailab#2551).
- Meanwhile only the owner can merge there, with the admin override (a force merge). Otherwise the pull requests wait
  for the reviewers.
- The reviewers pick up every open pull request on their first sweep after the converge, including any opened before
  it.
- The bots merge an eligible pull request once every policy and protection check passes: an allowed author, no
  `no-automerge`, both personas clean at the head, `CI / check (pull_request)` green, the switch on, and the branch
  up to date with `main`.
- The onboarding labels no pull request on home (operator instruction: it does not act on home's pull requests). To
  hold one for a deliberate release, add `no-automerge` before the converge.

## Verify the first review

After the converge, on both hosts:
- **Discovery.** `reviewer_discovery_last_success_timestamp_seconds{job="reviewer-node",repo="cchifor/home"}` is
  positive and advancing. `reviewer_discovery_age_seconds` exists before the first successful listing, so it proves
  nothing alone. `count by (instance) (reviewer_discovery_age_seconds{job="reviewer-node"})` is twelve for each host.
- **Reviews.** If no pull request is open at the converge, the first review comes with the next one opened. Each
  persona posts one final review at the current head of each open pull request. Its author is
  `reviewer-claude` (47) or `reviewer-codex` (48). Its last `<!-- review-bot:v1 persona=... head=<full sha> ... -->`
  marker names that head. The persona is the kind (`claude`, `codex`) or its neutral id (`r-` and 8 hex characters),
  as `scripts/reviewer-window/audit.py` accepts.
- **Merges.** A clean verdict is `APPROVED`, and the two count toward the two required approvals. An eligible pull
  request (above) ends in a merge by `reviewer-claude` or `reviewer-codex`.
- **Outdated branches.** The rule blocks outdated branches, so merging one open pull request makes the others
  outdated. Their author updates each branch, and both personas review the new head.

## Notes

- The bots review a pull request whose author is not a merge author, but never merge it.
- A stacked pull request is merged into its base branch, not `main`, and the rule protects only `main`. Hold the
  children with `no-automerge`.
- `scripts/owner-ops/required-contexts-home.txt` lists `CI / check (pull_request)` for
  `scripts/gitea-owner-merge.sh home ...`, which the owner uses for a pull request the bots hold.

## Rollback

In this order:
1. **Remove the allowlist entry through review.** In the same change:
   - remove `cchifor/home` from `pr_reviewer_repos`;
   - remove it from `REPOS` in `scripts/reviewer-window/audit.py`;
   - remove it from `AllowlistDefaultsTest.EXPECTED` in `scripts/tests/test_reviewbot.py`;
   - set the repository count in `scripts/reviewer-window/test_audit.py` back to eleven;
   - then run the validation below.
2. **Converge both hosts.**
3. **Only then remove the protection and the reviewers' access.** This is an owner operation, through
   `scripts/gitea-owner-op.sh` with a one-off ops file (`# scopes: write:repository`), never a hand-minted token:

   ```text
   DELETE /repos/cchifor/home/branch_protections/main - 204
   DELETE /repos/cchifor/home/collaborators/reviewer-claude - 204
   DELETE /repos/cchifor/home/collaborators/reviewer-codex - 204
   ```

Posted reviews stay.

Validation:
- `python3 -m unittest discover -s scripts/tests -p test_reviewbot.py`
- `python3 -m unittest discover -s scripts/tests -p test_gitea_owner_op.py`
- `python3 -m unittest discover -s scripts/tests -p test_gitea_owner_merge.py`
- `cd scripts/reviewer-window && python3 -m unittest test_audit`
