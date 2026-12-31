# Tracerig reviewer onboarding

The owner asked on 2026-12-30 (about 09:53Z) for the two review bots (`reviewer-claude`, `reviewer-codex`) to review
`cchifor/tracerig`: "Add https://git.chifor.me/cchifor/tracerig to reviewers list". It gets the same loop as the other
admitted repositories:
- both personas review the current head;
- CI is green;
- the author is allowed;
- `no-automerge` holds a pull request.

The packaged reviewers take the merge rules from the coordination policy (`policy.json` in `chifor/reviewer-coord`),
not from the role: its global `automerge` switch, its merge authors and its owner-only paths.

## Choices

The owner's request covers review. The choices below were made at onboarding by the operator, mirroring the latest
onboarding (`cchifor/home`, 2026-12-20, `docs/runbooks/home-reviewer-onboarding.md`). They fall under the owner's
standing approval of ailab changes. Any pull request can still be held with `no-automerge`.

- **Review and bot merge**, as for `cchifor/home`.
- **The bots-only `main` rule** of `cchifor/specpulse` and `cchifor/workbricks-apps`, through
  `scripts/owner-ops/reviewer-onboard.ops`: tracerig's CI is workflow `CI`, job `verify`, so the preset's fixed
  context `CI / verify (pull_request)` is the one it reports. `reviewer-onboard-check.ops` (`CI / check`) does not fit.
  Tracerig's `main` is unprotected, so any writer can merge a pull request nobody reviewed. `cchifor/tracerig` is not a
  template (`template=false`).
- **No coordination-policy change from this onboarding.** The policy has no repository allowlist, only per-repository
  additions. The rule sets no `protected_file_patterns`, so nothing needs mirroring into
  `owner_approval_paths_by_repo`. There is no new persona, author exception or merge-gate exception.
- **The author.** Every tracerig pull request so far comes from `dev-worker-5-bot`. It is in the role's
  `pr_reviewer_merge_authors` (slot 5, owner decision 2026-12-27). The packaged reviewers read the policy's
  `merge_authors` instead. Read on 2026-12-30 at about 10:05Z (git in the forge's pod, the read path of
  `scripts/reviewer-policy-edit.py`), they stop at `dev-worker-4-bot`: slots 5 and 6 are missing. Until ailab#2935 is
  merged and its write is live, the bots review tracerig's pull requests but never merge them. The policy has no
  repository list, and no per-repository entry is needed for tracerig.

## State before (2026-12-30, read as `workstation-bot` from 09:55Z to 09:58Z)

- **Repository:**
  - private, created 2026-12-29 at 19:24Z, `template=false`, not a fork or a mirror, no topics;
  - **default branch `feat/sdd-product-analytics-platform`, not `main`**; Actions enabled;
  - merge commits, squash, rebase and fast-forward allowed; default style merge, so the reviewers' merge commits work.
- **Protection and access:**
  - `main` was unprotected: `protected=false`, no effective rule, `user_can_merge=true` for `workstation-bot`;
  - no branch listed an effective rule (`effective_branch_protection_name` empty on all 19);
  - `GET /repos/cchifor/tracerig/branch_protections` answers 403 to `workstation-bot` (admin only), so the rule list
    itself was not read: the POST in step 1 answers 403 if a `main` rule exists after all;
  - no collaborators, no labels, no topics.
- **CI:** one workflow, `.gitea/workflows/ci.yml`: workflow `CI`, one job `verify` on `self-hosted-hv`, on
  `pull_request` and on `push` to `main`.
  - It reports `CI / verify (pull_request)` on pull-request heads and `CI / verify (push)` on `main`.
  - `main` at `463dc23` was green (`CI / verify (push)`, 07:42Z).
  - At 09:52Z, 12 of the 13 open heads had failed `CI / verify (pull_request)` and #2's was pending. Nothing merges
    through the bots until a head is green.
- **Pull requests:**
  - `dev-worker-5-bot` opened #1 to #15.
  - #1 (`feat/sdd-product-analytics-platform` into `main`) was merged by `chifor` at 07:37Z.
  - #9, #2 and #3 were merged by their author into their feature bases at 09:45Z, 09:56Z and 09:57Z.
  - At 09:58Z eleven were open: #4 to #8 and #10 to #15. All are stacked onto feature branches; none targets
    `main`. None was a draft, and none had labels or reviews.
  - The author went on merging them into their feature bases; at 10:07Z three were open: #4, #7 and #8.

