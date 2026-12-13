# Repository template reviewer onboarding

The owner asked on 2026-12-13 for the two review bots (`reviewer-claude`, `reviewer-codex`) to review
`cchifor/repository-template` too. The owner chose **review and bot merge, with the template's `main` branch
protection left unchanged**.

Why the rule stays as it is: Gitea's template generation with `protected_branch: true` copies the template's live
`main` rule into every generated repository. The template also records its rule in its own
`.gitea/branch-protection.json`. A bots-only rule would be copied into every new repository and block it.

## State before (2026-12-13)

- **`main` rule:**
  - `CI / verify (pull_request)` required, 0 approvals;
  - block on outdated branch, dismiss stale approvals;
  - protected file patterns `.gitea/**;scripts/guards/**;scripts/tools/**;scripts/deploy/**;scripts/test.sh;.gitleaks.toml;.gitleaksignore;.pre-commit-config.yaml;.gitattributes;mise.toml`;
  - `block_admin_merge_override=false`.
- **Merge style:** squash only (`allow_merge_commits=false`, `default_merge_style=squash`). Its provenance tooling
  needs one first-parent commit per PR.
- **Collaborators:** `renovate-bot` only.

## What changes

1. Both reviewer identities get write on the repository. Done by an owner operation on 2026-12-13 at 13:14:39Z
   (204, 204).
2. The allowlist entry `cchifor/repository-template` and the per-repo merge style (this change). Reviewbot used to
   merge with `Do: merge` everywhere, which a squash-only repository refuses with a 405.
   `pr_reviewer_merge_style_by_repo` now sets `squash` for this repository. Every other repository keeps `merge`,
   and an unknown style makes the bot refuse to merge.
3. A converge of both reviewer hosts, from `ansible/`: `ansible-playbook reviewers.yml -t reviewbot`. The operator
   runs it later, at a time coordinated with dev-worker-4. Afterwards confirm on both hosts that the rendered
   configuration lists the repository and its style. The file holds credentials: check names only, never print it.

Its pull requests come from `workstation-bot` and `renovate-bot`, both already merge authors.

## Notes

- A pull request that changes a protected file still gets a 405 from the bots. It goes through the template's
  owner path, unchanged by this admission: check by hand that the head is current with `main` and its required
  check is green, then run `scripts/gitea-owner-op.sh` with a one-off ops file holding
  `POST /repos/cchifor/repository-template/pulls/N/merge` and the body
  `{"Do":"squash","force_merge":true,"head_commit_id":"<full sha>","delete_branch_after_merge":true}`.
  `scripts/gitea-owner-merge.sh` does not fit this repository: it always merges with `"Do": "merge"`, which a
  squash-only repository refuses.
- A stacked pull request is merged into its base branch, not `main`. Hold the children with the `no-automerge`
  label (created on the repository 2026-12-13, id 363).

## Rollback

In this order:
1. remove the allowlist entry (and the style) through review;
2. converge both hosts;
3. only then remove the reviewers' access.

Posted reviews stay.
