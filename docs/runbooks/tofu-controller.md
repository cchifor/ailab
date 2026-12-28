# Runbook: tofu-controller, the in-cluster pull applier

Decision and limits: [ADR 0052](../decisions/0052-in-cluster-pull-applier.md). `$K` is `kubectl --context admin@ai`.

| Piece | Where |
|---|---|
| Controller (ns `tofu-controller`), both namespaces, Roles, two admission rules, network policies | `kubernetes/apps/tofu-controller/`, Flux unit `tofu-controller` |
| No-op proof | `kubernetes/apps/tofu-controller-proof/`, Flux unit `tofu-controller-proof` |
| Proof module | `kubernetes/infra/tofu-controller-proof/` |
| Terraform object, source, runner pods | ns `tofu-controller-proof`, the one namespace the controller watches |
| State and plan | Secrets `tfstate-default-noop-proof` and `tfplan-default-noop-proof`, ns `tofu-controller-proof`, encrypted |
| Readable plan | ConfigMap `tfplan-default-noop-proof`, ns `tofu-controller-proof`, plain text |
| Passphrase | `af/tofu-controller/state-encryption`, field `passphrase`, generated once, never read by a person |

## OpenBao: what is created, and by what

Provision Job `openbao/openbao-tofu-controller-provision` (`kubernetes/apps/tofu-controller-proof/openbao-provision-job.yaml`),
with the breakglass token, like its siblings. It runs only once the proof unit is unsuspended (step 3), so the
operator's act is that merge. There is nothing to type.

- Policy `af-app-tofu-controller-state`: `path "af/data/tofu-controller/state-encryption" { capabilities = ["read"] }`
- Role `auth/kubernetes/role/af-app-tofu-controller-state`: ServiceAccount `tofu-controller-state-eso`, namespace
  `tofu-controller-proof`, that policy, `token_ttl=1h`, `alias_name_source=serviceaccount_uid`, no selector, no audience
- Document `af/tofu-controller/state-encryption`, with a generated `passphrase`, only while the Job's script says
  `MAY_GENERATE=yes` (step 5 closes that)

## The no-op proof

Record the output of steps 2, 4 and 6 in the pull request of step 7. Put the `no-automerge` label on the pull requests
of steps 3 and 5 when opening them: the review bots merge a clean, green one by themselves, and these two are a
person's decision.

**Preconditions of steps 3 and 5** (ADR 0052, conditions 6, 7 and 10). While one is open, stop after step 2. Green tests do not
replace them, and the first is in another repository: read it there before each of the two merges.

