# Runbook: the estate pin table for Relay agent VMs

Status: **DRAFT, nothing applied.** This page and the three files it describes are a draft for
review. Merging them changes nothing on the estate: the table is data, and no rule is made from it
until a later stage's own change reads it and an operator applies that change in its own window.

This is stage S20a of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, section A5 "Estate pins" and "Policy content, in
order"). An agent VM's guest is root, so the estate endpoints it may reach are a short, fixed list:
the pin table. Everything else on the estate is in the hard-deny set, which has no exception.

## What is where

| Thing | Where |
| --- | --- |
| The table | `kubernetes/edge/agent-pins.yaml` |
| Its loader and validator | `scripts/edge/agent_pins.py` |
| The offline test | `scripts/tests/test_agent_pins.py` (runs in the `script-tests` workflow on every pull request) |
| The edge registry it is checked against | `kubernetes/edge/hostnames.yaml` |
| The Proxmox host names it is checked against | `inventory/hosts.yml` (`pve_nodes`) |

## The table

| Kind | Rows | Address | Ports | Edge tier |
| --- | --- | --- | --- | --- |
| `vnet-gateway` | one per Proxmox host: `ai-node1`, `ai-node2`, `ai-node3` | **not set in this draft** (`null`); the gateway of that host's agent VNet, chosen in S20b | DNS udp/53 and tcp/53 (a group rule); DHCP udp/67 (the VM-level `dhcp` option, not a rule) | none |
| `edge` | `relay`, `git`, `router` | `192.168.0.51`, the edge VIP | tcp/443 only | `agent` (added by S20d) |

A `vnet-gateway` row applies only to agent VMs on its own host. Another host's gateway is not a pin.

The three `edge` rows are one firewall allow, `192.168.0.51/32` tcp 443: the edge decides by host
name which of its hosts an agent reaches. `scripts/edge/agent_pins.py` gives each reader its view:

| Reader | Stage | Call | Gets |
| --- | --- | --- | --- |
| The edge generator | S20d | `agent_hosts(load())` | `git`, `relay`, `router`: the hosts that get `agent_access: true` |
| The firewall module | S21b | `group_allows(load(complete=True), node)` | the estate allows for one host, in the order of A5: the VIP on tcp/443, then DNS to that host's gateway |
| The host guard | D14 | the hash of what S21b compiled | no direct read |
| The forge proof | S48 | the `git` row | adds a gateway row only if owner decision O17 chooses a forge gateway |

### What the validator refuses

- a row that is a control-plane, Kubernetes node, NAS or hypervisor address, or any address on the
  S25a negative list. The list is in `agent_pins.py` (`DENIED_ADDRESSES`, `DENIED_NETWORKS`); the
  test also reads the control planes and nodes from `hostnames.yaml` and the hypervisors, the NAS
  and their storage links from `inventory/hosts.yml`, so an address added there later is covered;
- a row that names OpenBao in any field, or carries port 8200 or 30820. No agent VM reaches
  OpenBao: the plan's decisions O6 and O11 are removed;
- an `edge` row that is not the VIP on tcp/443 with tier `agent`, or whose host is not public,
  `auth: native`, not Access-gated, published, without `restricted_paths` and with `lan_dns: true`;
