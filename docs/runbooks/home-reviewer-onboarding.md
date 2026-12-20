# Home reviewer onboarding

The owner asked on 2026-12-20 for the two review bots (`reviewer-claude`, `reviewer-codex`) to review
`cchifor/home`: "add https://git.chifor.me/cchifor/home repository to reviewer's list so they can review it". It
gets the same loop as the other admitted repositories:
- both personas review the current head;
- CI is green;
- the author is allowed;
- `no-automerge` holds a pull request.

Merges also need the coordination policy's global `automerge` switch to be on.

## Choices

- **Review and bot merge**, as for `cchifor/repository-template` (2026-12-13), the latest onboarding.
- **The bots-only `main` rule** of `cchifor/specpulse` and `cchifor/workbricks-apps`: `main` was unprotected, so any
  writer could merge a pull request nobody reviewed. `cchifor/repository-template` kept its own rule only because
  Gitea's template generation copies a template's rule into every generated repository. `cchifor/home` is not a
  template (`template=false`).
- **No coordination-policy change.** The rule sets no `protected_file_patterns`, so nothing needs mirroring into
  `owner_approval_paths_by_repo`. Its pull requests come from `workstation-bot`, already a global merge author.
  There is no new persona, author exception or merge-gate exception.

## State before (2026-12-20, read as `workstation-bot` at about 19:05Z)

- **Repository:** private, created 2026-12-20 at 14:32Z, `template=false`, default branch `main`, Actions enabled.
  It is on repository template v2.1.0 through Copier (`.copier-answers.yml`, `_commit: v2.1.0`; home#2). Merge
  commits, squash, rebase and fast-forward are allowed, and the default style is merge. The reviewers' normal merge
  commits therefore work.
- **Protection and access:** `main` was unprotected (`protected=false`, `user_can_merge=true` for
  `workstation-bot`). No collaborators, labels or topics.
- **CI:** one workflow, the template-owned `.gitea/workflows/ci.yml`: workflow `CI`, job `check`. It reports
  `CI / check (pull_request)` on pull-request heads and `CI / check (push)` on `main`. Both open pull requests' heads
  and `main` (`3218735`) were green.
- **Pull requests:** `workstation-bot` opened #1 to #9. `chifor` merged #1 to #7 by hand, from 17:17Z to 18:30Z.
  #8 and #9 were open, with no labels and no reviews.

## Activation

**Access and protection come before the allowlist entry merges**, as for `cchifor/specpulse`. The entry takes effect
on ANY reviewer-host converge after this change merges, not only the one in step 4. The repository is private, so if
the entry is live before the reviewers have access, both personas poll a repository they cannot see.

1. **Access and protection**, before this change merges. An owner operation from the workstation, from a checkout of
   this change's reviewed head:

   ```bash
   scripts/gitea-owner-op.sh scripts/owner-ops/reviewer-onboard-check.ops --var REPO=home             # dry run
   scripts/gitea-owner-op.sh scripts/owner-ops/reviewer-onboard-check.ops --var REPO=home --execute
   ```

   - `reviewer-onboard.ops` does not fit. Its rule requires `CI / verify (pull_request)`, which this repository
     never reports, so nothing could merge. `reviewer-onboard-check.ops` makes the same three calls with the same
     rule, and requires `CI / check (pull_request)`.
   - Read the rule back with `GET /repos/cchifor/home/branches/main`, as `workstation-bot`. Expect
     `protected=true`, `required_approvals=2`, `status_check_contexts=["CI / check (pull_request)"]`,
     `user_can_push=false` and `user_can_merge=false`.
   - Read the access back with `GET /repos/cchifor/home/collaborators`: `reviewer-claude` and `reviewer-codex`, with
     write, and no one else.
2. **The `no-automerge` label**, as `workstation-bot` (write is enough): `POST /repos/cchifor/home/labels` with
   `cchifor/repository-template`'s name, colour and description. Without it nothing can hold a pull request.
3. **The allowlist entry** (this change). It changes `ansible/roles/pr_reviewer/`, an owner-only path, so it merges
   through `scripts/gitea-owner-merge.sh ailab <PR> <full sha>`, run from a checkout of current `gitea/main`.
4. **A converge of both reviewer hosts**, from `ansible/`, through the container controller:
   `ansible-playbook reviewers.yml -t reviewbot`, both hosts in one batch, without `--limit`.
   - Afterwards, confirm on both hosts that the rendered configuration lists the repository, by its presence only:
     `sudo grep -c '"gitea:cchifor/home"' /etc/reviewer/config.toml` answers `1`.
   - Each host now discovers twelve repositories. The full-cutover section of `dev-workers.md` counts eleven: that
     was the set on 2026-12-19.

**Between steps 1 and 4** the open pull requests need two reviewer approvals that cannot exist yet. Only the owner
can merge then, with the admin override (the web UI's force merge). The reviewers pick up #8 and #9 on their first
sweep after the converge.

## Verify the first review

After the converge, on both hosts:
- `reviewer_discovery_age_seconds{job="reviewer-node",repo="cchifor/home"}` exists, and stays under the 600 s
  threshold of `ReviewerDiscoveryStale`. `count by (instance)` of that metric is twelve on each host.
- Each persona posts one final review at the current head of each open pull request, carrying its marker
  `<!-- review-bot:v1 persona=<claude|codex> head=<full sha> verdict=... -->`.
- A clean verdict is `APPROVED`, and both count toward the two required approvals. With `automerge` on, a clean pair
  at the head with `CI / check (pull_request)` green ends in a merge by `reviewer-claude` or `reviewer-codex`.
- Merging one pull request makes the other one outdated, because the rule blocks outdated branches. Its author
  updates the branch, and both personas review the new head.

## Notes

- A pull request whose author is not a merge author (`pr_reviewer_merge_authors`) is reviewed but never merged by
  the bots.
- A stacked pull request is merged into its base branch, not `main`. Hold the children with `no-automerge`.
- `scripts/owner-ops/required-contexts-home.txt` lists `CI / check (pull_request)` for
  `scripts/gitea-owner-merge.sh home ...`, which the owner uses for a pull request the bots hold.

## Rollback

In this order:
1. remove the allowlist entry through review;
2. converge both hosts;
3. only then remove the protection and the reviewers' access.

Posted reviews stay.

Validation:
- `python3 -m unittest discover -s scripts/tests -p test_reviewbot.py`
- `python3 -m unittest discover -s scripts/tests -p test_gitea_owner_op.py`
- `cd scripts/reviewer-window && python3 -m unittest test_audit`