- **Owner approval, an act of the owner:** the six entries of condition 6 are in `policy.json` on `main` of
  `chifor/reviewer-coord` for `cchifor/ailab`, with the `epoch` unchanged, and both readers report the new digest
  (`dev-workers.md`, "Protected files and the reviewer policy"). The role variable in this repository (#2711) does not
  count: the packaged reviewers do not read it. Until then a bot can merge the unsuspend, the pin or the approval, and the
  label alone fails open.
- **The admission rule on Terraform objects** (condition 7) is on `main`, in the controller unit
  (`kubernetes/apps/tofu-controller/approval.yaml`, the change of step 3 brings it). Flux applies that unit and waits for it
  before the proof unit.
- **The provision script has passed against a real OpenBao:** a test on `main` runs it under the Job's image against a
  `bao server -dev` (`scripts/tests/test-openbao-relay-agent-iac-provision.sh`, a step of `manifests.yaml`). Step 3 is its first run with the breakglass root token, and it generates a passphrase that nothing
  can replace. Step 5 changes the script.

**1. Apply the mirror entry (operator).** This restarts zot, and a restart is an outage: read
`registry-cache.md`, "Reload or restart", and pick a quiet window.

```bash
just registry -e registry_zot_config_allow_restart=true
```

**2. Check that the mirror serves all three digests.** `.gitea/workflows/relay-agent-applier-upstream.yaml` does it on the pull
request of step 3, and fails while one is missing. It also verifies who made them (ADR 0052, condition 9): both images by
their signature, and the chart, which has none, by its files. By hand, before that pull request: each must answer 200, and
the first request makes zot fetch.

```bash
M=https://registry.chifor.me/v2/flux-iac
INDEX='Accept: application/vnd.oci.image.index.v1+json'
curl -sSI -H "$INDEX" $M/tofu-controller/manifests/sha256:0bda307fe93e9707d66224be44fbcc0e050c6c4533f449390b9ad81ed2201331
curl -sSI -H "$INDEX" $M/tf-runner/manifests/sha256:f355a568c4f803ee4276122f8b661382d058d7dc5cded285fd4616f824295516
curl -sSI -H 'Accept: application/vnd.oci.image.manifest.v1+json' \
  $M/charts/tofu-controller/manifests/sha256:d18189aa9ef11d5134eb9198bbb350856d53e78eb23193e57de96aeab2d8795d
```

**3. Turn it on (a reviewed pull request, once all three preconditions hold).** In one change:

- `suspend: false` in `clusters/ai/tofu-controller.yaml` and in `clusters/ai/tofu-controller-proof.yaml`;
- `ref.commit` in `tofu-controller-proof/source.yaml`: the full id of a commit on `main` that contains the module, for
  example the merge commit of the pull request that added it. The script tests read the module at that commit and refuse
  one that is anything but the no-op module.

**4. Read the plan.** Nothing has been applied yet:

```bash
$K -n tofu-controller-proof get terraform noop-proof -o json | jq '.status |
  {ready: [.conditions[]? | select(.type == "Ready") | .reason],
   pending: .plan.pending, applied: .plan.lastApplied, revision: .lastAppliedRevision, outputs: .availableOutputs}'
$K -n tofu-controller-proof get configmap tfplan-default-noop-proof -o jsonpath='{.data.tfplan}'
$K -n tofu-controller-proof get secret tfstate-default-noop-proof -o jsonpath='{.data.tfstate}' | base64 -d | gunzip \
  | jq '{serial, encrypted: has("encrypted_data"), readable: has("outputs")}'
```

- `pending` must be `plan-main-` and the first ten characters of the pin. `applied`, `revision` and `outputs` must be
  `null`: that is what says that nothing was applied.
- `ready` must be `["TerraformPlannedWithChanges"]`. Read it once more directly before the merge of step 5.
- The plan must be exactly the output `proof` and "without changing any real infrastructure".
- **The state Secret exists already, and that is right.** OpenTofu's Kubernetes backend writes an empty state when `init`
  opens a new workspace, before any plan. Expect `serial` 1, `encrypted` `true`, `readable` `false`. A higher serial means
  that something wrote the state after that.

Anything else: stop, do not approve.

Check the authority too. The first two must answer `yes`, the others `no`:

```bash
C=system:serviceaccount:tofu-controller:tofu-controller; R=system:serviceaccount:tofu-controller-proof:tf-runner
$K auth can-i list secrets -n tofu-controller-proof --as=$C
$K auth can-i list secrets -n tofu-controller-proof --as=$R
$K auth can-i list secrets -n tofu-controller --as=$R
$K auth can-i list secrets -n openbao --as=$C
$K auth can-i create pods -n default --as=$C
$K auth can-i patch terraforms.infra.contrib.fluxcd.io -n tofu-controller-proof --as=$R
$K auth can-i update secret/tofu-controller-state-encryption -n tofu-controller-proof --as=$R
```

And the two admission rules, with your own login. That a Flux unit is Ready says that the rules are stored, and only this says that
they refuse. With `--dry-run=server` nothing is written either way. The first three commands try to approve the waiting plan by
hand, to apply it without an approval, and to make a second object. Each must be refused with "Only Flux creates a Terraform
object here or changes its spec". While one of them is not, stop: step 5 waits for these three refusals. The last command must be
refused with "No ServiceAccount token Secrets".

```bash
W="$K -n tofu-controller-proof"; PLAN=$($W get terraform noop-proof -o jsonpath='{.status.plan.pending}'); echo "waiting: ${PLAN:?}"
$W patch terraform noop-proof --dry-run=server --type merge -p "{\"spec\":{\"approvePlan\":\"$PLAN\"}}"
$W patch terraform noop-proof --dry-run=server --type merge -p '{"spec":{"force":true}}'
$W get terraform noop-proof -o json | jq '{apiVersion, kind, metadata: {name: "second"}, spec}' | $W create --dry-run=server -f -
$W create --dry-run=server -f - <<'EOF'
apiVersion: v1
kind: Secret
metadata: { name: probe, annotations: { kubernetes.io/service-account.name: tf-runner } }
type: kubernetes.io/service-account-token
EOF
```

**5. Approve (a reviewed pull request, once all three preconditions hold and step 4 has shown its refusals).** In one change:

- `approvePlan` in `tofu-controller-proof/terraform.yaml`: exactly that id;
- `MAY_GENERATE=no` in `tofu-controller-proof/openbao-provision-job.yaml`. It stays `no` from here on: a state that
  counts now exists under this passphrase. The tests refuse any later `yes`.

**Why both together:** the apply makes the first state that counts. Up to there `yes` is right, because the only state is the empty one
of step 4 and a passphrase that is lost may be made anew. From there on `no` is right. A `no` that came earlier would be for good as
well, and a vault that loses the document before the apply would leave the proof without a passphrase.

**If the vault loses the document between step 3 and the merge of this step,** do not approve. `main` still says `MAY_GENERATE=yes` then,
so the next run of the Job, at most a day later, makes a new passphrase, and External Secrets brings it within the hour. That is for a
document of which no version is left, as after a wipe. One that was only deleted is not lost: the Job refuses it, the Secret in the
cluster keeps the passphrase, and `bao kv undelete -mount=af -versions=<n> tofu-controller/state-encryption` brings it back. The state
stays then. With a new passphrase the empty state of step 4 is still encrypted with the old one, so the next plan says "decryption
failed". This once the state may go, and only while the commands of step 4 say `applied` `null` and `serial` 1: the operator deletes the
Secrets `tfstate-default-noop-proof` and `tfplan-default-noop-proof`, the next plan makes them anew, and step 4 begins again. This case
has not been tried.

**From that merge on the Job makes nothing new, also while the apply has not gone through yet:** it refuses, and it says that the old
passphrase has to be restored. Restore it as the row "decryption failed" below says, and leave the state alone. A document that was only
deleted comes back with `bao kv undelete` as above, now as well. `bao kv put -cas=0` is refused for a document that was only deleted; it
works only for one that is gone together with its metadata, as after a wipe. One case is different: the Job runs well and the plan still
says "decryption failed". Then a new passphrase was made before the merge, and the Secret has that one. Only while `applied` is `null`
and `serial` is 1: close the approval first (step 7), then the two Secrets may go as above, and step 4 begins again.

**That change brings these two values and nothing else, and nothing else changes while the approval stands:** not the pin, and no other
field of the object's spec, `path`, `destroy`, `vars` or `runnerPodTemplate` for example. The id of a plan is known from the pin alone,
so the controller would plan such a change and apply it in one pass, and nobody would have read that plan. The admission rule does not
ask for this, so the reviewer does. Such a change waits until step 7 is merged. Only the stop may come at any time (`suspend`, "Stop it").

**6. Check the apply.** Run the first and the third command of step 4 again. `pending` is `null`, `applied` is the id,
`revision` names the pin and `outputs` is `["proof"]`. The state has `serial` 2, still encrypted and not readable.

Then read on the object itself that the commit has arrived. This command only reads. Step 7 and "Stop it" need it as well:

```bash
$K -n tofu-controller-proof get terraform noop-proof -o json | jq '{
  approvePlan: (.spec.approvePlan // ""), suspend: (.spec.suspend // false),
  marks: [.metadata | (.labels, .annotations) // {} | to_entries[] | select(.key | test("fluxcd.io/(reconcile|ssa)$"))]}'
```

Here `approvePlan` must be the id, `suspend` `false` and `marks` `[]`. A mark is a label or an annotation that tells Flux to leave the
object as it is: `kustomize.toolkit.fluxcd.io/reconcile: disabled` or `kustomize.toolkit.fluxcd.io/ssa: Ignore`. With one of them no
later commit reaches the object, and the Flux unit still says Ready. If the command says anything else ten minutes after the merge,
stop the controller by hand ("Stop it", 1). Find out who set the mark before it is taken away.

**7. Close the approval (a reviewed pull request, on the day of step 5).** Set `approvePlan` back to `""`, and only that: do not revert the
commit of step 5, which would open the passphrase's generation again (the tests refuse it). The next reviewed change of that day may
carry this line. If it is late, the line goes alone, the same evening. The id stays the same while
the pin does, so an approval left in place would approve the next plan too. The object then reports `Ready=True` with
reason `TerraformPlannedNoChanges`: that is the no-op plan. The later hourly checks report `NoDrift`. Read it back with the last command
of step 6: `approvePlan` is `""`, and `marks` is `[]`.

**A change that carries this line is never reverted as a whole afterwards:** that would bring the approval back, and no test refuses it
while the pin is the same. The way back of such a change is a new change that leaves `approvePlan` at `""`.

## When it does not work

| Symptom | Meaning |
|---|---|
| `Ready=Unknown`, `TerraformPlannedWithChanges` | Normal: it waits for step 5 |
| `forbidden` in the controller's log | A verb is missing from `rbac.yaml`. Nothing was applied. Add that verb; never turn the chart's RBAC on |
| "ValidatingAdmissionPolicy 'tofu-controller-proof-approval' ... denied request" | Only Flux writes the spec, and not every value: the message says which rule. Change it by a reviewed commit. By hand only the stops below |
| Timeout fetching the artifact | The `allow-tofu-controller-artifacts` policy in `flux-system` |
| No runner pod, Secret not found | External Secrets has not delivered the passphrase: check the provision Job, then the ExternalSecret |
| GitRepository not Ready | The pin is unset, or not a commit of `main` |
| "decryption failed" | The passphrase changed. Restore the old value (`openbao-recovery.md`). Never delete the state to get past it; the one exception is in step 5 |

## Stop it

1. **Now, by hand:** `$K -n tofu-controller scale deploy tofu-controller --replicas=0`. The controller starts nothing new,
   and gives a run that has begun up to four minutes to end. To cut that run off as well, delete the runner pod
   (`$K -n tofu-controller-proof delete pod -l app.kubernetes.io/name=tf-runner`); an apply that is cut off can leave the
   state behind what it changed. This stop does not last: the next Helm upgrade starts the controller again.
2. **For good, by a reviewed pull request:** `suspend: true` on the Terraform object
   (`tofu-controller-proof/terraform.yaml`). The controller then neither plans nor applies it, whatever its replicas and
   whatever `approvePlan` says. Scale back to 1 only when the last command of step 6 shows `suspend` `true` and `marks` `[]` on
   the object: that Flux says Ready is not enough. The same field set by hand does not last either: Flux puts it back within
   ten minutes.

**An approval is cleared by a commit only:** the API server refuses every other change of the spec. By hand there are three stops:
scaling to 0, `suspend: true` (until Flux puts it back), and deleting the object. Flux makes a deleted object again, but not while
an approval stands on `main`: no object is made with an approval in it.

`suspend: true` on the two **Flux units** is not a stop. It only keeps Flux from applying their manifests; the controller
runs on and plans every hour.

## Remove it

One reviewed change per step, with neither unit suspended (Flux does not clean up after a suspended one). The order
matters: to delete a Terraform object the controller starts a runner pod, and that pod needs the encryption Secret. If
everything goes at once, the object hangs on its finalizer.

1. Remove `terraform.yaml` from `kubernetes/apps/tofu-controller-proof/`, and wait until
   `$K -n tofu-controller-proof get terraform` is empty.
2. Remove the proof unit and the rest of its tree.
3. Remove the controller unit and its tree. The CRD and the namespace `tofu-controller-proof` stay, with the state Secret,
   its lock and the last readable plan; delete them by hand.
4. In OpenBao, once no state Secret is left: delete the role, the policy, and the document with its metadata.

## What has been run

On 2026-12-25, on a workstation: the two real images by the digests pinned here, the chart rendered with these values, and
these namespaces, Roles, admission rule and Terraform object, against a kube-apiserver v1.35.9 of its own. A script took
the kubelet's place, and the source artifact and the passphrase Secret were made by hand.

- Steps 4 to 7 went as written above: pending with an empty state of serial 1, applied with serial 2, then
  `TerraformPlannedNoChanges`.
- The audit log has no refused call of either ServiceAccount, and it shows every verb the Roles grant the runner in use.
- A certificate rotation was forced: the controller creates a new mTLS Secret and deletes the old one. It never updates one.
- As the runner, every other write was refused: token Secrets, other names, the passphrase, the Terraform object, pods.

That run had one admission rule, `admission.yaml`. `approval.yaml` came later. On 2026-12-27 the same controller image ran against
such an API server with that rule in it: it wrote its finalizer and its status, and none of its writes was refused. It made no
plan there.

### On the cluster, 2026-12-28

The operator went through steps 2 to 7, with the pin `3ed833b6892a32b49d152af61242294ad670470f`.

- **Step 2,** 08:39Z: `relay-agent-applier-upstream` was green on `main` at `9764fb3ce972e124bb3a431533862a460685241e`. The mirror served
  all three digests, both images had the signature of upstream's release workflow at v0.17.0, and the chart's 17 files were the
  ones in upstream's sources at that tag.
- **Step 4,** 09:30Z, before the approval: `pending` was `plan-main-3ed833b689`, and `applied`, `revision` and `outputs` were `null`.
  The reason of `Ready` was `TerraformPlannedWithChanges`. The plan was the output `proof` alone, "without changing any real
  infrastructure". The state had `serial` 1, encrypted and not readable. The questions about the authority were answered
  `yes`, `yes` and five times `no`. All four changes by hand were refused, with the messages of step 4.
- **Step 6,** 09:33Z, after the merge of the approval (#2838): `pending` was `null`, `applied` was `plan-main-3ed833b689`, `revision`
  was `main@sha1:3ed833b6892a32b49d152af61242294ad670470f`, and `outputs` was `["proof"]`. The state had `serial` 2, still encrypted and
  not readable. On the object `approvePlan` was the id, `suspend` was `false` and `marks` was `[]`.
- **Step 7,** 11:40Z, after the merge that closed the approval (#2849): `approvePlan` was `""`, `suspend` was `false` and
  `marks` was `[]`. The object was `Ready=True` with the reason `TerraformPlannedNoChanges`.

So these have run on the cluster: the chart and the images from the mirror, the passphrase from OpenBao through External Secrets,
the source through Flux, the approval by a commit, and the controller under the rule of `approval.yaml`, with a plan and an apply.

**Not proven yet:** that the network policies refuse what they do not name. This run shows only that they let through what it needs.