- any set of `edge` hosts other than `relay`, `git` and `router`;
- a `vnet-gateway` row with any service but DNS and DHCP, an address that is not RFC 1918, or an
  address inside a network the plan tells the operator to avoid (the `Home` /23, every UniFi VLAN,
  the pod and service CIDRs, the storage links, the guests' Docker pool);
- an IPv6 address, a prefix, a name, a port range, an unknown key, kind, tier or service.

## What this stage does not do

- It creates no firewall rule, security group, IP set, SDN object, edge rule or DNS record.
- It does not hold the hard-deny set. S21b owns the set and its test checks it against A5.
- It does not choose the three agent /24s or their gateway addresses. The operator does, in S20b.
- It does not set `agent_access` on any edge host. S20d does, after the owner approves (OA3).

The safety steps the plan requires for live changes are in the runbooks of the stages that make
them, and none of them is waived by anything here: the dead-man timer and the quorum, etcd and NFS
checks for the SDN apply (S20b); firewall code applied with the datacenter `enable` at 0 and all
policies ACCEPT (S21b); the staged enable under a local dead-man timer with no agent VM in
existence (S21c).

## Decisions and values this draft leaves open

| Value | Who decides | Where it goes | State in the draft |
| --- | --- | --- | --- |
| The VNet gateway address of each host | Operator, in S20b, after the S21a inventory | `address` of the three `vnet-gateway` rows | `null` |
| The corosync and Thunderbolt link networks | Operator, read in S21a | `S21A_LINK_NETWORKS` in `scripts/edge/agent_pins.py` | empty |
| A fourth edge host (a forge gateway) | Owner, O17 | `AGENT_EDGE_HOSTS` and one `edge` row, in one pull request | not present |

None is a secret. The table, the validator and the test hold no credential.

## Preconditions

For merging this stage:

1. The pull request shows `script-tests` green. On this forge a run that never started shows no
   check at all: if there is none, re-trigger it before merging.
2. `vip` in `kubernetes/edge/hostnames.yaml` is still `192.168.0.51`, and `relay`, `git` and
   `router` are still public, `auth: native`, not Access-gated, with `lan_dns: true`. The test
   fails otherwise; a failure here means the edge changed, not that the test is wrong.

For setting the gateway addresses (step 2 below), additionally:

3. `results/s21a-inventory.md` exists, with the corosync link addresses and the Thunderbolt
   networks of all three hosts (S21a, an operator read that changes nothing).
4. The operator has chosen the three /24s (S20b). They avoid every network in the plan's A5
   "Position" list and every network S21a recorded.

## Steps

No step here touches a host, Proxmox, the gateway, OpenBao or the cluster. Each is a change to
committed files, made in a pull request.

### 1. Merge the draft table (this stage)

```sh
python scripts/edge/agent_pins.py check
python -m unittest discover -s scripts/tests -p "test_agent_pins.py" -v
```

Open the pull request with the four files of "What is where" (the registry and inventory are
unchanged). Merge after review. Effect on the estate: none.

### 2. Set the gateway addresses (with S20b, not before)

In the pull request of S20b, in this order:

1. Add every network from `results/s21a-inventory.md` to `S21A_LINK_NETWORKS` in
   `scripts/edge/agent_pins.py`, each with its name. Add them even when a network is already
   covered by `DENIED_NETWORKS`: the list is the record that the inventory was read.
2. Set `address` on the three `vnet-gateway` rows of `kubernetes/edge/agent-pins.yaml` to the
   gateway address of each host's /24. Use the same subnet list the SDN module reads, so the two
   cannot differ.
3. In `scripts/tests/test_agent_pins.py`, replace `test_no_address_is_invented_before_s20b` and
   `test_complete_refuses_the_draft` with tests that pin the three chosen addresses and expect
   `check --complete` to pass.
4. Run:

   ```sh
   python scripts/edge/agent_pins.py check --complete
   python -m unittest discover -s scripts/tests -p "test_agent_pins.py" -v
   ```

Effect on the estate: none. The addresses take effect only when the operator applies S20b (the
VNet) and S21b (the group), each under its own runbook.

### 3. Add or remove an edge host (only on an owner decision)

Change `AGENT_EDGE_HOSTS` in `scripts/edge/agent_pins.py`, the `edge` rows of the table and the
test's expected set in ONE pull request, and name the owner decision (OA3 or O17) in its
description. The pull request of S20d must then show the same hosts with `agent_access: true`; the
validator refuses a difference in either direction once any host carries that flag.

## Read-back

| After | Command | Expected |
| --- | --- | --- |
| Step 1 | `python scripts/edge/agent_pins.py check` | exit 0; `agent pin table OK: 6 rows; edge hosts git, relay, router; VNet gateway address UNSET for ai-node1, ai-node2, ai-node3 (S20b sets them)` |
| Step 1 | `python scripts/edge/agent_pins.py check --complete` | exit 1; three `address is not set` lines and one `S21A_LINK_NETWORKS is empty` line. This is the proof that no reader can compile a rule from the draft |
| Step 1 | `python scripts/edge/agent_pins.py show` | six lines: three `vnet-gateway` rows with `UNSET`, three `edge` rows with `192.168.0.51` and `tcp/443` |
| Step 1 | the `script-tests` run on the pull request | green, with `test_agent_pins` in its log |
| Step 2 | `python scripts/edge/agent_pins.py check --complete` | exit 0; `every VNet gateway address set` |
| Step 2 | `python scripts/edge/agent_pins.py show` | each `vnet-gateway` row shows the gateway of the /24 that S20b's plan output shows for the same host |
| Step 3 | `python scripts/edge/agent_pins.py check` | exit 0, and the edge hosts printed are the ones the owner approved |

The proof that the pins behave as written on the estate is not here. It is S25a: from a guest that
holds no secret, the positive rows succeed and every negative row fails, and fails again with
`pve-firewall` stopped.

## Rollback

The table is a committed file, so rollback is a revert of the pull request that changed it.

- **Before S20d and S21b have been applied** (the state after step 1 or step 2): revert the pull
  request. Nothing on the estate read the table, so nothing else is needed.
- **After S21b has been applied:** a revert here does NOT change the security group on the
  cluster. The group changes only when the operator applies the firewall module again, under the
  S21b runbook. To take a pin away in a hurry, do not start here: stop the agent VMs (the rollback
  of S21c is "stop every agent VM, then `pve-firewall stop` on each host, then `enable` 0 in
  code"), then correct the table and reapply S21b.
- **After S20d has been rolled out:** removing an `edge` row here does not close the agent tier
  for that host. The edge changes only when its registry changes and the operator rolls it out
  with the usual ten minutes' notice.
- **A wrong gateway address after step 2:** correct it in a new pull request and reapply S21b. Do
  not edit `cluster.fw` by hand: the D14 guard compares it with the committed hash and stops pool
  VMs on a difference.

In every case finish with `python scripts/edge/agent_pins.py check` (or `check --complete` once
the addresses are set) and a green `script-tests` run.

## What is not proved

- Nothing here was tested against Proxmox, the edge or a guest. The test checks the table against
  committed files only.
- The denied list is as complete as the plan's S25a list, `hostnames.yaml` and
  `inventory/hosts.yml`. The corosync and Thunderbolt link networks are not in the repository
  until S21a is run; `check --complete` refuses to pass until they are recorded.
- That a rule compiled from the table lands in the group in the order of A5 is S21b's test, and
  that the edge admits exactly these three hosts to the agent tier is S20d's.
