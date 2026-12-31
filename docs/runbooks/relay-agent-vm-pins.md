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
| The table | `kubernetes/infra/relay-agent-identity/agent-pins.yaml` |
| Its loader and validator | `scripts/edge/agent_pins.py` |
| The offline test | `scripts/tests/test_agent_pins.py` (runs in the `script-tests` workflow on every pull request) |
| The edge registry it is checked against | `kubernetes/edge/hostnames.yaml` |
| The Proxmox host names it is checked against | `inventory/hosts.yml` (`pve_nodes`) |
| The VNet gateway addresses | `kubernetes/infra/relay-agent-sdn/vnets.yaml`, `gateway`: typed there and nowhere else; the loader fills them in |

## The table

| Kind | Rows | Address | Ports | Edge tier |
| --- | --- | --- | --- | --- |
| `vnet-gateway` | one per Proxmox host: `ai-node1`, `ai-node2`, `ai-node3` | `null` in the table; the loader takes the `gateway` of that host in `vnets.yaml` | DNS udp/53 and tcp/53 (a group rule); DHCP udp/67 (the VM-level `dhcp` option, not a rule) | none |
| `edge` | `relay`, `git`, `router` | `192.168.2.51`, the edge VIP | tcp/443 only | `agent` (added by S20d) |

A `vnet-gateway` row applies only to agent VMs on its own host. Another host's gateway is not a pin.

The three `edge` rows are one firewall allow, `192.168.2.51/32` tcp 443: the edge decides by host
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
- an `edge_vip` that is neither the `vip` of `hostnames.yaml` nor that address with the same last number in the
  other of the networks `Home` and `Infra`. The edge moves from one to the other, and the LAN's DNS follows the
  registry at once. This table does not: its address is in the packet table that the hosts have loaded, so it
  changes only in the pull request that goes with a host release. Between the two an agent VM reaches no edge host, and
  `check` prints a line that says so and passes. Until that release nobody else gets an address that the edge or a Proxmox
  host has left: the packet table still lets agent VMs through to the first, and still sends them out under the second. All of them are
  fixed addresses outside the DHCP range of `Home` (`lan.dhcp_start` in `kubernetes/edge/gateway.yaml`);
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
- It does not hold the three agent /24s or their gateway addresses. `docs/network-plan.md` allocates them
  and `vnets.yaml` carries them; an address typed in this table as well is refused.
- It does not set `agent_access` on any edge host. S20d does, after the owner approves (OA3).

The safety steps the plan requires for live changes are in the runbooks of the stages that make
them, and none of them is waived by anything here: the dead-man timer and the quorum, etcd and NFS
checks for the SDN apply (S20b); firewall code applied with the datacenter `enable` at 0 and all
policies ACCEPT (S21b); the staged enable under a local dead-man timer with no agent VM in
existence (S21c).

## Decisions and values this draft leaves open

| Value | Who decides | Where it goes | State in the draft |
| --- | --- | --- | --- |
| The VNet gateway address of each host | Operator, by review of the allocation in `docs/network-plan.md` | `gateway` in `kubernetes/infra/relay-agent-sdn/vnets.yaml` | set |
| The corosync networks, live addresses and routes | Nobody: the owner bootstrap's preflight reads them on the hosts and refuses an overlap before any token exists | `kubernetes/infra/relay-agent-identity/host-facts.yaml`, by the automation's pull request; `scripts/edge/agent_pins.py` reads it, so a later /24 is checked in CI too | not reported yet |
| A fourth edge host (a forge gateway) | Owner, O17 | `AGENT_EDGE_HOSTS` and one `edge` row, in one pull request | not present |

None is a secret. The table, the validator and the test hold no credential.

## Preconditions

For merging this stage:

1. The pull request shows `script-tests` green. On this forge a run that never started shows no
   check at all: if there is none, re-trigger it before merging.
2. `vip` in `kubernetes/edge/hostnames.yaml` is `192.168.2.51` (the check takes `192.168.0.51`
   too, until nothing has the old addresses any more), and `relay`, `git` and `router` are still public, `auth: native`, not Access-gated,
   with `lan_dns: true`. The test fails otherwise; a failure here means the edge changed, not that the
   test is wrong.

For changing a gateway address (step 2 below), additionally:

3. The new /24 is allocated in `docs/network-plan.md` in the same pull request.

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

### 2. Change a gateway address

Change the row in `docs/network-plan.md` and in `kubernetes/infra/relay-agent-sdn/vnets.yaml` in one
pull request. The table of this page is not touched: its three rows stay `null`. CI runs, on every
pull request:

```sh
python scripts/edge/agent_pins.py check --complete
python -m unittest discover -s scripts/tests -p "test_agent_pins.py" -v
python -m unittest discover -s scripts/tests -p "test_relay_agent_network.py" -v
```

Effect on the estate of the merge alone: none while the host's row has `apply: false`.

### 3. Add or remove an edge host (only on an owner decision)

Change `AGENT_EDGE_HOSTS` in `scripts/edge/agent_pins.py`, the `edge` rows of the table and the
test's expected set in ONE pull request, and name the owner decision (OA3 or O17) in its
description. The pull request of S20d must then show the same hosts with `agent_access: true`; the
validator refuses a difference in either direction once any host carries that flag.

## Read-back

| After | Command | Expected |
| --- | --- | --- |
| Step 1 | `python scripts/edge/agent_pins.py check` | exit 0; `agent pin table OK: 6 rows; edge hosts git, relay, router; every VNet gateway address set`. A second line only while the edge has moved and the hosts' packet table has not |
| Step 1 | `python scripts/edge/agent_pins.py show` | six lines: three `vnet-gateway` rows with the gateways of `vnets.yaml`, three `edge` rows with `192.168.2.51` and `tcp/443` |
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
  `inventory/hosts.yml`. The corosync networks are not in this repository, and no test here can
  know them: the owner bootstrap's preflight reads them on the hosts and refuses an overlap
  (`docs/runbooks/relay-agent-bootstrap.md`).
- That a rule compiled from the table lands in the group in the order of A5 is S21b's test, and
  that the edge admits exactly these three hosts to the agent tier is S20d's.
