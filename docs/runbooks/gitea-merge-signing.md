# Runbook: the forge signs its merges

Gitea makes the merge commit itself, so nobody's own key can sign it. With this, the forge signs with a key of its own.
A reader of the public GitHub mirror can then tell a merge of the forge from a commit that only the mirror has. The first
reader is the source of the in-cluster applier (ADR 0052, condition 8).

| What | Where |
| --- | --- |
| Makes the key, once, and keeps it | `kubernetes/apps/apps/gitea/merge-key/`, Flux unit `kubernetes/apps/clusters/ai/gitea-merge-key.yaml` |
| Uses it, and says what is signed | `kubernetes/apps/apps/gitea/gitea.yaml`: `valuesFrom`, `initPreScript`, `[repository.signing]` |
| Leaves merge and squash as the only ways into `cchifor/ailab` | `scripts/owner-ops/ailab-merge-styles.ops`, an owner operation |
| Who may change these | The owner. `pr_reviewer_owner_approval_paths_by_repo` has the five lines; the reviewers go by `policy.json`, so the lines count when they are there too (ADR 0052, condition 6) |
| Tests | `scripts/tests/test-gitea-merge-signing.sh` (the real scripts under the pinned image, without a network; run by `.gitea/workflows/gitea-merge-signing.yaml` when one of these files changes) and `scripts/tests/test_gitea_merge_key.py` (the manifests) |

## What is signed

The setting is `MERGES: approved`. Gitea reads it as: the pull request goes to a **protected** branch, and at least one approval
counts when the forge writes the commit. An unknown value means `never`, without an error: after a typing mistake the forge merges
unsigned. In a list, an unknown word is left out and the other words hold.

| Commit | Signed |
| --- | --- |
| Such a pull request, merged as merge or squash | Yes |
| The same by force, when the branch's rule asks for more approvals or a review rejects it | Yes |
| The same, merged as rebase or rebase-merge | Yes, every commit that the rebase writes, those in the middle too. A plain rebase of a branch that is on top of main already writes none, so nothing is signed |
| The same, not merged, but its branch updated by rebase | Yes, every commit that the rebase writes |
| The same, its branch updated by merge | No |
| The same, merged as fast-forward-only | No: the forge makes no commit |
| A pull request without a counted approval, also by force, or into a branch without protection | No |
| A push, by anybody | No. A commit that has a signature already keeps it |
| An edit in the browser or over the API, the wiki, the first commit of a repository | No, by choice |

An unsigned merge still merges. Nothing on the forge asks for a signature: the branch rule "require signed commits" would
refuse every pull request, because it looks at the commits of the branch too.

**A repository whose signatures somebody reads allows no rebase.** Only then has the forge merged what it signs
there. For `cchifor/ailab` that is `scripts/owner-ops/ailab-merge-styles.ops`: no rebase, no rebase-merge, no
fast-forward-only and no update of a branch by rebase, for administrators too. The two ways that are left, merge and squash, are
signed. It must be in place before a reader pins the key.

**What a signature says:** this forge wrote the commit, for a pull request with one counted approval into a protected branch.
**What it does not say:** in which repository, whether that one allows a rebase, who approved, who merged, whether the rule of the
branch was kept, or whether the commit is the newest one. One key serves the whole forge. So a signature is no approval by itself.
Who may approve and merge into a branch is the rule of that branch, and a reader that needs more than "it comes from this forge"
checks it itself. The limits of these rules are recorded with the owner and the operator.

## Before anything pins this key

The forge can sign before these two are settled, because nothing reads the signature yet. The first reader comes after them. Each
is a condition of the step that it names: that step does not begin until the answer is recorded with the owner and the operator.

| Condition of | To be settled before it |
| --- | --- |
| **The step that pins the public half** (ADR 0052, condition 8) | What the reader needs besides a good signature. The signature says that this forge wrote the commit, for an approved pull request into a protected branch. It does not say that the commit is on `main` of `cchifor/ailab`. Either the forge's own rules make sure of that, or the reader checks it |
| **The step that completes the reviewers' list** (ADR 0052, condition 6) | Which paths belong to this key. The five lines name the files of the key and its settings. What the cluster runs is put together from more files than these. Each of those that has a say in the settings joins the list, or a recorded decision says why not |

## The key

OpenPGP, Ed25519, for signatures only, no subkey, no expiry (an expired key makes every merge on the forge fail).

1. Git declares Secret `gitea-merge-key` in namespace `gitea`, empty. Job `gitea-merge-key` makes the key in its memory and
   fills the Secret. Its log has the fingerprint, never the key.
2. A second run changes nothing. The Secret says which number its key has, and only a higher `KEY_NUMBER` makes another key.
   The Job is repeated about every hour: it asks for the Secret's metadata, sees the number and ends.