## Activation

**Access and protection come before the allowlist entry merges**, as for `cchifor/home`. The entry takes effect on ANY
reviewer-host converge after this change merges, not only the one in step 4: the daily fleet converge
(`scripts/fleet-converge-daily.sh`) runs `reviewers.yml` from `main` every morning. The repository is private, so if
the entry is live before the reviewers have access, both personas poll a repository they cannot see.

The bots cannot merge this change ahead of step 1: it touches `ansible/roles/pr_reviewer/`, `scripts/owner-ops/`,
`scripts/tests/test_reviewbot.py` and `scripts/tests/test_gitea_owner_merge.py`, owner paths of `cchifor/ailab` in the
live policy (read 2026-12-30), so it merges only with the owner's Approve or by the owner. Step 1 was done before any
merge (below).

1. **Access and protection**, before this change merges. An owner operation from the workstation, from a checkout of
   current `gitea/main`:

   ```bash
   scripts/gitea-owner-op.sh scripts/owner-ops/reviewer-onboard.ops --var REPO=tracerig             # dry run
   scripts/gitea-owner-op.sh scripts/owner-ops/reviewer-onboard.ops --var REPO=tracerig --execute
   ```

   - The dry run (2026-12-30 09:56Z, at `gitea/main` `102d36a80`) plans exactly three calls with one owner token
     (scopes `write:repository`): `PUT .../collaborators/reviewer-claude` (204), `PUT .../collaborators/reviewer-codex`
     (204), `POST .../branch_protections` with `reviewer-onboard-protection.json` (201).
   - **Done** at 10:04:09Z by the operator: 204, 204, 201. Read back as `workstation-bot` at 10:07Z: `protected=true`,
     `required_approvals=2`, `status_check_contexts=["CI / verify (pull_request)"]`, `user_can_push=false`,
     `user_can_merge=false`; collaborators `reviewer-claude` and `reviewer-codex`, and no one else.
   - The collaborators come first: Gitea silently drops a whitelisted user without write access.
   - Read the rule back with `GET /repos/cchifor/tracerig/branches/main`, as `workstation-bot`. Expect
     `protected=true`, `enable_status_check=true`, `status_check_contexts=["CI / verify (pull_request)"]`,
     `required_approvals=2`, `user_can_push=false` and `user_can_merge=false`.
   - Read the `protected_branch` row as an admin (read-only, on the infra-pg primary). Compare it field for field with
     `cchifor/workbricks-apps`'s. Only `id`, `repo_id` and the timestamps may differ. Both whitelists must hold
     `reviewer-claude` (47) and `reviewer-codex` (48), and the merge whitelist also `chifor` (3).
   - Read the access back with `GET /repos/cchifor/tracerig/collaborators`: `reviewer-claude` and `reviewer-codex`,
     with write, and no one else.
2. **The `no-automerge` label**, as `workstation-bot` (write is enough): `POST /repos/cchifor/tracerig/labels` with
   `cchifor/home`'s name, colour and description: `{"name": "no-automerge", "color": "b60205", "description": "Review
   bots review this PR but never merge it (remove to let them merge)."}`. Without it nothing can hold a pull request.
3. **The allowlist entry** (this change).
   - The policy's `merge_authors` lack `dev-worker-5-bot` (above). Adding it is a policy write of its own, ailab#2935
     (`docs/runbooks/dev-workers.md`, "A decided change of `policy.json`"), not part of this change. This entry does not
     wait for it: without it the bots review and do not merge.
   - Then merge this change, from a checkout of current `gitea/main`, and check that it is merged and that the converge
     in step 4 runs from a `gitea/main` that holds it.
4. **A converge of both reviewer hosts**, from `ansible/`, through the container controller:
   `ansible-playbook reviewers.yml -t reviewbot`, both hosts in one batch, without `--limit`.
   - The rendered configuration changes, so the role restarts `reviewer.service` on both hosts.
   - Afterwards, confirm on both hosts that the rendered configuration lists the repository, by its presence only:
     `sudo grep -c '"gitea:cchifor/tracerig"' /etc/reviewer/config.toml` answers `1`.
   - Each host now discovers thirteen repositories.

