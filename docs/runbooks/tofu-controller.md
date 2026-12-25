# Runbook: tofu-controller, the in-cluster pull applier

Decision and limits: [ADR 0052](../decisions/0052-in-cluster-pull-applier.md). `$K` is `kubectl --context admin@ai`.

| Piece | Where |
|---|---|
| Controller, Roles, network policies | `kubernetes/apps/tofu-controller/`, Flux unit `tofu-controller` |
| No-op proof | `kubernetes/apps/tofu-controller-proof/`, Flux unit `tofu-controller-proof` |
| Proof module | `kubernetes/infra/tofu-controller-proof/` |
| State and plan | Secrets `tfstate-default-noop-proof` and `tfplan-default-noop-proof`, ns `tofu-controller`, encrypted |
| Readable plan | ConfigMap `tfplan-default-noop-proof`, ns `tofu-controller`, plain text |
| Passphrase | `af/tofu-controller/state-encryption`, field `passphrase`, generated once, never read by a person |

## OpenBao: what is created, and by what

Provision Job `openbao/openbao-tofu-controller-provision` (`kubernetes/apps/tofu-controller-proof/openbao-provision-job.yaml`),
with the breakglass token, like its siblings. It runs only once the proof unit is unsuspended (step 3), so the
operator's act is that merge. There is nothing to type.

- Policy `af-app-tofu-controller-state`: `path "af/data/tofu-controller/state-encryption" { capabilities = ["read"] }`
- Role `auth/kubernetes/role/af-app-tofu-controller-state`: ServiceAccount `tofu-controller-state-eso`, namespace
  `tofu-controller`, that policy, `token_ttl=1h`, `alias_name_source=serviceaccount_uid`, no selector, no audience
- Document `af/tofu-controller/state-encryption`, with a generated `passphrase`

## The no-op proof

Record the output of steps 2, 4 and 6 in the pull request of step 7. Put the `no-automerge` label on the pull requests
of steps 3 and 5 when opening them: the review bots merge a clean, green one by themselves, and these two are a
person's decision.

**1. Apply the mirror entry (operator).** This restarts zot, and a restart is an outage: read
`registry-cache.md`, "Reload or restart", and pick a quiet window.

```bash
just registry -e registry_zot_config_allow_restart=true
```

**2. Check that the mirror serves all three digests.** Each must answer 200. The first request makes zot fetch.

```bash
M=https://registry.chifor.me/v2/flux-iac
INDEX='Accept: application/vnd.oci.image.index.v1+json'
curl -sSI -H "$INDEX" $M/tofu-controller/manifests/sha256:0bda307fe93e9707d66224be44fbcc0e050c6c4533f449390b9ad81ed2201331
curl -sSI -H "$INDEX" $M/tf-runner/manifests/sha256:f355a568c4f803ee4276122f8b661382d058d7dc5cded285fd4616f824295516
curl -sSI -H 'Accept: application/vnd.oci.image.manifest.v1+json' \
  $M/charts/tofu-controller/manifests/sha256:d18189aa9ef11d5134eb9198bbb350856d53e78eb23193e57de96aeab2d8795d
```

**3. Turn it on (a reviewed pull request).** In one change:

- `suspend: false` in `clusters/ai/tofu-controller.yaml` and in `clusters/ai/tofu-controller-proof.yaml`;
- `ref.commit` in `tofu-controller-proof/source.yaml`: the full id of a commit on `main` that contains the module, for
  example the merge commit of the pull request that added it.

**4. Read the plan.** Nothing has been applied, so the first command must answer NotFound.

```bash
$K -n tofu-controller get secret tfstate-default-noop-proof
$K -n tofu-controller get terraform noop-proof -o jsonpath='{.status.plan.pending}{"\n"}'
$K -n tofu-controller get configmap tfplan-default-noop-proof -o jsonpath='{.data.tfplan}'
```

The id must be `plan-main-` and the first ten characters of the pin. The plan must be exactly the output `proof` and
"without changing any real infrastructure". Anything else: stop, do not approve.

Check the authority too. The first must answer `yes`, the others `no`:

```bash
C=system:serviceaccount:tofu-controller:tofu-controller; R=system:serviceaccount:tofu-controller:tf-runner
$K auth can-i list secrets -n tofu-controller --as=$C
$K auth can-i list secrets -n openbao --as=$C
$K auth can-i create pods -n default --as=$C
$K auth can-i patch terraforms.infra.contrib.fluxcd.io -n tofu-controller --as=$R
```

**5. Approve (a reviewed pull request).** Set `approvePlan` in `tofu-controller-proof/terraform.yaml` to exactly that id.

**6. Check the apply.** The first command prints `encrypted_data` among the keys and no `outputs`:

```bash
$K -n tofu-controller get secret tfstate-default-noop-proof -o jsonpath='{.data.tfstate}' | base64 -d | gunzip | jq 'keys'
$K -n tofu-controller get terraform noop-proof
```

**7. Close the approval (a reviewed pull request).** Set `approvePlan` back to `""`. The id stays the same while the pin
does, so an approval left in place would approve the next plan too. The object then reports `Ready=True` with
reason `TerraformPlannedNoChanges`: that is the no-op plan.

## When it does not work

| Symptom | Meaning |
|---|---|
| `Ready=Unknown`, `TerraformPlannedWithChanges` | Normal: it waits for step 5 |
| `forbidden` in the controller's log | A verb is missing from `rbac.yaml`. Nothing was applied. Add that verb; never turn the chart's RBAC on |
| Timeout fetching the artifact | The `allow-tofu-controller-artifacts` policy in `flux-system` |
| No runner pod, Secret not found | External Secrets has not delivered the passphrase: check the provision Job, then the ExternalSecret |
| GitRepository not Ready | The pin is unset, or not a commit of `main` |
| "decryption failed" | The passphrase changed. Restore the old value (`openbao-recovery.md`). Never delete the state to get past it |

To stop the applier at once: `$K -n tofu-controller scale deploy tofu-controller --replicas=0`, then `suspend: true` by
pull request.

## Remove it

One reviewed change per step, with neither unit suspended (Flux does not clean up after a suspended one). The order
matters: to delete a Terraform object the controller starts a runner pod, and that pod needs the encryption Secret. If
everything goes at once, the object hangs on its finalizer.

1. Remove `terraform.yaml` from `kubernetes/apps/tofu-controller-proof/`, and wait until
   `$K -n tofu-controller get terraform` is empty.
2. Remove the proof unit and the rest of its tree.
3. Remove the controller unit and its tree. The CRD and the namespace stay, with the state Secret; delete them by hand.
4. In OpenBao, once no state Secret is left: delete the role, the policy, and the document with its metadata.

## Not proven yet

Written from the v0.17.0 sources and tested offline. The first run of the steps above is the proof of: the Roles, the
network policies, the chart and images through zot, delivery of the passphrase, and the approval by commit.
