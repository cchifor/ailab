# Repository template reviewer onboarding

The owner asked on 2026-12-13 for the two review bots (`reviewer-claude`, `reviewer-codex`) to review
`cchifor/repository-template` too. The owner chose **review and bot merge, with the template's `main` branch
protection left unchanged**.

Why the rule stays as it is: Gitea's template generation with `protected_branch: true` copies the template's live
`main` rule into every generated repository. The template also records its rule in its own
`.gitea/branch-protection.json`. A bots-only rule would be copied into every new repository and block it.

The template flag on `cchifor/repository-template` was unset on 2026-12-13 at 14:45:11Z, after the v2.0.0 tag
(owner decision; the inverse is `PATCH {"template": true}`). Branch protection was not changed.

## State before (2026-12-13)

- **`main` rule:**
  - `CI / verify (pull_request)` required, 0 approvals;
  - block on outdated branch, dismiss stale approvals;
  - protected file patterns `.gitea/**;scripts/guards/**;scripts/tools/**;scripts/deploy/**;scripts/test.sh;.gitleaks.toml;.gitleaksignore;.pre-commit-config.yaml;.gitattributes;mise.toml`;
  - `block_admin_merge_override=false`.
- **Merge style:** squash only (`allow_merge_commits=false`, `default_merge_style=squash`), since 2026-11-08.
- **Collaborators:** `renovate-bot` only.

## What changes

1. Both reviewer identities get write on the repository. Done by an owner operation on 2026-12-13 at 13:14:39Z
   (204, 204).
2. **Merge commits allowed.** The owner decided on 2026-12-13 that the template allows merge commits and keeps
   them allowed (squash stays allowed). The operator applied `allow_merge_commits=true` and
   `default_merge_style=merge` at 13:54:08Z by owner operation; `scripts/owner-ops/repository-template-settings.json`
   records it. The v2 stack merges with merge commits and tags releases on them, and Copier tracks provenance by
   tag, so the old squash-only rule no longer applies. The reviewers' normal merge commits therefore work, and the
   reviewbot needs no change.
3. The allowlist entry `cchifor/repository-template` (this change).
4. A converge of both reviewer hosts, from `ansible/`: `ansible-playbook reviewers.yml -t reviewbot`. The operator
   runs it later, at a time coordinated with dev-worker-4. Afterwards confirm on both hosts that the rendered
   configuration lists the repository. The file holds credentials: check names only, never print it.

Its pull requests come from `workstation-bot` and `renovate-bot`, both already merge authors.

## Notes

- A pull request that changes a protected file still gets a 405 from the bots. It goes through the owner path:
  `scripts/gitea-owner-merge.sh <repo> <PR> <full sha> --execute`. It waits for CI, then force-merges after the
  protected-files 405. Its gate reads `scripts/owner-ops/required-contexts-repository-template.txt`
  (`CI / verify (pull_request)`).
- A stacked pull request is merged into its base branch, not `main`. Hold the children with the `no-automerge`
  label (created on the repository 2026-12-13, id 363).

## Rollback

In this order:
1. remove the allowlist entry through review;
2. converge both hosts;
3. only then remove the reviewers' access.

Posted reviews stay.