3. When the fingerprint is there, helm-controller upgrades the forge. The new pod takes the key into a home of gpg in memory.
4. Velero copies neither the Secret (its label) nor that memory (the pod's annotation), and the key is never on the data volume.
5. The encrypted etcd snapshots of `talos-backup` hold the Secret, as they hold every object of the cluster. They are the lasting
   copy of the key, and an older snapshot can hold an older key.

Whoever may read Secrets in this namespace may read this key, as with the forge's other Secrets; who that is, is recorded with the
owner and the operator.

**Why not in OpenBao, and why the owner types nothing.** Among the live objects the key is in one place, that Secret. OpenBao
would be one more; it needs a policy, a login and a run of its provisioning; and a new cluster could not install the forge before
the vault is open. Nothing is encrypted with this key, so there is nothing to save: a lost key is replaced by the next one. An
act of the owner with `scripts/gitea-owner-op.sh` cannot do it at all: Gitea has no API for its own signing key. So the owner
handles no key, and there is nothing to clean up afterwards.

**A key that is missing or broken at the start does not stop the forge.** Gitea signs only when the global Git configuration of its
own Git home says so. Every start of the pod takes that home away first (`[git] HOME_PATH`) and writes the word there only after
the key has made a good signature. `merge key: NOT READY` in the log of the init container means unsigned merges until the next
good start. One case is left: a key that breaks **while** the forge runs. Then every approved merge into a protected branch is
refused until the pod is restarted.

**A key that is not there holds back every change of the forge's release**, not the running forge: HelmRelease `gitea` says
`ValuesError` and does nothing until Secret `gitea-merge-key` has a fingerprint. That is what makes the first change one restart and
not two. What waits with it: "If the key does not come" below.

## Switching it on

**The forge restarts once.** Strategy `Recreate`: the old pod goes first. A plain restart was never timed here. The last
upgrade was away 4 min 42 s with a database dump in it (`docs/runbooks/gitea-upgrade.md`, "Record"); this one has no dump and no migration.
Plan for five minutes.

| When | Who | Does |
| --- | --- | --- |
| Before | Operator | The two looks below. Stages the recovery files (`docs/runbooks/gitea-upgrade.md`, step 3 of the procedure). Chooses a time with few CI jobs, and with no other rollout of the forge, the registry or a node |
| 10 minutes before | Operator | Announces the restart |
| | Owner | Approves the merge and the settings operation of the next line, in one sentence to the operator |
| | Operator | Merges the pull request |
| At once | Operator | From a checkout of the new `main`: `bash scripts/gitea-owner-op.sh scripts/owner-ops/ailab-merge-styles.ops --execute`, and the check in the header of that file. It comes before the key. If the forge is away already, run it when the forge is back: a reader must not pin the key before it |
| Some minutes later | Flux | Makes the key, then restarts the forge: first the mirror, the Job and the key |
| Then | Operator | The check afterwards |

The two looks before the merge. Gitea's Git home moves away from `/data/home`, so nothing that somebody put there may be needed:

```bash
k="kubectl --context admin@ai -n gitea"
$k exec deploy/gitea -c gitea -- ls -A /data/home
$k exec deploy/gitea -c gitea -- env HOME=/data/home git config --global --name-only --list | sort -u
```

Gitea 28.4.0 writes `.gitconfig` itself, with names from `core`, `diff`, `fetch`, `fsck`, `gc`, `maintenance`, `receive`, `safe`,
`transfer`, `uploadpack` and `user`. Another file (`known_hosts`, a key) or another name (`url`, `http`, `credential`,
`core.sshcommand`) was put there by hand: find out what needs it, and bring that into the values before the merge. The push mirror to
GitHub goes with a personal access token (ADR 0017), so over HTTPS, and needs nothing from that home.

Who notices: everybody who uses the forge while it is away. A CI job that ends in that time cannot report and fails; a longer
one goes on, if the forge is back within 10 minutes. Flux sources that read the forge show an error and keep their last
artifact; `flux-system` reads the GitHub mirror and does not notice. Merges look as before, with a signature: the
committer stays who it was. On GitHub the signed merges get the mark "Unverified" and older commits have no mark: GitHub does not
know this key. That mark says nothing about the commit. A reader checks against the public half that it pinned, not against GitHub.
In `cchifor/ailab` the buttons for rebase and fast-forward are gone.

### The check afterwards

```bash
k="kubectl --context admin@ai -n gitea"
$k get secret gitea-merge-key -o jsonpath='{.metadata.annotations.ailab\.io/merge-key-fingerprint}{"\n"}'
$k get pods -l app.kubernetes.io/name=gitea -o jsonpath='{.items[*].metadata.annotations.merge-key}{"\n"}'
$k logs deploy/gitea -c init-directories | grep 'merge key'
```

The same 40 characters three times. Then the next merge of an approved pull request: `verified` is `true`, and the same commit is on
the mirror.

```bash
bash scripts/gitea-api.sh GET /repos/cchifor/ailab/branches/main | grep -oE '"verification":\{"verified":[a-z]*|"id":"[0-9a-f]{40}"'
git ls-remote https://github.com/cchifor/ailab.git refs/heads/main
```

| What you see | What it is |
| --- | --- |
| HelmRelease `gitea` says `ValuesError` | The key is not made yet. The next section |
| The same, and the Job's log says `merge key <number> stays` | The Secret has the annotations of a key, but no `fingerprint` in its data: it was edited by hand, or restored in part. The Job looks at the number only, so waiting does not help. Raise `KEY_NUMBER` above that number: "Another key" |
| `merge key: NOT READY` in the init container's log | The forge runs, and its merges are unsigned. The line above it says why |
| `verified` is `false` with `gpg.error.not_signed_commit` | That commit was a push, a merge without a counted approval, a fast-forward, or it is older than the key |

### If the key does not come

The forge runs on as before the merge. What waits: the Flux layer `apps` waits for HelmRelease `gitea`, and says so after 15 minutes.
Until the key is there

- `edge-proxy`, `edge-certificates`, `edge-connector` and `relay-budget-authority` take no change, because they depend on `apps`. What
  they have brought up keeps running;
- a change of another app in `apps` is applied, but late, because every run waits 15 minutes for the forge;
- no change of the forge's own release goes out, not even an urgent image.

`$k logs job/gitea-merge-key` says why there is no key, and `$k get pods -l app.kubernetes.io/name=gitea-merge-key` shows a pod that did not start.
**No fingerprint 15 minutes after the merge: revert the pull request.** Flux takes the revert when its running wait ends, up to 15
minutes later. The forge is not restarted by it, because it never left its old release.

### If the forge does not come back

A revert is a merge on the forge, so it cannot be the first step, and the release is never rolled back by itself
(`RetryOnFailure`). Take the forge back by hand and revert then. `docs/runbooks/gitea-upgrade.md`, "Rollback", has the commands; there was no
migration, so its steps 2 and 4 (database, volumes) are left out:

1. Step 1: freeze HelmRelease `gitea`, and wait until no Helm action is pending. A failing one takes up to 15 minutes.
2. Step 3: `helm upgrade` with the staged values and chart. `app.ini` keeps the new settings; without a key they sign nothing.
3. Step 5: start and verify, revert the pull request on the forge, and unfreeze when the revert has arrived in the cluster.

### The public half, for a reader

First "Before anything pins this key", above. The forge serves the public half to anybody with a login, exactly as a file wants it:

```bash
bash scripts/gitea-api.sh GET /repos/cchifor/ailab/signing-key.gpg | sed 1d > <file>
```

(`sed 1d` takes the HTTP status off.) A reader pins that file in Git, through a reviewed pull request; it does not fetch the key
when it needs it. The reviewer compares the file's fingerprint, `gpg --show-keys <file>`, with the first line of the check
above: that one comes from the cluster, where the key was made, and not from the forge.

### The way back

Tell the readers first: one that verifies stops at the first unsigned merge. Commits that are signed stay signed, and the pinned
public half still verifies them. Then one of these, each with one restart:

- **Stop signing:** `SIGNING_KEY: none` in `gitea.yaml`.
- **Take all of it out:** revert the pull request. `app.ini` keeps the settings (`docs/runbooks/gitea-upgrade.md`), which does no harm:
  without a key they sign nothing. **The Secret stays in the cluster** (`prune: disabled`), so when the change comes back the same key
  signs, and every pin is still right. The merge settings of `cchifor/ailab` stay too; their inverse is in the header of the ops file.
- **Give the key up for good:** a pull request takes the line `prune: disabled` away in
  `kubernetes/apps/apps/gitea/merge-key/merge-key.yaml`, and the revert comes after Flux has applied that one. Now Flux deletes the
  Secret, and a key that is made later is another one, though it has number 1 again: every reader has to pin it anew.

After a restore of the control plane, "the same key" is not certain until the fingerprint has been compared: the next section.

## Another key

When the key may not be trusted any more, or to change it: raise `KEY_NUMBER` in
`kubernetes/apps/apps/gitea/merge-key/merge-key.yaml`. The Job makes the next key **over** the old one, and the forge restarts by
itself and signs with it. Announce that restart too.

**Never revert that pull request; go on to the next number.** The number does not go down: after a revert the new key stays, and the
Job says so in its log and changes nothing.

Every reader that pins the old key refuses the merges from then on, until a reviewed pull request gives it the new public half.
That is the intent.

**After a restore of the control plane, compare the fingerprint with the pinned one.** When Flux is ready again and the Job has run
(about an hour): the first line of "The check afterwards" against `gpg --show-keys <file>` of the file that the readers pinned. The
same 40 characters: nothing to do. An old key: raise `KEY_NUMBER` above the number in the Secret's annotation
`ailab.io/merge-key-number`. After that, or when the Job has already made a new key by itself, every reader pins the new public half.

**When the Secret is lost**, the running forge goes on with the key it has in memory. Flux declares the Secret again within 10 minutes, and the
Job fills it when its last run is an hour old and Flux makes it again: up to about 80 minutes in all, and until then "If the key does not
come" holds. A higher `KEY_NUMBER` does it at once. Either way it is another key, with a restart and a new pin for every reader.
