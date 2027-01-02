# The VM agent and the live Relay hub

The VM-per-agent provider (relay issue 1051), gate R2. **Everything here ships off** and is switched on step by step
([The switches](#the-switches)); `python3 scripts/relay_agent_runtime.py check` says what is on. It needs a hub release that knows
VM sites: see [Which Relay release](#which-relay-release).

One fleet agent runs in one Proxmox VM. For that, two programs run in the cluster:

- **the hub**, which is there already. It runs from plain manifests (`kubernetes/apps/apps/relay/relay.yaml`), not from
  Relay's Helm chart, so what the chart does for VM sites is written here a second time and held against the chart by a test;
- **the VM agent**, in namespace `relay-vm-agent`. It alone holds the Proxmox token and makes the VMs.

```
site.yaml, identity.yaml, vnets.yaml, inventory
   -> scripts/relay_agent_site.py -> relay-site-input.json (what a VM is and where it runs)
        + the hub's cluster release, the Relay release that runs, the host facts
   -> scripts/relay_agent_runtime.py
        -> kubernetes/components/relay-vm-sites/site.json            the hub's site file
        -> kubernetes/apps/relay-agent-runtime/generated.yaml        the installer's input
```

| Files | What they do |
| --- | --- |
| `kubernetes/components/relay-vm-sites/` | The hub's side: the site file, the setting that lets the agent vouch for its own VM, the container that links the site's files, the hub's certificate as a client of the agent, the installer's right in the hub's namespace, the hub's way out to the agent |
| `kubernetes/components/relay-vm-site-approvals/` | The reviewed approvals ([Pairing a site by a commit](relay-agent-automation.md#pairing-a-site-by-a-commit)) |
| `kubernetes/components/relay-fleet-policy/` | The fleet policy as the owner merged it, the same with its signature, and the key that checks it |
| `kubernetes/apps/relay-agent-release/policy-signer-cronjob.yaml` | [The signer of that policy](#who-signs-the-policy) |
| `kubernetes/apps/relay-agent-runtime/` | The agent's side: the namespace, the installer's Job and rights, the Proxmox token out of OpenBao, the network policies. In `recovery/`, the Job of [run 2](#run-2) |
| `kubernetes/apps/relay-agent-guards/vm-agent.yaml` | What may be created in that namespace, and by whom. Active before the token is there |
| `kubernetes/apps/clusters/ai/relay-agent-runtime.yaml` | The Flux unit of the agent's side, suspended |

## Which Relay release

Every switch needs the same one: **Relay v0.31.0 or a later release**. v0.30.0 has the guest artifact, and no VM agent. From v0.31.0
on there is an installer that knows the command `release`, the hub's image holds the program of the container `vm-binding-link`, and
the hub takes another key for a site that is paired already. What is written here was compared with Relay's chart before that
release; the comparison is made [again with the release itself](#at-each-relay-release).

Nobody has to remember that. `check` opens switch 1 only with a release part, only an installer of such a release prints one,
and the hub must not be older than the release of the part.

## Inputs

| File | The one place for |
| --- | --- |
| `kubernetes/infra/relay-agent-identity/site.yaml`, section `agent_site` | The site's name, its one slot, the number of the pairing (`attempt`), the number of the installer's run, and the owner's statement about [the token limit](#no-token-limit) |
| The same file, section `agent_policy` | The owner's limits for the agents, and the owner's id at the hub. Null until they are said; the pairing waits for them |
| `kubernetes/infra/relay-agent-identity/vm-agent-release.yaml` | The Relay release that runs, as one piece: the VM image an agent is cloned from, the agent's and the installer's image, the turn driver. Generated: [the pull request `relay-agent/vm-image`](relay-agent-automation.md#the-relay-release-and-the-image-built-from-it) changes it |
| `kubernetes/infra/relay-agent-identity/vm-agent-pair.yaml` | [An agent that is newer than its image](#an-agent-that-is-newer-than-its-image): the one pair of releases that the owner said yes to, or none |
| `kubernetes/infra/relay-agent-identity/vm-agent-release-part.json` | What that release says of any VM site: the runtime manifest, the digests of the harness, the smallest version of the agent. Printed by the release's own installer, and moved by the same pull request |
| `kubernetes/components/relay-fleet-policy/policy-public-key.pub` | The public half of the owner's policy key |
| `kubernetes/components/relay-fleet-policy/policy-request.json` | The policy as the owner merges it, before it is signed. The signer in the cluster reads it from main, and it is in no object there |
| `kubernetes/components/relay-fleet-policy/policy.json` | The same policy with its signature |

Everything else has its place already, and `show` names it. **Nothing is typed twice**: a test looks for each value of the
site in every file that a person wrote, this page included.

```bash
python3 scripts/relay_agent_site.py render       # first: the half the R1 gate is told too
python3 scripts/relay_agent_runtime.py render    # the rest. CI runs both, and prints what is stale as one patch
python3 scripts/relay_agent_runtime.py check     # is every file current, and is no switch on too early?
python3 scripts/relay_agent_runtime.py show      # each value, its place, and what is still unset
```

While a value is unset, the site file and the input are `{"unset": [...]}`. The hub and the installer both refuse that.

`vm-guest-release.json` beside it says the same of the release that `ansible/relay-agent-vm-image-inputs.yml` pins, from which
the *next* VM image is built. **All images come from one Relay release**, but for [one named pair](#an-agent-that-is-newer-than-its-image),
and a new pin changes nothing that runs until its VM image is built and accepted.

**The release part is not the cluster site's.** `kubernetes/components/relay-cluster-release/release.json` has a runtime
manifest too, and Relay refuses that one for a VM: it would show only at the owner's policy, after the approval. So `check`
refuses switch 1 with a part that states no managed Pi, or that is of another release than the images beside it.

### An agent that is newer than its image

A VM image is built, tested by the gates and accepted for one Relay release. A later release often changes nothing of what is in it. Then
its VM agent may run from the image that stands, and no template is built and tested again. Four things have to hold, and `check` or
the tool that writes the pull request refuses each that does not:

1. **The same guest for an agent.** The turn driver and the versions of the harness are equal in both releases. The code compares the two
   signed guest artifacts when it proposes the pair, and CI does it again for every commit while the older release is the pinned one. Once
   the pin has moved, `check` compares what runs with the values of the pair, and no artifact is read again. The artifacts themselves are
   never equal: the connector in them carries its release's version, which the hub stores and compares with nothing. The pair names it, and
   every other file that differs, in `differs`.
2. **The image that stands, and no other**: the one that was built from the guest artifact of the older release, as the cluster reports it.
3. **The pair is named**, in `kubernetes/infra/relay-agent-identity/vm-agent-pair.yaml`: both releases, each with the digest of its guest
   artifact, the newer one's commit, and the files that differ. The merge of that file is the owner's yes to this pair and to no other. A
   second artifact of the older release is another pin, and none of the pair.
4. **Everything else is one release**: the agent, its installer, the release part, and a hub that is not older.

The image is never the newer one. Nobody writes the file by hand: `scripts/relay_agent_relay_release.py` proposes the pair in the pull
request `relay-agent/relay-release` whenever the four hold, together with what then runs. When the guest differs, the same pull request moves
the pin instead and says why, and a new image is built. The pair ends by itself when agents run from the image of a newer release.

### Who makes each value

| Value | Made by | Reaches Git by |
| --- | --- | --- |
| Digests of the guest artifact, of the agent and of the installer, and the release part | Relay's release; the operator's signature | Pull request `relay-agent/relay-release`. The merge that moves the hub's image starts the search, and from switch 1 on it is repeated every hour |
| Name and digest of the VM image | The build in the cluster | Pull request `relay-agent/vm-image` |
| Name of the key's Secret, the policy's epoch, the Job's name | `render` | The patch that CI prints on the pull request ([how](relay-agent-automation.md#what-is-generated-and-is-never-typed)); a pull request of the automation has it already |
| `attempt`, for a new image or release | `relay-agent/vm-image` raises it itself | The same pull request |
| `attempt`, after a restore, a denial or a lost key; `run`, when a Job gave up | **A person decides it** | One number in a pull request |
| The site's public key | The installer | Pull request `relay-agent/site-approval` |
| The approver's subject | The hub has it. The operator, once, with `approver` | An encrypted Secret |
| The comparison with Relay's chart | [`generate`](#at-each-relay-release), from a private checkout | **By hand: the chart's part once for each hub release, the installer's once for each release that the VM agent comes from.** Open: see below |
| The owner's limits, and the owner's id at the hub | **The owner decides them.** The operator reads the id once, from the row of the hub that also has [the approver's subject](relay-agent-automation.md#the-approver) (table `users`, column `id`) | Section `agent_policy` of `site.yaml`, in merge C |
| The policy to sign | `scripts/relay_agent_policy_request.py`: the pins by Relay's program `vm seed` in the hub's image, the limits from that section, the site from its key, the dates from the day | `policy-request.json`, in the pull request with the approval; a later one in `relay-agent/policy-request` |
| The policy's signature, and the public half of its key | [The signer in the cluster](#who-signs-the-policy) | `policy.json`, in the pull request `relay-agent/fleet-policy`, merge E; `policy-public-key.pub`, in merge C |
| `no_token_limit` | **The owner decides it** | One word in a pull request, before the pairing |

**One open point, with the smallest proposal. It is not built.** *The comparison:* CI may not read Relay's repository, and the result holds
digests only. Relay's release could print the hub's part of the chart for a given input, as it prints the release part; the pull request
`relay-agent/relay-release` would then carry the comparison. It needs a command in Relay's installer, and no credential.

## What the installer does

The Job `relay-vm-agent-install` runs Relay's own installer image. In this order, and with nobody typing a step, it

1. gets the hub's recovery generation from its init container ([below](#the-recovery-generation));
2. waits until what others make is there (`prerequisites_pending` names what is missing): the namespace with its level
   `restricted`, the Proxmox token, and the hub's certificate as a client of the agent;
3. makes the site's keys, as Secrets of its namespace that exist nowhere else;
4. publishes what the approval needs in ConfigMap `relay-vm-site-approval-request`, asks the hub to pair the site, and waits;
5. after the approval: waits for the signed policy (`fleet_policy_pending`);
6. with the policy: applies the agent's certificate and the hub's ConfigMap of the site (`relay-vm-site-binding`, in the hub's
   namespace), and then the agent.

It waits with its pod running, up to six days for each thing. Exit 3 says that one of them was still missing then, and exit 4 that
another run stored the site's state in between. Neither is a failure: the next pod goes on. The Job
gives up after seven days, or after six failures; `docs/runbooks/vm-agent.md` of the relay repository explains each code. A new
image, input or policy makes another Job by itself, with an input ConfigMap of its own. To run the same one again, raise `agent_site.run`.

**Three certificates**, all from ClusterIssuer `ailab-ca`: the agent's two listeners share one, the hub has one as the
client of both, which comes with the hub's side and not from the installer, and OpenBao's is there already. One CA signs both sides, so
its public half, which is in this repository, is the only anchor. The agent admits the hub's certificate by its name, not every certificate of that CA. cert-manager renews
them and both programs read the files again.

### The recovery generation

The site's pin holds the generation of the hub's database, and the hub refuses another one. That value is never in Git
(`docs/runbooks/relay-researcher-hub-upgrade.md`). So the reviewed input says `null`, and `relay_agent_runtime_input.py`
reads the value from the hub's own ConfigMap `relay-recovery-generation` when the installer starts. After a restore of the hub
the site is [paired anew](#pairing-anew).

## The merges of R2

Five, in this order. The owner merges each, and nobody types a value into one. What can go back together is one merge. Before C a small one
switches [the signer of the policy](#who-signs-the-policy) on.

| | Merge | Made by | It waits for | The way back |
| --- | --- | --- | --- | --- |
| A | **The hub's release** (switch 0) | The operator, as each hub release | [That release](#which-relay-release), signed; no other hub work in that hour | None by the image: it migrates the database. A newer release repairs. So it is alone |
| B | **What agents run from**: `relay-agent/vm-image`, with the VM image that was built from the hub's release. When the image that stands is of an older one, `relay-agent/relay-release` comes before it. With the same guest that one is enough, by [the pair](#an-agent-that-is-newer-than-its-image); otherwise it has a new image built | The automation. For a new pin or a pair the operator makes a branch from its proposal and adds [the installer's part](#at-each-relay-release) | A, and a finished VM image | A revert, while C is off. It is alone because a machine writes its digests from what the registry and the cluster say |
| C | **R2 on** (switches 1, 2 and 3), with the policy key, [the statement](#no-token-limit) and [the owner's limits](#what-the-policy-says) | The operator, with [three commands](#merge-c-r2-on) | A and B; [the signer runs](#merge-c-r2-on); the R1 gate passed; the line `auth/kubernetes/role/af-app-relay-vm-agent written` in the log of the provision Job ([switch 2](#switch-2-the-agents-side)), which nothing here can see | One revert, until D is merged. Afterwards [switch by switch](#going-back) |
| D | **`relay-agent/site-approval`**: the site, and the policy for it, not signed yet | The automation, from what the site asks for | C has run, and the site's key is there | A revert, before E. The site then has no policy, and no agent. It still asks, so the automation opens D again. When the signer took the epoch in between, the new one has the next: an epoch stands for one policy |
| E | **`relay-agent/fleet-policy`**: the signed policy (switch 4), and [run 2](#run-2) on | The automation, from the signature that the cluster reports | D, and the line that [the hub has approved the site](#switch-3-pairing); the signature; [run 2](#run-2) ready to begin; and that nobody works with the hub | [Going back](#going-back), row 4 |

**Why D cannot be part of C:** the approval names a key that the site makes after C. **Why E cannot be part of D:** the signature is over
what the owner has merged, and its merge is a rollout of the hub, whose moment is chosen. `check` compares the two, so E adds nothing to
what D said.

The merge of D is the owner's yes to the site **and** to the policy. The policy names an installation, and that is worked out from the
site's key: `check` refuses a policy for another key than the one in the approval, so a wrong pair cannot merge.

### Merge C: R2 on

**The signer runs before it.** CronJob `relay-agent-policy-signer` comes suspended. When the log of the provision Job has the line
`auth/kubernetes/role/relay-agent-policy-signer written`, one merge sets `suspend: false` in
`kubernetes/apps/relay-agent-release/policy-signer-cronjob.yaml`. The first run after it publishes two things in one write: the public half of
the key, and that no epoch was taken yet. The second command below takes the half from there, and fails before. The third refuses while the
CronJob is suspended in this tree. So the report has its answer when the automation makes the first policy, which comes only after C.

```bash
python3 scripts/relay_agent_pairing.py approver                      # once: whose name an approval carries. It asks, and encrypts
python3 scripts/relay_agent_report.py policy-key --out <file>        # the public half of the policy's key, as the cluster reports it
python3 scripts/relay_agent_runtime.py on --policy-key <file>        # everything else, or a refusal that says what is missing
```

The last one writes nothing as long as `check` would refuse the result, so [the owner's limits](#what-the-policy-says) come into `site.yaml`
before it. The pull request says how to go back, in this order:

1. **Before D is merged**: one revert of this merge. Nothing runs yet that needs an order. The unit is suspended by it, so the
   installer's Job stays where it is. It finds no VM sites at the hub, can do nothing, and ends after seven days at the latest.
   The Secret with the Proxmox token and what delivers it stay too, until the removal at the end of [Going back](#going-back).
2. **After D**: first the merges after this one, as in [Going back](#going-back), rows 4 and 3. Then the agent's unit, and only then the
   hub's side: an agent whose hub forgot it cannot clean up.

`scripts/tests/relay_agent_path_of_merges.py` makes this merge, its revert, and the merge again, and runs every test after each.

## The switches

What the merges turn on, one by one, with how to see that it is right. `python3 scripts/relay_agent_runtime.py check` runs in
CI and refuses a switch that is on without what is in its row. **No switch from 1 on is turned on before
`scripts/relay_agent_chart_contract.py` is on `main`**: its `check` holds `scripts/relay-agent-chart-contract.json` to the release of the hub,
and the program above does not.

| # | Switch | Where | It needs |
| --- | --- | --- | --- |
| 0 | The hub release, with everything below still off | the image in `kubernetes/apps/apps/relay/relay.yaml` | [that release](#which-relay-release), published. The hub's image has no signature: its digest comes from the release's receipt and is reviewed (`docs/runbooks/relay.md`). Signed are the images that the automation takes by themselves: the guest artifact, the VM agent, its installer and the worker image |
| 1 | The hub's side | `relay-vm-sites` **and** `relay-vm-site-approvals` in the components of `kubernetes/apps/apps/relay/kustomization.yaml`, together, with the schedule of `.gitea/workflows/relay-agent-relay-release.yaml` | switch 0 with that release or a newer one; every input set; the agent's release not newer than the hub's; `scripts/relay-agent-chart-contract.json`, its chart's part from the hub's release, its installer's part from the release of the VM agent |
| 2 | The agent's side | `suspend: false` in `kubernetes/apps/clusters/ai/relay-agent-runtime.yaml` | 1. The same release in the installer. The guards (`kubernetes/apps/clusters/ai/relay-agent-guards.yaml`) on, with `Deny` in each rule of `vm-agent.yaml`, and the unit `relay-agent-iac` on: its Job makes the login that reads the Proxmox token, within minutes after its script reached main, and [its log says so](#switch-2-the-agents-side). The node's VNet applied (`vnets.yaml`). And the R1 gate passed, which no script here can see |
| 3 | Pairing | `suspend: false` in `kubernetes/apps/clusters/ai/relay-agent-pairing.yaml`, with [the approver](relay-agent-automation.md#the-approver) and the schedule of `.gitea/workflows/relay-agent-pairing-review.yaml`; then the approval that the automation proposes | 2. The hub of that release: an older one reads no approvals file. [The statement](#no-token-limit) about the token limit |
| 4 | The policy | `policy.json`, and `relay-fleet-policy` in the hub's components | the site approved, and `policy-request.json` merged, of which `policy.json` is the signed form. The same release: its `vm seed` makes the policy that this hub accepts |

**Switches 0, 1 and 4 are rollouts of the hub, and a rollout is not short.** The old hub stops first. Then the new pod dumps the
database, publishes the artifacts and migrates, and only then the hub starts. The dump and the publishing may each take up to
30 minutes, and a scheduled backup that runs at that time can hold the volumes for up to an hour. Do them when nobody works with the hub.

**A hub that is away for more than 15 minutes ends every agent in a VM.** Nobody could renew its lease, so the hub ends it
when it is back, and has the VM stopped. The VM is not destroyed: what the agent did not push is on its disk and nowhere else. It keeps
the site's one slot until somebody removes the agent. So once an agent runs in a VM, let it finish and save its work before each
rollout of the hub, also before one that has nothing to do with this page.

### Switch 0: the hub release

1. In a Relay checkout at the release tag: [At each Relay release](#at-each-relay-release).
2. Move the hub's image as always (`docs/runbooks/relay.md`, "Backup-gated GitOps rollouts"): the
   rollout makes a backup, then migrates, then starts the hub. **There is no way back by the image alone from here on**
   ([Going back](#going-back)).

**It is right when** the hub is ready, and the workers it has go on.

### Switch 1: the hub's side

The inputs come first. The automation has proposed the Relay release, the VM image with the images that belong to it, and the host
facts, each in a pull request of its own. The **public** half of the policy key comes with this switch. `check` prints what is still
unset.

**The exception.** This switch sets `RELAY_VM_AGENT_ASSERTED_BINDING`: nothing independent of the VM agent checks which VM
gets an agent's identity. The owner accepted that for exactly one VM agent at a time. The generator refuses a second slot,
`check` refuses a second approved site and that setting in any other file, and the hub itself counts: it admits no second
agent. The setting goes on together with VM sites, so there is no agent from before it that would have to be counted. This
says who counts, and changes nothing:

```bash
kubectl -n relay exec deploy/relay -c relay -- node dist/scripts/self-asserted-agents.js
```

**It is right when** the hub is ready, Certificate `relay-vm-site-binding-client` of namespace `relay` is Ready, and the container
`vm-binding-link` says `vm_binding_absent`. It goes on saying so until switch 4. Such a hub runs everything else as
before and lists no VM site. The hub reads the site file only when a site asks to be paired, so a file that it refuses does not show
here but in switch 3.

### Switch 2: the agent's side

**Before it**, Job `openbao-relay-agent-iac-provision` in namespace `openbao` is Complete, and its log has the line
`auth/kubernetes/role/af-app-relay-vm-agent written`. A change of its script or of one of its inputs starts that Job at once, and without one
it runs about once a day. Without the login the ExternalSecret below is not Ready and tries again; nothing else breaks.

**It is right when** ExternalSecret `relay-vm-agent-proxmox-token` is Ready, the installer's log has the line
`approval_request_published`, and the cluster's report has the request as `/v1/site-approval-request.json`. The pod runs on and waits for
merge D. **Nobody waits for its end**: `pairing_pending` and exit 3 come only when its six days are over. If the init container says
`refused`, it says why: a missing Role means that switch 1 has not reached the cluster. When both switches come with one merge, that can
be so for some minutes, and the Job tries again for about ten. **A Job that has failed does not start again by itself**: raise `agent_site.run` by a pull request. If the API server
refused an object, the message names the guard ([What it cannot do](#what-may-run-in-the-namespace)).

### Switch 3: pairing

The approver first, with one command of the operator ([The approver](relay-agent-automation.md#the-approver)); its two files belong
to this pull request. Then as in [Pairing a site by a commit](relay-agent-automation.md#pairing-a-site-by-a-commit): the
automation opens the pull request `relay-agent/site-approval`. The tool has compared the name, the cluster, the slots and the size with
the site input before, and proposes nothing that differs. The merge is the approval. What was approved stands in
`approved-input.json` beside it. **A change of a row there without a new key in `approvals.json` is never merged**, also when
`render` made the row anew: CI compares it with main's (`check --against-main`). A row with a new key has to say what the site is in that
pull request, and a signed policy is main's, or the signature of the request that main has.

If it is merged and nothing happens, **the hub's log** says why, and the installer's does not: it goes on waiting, with a new
`pairing_requested` about every 15 minutes. The hub's line is `VM site not approved from the approvals file`, with a reason that
Relay's runbook `vm-agent.md` explains. `vm_site_release_unavailable` means that the hub refuses the site file of switch 1.

**It is right when** the installer's log says `fleet_policy_pending`, with the tenant and the installation that the merged policy names. It
comes at once after the hub's approval, and it is the sign for that. The signer and the automation do not ask the hub, so the
signature and the pull request of merge E can be there earlier. The container
`vm-binding-link` still says `vm_binding_absent`: what it links comes with the policy.

### Switch 4: the policy

`policy-request.json` is the policy as the owner merged it, in merge D, and a signature over it makes `policy.json`. The automation
brings that in the pull request `relay-agent/fleet-policy`, the first time together with the component and [run 2](#run-2), and always with the
epoch, the copy for the agent and a new run of the installer. `check` verifies the signature with `policy-public-key.pub`, and refuses a
policy that says anything else than the merged request of its epoch. **Merging it rolls the hub.**

**Before the merge** the line `fleet_policy_pending` of switch 3 is there with the right tenant and installation, and the first time run 2
is ready to begin. [Its Job](#run-2) listens for six hours from this merge on, and takes the first `destroy_sent` that it sees.

**It is right when** the container `vm-binding-link` says `vm_binding_linked` with the installation of switch 3, Deployment
`relay-vm-agent` is ready, the Job is complete, and the hub shows the site as connected.

### What the policy says

One site, one fleet, one agent, and every limit written out. Nobody writes the file: `scripts/relay_agent_policy_request.py` makes it, in the
workflow that proposes the approval.

| Member | From |
| --- | --- |
| The tenant | The hub's manifests |
| The installation | The site's key in the approval |
| The template, the inference, the runtime image, the token limit | `vm seed` of the hub's own image, which reads the site file and the Router's connections, without a network and without a secret |
| How the agent runs (`profile`) | `PROFILE` of `scripts/relay_agent_fleet_policy.py`: Relay's one name for an agent in a VM, which `vm seed` does not print. Where it is looked up at each release of the hub is written there |
| The owner's id, the longest life, the length of a turn, the starts, the replacements, the buses | `agent_policy` of `kubernetes/infra/relay-agent-identity/site.yaml` |
| The dates | The first day is the day on which the automation makes the file, from 00:00 UTC; the length is in the same section. An open pull request keeps its first day while nothing else would be different and more than half of the time is left |
| The epoch | One more than the highest in Git and than the last one that [the signer took](#who-signs-the-policy), which the cluster's report says (0 before the first). Without that answer no policy is proposed, and the workflow is red and says so |

**Two limits are easily read for something else.** `max_uses` counts every start for the whole life of the policy, replacements included,
and a start never comes back. `max_buses` counts every bus that this site ever made, those of deleted fleets too. Left out, Relay would fill
the first one in with four, so a policy without one of them is refused.

The workflow opens `relay-agent/policy-request` by itself when less than half of the time is left, when a limit in `site.yaml` changed,
when the hub's program prints other pins, or when the cluster's report says that the epoch of the merged policy was taken by another one.
`.gitea/workflows/relay-agent-pairing-check.yaml` compares each new policy with that section and with a fresh `vm seed`. It asks that before
the merge only, and only of a change that touches the file: on main the dates pass by themselves, and a file of main that is over or broken
keeps no other change from its merge.

### Who signs the policy

**The owner says yes by merging the unsigned policy. A program in the cluster signs the one that `main` has, and no person holds the key.**
CronJob `relay-agent-policy-signer` (`scripts/relay_agent_policy_signer.py`) looks every five minutes:

1. It asks source-controller which commit of `main` has the forge's signature. Without one it ends there.
2. It reads `policy-request.json` of that commit from the public mirror, by the commit's id. **The text comes from nowhere else**: no
   argument, no setting and no ConfigMap can hold one, so a Job that somebody starts of it by hand signs the merged policy or nothing.
3. It refuses, with the reason in the report: a file that is not, byte for byte, what `scripts/relay_agent_policy_request.py` writes; a policy
   of another form than `scripts/relay_agent_fleet_policy.py` knows (one site, one agent, every limit written out); one for another site than
   the approved one; one that has ended, or of which less than half is left; **an epoch below the highest that was taken, and another policy
   under an epoch that was**.
4. It logs in to OpenBao for ten minutes or two requests, with one right: to sign with the key `relay-fleet-policy` and to read its public
   half. When that half is not the committed `policy-public-key.pub`, or the key has another setting than the provision Job gave it, or was
   imported and not made there, nothing is signed.
5. **It takes the epoch**: it writes the epoch and the digest of the policy into its ConfigMap, and only then asks for the signature. So from
   then on the epoch stands for that policy, also when the run is cut off.
6. It checks its own signature with the committed half, and publishes it. The workflow that proposes the approvals takes it from the report,
   checks it again, and opens [merge E](#the-merges-of-r2).

Every run also compares the committed half with the one it published, so a wrong half is in the report before a policy is merged. It reads
that one from OpenBao again when it is older than an hour, and in every run while no half is committed. So a key that was made anew, for
example after OpenBao lost its storage, is seen by itself: before merge C the report has the new half, and after it the run fails with
"another public half" within an hour. A merged policy that is refused comes first: then the report has that reason, and no half is read.

It writes nothing into the hub, and nothing is taken from it on trust: `check` compares the signed policy with the merged one in every pull
request, and verifies the signature again with another program.

**A later policy** is a new `policy-request.json` with a higher epoch, and so is a return to an older one: the old content under a new number.
The agents go on with the policy they have until the new one is signed and merged. An older signed policy is never put back: its signature is
still good, and the hub remembers no epoch. The check of a pull request takes a signed policy that main does not have only when it says the
same as the request that main has at that moment, and has not ended by then. So merge E is refused when its request was taken back or
replaced, by a check that runs afterwards: an older green one stands until the review job that main's push starts has closed the pull request.
The other way round, a request is not taken away while main has a signed policy: [the signed file goes back first](#going-back).

**Another key is an act of its own that does not exist yet.** The check of a pull request refuses to change a committed public half, and
compares the first one with the half in the cluster's report (`check --with-the-cluster`, which the workflow sets; without that option `check`
asks no network). While the report gives no answer, that check is red.

**It runs on any node.** Its memory of the highest epoch is ConfigMap `relay-agent-fleet-policy-signed` in the cluster's store, and the signed
policy in Git is the second one: a ConfigMap that was lost gets its epoch back from there. When that file has a signature that the committed
half does not verify, and the ConfigMap is empty, the run fails and the report says no epoch. A run that is cut off leaves at most the epoch
that it took, and the next one makes the same signature: an Ed25519 signature of the same text is the same 64 bytes.

**When `RelayAgentPolicyNotSigned` fires**, no run has succeeded for more than two hours. The log of the last Job says why, and a refusal is in the
report too, as `/v1/fleet-policy-refused.json`. A refused policy is repaired by a new pull request, never at the key. Nothing here turns the key.
The signer asks for a signature by the version that it compared with the committed half, so a version that somebody makes later signs nothing.

**To stop it**: `suspend: true` in `spec` of the CronJob, by a commit that Flux has applied. That ends no run that has begun. So look then, until
every Job `relay-agent-policy-signer-...` is complete or failed and no pod of one is running or pending (finished ones are kept for a day):
`kubectl -n relay-agent-release get jobs,pods`. Ten minutes after that no login of it is good any more. What is signed already stays valid until
its end; [Going back](#going-back) is what ends an agent, and says how far the signer itself goes back.

### Run 2

Run 2 is the gate of R2: one agent in one VM, 15 minutes, a hard end at minute 25. What is asked and when it has passed is in Relay's
release plan (`docs/plans/2026-12-25-vm-provider/releases.md` there). It begins after switch 4, once the owner has accepted the
record of run 1. One of its rows is that a new VM agent finishes a delete that the one before it has sent, and sends no second one. For that
the agent's pod has to go within the seconds between the two. **A Job does it, and nobody deletes a pod by hand.**

**On**: the line `components: [recovery]` in `kubernetes/apps/relay-agent-runtime/kustomization.yaml` is no comment any more (act 58). **It
comes on in the last merge before the run, and never earlier**: that is merge E when the run follows it. The Job deletes the agent's pod at the
first `destroy_sent` after its start, whichever VM that is, also when the agent clears up a start that failed. So while the line is on, no
VM but that of the run is removed. The Job's six hours begin with that merge. When they pass before the run, a pull request of its own takes
the line away and another one brings it back. `check` refuses the line before switches 2 and 4.

**While the line is on, nothing changes the Job**: no merge touches `kubernetes/apps/relay-agent-runtime/recovery/` or the digest of its
image. Any change there starts the Job again, and it would delete the agent's pod a second time.

Kubernetes can start the pod of a Job a second time, here only when the first one has ended completely (`podReplacementPolicy: Failed`).
A second one reads the log from its own start on and waits for another `destroy_sent`. Run 2 removes one VM, the deletion names one pod
by its uid, and Relay accepts a replacement at any moment. So no record is kept of what the first one did.

The Job `relay-vm-agent-recovery` then follows the log of the agent's pod. Its line `following` names the pod: **click "Stop" in the
product only when it is there.** When the agent logs `destroy_sent`, the Job writes the line `deleting` with the pod and the `operation`,
and deletes exactly that pod, by its uid, once, with a grace of one second. The agent's Deployment starts the replacement. The Job ends
with one line:

| `result` | What happened |
| --- | --- |
| `hit` | The pod went before it had reported its evidence |
| `missed` | The evidence came first, the pod had gone without the Job, or the six hours were over before the deletion. `deleted` says whether the Job's deletion was taken all the same. The run is not wrong: Relay accepts a replacement at any moment, and its own tests hold the exact ones |
| `no line` | `destroy_sent` did not come within six hours. The Job deleted no pod |

**The record's `operation` has to be the remove of the run's own VM**, as the hub's record of the run names it. With any other one the
Job's one deletion went to another remove, and run 2 is not proved: both pull requests come again, and the run too.

**`no line` does not say that no delete was sent.** When an agent ends between its declaration of a delete and the delete, the next one
sends it and writes no line, and everything went right. The hub's record says what became of the VM, and the VM stays the agent's:
nobody ends it by hand because of this word.

`whole_log: false` says that the pod's log broke off, so the hub's own record decides which came first. Exit 2 with `refused` is a
fault, with its reason; it deletes nothing after that. A log of the agent that could not be read after `destroy_sent`, asked for three
times, is such a fault and no `missed`. A Job whose last line is `deleting` was stopped itself: the deletion may have been sent, the line
says for which `operation`, and the hub's record says the rest.

**Off**: the line is a comment again, with the next pull request after the run. Flux then removes the Job, its account and its
rights. The Job has ended by itself before, so this can ride on another change. A second run needs both pull requests again.

**Once the record of the run is kept, delete its empty fleet in the product ("Delete fleet"), before the trial's first project or a second
run**: the policy allows one fleet, and removing the agent leaves it.

**What it may do**: list and delete the pods of `relay-vm-agent` and read their logs. No Secret, no other namespace, and of the
network only the Kubernetes API. The guards know its one container, by its account and its image.

### No token limit

The site has one model: the route that `show` prints as `model_policy`, on a server of the estate. So its agents get no token
limit and need no budget (the owner's choice of 2026-12-26, instead of a prepaid one). **The statement is the owner's**, and it is
one word: `no_token_limit: true` in `agent_site` of `kubernetes/infra/relay-agent-identity/site.yaml`. The generator then writes it
into the site file in Relay's own words (`relay:docs/runbooks/vm-local-model.md`), with the model and with `starts_per_day`.

**When.** After switch 0 and before switch 3, best together with the inputs of switch 1:

- A hub or an installer that is older than the statement refuses the whole site file. `check` knows since which release they
  know it, from [`generate`](#at-each-relay-release), and refuses switch 1 before that.
- A site that is paired keeps what it was paired with. `check` refuses switch 3 without the statement, and asks for a
  [new pairing](#pairing-anew) when it changes later.

**What still ends an agent**: its lease and its longest life, the one slot, and 20 starts in 24 hours (`starts_per_day`), which
end a loop of failed starts. Nothing counts tokens. The policy of switch 4 has to hold a number all the same: Relay's `vm seed` writes
the largest one, 1000000000, which stands for "none", and the hub refuses a smaller one for such a site.

**What the hub cannot see.** It reads the class `local`, a word that somebody gave the Router's account behind the route. It
does not see the address. **Whoever puts `local` on a paid account, or that account behind this route, removes the limit from that
money.** The Router's accounts and routes are its own state, changed through its admin API, and in no repository. So no check here can
look before a merge. What there is instead:

1. **Before the statement is merged, the operator reads the route back** (`GET /admin/v1/config` of the Router, as in
   `docs/runbooks/relay-router-connection.md`, "Readback before the trust restart"): one target, enabled, whose account is
   `lan-<address>-<port>` with an address of [the network plan](../network-plan.md); no fallback; `access` exactly `["local"]` on
   the route and on the account. The answer belongs into the pull request.
2. **The alert `RelayVmModelNotLocal`** comes with switch 1. It fires at the first request on this route that another account
   than a LAN server answered. That is after the money was spent, though minutes and not days. It knows an account by its id, so it does
   not see a LAN account whose address was changed to a paid one.
3. **What would close it**: the Router itself refuses a change that gives this route a target outside the LAN, as it does
   already for the routes under `messages-native-routes`. That is a change of the Router and not made.

## Pausing the site

A paused site starts nothing, and it stays paused when it is paired anew under its name. The console has no page for it, so it
is a call of the operator's program (`docs/runbooks/relay.md`, "Operator automation identity"). The id is the site's
installation, from `list-installations`:

```bash
act=$(python3 -c 'import uuid; print(uuid.uuid4())')   # one for each act; keep it for a repetition of the same act
python scripts/relay-operator.py call pause-vm-site <installation id> --expect-name <name of the site> --operation-id "$act"
```

`resume-vm-site` takes the same arguments and an id of its own. It brings no agent back.

**A pause removes the agent that runs.** What was only in its VM is lost, so let it save its work first. The VM is gone when the
site's slot is free, and the VM agent has to run for that.

**It is right when** the command ends with 0. With another end it says what to do. Repeat an act only with the id that it had: the
hub knows a resume that it carried out by its id, so a late repetition ends no pause that somebody set in between.

## Pairing anew

The hub approves a key once, and it keeps what the site was then: the runtime, the VM image, the egress policy, the size, the workspace,
the slot, the cluster and its own recovery generation. So these need a new key:

- **every new Relay release and every new VM image**;
- **a restore of the hub.** The restored hub has revoked every installation;
- a request that was denied at the hub, a key that is lost, and a return to an earlier release.

The name of the key's Secret is a digest of those values and of `agent_site.attempt`. So another number, or another value, is another
key, and no Secret is deleted by hand. `check` refuses a changed value while the site is approved with the old one, unless
the same pull request raises the number. The pull request `relay-agent/vm-image` does that itself, and says so.

1. **Before the merge, remove the agent that runs in the VM, with its workspace, at the hub.** No other
   process than the old VM agent destroys the old VM, and step 4 ends that one. As long as something is left there, the approval
   has no effect: the hub logs `replaced_site_in_use`, and the old site goes on. After a restore the hub waits for nothing here: the old installation
   is revoked already, so go to step 2.
2. Merge the pull request with the higher number. The installer makes the new key and publishes it.
3. The automation proposes the approval. It takes the place of the old entry. With the merge the new site is approved, and at the same
   moment the old one is revoked. The same pull request holds the policy for the new key, not signed yet, because the site has another
   installation now: `check` refuses the one without the other. (Under the number that is approved already, another key is not proposed: the
   run of `relay-agent-pairing-review` is red.)
4. The signed form of it comes in the next pull request. With it the installer replaces the agent.

**After a restore, look at the node for a VM that is left.** An agent that ran meanwhile is unknown to the new site, which
will not destroy its VM. It ends with its lease, and its disk stays until a person removes it.

**What is left behind**, and is no danger because the hub has revoked it: the old key's Secret, and the old control namespace
(named after the old installation). The installer has no right to delete, so nothing removes them.

### A release that changes the agent's pod

The guards admit the agent's pod in one form: its container, its arguments, what its volumes show and where it mounts them, as the Relay release
of this commit has them (`AGENT` in `scripts/relay_agent_guards.py`). A new form arrives with its merge, and the agent that runs keeps the old one until the site is
paired anew. If its pod had to be replaced in between, the guards would refuse it, and its VM would stay. So `check` refuses another form
while a site is approved. The record of the approval holds the container, the arguments, the mounts and the volumes. A change of anything else
that the rule in `kubernetes/apps/relay-agent-guards/vm-agent.yaml` says of that pod needs the same way while a site is approved, and `check`
does not see it. The order is then:

1. [Going back](#going-back), rows 4 and 3: the old VM is gone, and the approval is taken out. This is done before the pin moves, and so before
   the new image is built: the new form, in `AGENT` and in `agent_objects` of `scripts/relay_agent_guards_measure.py`, belongs to the pull
   request that moves the pin or names the pair, because `check` compares it with the installer of that release.
2. The pull requests of the release: the hub's, the pin's, and then what agents run from. The site's key is another one by that, because its runtime is.
3. The pairing unit on again. The site asks for its approval, and steps 3 and 4 above follow.

Rows 4 and 3 need the hub. If it is down and such a release is what repairs it, see [The hub is down](#the-hub-is-down).

## Going back

**An older hub does not start on a newer database.** So there is no way back by the image alone, and `check` refuses a hub
image below the VM agent's release while VM sites are on. What there is:

- **Something is wrong with VM sites, and the hub is fine**: go back switch by switch, below. The hub stays on its release.
- **The hub does not start, and the switches may be the reason**: [The hub is down](#the-hub-is-down).
- **The hub release itself is wrong**: a newer release that repairs it. Or the backup that the rollout made before the
  migration, with a new recovery generation (`docs/runbooks/relay.md`). What happened since is lost then,
  and the site has to be [paired anew](#pairing-anew): raising `run` is not enough.

**Switch by switch, from the end.** Never take the hub's side away first: the agent would lose the routes it needs to clean
up, and a VM would be left that nobody ends.

| From | Do | It is done when |
| --- | --- | --- |
| 4 | Stop and remove the agent at the hub, and **wait until the hub shows no agent of the site and the VM is gone from the pool**. The pull request takes the policy from the agent's pod, which cannot start again without it, and nothing else ends the VM. Only then, in one pull request, take `relay-fleet-policy` out, put the placeholder back into `policy.json`, as it was before switch 4, and make the line of [run 2](#run-2) a comment again if it is none: `check` refuses the first two without each other, because the installer would go on with that policy, and both without the third. While nothing has changed these files since, the revert of merge E is that change. `policy-request.json` stays, in row 3 too: the next policy counts on from its epoch. **The automation then opens one or both of these again**: `relay-agent/fleet-policy`, with the same signature and with run 2 switched on, as long as the policy has not ended, and `relay-agent/policy-request`, when less than half of its time is left or it has ended. **Nobody merges them** | the hub is ready without the policy |
| 3 | Revoke the installation at the hub. Then, in one pull request: take its entry out of `approvals.json`, and run `python3 scripts/relay_agent_runtime.py render`, which takes its record out of `approved-input.json`; suspend the pairing unit; and make the two lines of the schedule in `.gitea/workflows/relay-agent-pairing-review.yaml` a comment again, because CI takes unit and schedule only together. The revert of merge D is not that change: it takes `policy-request.json` away too, and leaves the pairing on. After the merge close both requests of row 4, whichever is open: with the pairing off the automation closes nothing and opens nothing | the hub refuses the agent |
| 2 | Suspend the unit. **That stops nothing that runs**: the agent's Deployment stays | see below |
| 1 | Take both components out, together, and make the two lines of the schedule in `.gitea/workflows/relay-agent-relay-release.yaml` a comment again. `check` refuses it while a site is approved | the hub is ready without `vm-binding-link` |

`RELAY_VM_AGENT_ASSERTED_BINDING` stays on while a site is paired, because it goes only with switch 1. A VM that lost its proof
would end after its lease.

**[The signer](#who-signs-the-policy) goes back as far as it has come.** Its key and its ConfigMap stay each time: the ConfigMap is the memory of
the highest epoch.

| How far it has come | The way back |
| --- | --- |
| It was never on | Revert the merge that brought it. Once `scripts/reviewer-policy-edit.py` names its files, that merge stays: a suspended signer does nothing |
| It is on, and `main` has no policy | [Stop it](#who-signs-the-policy): `suspend: true`, in a change of its own. The merge that brought it stays. Later merges rest on it, and from [merge C](#merge-c-r2-on) on its files have the site's values |
| The site is approved, and its policy is signed | Rows 4 and 3 of the table above, then the row before this one. The merge stays here too |

**The agent's namespace is not pruned** (`prune: disabled`), because the site's keys are in it and nowhere else. To remove
the agent for good, do rows 4 and 3, and then, **with the unit still on** (Flux carries no change of a suspended unit into the cluster, and
prunes nothing when a suspended one is deleted; so switch it on again if it is off):

1. A pull request that takes that annotation out of `kubernetes/apps/relay-agent-runtime/namespace.yaml`. Go on when it is gone in the
   cluster: `kubectl get namespace relay-vm-agent -o jsonpath='{.metadata.annotations}'` does not name it any more.
2. A pull request that removes the unit's file, the hub's components, and the scripts and tests of this page, which read both. Flux
   then deletes the namespace with everything in it. The hub needs its side no longer: row 3 revoked the installation.

The namespace that the agent uses for its lease (named after the installation) is made by the installer and not by Flux, and
Relay's installer has no removal yet.

### The hub is down

Then nobody can stop an agent or revoke an installation at the hub, and the way above is closed. One command
makes the whole change, and one pull request carries it:

```bash
python3 scripts/relay_agent_runtime.py off
```

It takes every component of this page out of the hub's overlay, empties `approvals.json` and its record, suspends the
units of the agent and of the pairing, and takes the schedules of the two workflows and the line of run 2 away. The hub's manifests are then byte for byte those of before switch 1, but for the image. A test
proves that with the real kustomize. **The image stays**: the database is migrated, and an older hub does not start on it.

What it does not do, and what ends by itself:

- **The VM ends with its lease**, within 15 minutes, because nobody renews it. Its disk stays, and so does the VM's
  definition on the node.
- The agent's Deployment runs on and finds no hub. It makes no VM without the hub's order. Its Proxmox token is still valid:
  taking it away is an act of the operator at the node, and no pull request does it.
- The hub's ConfigMap of the site, the Secret of its certificate and the control namespace stay. Without the component nothing reads
  them.

**When the hub is back**, with its own database and with the [form of the agent's pod](#a-release-that-changes-the-agents-pod) that it had:
revert that pull request. The site, its approval and its key are the same as
before. If the site is not wanted any more, revoke its installation at the hub, and remove the VM and its disk at the node.
When the hub came back from a backup: revert it, and then go on with [Pairing anew](#pairing-anew), from its step 2. `attempt` is raised there and
not in the revert, which CI takes only for the site that was approved.

**When the release that repaired it has another form of the agent's pod, do not revert it.** `check` would refuse that, because the
revert brings the approval with the old form back. Instead:

1. One pull request puts the placeholder back into `policy.json`. `policy-request.json` stays: the next policy counts on from its epoch.
2. What agents run from moves to that release. The site's key is another one by that, because its runtime is.
3. `python3 scripts/relay_agent_runtime.py on` writes the pull request that switches on again.
4. [Pairing anew](#pairing-anew), without its step 2. If the pod of the old agent is gone by then, the guards keep it away: revoke its
   installation at the hub, and remove the VM and its disk at the node.

If the hub still does not start after this change, the reason is not on this page: it is the release
([Going back](#going-back)).

## At each Relay release

The live hub is not the chart, so the two could drift. `scripts/relay-agent-chart-contract.json` holds a digest for each part of what the
chart renders for this estate's values: names, variables, paths, ports, rights, limits. It also holds one for each object that the installer
applies. No line, name or value of Relay's repository is in it, because this repository is mirrored in public.

**The file has two parts, each from a release of its own. Whoever proposes one of these pull requests makes its part before the merge, in the
same pull request**, and the other part stays as it is:

| The pull request moves | The part | The release |
| --- | --- | --- |
| the hub's image | the chart's, `--relay` | the hub's |
| the pinned guest, or names [a pair](#an-agent-that-is-newer-than-its-image) | the installer's, `--installer` | the one that the VM agent comes from: the pinned one, or the newer one of the pair |

```bash
git -C <relay checkout> checkout v<release> && npm --prefix <relay checkout> ci
python3 scripts/relay_agent_chart_contract.py generate --relay <relay checkout>        # for the hub's image
python3 scripts/relay_agent_chart_contract.py generate --installer <relay checkout>    # for the guest or a pair
```

Neither can be made while `vm-guest-release.json` has no values of the pinned release. The job `relay-agent-site-render` prints them on the
pull request that moves the pin; the automation's own has them already.

The chart's part renders the chart with VM sites off and on, and refuses a chart that changes anything else of the hub. It also writes down
the first release that knows [the statement](#no-token-limit) about the token limit. The installer's part has the objects that
`scripts/relay_agent_guards_measure.py` asks the admission rules about: when one differs, change `agent_objects` there, and the next
measurement says whether the rules admit it. Both compare the result with the manifests here, and let Relay's installer read this estate's
input (`plan`, which calls nothing).
Repair each difference that it prints, or add it to `DELIBERATE` in the script with its reason. With the checkout it says what
Relay has; without it, `check` only names the part that differs.

When the hub moves first to a release that changes the agent's pod or the installer's Job, what runs here is still of the older one. So neither
`AGENT` in `scripts/relay_agent_guards.py` nor `kubernetes/apps/relay-agent-runtime/installer.yaml` changes with the hub: what `check` names
below `guard.agent`, `job` and `rights` gets a row in `DELIBERATE`. `AGENT` follows with the pin or the pair, where the installer's part asks
for it, and `installer.yaml` with what agents run from. The row goes in the same pull request: `check` refuses one that no difference needs.
For some paths `test_what_is_compared` in `scripts/tests/test_relay_agent_chart_contract.py` refuses such a row: the Job's `args` and its
security context, for example, and the rights of the installer. Then the pull request that adds the row also takes the path out of that
test's list, and the one that removes the row puts it back.

CI has no access to Relay, so it compares the manifests with the file (`check`). It refuses the chart's part of another release once the hub
has VM sites. It refuses the installer's once that is so, or once one of the rules over the VM agent refuses. Before that it prints which
part is of another release, with the whole command. That is what makes the step impossible to forget.

`scripts/tests/test-relay-vm-sites-render.sh` renders both sides with the real kustomize, on every pull request.

**A new release does not reach the agent with the hub.** It comes with the VM image of that release, and that is a
[new pairing](#pairing-anew).

## Who talks to whom

| From | To | Where it is written |
| --- | --- | --- |
| the hub | the agent, TCP 8443 (binding, readiness) and 8444 (liveness) | `kubernetes/components/relay-vm-sites/network-policy.yaml`, and the agent's ingress in Relay's bundle |
| the agent and the installer | the hub, by its public name at the edge | `kubernetes/apps/relay-agent-runtime/networkpolicy.yaml` |
| the agent and the installer | the Kubernetes API | the same file |
| the agent and the installer | DNS of the cluster | the same file; the agent's in Relay's bundle |
| **the agent only** | the Proxmox API of the one node | Relay's bundle, from the site input |

Everything else is denied in the agent's namespace. The agent's own policies are applied by the installer; the two that
name the API server and the edge are here, because under Cilium an address rule matches neither.

**The Proxmox hosts' own firewall says nothing about the agent yet.** `vm_agent_node_addresses` in
`kubernetes/infra/relay-agent-firewall/inputs.yaml` is `null`, and that stage is off. Relay's Deployment names no node, so the
agent can run on every node without a taint. Before that stage goes on, somebody has to name the nodes there and pin the agent
to them, or it loses the Proxmox API.

## What may run in the namespace

Admission guards of the cluster (`kubernetes/apps/relay-agent-guards/vm-agent.yaml`, built like those of
[the applier](relay-agent-applier.md)) admit what this page describes and nothing else: three known service accounts, each
with its images by digest; the two Jobs and the Deployment by name; the installer's token for the installer's container and the
init container alone, each mounted by name; no `exec`, no foreign RoleBinding, ExternalSecret, Secret or NetworkPolicy. In the hub's
namespace the installer writes the ConfigMap of the site, and it changes no namespace and no certificate of the hub. The guards
fail closed, and their unit comes before this one. A new image reaches them with the pull request that brings it.

The installer's image is signed and pinned by digest, of the same release as the agent. The namespace is in neither Velero schedule, so
no Velero backup holds a key of the site. The etcd snapshots hold every Secret of the cluster, these too, encrypted
([ADR 0010](../decisions/0010-backup-and-dr.md)).

## Decisions

Made here without asking, each the smallest that is safe:

1. **The issuer key, and the site and binding digests, are derived** from the site's name, cluster, node and pool. Nobody
   holds a private half of that key: the agent signs with its installation key.
2. **One merge for what goes back together**, and one for each thing that does not: [the merges of R2](#the-merges-of-r2). The switches are
   still single, and `check` holds the order of each.
3. **A changed value does not pair a site anew by itself.** The new name of the key would do it. But the owner has to approve
   again after it, the site and its policy, so `check` asks for the higher number as well. It is also what gives a return to an earlier release a new name.
4. **The components, the inputs, the unit and the hub's overlay are on the owner-only list**
   ([Who may approve](relay-agent-automation.md#who-may-approve)): each switch is the owner's word.
5. **The hub's certificate comes with the hub's side, and the installer may only wait for it**, as in Relay's chart: a Certificate
   writes the Secret of whatever name it states.

## What Relay does not say yet

Needed there, and not worked around in silence:

- a program that prints the hub's part of the chart ([Who makes each value](#who-makes-each-value));
- a new release without a new key: today each one costs the owner an approval and a signature;
- the recovery generation from the hub, and not from the reviewed input;
- an input without `issuerPublicKey`, `bindingDigest`, `siteDigest` and `stopEpoch`, which only repeat what the operator said;
- network policies that also work under Cilium (the API server and a load balancer of the cluster are no address there);
- a removal by the installer: the agent, its control namespace, the hub's ConfigMap of the site, and what an earlier pairing left.

## Not proved

- That the live hub starts with these components. It is of a release that knows them.
- That the installer image runs with the filled input. Relay's `release`, `plan`, `vm seed` and `vm core`, run from its source,
  take what is generated here.
- That its init container `recovery-generation` reads the hub's ConfigMap in this cluster. Relay's Dockerfile puts `kubectl` v1.35.0
  into that image, whose base has `sh`, and the installer calls the same `kubectl`. That this `sh` starts it there, CI tries with each
  release, without a cluster (`scripts/relay_agent_guest_units.py part`).
- That a runner can pull and run the two signed images that make the release part.
- That Cilium lets the four paths through and nothing else. The rules have the form of those that work today.
- That the ESO login reads the token, with its own audience: the provision Job has not run with the role of the VM agent.
- That External Secrets puts the approver's subject into the approvals file. No other object here uses its `kubernetes` provider.
- Going back, in every step but the render of `off`.
- That the Job of run 2 is fast enough to hit its moment: the time that Proxmox takes for the delete was never measured.
