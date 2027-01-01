# Runbook: the one-time owner bootstrap

Status: **DRAFT, nothing applied.** No command on this page has run against a Proxmox host or
OpenBao. The scripts are tested offline against stand-ins only
([Checks](#checks)); [What is not proved](#what-is-not-proved) lists every fact taken from
documentation.

This is the root of trust of the Relay agent VM automation (VM-per-agent provider, relay issue
1051). After it, nothing is done by hand: the hosts converge themselves from signed release tags
(`docs/runbooks/relay-agent-host-pull.md`) and the in-cluster applier applies merged `main`
(`docs/runbooks/relay-agent-applier.md`). The whole order is in
`docs/runbooks/relay-agent-automation.md`.

## What is here

| Thing | File |
| --- | --- |
| The bootstrap, run by the owner as root on a host | `scripts/relay-agent-owner-bootstrap.sh` |
| Everything it decides, and the OpenBao client | `scripts/relay_agent_bootstrap_lib.py` |
| What it creates (data, by pull request) | `kubernetes/infra/relay-agent-identity/identity.yaml`, with the networks of `kubernetes/infra/relay-agent-sdn/vnets.yaml` and the guest size of `site.yaml`; resolved by `scripts/relay_agent_identity.py plan` |
| The store's start script, installed on `ai-node3` | `scripts/relay-agent-store.sh` |
| The release public key | `docs/keys/relay-agent-host-release.pub`, added by a pull request that a workflow opens ([relay-agent-automation.md](relay-agent-automation.md), "The release public key") |

The script holds no name, address, VMID or privilege of its own. While any decision in
`identity.yaml` is null, `plan` refuses and the script calls nothing.

## Before the bootstrap

1. `python3 scripts/relay_agent_identity.py check --complete` passes on `main`, and `site.yaml` records
   the size of a guest (`template`, `test_vm`). The preflight names what is missing.
2. The units `relay-agent-iac` and `relay-agent-release` are switched on (`docs/runbooks/relay-agent-applier.md`). The first
   one's provision Job has made the OpenBao side; `identity` reads back every part it needs and refuses by name while one is
   missing; nobody checks it first. The second one brings the two accounts of [the two logins](#the-two-logins).
3. The release public key is on `main`, and you have its fingerprint from the pull request that
   added it.
4. [The merge rule of `main`](#the-merge-rule-of-main) is what the owner decided, and the reviewers' own list
   holds the paths of this work. Until then `identity` creates no Proxmox token.

**Nothing else is read or looked up by hand.** What the draft asked a person to find is now a check of
the script:

| What | Read by | Refused when |
| --- | --- | --- |
| The privilege names of this Proxmox version | `preflight` | the Administrator role lacks one |
| Free memory | `preflight` | less is available than the guests of `capacity` at full size plus `memory_reserve_mib` |
| Free space and metadata of the pool the store is cut from | `preflight` | the pool would be fuller than `source_pool_max_percent` with the whole store in use |
| Whether the template, the test VM and one more VM of its size fit the store | `preflight` | their disks can grow to more than the agents' pool |
| The next-id range, and who uses a VMID of a band | `preflight` | a guest outside the plan's pools does. The range found is recorded and put back by the teardown |
| Storage, volume group, zone and VNet names in use | `preflight` | one exists and is not what the plan would make, its size included |
| Pools, users, tokens and roles with a name of the plan | `preflight` | the bootstrap did not make it: the comment of a pool, a user or a token is not the plan's, or a role is granted to somebody else |
| Whether an agent `/24` meets anything | `preflight` for the corosync rings and every host's configured interfaces; `host` for the live addresses and routes of the host it runs on | one overlaps |
| Whether the running kernel has the kinds of tables that the outer filter needs beside `inet`: `CONFIG_NF_TABLES_BRIDGE` and `CONFIG_NF_TABLES_ARP` in `/boot/config-<its version>` | `preflight` | the file says that one is not set. Without the file, or without a word about it, the line says `not known` and nothing is refused: the role loads the tables in a namespace of its own first |
| OpenBao's address, its CA, the address to connect to | the script, from `ansible/roles/openbao_agent` | it does not answer unsealed, over TLS verified for its name |
| The logins of the applier, of the R1 gate, of the VM agent and of the release signer, and the two state passphrases | `identity`, with its own login, before the first change on the host | one is missing, or bound to another ServiceAccount or namespace |
| **The CA certificate of the Proxmox API** and the cluster's link networks (corosync, migration): public facts, recorded and not only checked | `preflight` prints them; `identity`, `rotate` and `host-facts` write them to OpenBao (`af/relay-agent-iac/host-facts`), and the automation opens the pull request that commits them ([relay-agent-automation.md](relay-agent-automation.md), "Host facts") | the node's API answers with a certificate that `/etc/pve/pve-root-ca.pem` did not sign |
| The packet filter, forwarding, addresses and routes as they are before this work | `preflight`, `host` and `identity`; once | n/a: recorded in `/var/lib/relay-agent-bootstrap/before/` and printed, for [the before and after of the outer filter](relay-agent-outer-filter.md) |

### The merge rule of main

What decides about the four tokens is a file on `main`: a plan approval, an admission rule, a host
release. Whoever can merge such a file alone holds what the tokens hold. The forge itself refuses no single
file: its protected-file patterns for `main` are empty (read on 2026-12-26). So these things have to be true,
and what says so is kept outside this repository.

`identity` and `rotate` read them before they change anything, when there is a token to create, and create
none unless

- **the rule of `main`** is what the owner decided on 2026-12-26: only the owner and the two review bots merge,
  and only with green tests. The merge whitelist is on and holds exactly `chifor`, `reviewer-claude` and
  `reviewer-codex`, and no team. This check asks for two things more. At least 1 approval is required. The approvals
  whitelist is on and holds exactly the same three, and no team: only their approvals count. The required status
  checks are exactly those of `scripts/owner-ops/required-contexts-ailab.txt`, and there is at least one. Nobody but
  `chifor` may push to `main` without a pull request, nobody at all may push to it by force, and no account may bypass the
  rule: each of these would go past the rest;
- **the reviewers' owner-only list**, `policy.json` of `chifor/reviewer-coord`, holds every path of this work.
  Without it a bot, which is on the whitelist, could merge a file that decides. The copy here is
  `ansible/roles/pr_reviewer/defaults/main.yml`;
- for `identity`, **the files on that list are the reviewed ones**: when the owner's act that filled the list was merged, `main`
  had every file below its entries exactly as the manifest beside `policy.json` says, and no other
  ([the act](relay-agent-automation.md#the-owners-act-that-fills-the-list), `scripts/relay_agent_final_cut.py`). `rotate` replaces a token
  that exists and does not ask this again.

`scripts/relay_agent_merge_rule.py` does the first two, and [the next section's](#no-agent-administers-the-cluster), with three
or four reads and a forge token of the owner's own session
(scope `read:repository`). It changes nothing; the act that changes the rule is a separate owner operation
(`docs/runbooks/owner-credentials.md`), and so is the one that fills the list
([relay-agent-automation.md](relay-agent-automation.md), "Who may approve"). What cannot be read is a no.
Each refusal says what it found and names the owner's act that closes it.

### No agent administers the cluster

An identity with `cluster-admin`, `admin` or `edit` can take the place of Flux and so reach the tokens. The
owner decided on 2026-12-26 that the one agent that had this, `dsh`, has no rights in the cluster before the first
Proxmox token exists: it is not needed any more and will be retired.

**What `main` says, the bootstrap reads.** `identity` and `rotate` create no token while
`kubernetes/apps/apps/dsh/k8s-admin.yaml` on `main` holds anything besides the account itself; a binding to `view` is a no too.
They name what they found and the act: merge the pull request of `fix/dsh-no-cluster-rights`, wait until Flux has applied it.
When `dsh` is retired the file goes. The forge then answers 404, which it also does for a missing right, so this counts as gone
only when the same token reads another file of `main` in the same run. Its entry in the owner-only list may stay.

**What the cluster holds, it cannot read:** it runs on a Proxmox host and has no access to the cluster. Both print the command
that does, and neither can see whether somebody ran it or what it said. Run it before the first `identity`, on the same day, from a
machine that may list roles and their bindings. It only reads. It refuses by name whoever holds `cluster-admin`, `admin` or `edit` anywhere, and whoever has the same reach under another name. One run names
everybody it refuses, each with the role and with every one of these reasons that is not accepted for that account. Of those that
are accepted it prints the full administrators:

| It | Where it counts |
| --- | --- |
| is a full administrator: every right on every kind | In every namespace |
| writes every kind | In every namespace |
| may give out rights that it does not have | In every namespace |
| may act as somebody else | In every namespace |
| may change admission policies | In every namespace |
| may change webhook configurations | Bound for the whole cluster |
| may make tokens of service accounts | Bound for the whole cluster, or where an administrator's account lives |
| may run a pod under the account of an administrator | Bound where an administrator's account lives |
| writes Flux's kustomizations, which come from `main` alone | In every namespace |
| writes Flux's helmreleases, which come from `main` alone | In every namespace |
| writes Flux's sources, which come from `main` alone | In every namespace |

An administrator's account lives in `kube-system`, and in the namespace of every full administrator and of every account below that
may make tokens. Pods, workloads and tokens that are made as a Secret are asked for by the bindings in these namespaces; a binding for
the whole cluster is not judged by them. A `Role` of any other namespace is asked for Flux's objects alone. The verb `*` counts as
every verb. A rule for some names alone counts too, with three limits: giving out roles counts when one of the named roles has a
reason itself, where it can be given out, and acting as somebody or making a token counts when one of the names is accepted below.
Other names are printed for information.

These may have every right. Every one that is found is printed with its reason:

| Who | Why |
| --- | --- |
| `system:masters` | The certificate of the operator's own kubeconfig |
| `flux-system/kustomize-controller` | A controller of Flux: it applies `main`, and what is merged there is what the owner or the operator approved |
| `flux-system/helm-controller` | A controller of Flux: it applies `main`, and what is merged there is what the owner or the operator approved |
| `velero/velero-server` | It restores the whole cluster from a backup, so it writes every kind |

These are accepted for what the second column says, and refused for anything else:

| Who | For what | Why |
| --- | --- | --- |
| `kro-system/kro` | Is a full administrator: every right on every kind | Its own role gives it that, and it makes what its definitions ask for, of any kind; the definitions come from `main` |
| `kyverno/kyverno-admission-controller` | May change admission policies | It makes admission policies as its work |
| `kyverno/kyverno-admission-controller` | May change webhook configurations | It makes the webhooks through which the API server asks it |
| `kyverno/kyverno-cleanup-controller` | May change webhook configurations | It makes the webhook that checks its own policies |
| `cert-manager/cert-manager-cainjector` | May change webhook configurations | It writes the certificate authority into the webhooks that ask for it |
| `cnpg-system/cnpg-operator-cloudnative-pg`, `external-secrets/external-secrets-cert-controller`, `metallb-system/metallb-controller` | May change webhook configurations | It keeps the certificate of its own webhooks |
| `external-secrets/external-secrets` | May make tokens of service accounts | It logs in to a secret store as the account that the store names |
| `kube-system/cilium-operator`, by the Role `cilium-operator-ztunnel` of that namespace | May run a pod under the account of an administrator | The network operator of the chart: it makes its own daemon sets in `kube-system` |
| The user `system:kube-controller-manager`, by the role of that name | May make tokens of service accounts | A part of the control plane: it runs each of the API server's controllers under an account of its own |
| `flux-system/source-controller`, `flux-system/notification-controller`, `flux-system/image-reflector-controller`, `flux-system/image-automation-controller`, `flux-system/source-watcher` | Writes Flux's kustomizations, which come from `main` alone; writes Flux's helmreleases, which come from `main` alone; writes Flux's sources, which come from `main` alone; may make tokens of service accounts | Flux's own installation gives this role to each of its controllers |

The API server's own controllers in `kube-system` pass by the ClusterRole that the API server writes for each of them. The script
holds their names, `CONTROLLERS`, as Kubernetes 1.35 has them: a controller that a newer Kubernetes brings is refused by name until it
is added there. Another name is added here and in the script by a reviewed change, with its reason, or it loses the right.
The check asks for the rights in the first table. It is no audit of every right in the cluster.

```bash
python3 scripts/relay_agent_final_cut.py administrators
```

## The bootstrap

It runs as root on the Proxmox host, from the tree of one reviewed commit of `main`. **Nobody brings that tree to a host by
hand.** `scripts/relay_agent_host_run.py` does it: it builds an archive of the commit that is the same bytes on every machine and
prints its SHA-256, the approval of the run holds that line, and the host compares the SHA-256 before it unpacks anything. It
runs `host`, `identity` and `teardown` and nothing else. How it is used is [below](#from-another-machine).

The commands below are what runs in that tree.

`--dry-run` in front of any subcommand prints every command and changes nothing. It still reads the
host.

### The two logins

`host` and `identity` log in to OpenBao themselves, with a token of a ServiceAccount of the cluster. Nobody logs in to
OpenBao as root for them.

| ServiceAccount, OpenBao role and policy (one name) | For | What its login may do, for ten minutes at most |
| --- | --- | --- |
| `relay-agent-release-key-read` | `host`, on each of the three hosts | One request: read the public half of the release key |
| `relay-agent-iac-bootstrap` | `identity`, `rotate` and `host-facts`, on `ai-node3` | Create and update the four token documents and the host facts, read the definitions it checks, never a stored value |

Both accounts are alone in the namespace `relay-agent-bootstrap`. They hold no right in the cluster, and no pod may run there. A
token of them is good for ten minutes and for the audience `relay-agent-bootstrap`, which is this login and nothing else
(`kubernetes/apps/relay-agent-guards`).

1. **Open them.** A pull request sets `bootstrap_login.open_until` of
   `kubernetes/infra/relay-agent-identity/site.yaml` to a time in UTC, in quotes, at most twelve hours away when the provision
   Job runs, which is right after the merge. The log of Job `openbao-relay-agent-iac-provision` ends with two lines
   `... OPEN until <time>`. A time that is further away is refused, and the Job is red. **Set it back to `closed`:** a time
   that was refused as too far away opens them at a later run.
2. **Nobody asks for a token or types one.** The run [from another machine](#from-another-machine) gets it just before it connects,
   from a container of its own that has the login to the cluster and not the key to the hosts, and hands it to the script on standard
   input and nowhere else. What is asked:

   ```bash
   kubectl --context admin@ai -n relay-agent-bootstrap create token relay-agent-release-key-read --audience=relay-agent-bootstrap --duration=10m   # host
   kubectl --context admin@ai -n relay-agent-bootstrap create token relay-agent-iac-bootstrap --audience=relay-agent-bootstrap --duration=10m      # identity
   ```

3. **Close them** right after the last run of the script, `host` on all three hosts and `identity` on `ai-node3`: a pull
   request sets `open_until: closed`. The Job runs at once. **Read two things:**
   - its log has the line `bootstrap logins: closed (bootstrap_login.open_until of site.yaml names no time)`. Only a run that
     closes and does not open again prints it, and only after it has looked that both roles are gone;
   - the annotation `relay-agent-iac/provision-open-until` of the Job's pod template is `closed`. So this is the Job of the
     closing merge, and not the one before it:

   ```bash
   kubectl --context admin@ai -n openbao get job openbao-relay-agent-iac-provision -o jsonpath='{.spec.template.metadata.annotations.relay-agent-iac/provision-open-until}'
   ```

   A login that could not be taken away, or not be looked for, makes the Job red and says `THE BOOTSTRAP IS NOT CLOSED`.

Step 3 is what closes them. If it is late, the next run of the Job after `open_until` does the same, within a day. A time
that is past never opens them again, and a run that gets past the check of its inputs closes them before it does anything else.

### On every host: `host`

```bash
bash scripts/relay-agent-owner-bootstrap.sh --dry-run host
bash scripts/relay-agent-owner-bootstrap.sh host
```

It asks for a token of `relay-agent-release-key-read` ([above](#the-two-logins)) with a prompt that does not echo, logs in
to OpenBao with it, reads the public half of the signing key over verified TLS, prints the SHA-256 fingerprints of that key and of
`docs/keys/relay-agent-host-release.pub`, and refuses when they differ, when OpenBao does not answer and
when the login may not read the key. So the key on the host is the one OpenBao signs with, whatever a pull
request said. The login is one of its own, good for that one request; the bootstrap's, which can write the Proxmox
tokens, stays on `ai-node3`.

**When a host does not reach OpenBao**, `--expect-fingerprint <fingerprint>` takes the place of the token. Read the
value from OpenBao where it answers, never from the forge: `bao read -format=json transit/keys/relay-agent-host-release`,
the newest version's `public_key` into a file, then `python3 scripts/relay_agent_bootstrap_lib.py fingerprint <file>`.
This is the weaker way: a person carries the value.

Then it checks the host's own addresses and
routes against the three agent networks, records the rule sets, and:

1. installs those of `git`, `openssl` and `ansible-core` that the host does not have, by name, from its configured Debian
   repositories (and, before the address check, `python3-yaml`, which reads the plan). **A package that the host has is not asked
   for, and it is neither upgraded nor removed.** After `apt-get update` the script asks `apt-get --simulate` what the install would
   do. It shows the new packages with their versions, dependencies too. If a package that is there would get another version or go,
   also as a dependency, or if the answer cannot be read, it names what it found, installs none of them and stops with exit 3. That
   step has then changed nothing but apt's package lists. An upgrade of the host is a decision of its own; after it the same command is run again.
   **One exception to "a run that was cut off is repeated": a run that is cut off while apt installs a package.** dpkg then has a
   package half installed, and the same command again refuses and changes no package. It ends with exit 2 and names the package when dpkg
   says it of one of the four. It ends with exit 3 when it is one that they need, or a `python3-yaml` that can be imported already:
   with `WOULD FINISH the install of`, or with apt's own line, `dpkg was interrupted`.
   **A dry run that ends with 0 does not prove that the host is not in this state:** apt's simulation does not see the package
   that dpkg was at work on. The look before the dry run is `dpkg --audit`, as root. It only reads. When it says nothing, nothing is half
   done; its exit is 0 also when it names a package, so what counts is what it says. Nothing gets out of that state by itself, and nobody
   types a command that apt or dpkg names. The operator is told, and it is their decision or the owner's what happens
   then: a reviewed change, and no hand step on the host;
2. writes `/etc/relay-agent-host/release.pub` (the key) and `/etc/relay-agent-host/source.json`
   (the mirror URL and the tag pattern of `identity.yaml`). These two files are the only thing a
   release can never change: who signs, and where releases come from;
3. runs `ansible/relay-agent-host.yml` with phase `bootstrap` and a local connection: the pull
   wrapper, its manifest library and its timer, from this checkout;
4. starts `relay-agent-host-pull.service` once. With no signed release tag yet, that first pull
   answers `current` and applies nothing. If the pull fails, the script exits 3 with a warning; the
   key stays pinned and the timer keeps looking.

The key is the one this repository pins, and no option names another file: while the pull request that
adds it is not merged, `host` refuses. A host that already pins another key is refused unless
`--replace-key` is given. Afterwards the pull wrapper compares the host's copy with the key on `main` in
every run, and refuses every release while the two differ.

### On `ai-node3`: `preflight`, `identity`, `verify`

`identity` creates cluster-wide objects and the store, so it runs on one host: the `node` of
`identity.yaml`. On any other host it refuses.

```bash
bash scripts/relay-agent-owner-bootstrap.sh preflight            # optional: identity runs it too
bash scripts/relay-agent-owner-bootstrap.sh --dry-run identity   # optional: prints the commands
bash scripts/relay-agent-owner-bootstrap.sh identity
```

OpenBao's address, CA and the addresses its name stands for come from this checkout. To use others,
set `RELAY_AGENT_OPENBAO_ADDR`, `RELAY_AGENT_OPENBAO_CA` and `RELAY_AGENT_OPENBAO_CONNECT` (one IP
address). None is a secret, and the certificate is verified for the name in every case.

`identity` asks for two tokens with prompts that do not echo, and for nothing else: first the forge
token that reads [the merge rule](#the-merge-rule-of-main), with the scope `read:repository` and deleted
after the run, then a token of `relay-agent-iac-bootstrap` ([above](#the-two-logins)), asked for just
before. Who makes the two and hands them over is [below](#from-another-machine).

Then, in this order:

0. `preflight`, the merge rule of `main`, the record of the rule sets, and the OpenBao checks of the table above, all before
   the first change. The login must hold its one policy and no other, have at least two minutes left and be able to write every path it
   will write. The host's public facts are written next, still before the first change on the host;
1. pools, roles, users;
2. [the store](#the-store) and its two Proxmox storages;
3. the `next-id` range (the earlier range is recorded in
   `/var/lib/relay-agent-bootstrap/next-id.saved.json` for the teardown);
4. each ACL row for the user, with the `--propagate` value of the plan;
5. for each token: its name and end date are recorded in `/var/lib/relay-agent-bootstrap/pending.*.json`, then
   `pveum user token add ... --privsep 1 --expire <now + expire_days> --output-format json` and the same ACL rows for the
   token, piped into the library, which writes `user@realm!tokenid=secret` to its OpenBao path only when the token has its rows.
   The record goes when OpenBao confirmed the write;
6. ACL rows a principal of the plan still holds from an earlier plan are removed;
7. the OpenBao login is given back, as it is when the run fails or is cut off, and `verify` runs.

Every step is idempotent. A second run on a host that matches does nothing and asks for no token. A
run that was cut off is repeated: it continues where the first one stopped, the store included (not when it was
cut off while apt installed a package: see `host`). A token whose record is still there may exist without its value
in OpenBao: the next run removes it and makes it again, and it touches no token whose end date is not the recorded
one. One run at a time: a second one on the same host refuses.

**`identity` runs again when a merge changes the pools, the roles or the rows of `identity.yaml`**, and not after a new
image: the rights on the template are on its pool, which stays
([the run that moved them there, and what it must show](relay-agent-jobs.md#the-rights-on-the-template)).

**A rotation** has two halves. `rotate <token>` makes the token with the new `token_id` and leaves the one before it.
`rotate <token> --retire-old` removes that one, and refuses while the new one has no confirmed delivery, has expired or
lacks a right.

### From another machine

`scripts/relay_agent_host_run.py` runs `host`, `identity` or `teardown` on one Proxmox host from a checkout elsewhere. It is
the same script of the same reviewed commit, and nothing else: no option takes a command. **It is used only once the owner has
approved this way.** Until then the bootstrap is not run.

It runs in containers and not on the workstation itself, with Docker, from **a new checkout of the commit** in which nobody has run the
tests: they leave a `__pycache__` beside the program, and then it is refused. `AILAB_MAIN` names the checkout that has the kubeconfig of this
cluster, `kubernetes/infra/_out/kubeconfig`, which is not in git; without it, it is this checkout's own. **That kubeconfig and the key to the
hosts, `~/.ssh/id_ed25519`, are there before the first line is typed**: in the place of a file that is missing Docker Desktop makes an empty
directory. Then the run is refused, and the directory has to be taken away before the file comes.

```bash
docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm look
docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm archive --commit <full commit id of main>
docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm dry-run --host 192.168.2.4 --approved "<the line>" host
docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm run --host 192.168.2.4 --approved "<the line>" host
docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm run-identity --host 192.168.2.4 --approved "<the line>" identity
```

1. **`look`** says whether the kubeconfig is one that this program uses: `yes`, or `NO` with the word of it that is wrong, and never a
   value. It takes the authority in the file as it is. It has no network, asks no cluster and makes no token, so it does not say that the
   cluster accepts that login. A dry run does not read the kubeconfig: without this line a wrong one is seen only in the first real run,
   which is then refused.
   **`archive`** prints one line with the commit and the SHA-256 of its archive. The archive is the same bytes on every machine.
   A commit that `main` itself was never at is refused, also one from the middle of a merged branch, and so is a program or a
   container that is not the one of that commit, and a file in `scripts/relay-agent-host-run/` that does not belong there: the refusal names
   it. The approval of the run is a comment that holds this line.
2. **`dry-run`, then `run`**, or `run-identity` for `identity`, take the line from that comment, build the archive again and refuse
   when it is another one. The host compares the SHA-256 itself before it unpacks anything. Each run comes after a `dry-run` with the
   same line, which is the script's `--dry-run`. The dry run of `host` asks `apt-get --simulate` too, but it does not run `apt-get update`,
   because that writes on the host. So its answer is from the package lists as they are there, and the real run asks again after its
   own `apt-get update`. A dry run that finds what a real run would stop at shows the rest all the same and ends with exit 2.
   On a host without `python3-yaml` it shows what apt says about all the packages, and that the rest cannot be shown before
   `python3-yaml` is there. That is no refusal and nothing was changed. **Who approves the run decides**, with this output in the
   comment, whether it goes on without the rest having been shown.
3. **The order**: `host` on `ai-node3` first. Then on `ai-node1`, then on `ai-node2`, and before each of these two `etcd` has all
   three members healthy and `pvecm status` says `Quorate: Yes`. **The program checks neither the order nor these two conditions.**
   `host` ends with the output of `pvecm status`, its dry run too, for a person to read: it decides nothing and changes no exit code,
   and when the read fails it says so in words. A run that was refused before it changed anything does not show it. Who runs it reads
   that and `etcd` before each of the two, and puts both into the comment of the approval. Then `identity` on `ai-node3`, then [close the two logins](#the-two-logins).
4. **The edge, from the host's side.** After the quorum, and in the same way, `host` shows what the edge answers this host: the checks of
   `scripts/edge/smoke.py --as agent` of the same commit, run there. They are anonymous requests that change nothing. They end with
   `all passed`, or with a line that says in words that the edge did not answer as its registry says, or that it was not asked: the host
   has no curl, or no `python3-yaml` yet, or the run took more than 1600 of its 1700 seconds. The exit code is the same in every case.

**The containers** are those of `scripts/relay-agent-host-run/compose.yaml`: two published images, each named by its digest, nothing
is built, and an account without any right. **None of them has the key that logs in to a host and a login to the cluster together**, and
a test asks that of every service in the file:

| Service | What it is lent, read-only | Where it connects |
| --- | --- | --- |
| `archive` | `scripts/` of the checkout | `github.com`, port 443 |
| `dry-run`, `run`, `run-identity` | The same, and the key to the hosts | `github.com`, port 443; the one host of `--host`, port 22 |
| `look` | Its program, and the kubeconfig | Nowhere: it has no network |
| `token`, `token-identity` | The same as `look` | The API of the cluster, `192.168.2.40`, port 6443 |
| `forge-token` | The same as `token` | The same, and `git.chifor.me`, port 443, once |

`run` starts `token` by itself, and `run-identity` starts `token-identity`: each pair has the account of its own login, and cannot use the
other's. A run asks for the token only when everything is checked: the commit, the archive, its own files, the pinned key. The container
beside it then runs the one command of [above](#the-two-logins) for its one account, hands the answer over in memory and ends. A run that
is refused before that asks for none. What the containers write is in memory and gone with them. **One run at a time**: a second `run` on
this computer is refused at once, and so is a second `run-identity`. **All runs of a day are started from one checkout**, with the same
`AILAB_MAIN`: from another one Docker Compose replaces the containers beside the first run, before the program can refuse the second. The
forge token of a first `run-identity` is deleted then, and no second one is made. The script on the host uses it once, before its first
change: when it is gone by then, that run is refused and nothing was changed.

**Two runs one after the other need no pause**, also when the first one was killed. When a run is refused with `try again in two minutes`, a
container beside the run before has not ended yet. The refused run logged in to no host: type the same line again after that time.

**The record of the run** has a line for each connection, `connection <time> <step>: <name> <address>:<port>`, one that was refused
too; and the account of the token, how long it is good for and until when, never the token. Each container prints its connections before it
makes them. When a run is refused because no answer came from the one beside it, it names the line that shows what that one said:
`docker compose -f scripts/relay-agent-host-run/compose.yaml logs token`, or `logs` with `token-identity` or `forge-token`.

**What holds them to these places is the programs.** They refuse every other place before anything connects, and git, ssh and kubectl
are told to use no proxy, no redirect and no settings of anybody else. **Three things do not hold them**, and the head of the file says
so: the containers' networks, because Docker Compose cannot limit by destination; a git, ssh or kubectl that does not do what it is told;
and a line that somebody types in another way than above.

The program connects to a host with OpenSSH and one key, to the three host keys of `scripts/relay_agent_host_run.known_hosts` and to no others.
There is no password, no other machine on the way and no second way: a key that is refused ends the run.

`identity` also needs the forge token of the [merge rule](#the-merge-rule-of-main). `forge-token` makes one for the length of the run, with
the scope `read:repository`. **That this is allowed** is the line `APPROVED` of `scripts/relay-agent-host-run/forge_token.py`, which only a
reviewed pull request changes. With `False` there `run-identity` is refused before it connects to a host, and `dry-run` works.

**What was tried**, on 2026-12-27 with stand-ins for the cluster, the forge and the host: two runs at the same time, from one checkout and from two;
two runs one after the other, also when the first one was killed and when the container beside it had not ended yet; and a run that is held
until that container has ended by its time. On 2026-12-28 with a forge and a database of their own, from the images that this repository pins,
with throwaway accounts and only `kubectl` as a stand-in: a token was made, could read the merge rule and change nothing, and was refused after its
end; and `sweep` removed one that a killed program had left. The estate's own forge and database were in neither, and `token-identity` was not.

The token is deleted by its name when the run is over, however it ends, also when the run was cut off or somebody stops the
container; then the database has to count none of that name, and the token's next use has to be refused with 401. When one of the two is not so, the
run says it, with the name, and ends with 5. It ends with 5 as well when nobody knows whether there was a token: then the name, if there is
one, is in what `logs forge-token` shows. When that container was killed before it handed the token over, and it is started again beside the
same run, it makes no second one: it names the first, the run says that name at once, and both end with 5. A token that stayed because this
computer itself went down is deleted by the next run, an hour later or more: only tokens of the same account whose name begins with
`relay-agent-host-run-`, and the run says how many.

**When the forge gives no token**, for example because the connection to the cluster was too slow, it may still make one after that. Its program
in the pod ends by itself after 35 seconds at the latest. So the container waits 40 seconds, deletes the name, and deletes it once more after 5.
The run says the name and ends with 5 all the same: nothing says how long the cluster may take to start a program whose request was on its way
already, or how long the database may take for a row that it was told before. A token that comes later still is found by the look after the last
run, below. This end can take five minutes when the cluster answers slowly. Leave it that time.

**After the last run of the day** the operator reads that no such token is left. This only reads, and shows names, never a value. A name says
when the token was made, in UTC: `relay-agent-host-run-<year month day hour minute second>-<8 characters>`.

```bash
primary=$(kubectl --context admin@ai -n databases get pod -l cnpg.io/cluster=infra-pg,cnpg.io/instanceRole=primary -o name)
kubectl --context admin@ai -n databases exec "$primary" -c postgres -- psql -U postgres -d gitea -Atc \
  "select name from access_token where uid=(select id from \"user\" where name='chifor') and name like 'relay-agent-host-run-%' order by name"
```

No line is right. When a name is there while no run is at work, the operator removes it with the same program, an hour after the time in
the name:

```bash
docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm forge-token sweep
```

It deletes the tokens of the same account whose name begins so and is more than an hour old, and nothing else. It makes no token, so it
works also while `APPROVED` is `False`. It says how many it deleted, and ends with 0 when the database has none of these names any more. It
ends with 5 when one is left, also one that is too young, and when it could not see that: then the line that it printed says why. A run that
is at work keeps its token as long as the clock of this computer is right, because that one is never an hour old. **So type it only when no
run is at work.**

**When `APPROVED` is `False` on the day of the bootstrap**, `host` runs on all three hosts, and `identity` has its dry run and nothing
else. So act 13 of [the table](relay-agent-automation.md#the-acts-in-order) waits: `ai-node3` has no store and no automation user, OpenBao
has none of the four Proxmox tokens and no public facts of the hosts. Steps 9 to 12 there go on without them, the first release tag of the hosts
first (act 14). **What waits is step 13 and all that follows**: the pull request `relay-agent/host-facts` (act 5) has nothing to bring, and
without the facts and the tokens the units of the network and of the VMs are not switched on (act 27), so there is no plan of the network to
approve (act 15). The two logins are closed all the same (act 11), and opened again for `identity`. The approval is a commit of its own, so
`archive` runs again then, and the approval of the run has the new line.

**When the connection breaks**, the run goes on to its end on the host, and a second one is refused until then. What it said is in
`/var/log/relay-agent-bootstrap.log` there. A last line `exit ... (this log is not complete)` means that the log could not be
written for a while; the exit code is the script's all the same.

**When the time is up**, after 1700 seconds, the host tells the script to stop: the step it is at ends, the script cleans up, and the
program ends with 124. **What counts then is the last line `exit` of the log** on the host: with `exit 0` the work was done, only what is
shown at the end came too late, and nothing has to be run again. With another one the run is repeated, and goes on where this one
stopped. **Look at the time of that line:** the log is that of all runs, also of the dry runs. One from before this run belongs to an
earlier run, and then this run is typed again. A step that takes longer than two minutes more is not cut off either, but then the program
ends with 137, the log has no last line `exit`, and the unpacked tree stays in root's home (it holds no secret). A new run is possible in
both cases. After 1900 seconds the program itself gives up, says so and ends with 124: then that step may still be at work on the host,
and a new run is refused until it has ended.

**The exit codes** are those of the script: 0 done, 1 a difference, 2 refused and nothing changed, 3 failed part-way, 4 `teardown`
left something behind on purpose. The program's own are 2 for a refusal, 5 when the forge token is not proven gone or nobody knows whether
there was one (when a run was sent to the host and came to its end, a line of the output says what it ended with), 6 when an error came that
the program does not know (the output names its kind and where it was; when a line `log in to the host` stands above, the run may be at work
there, and its log says how it ended), 124 and 137 when the time was up, and 255 when `ssh` did not connect or lost the connection. When
Docker itself cannot start a container, the command ends with 1 too, and says why in Docker's words: nothing was sent to a host.

### The store

A Proxmox storage alias over an existing thin pool has **no quota**: every volume on it takes from the
pool all other guests of the host are on. So the agent disks get a pool of their own, inside one
volume of fixed size (`identity.yaml`, `storage.dedicated`):

```text
pve/data                        the host's thin pool, unchanged
  pve/relay-agent-store         ONE thin volume of size_gib (180 GiB): this size is the cap
    /dev/mapper/relayagentstore   the same blocks as a plain device
      volume group relayagent
        vmdisks                 thin pool, 164 GiB, blocks zeroed  -> Proxmox storage relay-agent-vm (images)
        image                   12 GiB, ext4, /var/lib/relay-agent-image -> storage relay-agent-image (import, snippets)
```

- **The cap is hard.** When the store is full, the agent VMs get write errors and nobody else does.
  The host's pool can lose at most `size_gib` to it, and the preflight checks that before it is made.
- **Nothing is reserved up front**: the volume is thin, and what the agents trim goes back to the
  host's pool.
- **What is the store's is told by what it is**, not by its name: the mapped device by its table, the volume group by the
  device it is on, the mount by the device that is mounted, the volumes and the storages by their size and settings.
  Anything else under one of these names is neither used, formatted, unmounted nor removed: the run says so and stops.
- Both storages are restricted to `ai-node3`. `qnap-nfs` is not used, and `local-lvm` is not touched.
- `relay-agent-store.service` maps the device and mounts the image volume at boot, before Proxmox
  starts guests. No other unit requires it: if it fails, the host and its control plane start without
  it, and only the two storages are missing. The extra mapping is there because LVM does not look for
  volume groups inside a volume (`scan_lvs` stays off for the whole host).
- **The alert** is `kubernetes/apps/infrastructure/monitoring/relay-agent-store-rules.yaml`: over 70 %
  is a warning, over 85 % is critical. The exporter that feeds it is already on every host
  (`pve-thin-textfile`), so nothing is switched on for it.
- **A disk without a VM.** The pull wrapper of the host compares, at every run, the disks of the agent VMs and of
  the test VM (`vmid.agent_band` and `vmid.build_band`) with the guests' files of all nodes. Proxmox can end a destroy
  well and leave a disk. A disk that no file names for two hours raises
  `RelayAgentOrphanDisks`; its name is in `journalctl -u relay-agent-host-pull`. Nothing is deleted by it: such
  a disk may be all that is left of an agent's work. If the comparison itself was not possible for two hours, that
  is `RelayAgentOrphanDisksNotRead`: it says nothing about any disk, and its cause is in the same journal.

When the alert fires, read which volume holds the space, on the host:

```bash
lvs -o lv_name,lv_size,data_percent,pool_lv relayagent
```

The size of an existing store is never changed by a run: a plan with another `size_gib` is refused by
name. To change it, tear the store down (no guest may be left) and run `identity` again.

**What fits, each disk at its full size**, into the 164 GiB for VM disks:

| | Template | Test VM | Agent VM | Together |
| --- | --- | --- | --- | --- |
| R0: the template and the test VM, and one more VM of its size, which the preflight counts | 40 | 40 + 20 | 40 + 20 | 160 |
| R1: the gate's two VMs and its disk of 4 GiB; the test VM is gone | 40 | | 40 + 40 + 4 | 124 |
| The same while the test VM is there | 40 | 40 + 20 | 40 + 40 + 4 | 184: too much |
| R2: one agent | 40 | | 40 + 10 | 90 |

So the test VM goes (`test_vm.enabled: false`, applied) before the gate of R1
([its stops](relay-agent-jobs.md#before-a-run-of-the-gate)), and with it before the first agent VM, which comes after that gate. The first
step of the gate, `read` of relay's gate program (`scripts/vm-provider-gate.ts`), refuses with less than 84 GiB
free, which is two root disks of 40 and that disk. No VM is made before it.

### What relay's provider asks of the host

The provider is the program that makes and removes the agent VMs. The first three points are in `identity.yaml` and
`site.yaml` already. The last two are for whoever works on the host.

- **The storage of the VM disks is of the type `lvmthin`** (`zfspool` and `rbd` would do too). `relay-agent-vm` is one.
  The provider makes no VM on a storage of another type.
- **Its token has `Pool.Audit` on the agent pool.** Without it the list of VMs names no pool, and the provider finds
  none of its own.
- **The template is protected** (`template.protection` of `site.yaml`). A clone takes that over, so a new VM cannot be
  deleted by mistake from its first moment on.
- **`qemu-server` stays at 9.2.13 or older** on a host of agent VMs, as long as the provider's first version runs.
  From 9.2.14 on a host moves no disk out of a protected VM: a workspace can then neither be given to a VM nor
  taken back from it. From 9.1.19 on, a delete that leaves a disk behind ends with warnings, and the provider records that
  its result is not known. `dpkg-query -W qemu-server` says what a host has. The roles of this repository do not
  upgrade that package.
- **To remove an agent VM by hand**, take its protection off first: `qm set <vmid> --protection 0`, then
  `qm destroy <vmid>`. Every agent VM is protected, and so is every VM that never runs and only keeps a workspace
  disk. That disk is `scsi1`: it goes with the VM, and it may be all that is left of an agent's work. Afterwards look for
  disks that stayed: `lvs relayagent | grep vm-<vmid>-`.

### Where the secrets go

| Secret | Path it takes | Never |
| --- | --- | --- |
| The cluster's token, and the login to OpenBao that the script gets for it | standard input (a prompt that does not echo, when it is a terminal), an unexported shell variable, a pipe to the library, a request to OpenBao | an argument, an exported variable, a file, the journal |
| A new Proxmox token secret | `pveum`'s stdout, a pipe to the library, the body of one KV write | the terminal, an argument, a file |

`set +x` is the first line and the script refuses to run traced; core dumps are off. If OpenBao
does not confirm a write, the token just minted is removed (`pveum user token remove`) and the run
stops with exit 3: its secret existed nowhere, so nothing leaks and nothing is left to clean. Run
the same command again. That also holds when the removal did not work: the record of the token is still there.

The bootstrap policy lets its token look itself up, ask what it may do (`auth/token/lookup-self`,
`sys/capabilities-self`) and read the definitions in the table above, so a wrong or expired token is
refused before the first change on the host. That needs the provision Job of
`kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml` to have converged the policy; against
an older policy the check answers 403 and the run refuses, with nothing changed.

When the CA certificate was renewed or a link network changed, open [the two logins](#the-two-logins) again, ask for a token of
`relay-agent-iac-bootstrap`, and run `bash scripts/relay-agent-owner-bootstrap.sh host-facts`: it reads and checks the facts,
writes them and gives the login back. Then close the logins. The automation opens the pull request that replaces the committed
facts, and says that it replaces them.

**`host-facts` waits, as `rotate` does.** The program that [brings the script to a host](#from-another-machine) knows neither yet,
and nobody brings the tree there by hand.

## The release signature

Not part of the bootstrap: the cluster signs, and no person and no workflow holds anything that can.
[relay-agent-automation.md](relay-agent-automation.md), "The release signature" and "The release
public key". The bootstrap pins the public key on each host and reads back that the signer's login
exists.

## Teardown

After the applier's workspaces are destroyed and a signed release with every host role `absent` has
been applied (`docs/runbooks/relay-agent-automation.md`, "Teardown"):

```bash
bash scripts/relay-agent-owner-bootstrap.sh --dry-run teardown
bash scripts/relay-agent-owner-bootstrap.sh teardown              # the host identity ran on
bash scripts/relay-agent-owner-bootstrap.sh teardown --host-only  # each other host
```

They get there [from another machine](#from-another-machine), with a new line for the approval. No token is needed, so the real run is
started without the container that could ask for one, by `--no-deps`:

```bash
docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm dry-run --host 192.168.2.4 --approved "<the line>" teardown
docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm --no-deps run --host 192.168.2.4 --approved "<the line>" teardown
docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm --no-deps run --host <the address of each other host> --approved "<the line>" teardown --host-only
```

It removes, in this order: each token's ACL rows and the token, each user's rows and the user, the roles,
the pools, the two storages and the store with its unit. Then it puts the earlier `next-id` range back. Then it disables the pull timer and removes what the pull told node_exporter, its units, the pinned key,
`source.json` and `health.json`. It ends no run of the pull that is going on: it waits for it, in the first 20 minutes of its own run, and after
that it stops with exit 3 and is run again.

**It never touches a guest, and removes nothing while one is there.** A guest in a pool or a VMID band of
the plan is looked for first: it names them, changes nothing and exits 2, because the tokens it would
remove are what destroys them.

What it leaves is printed as `LEFT IN PLACE:` and the exit status is 4:

- the store, while any other volume is on it, while what is in it cannot be read, or when it, its storages or its
  sizes are not the plan's. A store that is not mapped is mapped first and then read;
- a pool, a user or a role that the bootstrap did not make, and a role somebody outside the plan still holds;
- the `next-id` range, on a host that has no record of the earlier one;
- the timer and the pinned key, while a file of the outer filter table, the SDN guard, the VNet's DHCP and DNS or the
  deadline stop is still there. The release before it has to set `relay_agent_host_vnet_dns_state` to `absent`: `off`
  removes nothing of that role, and without the timer and the key no release can. The teardown looks for these files once, before it
  stops the timer: when a pull begins just then and applies a new release that installs one of these roles, the role stays on a
  host without timer and key. `host` brings both back, and the teardown begins again with the release that sets the roles to `absent`.

`/var/lib/relay-agent-host` is kept: it records the last applied sequence, which is what refuses an
old signed tag if the host is bootstrapped again.

## Acts that stay with a person

| Act | Who | How |
| --- | --- | --- |
| Decide [the merge rule of `main`](#the-merge-rule-of-main), and put the paths of this work into both lists | Owner | above; the entries for `policy.json` come with the pull request that adds the paths here |
| Open the two OpenBao logins, and close them | Owner merges; operator proposes | two pull requests, [above](#the-two-logins) |
| Allow that the forge token of `identity` is made for it, for the length of its run, or take that back | Owner merges; operator proposes | a pull request on `APPROVED` of `scripts/relay-agent-host-run/forge_token.py`; with `False` there `identity` has its dry run only, [above](#from-another-machine) |
| Run `host` on each host | Owner, as root | [From another machine](#from-another-machine), in the order given there |
| Run `identity` on `ai-node3` | Owner, as root | the same way |
| Compare the CA certificate's fingerprint that `identity` prints with the one in the pull request `relay-agent/host-facts`, and merge it | Owner | once, and after each `host-facts` run |
| Trigger a rotation | Owner | a pull request, then `rotate`. That waits: the program that brings the script to a host does not know `rotate` and `host-facts` yet |
| Run `teardown` | Owner, as root | From another machine, with the lines of [Teardown](#teardown) |

## Open

- **The executable bit.** The script is run as `bash <script>` everywhere on this page, so nothing
  depends on it.
- **The first bootstrap runs before any signed release**, so what protects it is the SHA-256 of the
  approved archive, which the host compares, and the comparison of the release key with OpenBao's, not a signature.

- **What merge rule of `main` is enough**, see above. `identity` refuses until it is decided.

## What is not proved

- That `git.chifor.me` answers the bootstrap's host with the branch protection for a token of that
  scope, and that the forge reads a pattern as `scripts/relay_agent_merge_rule.py` does (its form is
  Gitea's documented one; a form the script does not know refuses).
- The `pveum`, `pvesm` and `pvesh` command forms and their JSON on Proxmox VE 9.2.2:
  `pveum user token add --output-format json` answering `full-tokenid` and `value`;
  `pvesh get /access/users --full 1` listing `tokens`; `pveum user token permissions` answering
  `{path: {privilege: propagate}}`; `pveum role modify --append 0` replacing the list; `--privs`
  taking a comma-separated list; `/cluster/options` `next-id` and `--delete next-id`. A form that
  differs fails a step or `verify`; it does not pass silently.
- The privilege names on the hosts. `preflight` reads them and refuses a name the host lacks.
- That the hosts reach OpenBao at the committed address.
- **The store.** No LVM command of it has run anywhere: `lvcreate --type thin` in `pve/data`, a
  linear mapping of that volume, a volume group and a thin pool inside it, and that a trim in the
  inner pool frees blocks in the outer one. Each step's result is read back by the next, and
  `verify` reads the whole store.
- `pvesh get /nodes/<node>/disks/lvmthin`, `/nodes/<node>/status`, `/cluster/config/nodes` and
  `/nodes/<node>/network` answering the fields the preflight reads. A field that is missing refuses;
  it does not pass.
- `relay-agent-store.service` before `pvestatd` and `pve-guests` at a real boot.
- `sys/capabilities-self` answering the bootstrap's login with `create` and `update` for the KV v2
  data paths, as the advance check expects.

## Checks

```bash
bash scripts/tests/test-relay-agent-owner-bootstrap.sh
bash scripts/tests/test-relay-agent-store.sh
python3 -m unittest scripts.tests.test_relay_agent_owner_bootstrap scripts.tests.test_relay_agent_store
```

The shell tests put stand-ins for every program that could change a host (`pveum`, `pvesm`, `pvesh`,
the LVM tools, `dmsetup`, `mkfs.ext4`, `apt-get`, `dpkg-query`, `systemctl`, `ansible-playbook`, `curl`, `qm`,
`pct` and the readers) first on `PATH` and abort unless bash resolves each to the stand-in. OpenBao is a local HTTPS server with a throwaway CA. It checks the exact command lists
of `identity`, `host` and `teardown`; that two canary secrets appear only in the request the fake
OpenBao received; that a failed delivery removes the token; that `--dry-run` calls nothing that
changes a host; and that every unset input refuses before any call.