**Between steps 1 and 4** a pull request into tracerig's `main` needs two reviewer approvals that cannot exist yet.
- That window runs from the owner operation to the first converge of both reviewer hosts from a `main` that holds this
  change. Meanwhile only the owner can merge into `main`, with the admin override (a force merge).
- No open pull request targets `main` today, so the window holds nothing that exists now.
- The reviewers pick up every open pull request on their first sweep after the converge, including those opened before
  it. The fair queue keeps the other repositories served.
- The bots merge an eligible pull request once every policy and protection check passes: an allowed author, no
  `no-automerge`, both personas clean at the head, a combined status of success, the switch on, and, for `main`, the
  branch up to date with `main`.

## Stacked pull requests and the default branch

- The rule protects only `main`. Tracerig's pull requests are stacked onto feature branches, which stay unprotected:
  the bots merge an eligible one into its feature base, and its author can still merge it there by hand, before or
  without the reviews (it did for #9, #2 and #3). To keep a child for review only, label it `no-automerge`.
- The default branch is `feat/sdd-product-analytics-platform`, so a pull request opened with the default base targets
  that branch, not `main`. Whether to protect that branch too, or to make `main` the default again, is the owner's call
  and not part of this onboarding.

## Verify the first review

After the converge, on both hosts:
- **Discovery.** `reviewer_discovery_last_success_timestamp_seconds{job="reviewer-node",repo="cchifor/tracerig"}` is
  positive and advancing. `reviewer_discovery_age_seconds` exists before the first successful listing, so it proves
  nothing alone. `count by (instance) (reviewer_discovery_age_seconds{job="reviewer-node"})` is thirteen for each host.
- **Reviews.** Each persona posts one final review at the current head of each open pull request. Its author is
  `reviewer-claude` (47) or `reviewer-codex` (48). Its last `<!-- review-bot:v1 persona=... head=<full sha> ... -->`
  marker names that head. The persona is the kind (`claude`, `codex`) or its neutral id (`r-` and 8 hex characters),
  as `scripts/reviewer-window/audit.py` accepts.
- **Merges.** A clean verdict is `APPROVED`. An eligible pull request (above) ends in a merge by `reviewer-claude` or
  `reviewer-codex`, if the policy lists its author.

## Notes

- The bots review a pull request whose author is not a merge author, but never merge it.
- `scripts/owner-ops/required-contexts-tracerig.txt` lists `CI / verify (pull_request)` for
  `scripts/gitea-owner-merge.sh tracerig ...`, which the owner uses for a pull request into `main` the bots hold.

## Rollback

In this order:
1. **Remove the allowlist entry through review.** In the same change:
   - remove `cchifor/tracerig` from `pr_reviewer_repos`;
   - remove it from `REPOS` in `scripts/reviewer-window/audit.py`;
   - remove it from `AllowlistDefaultsTest.EXPECTED` in `scripts/tests/test_reviewbot.py`;
   - set the repository count in `scripts/reviewer-window/test_audit.py` back to twelve;
   - then run the validation below.
2. **Converge both hosts.**
3. **Only then remove the protection and the reviewers' access.** This is an owner operation, through
   `scripts/gitea-owner-op.sh` with a one-off ops file (`# scopes: write:repository`), never a hand-minted token:

   ```text
   DELETE /repos/cchifor/tracerig/branch_protections/main - 204
   DELETE /repos/cchifor/tracerig/collaborators/reviewer-claude - 204
   DELETE /repos/cchifor/tracerig/collaborators/reviewer-codex - 204
   ```

4. **Then remove the owner-merge contexts file through review:** `scripts/owner-ops/required-contexts-tracerig.txt` and
   its `required-contexts-tracerig` expectation in `scripts/tests/test_gitea_owner_merge.py`. Not earlier: while the rule
   exists, `scripts/gitea-owner-merge.sh tracerig ...` needs the file.

Posted reviews stay.

Validation:
- `python3 -m unittest discover -s scripts/tests -p test_reviewbot.py`
- `python3 -m unittest discover -s scripts/tests -p test_gitea_owner_op.py`
- `python3 -m unittest discover -s scripts/tests -p test_gitea_owner_merge.py`
- `cd scripts/reviewer-window && python3 -m unittest test_audit`
