#!/usr/bin/python3
"""DHCP and DNS for this host's agent VNet: dnsmasq, and which VM gets which address.

Relay VM-per-agent provider (relay issue 1051). Installed by the ailab role relay_agent_vnet_dns as
/usr/local/sbin/relay-agent-vnet-dns and run by relay-agent-vnet-dns.service. Runbook:
docs/runbooks/relay-agent-vnet-dns.md (ailab).

    relay-agent-vnet-dns serve    what the unit runs
    relay-agent-vnet-dns show     the address of each VM of this host that has one, and why another has none

WHY NOT PROXMOX'S OWN DHCP. A zone with `dhcp: dnsmasq` makes every host of the cluster need the package: the network
reload that an SDN apply starts on each host stops with an error where it is missing (pve-network 1.6.5,
PVE/Network/SDN/Dhcp.pm). So the zone has no DHCP, and this host serves its own VNet.

WHY NOT A UNIT NAMED dnsmasq@... On a host with the package `dnsmasq`, each such reload stops every unit of that name,
whatever the zones say (Dhcp/Dnsmasq.pm, before_regenerate).

THE ADDRESS OF A VM FOLLOWS FROM ITS VMID and from nothing else: the n-th VMID of the agent VMs has the n-th address of
the VNet's range (config.json, which the role writes from the estate's own files). So it is known before the VM exists,
and nobody records it. What is read here is the MAC address of the VM's card, from its Proxmox configuration: dnsmasq
gives an address to a card it knows and to no other one. A VM that asks with a card of another VM still cannot use the
address: the host's outer table lets each VM send from its own address only (docs/runbooks/relay-agent-outer-filter.md).

dnsmasq runs only while the bridge of the VNet and the outer table are there. It is started again when a VM's card
changes, and when its program file does: a security update is then in effect without a person.

Standard library only.
"""
import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

DNSMASQ = "/usr/sbin/dnsmasq"
CONF = "/etc/relay-agent-vnet-dns/dnsmasq.conf"
CONFIG = "etc/relay-agent-vnet-dns/config.json"
RUN = "run/relay-agent-vnet-dns"
OUTER_TABLE = ["/usr/sbin/nft", "list", "table", "inet", "relay_agent_outer"]
GUESTS = "Proxmox's configuration of the VMs"
POLL_S = 2
TABLE_EVERY = 10  # rounds between two readings of the outer table: about 20 seconds
CARD = re.compile(r"^net0:\s*(\S+)\s*$", re.M)
MAC = re.compile(r"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")


class Unusable(Exception):
    """The configuration of the role cannot be used."""


def log(text):
    print(f"relay-agent-vnet-dns: {text}", flush=True)


def read_config(root):
    """{interface, node, addresses: {vmid: address}}"""
    path = root / CONFIG
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        first, last = ipaddress.IPv4Address(raw["range"][0]), ipaddress.IPv4Address(raw["range"][1])
        vmids = raw["vmids"]
        interface, node = raw["interface"], raw["node"]
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        raise Unusable(f"{path}: {error}") from error
    if not (isinstance(vmids, list) and vmids and all(type(v) is int for v in vmids) and vmids == sorted(set(vmids))):
        raise Unusable(f"{path}: vmids is not a sorted list of numbers")
    if int(last) - int(first) + 1 < len(vmids):
        raise Unusable(f"{path}: {first} to {last} has fewer addresses than there are VMIDs ({len(vmids)})")
    if not (re.fullmatch(r"[a-z][a-z0-9]{0,7}", str(interface)) and re.fullmatch(r"[a-z0-9][a-z0-9-]*", str(node))):
        raise Unusable(f"{path}: interface or node is not a plain name")
    return {"interface": interface, "node": node,
            "addresses": {vmid: str(first + index) for index, vmid in enumerate(vmids)}}


def card(text, interface):
    """The MAC address of net0 in one VM's configuration, if that card is on the VNet. A snapshot's section of the file
    has a net0 of its own, so only what stands before the first section counts."""
    found = CARD.findall(re.split(r"^\[", text, maxsplit=1, flags=re.M)[0])
    if len(found) != 1:
        return None
    options = dict(part.partition("=")[::2] for part in found[0].split(","))
    macs = [value for value in options.values() if MAC.match(value)]
    return macs[0].lower() if options.get("bridge") == interface and len(macs) == 1 else None


def leases(root, config):
    """(the lines for dnsmasq, what was left out and why), or None when Proxmox's configuration cannot be read."""
    directory = root / "etc/pve/nodes" / config["node"] / "qemu-server"
    try:
        there = {name for name in os.listdir(directory)}
    except OSError:
        return None
    cards, notes = {}, []
    for vmid in config["addresses"]:
        if f"{vmid}.conf" not in there:
            continue
        try:
            text = (directory / f"{vmid}.conf").read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue  # destroyed just now
        except OSError:
            return None
        mac = card(text, config["interface"])
        if mac is None:
            notes.append(f"VM {vmid} has no card net0 on {config['interface']}")
        else:
            cards.setdefault(mac, []).append(vmid)
    lines = []
    for mac, vmids in cards.items():
        if len(vmids) > 1:
            notes.append(f"VMs {', '.join(map(str, vmids))} have the same card {mac}: none of them gets an address")
        else:
            lines.append(f"{mac},{config['addresses'][vmids[0]]}\n")
    return "".join(sorted(lines)), notes


class Server:
    """One dnsmasq, and when it runs."""

    def __init__(self, root, config, dnsmasq=DNSMASQ, conf=CONF, table=OUTER_TABLE):
        self.root, self.config, self.dnsmasq, self.conf, self.table = root, config, dnsmasq, conf, table
        self.child, self.lines, self.notes, self.program, self.why, self.round = None, None, None, None, None, 0

    def waiting_for(self):
        """What is missing for dnsmasq to run, or None."""
        if not (self.root / "sys/class/net" / self.config["interface"] / "bridge").is_dir():
            return f"the bridge {self.config['interface']}"
        if self.child is None or self.round % TABLE_EVERY == 0:
            try:
                done = subprocess.run(self.table, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
            except (OSError, subprocess.TimeoutExpired):
                return "an answer of nft"
            if done.returncode != 0:
                return "the outer table, inet relay_agent_outer"
        return None

    def stop(self):
        if self.child is not None:
            self.child.terminate()
            try:
                self.child.wait(10)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()
            self.child = None

    def start(self):
        run = self.root / RUN
        run.mkdir(parents=True, exist_ok=True)
        (run / "hosts").write_text(self.lines, encoding="utf-8")
        # The address of a VMID may have been another card's a minute ago, and dnsmasq would keep it for that one until the
        # lease ends. Nothing is lost without the file: a VM that renews is told its address again (`dhcp-authoritative`).
        (run / "leases").unlink(missing_ok=True)
        self.program = self.program_now()
        self.child = subprocess.Popen([self.dnsmasq, "--keep-in-foreground", "--log-facility=-", f"--conf-file={self.conf}"])
        log(f"dnsmasq started on {self.config['interface']} for {self.lines.count(chr(10))} VMs")

    def program_now(self):
        try:
            found = os.stat(self.dnsmasq)
        except OSError:
            return self.program  # in the middle of an update
        return found.st_ino, found.st_mtime_ns

    def step(self):
        """One round. False when dnsmasq ended by itself: the unit then starts everything again."""
        if self.child is not None and self.child.poll() is not None:
            log(f"dnsmasq ended with {self.child.returncode}")
            return False
        missing = self.waiting_for()
        self.round += 1
        read = None if missing else leases(self.root, self.config)
        why = missing or (GUESTS if read is None else None)
        if why != self.why:
            self.why = why
            goes_on = ": dnsmasq goes on with the cards read before" if why == GUESTS and self.lines is not None else ""
            log(f"waiting for {why}{goes_on}" if why else "everything is there")
        if missing:
            self.stop()
            return True
        if read is None:
            if self.lines is None:
                return True  # not told yet who gets what
            read = self.lines, self.notes  # nobody loses an address for a moment without Proxmox's configuration
        lines, notes = read
        if notes != self.notes:
            self.notes = notes
            for note in notes:
                log(note)
        if self.child is None or lines != self.lines or self.program_now() != self.program:
            self.lines = lines
            self.stop()
            self.start()
        return True


def main(argv, root=Path("/")):
    parser = argparse.ArgumentParser(description="DHCP and DNS for this host's agent VNet.")
    parser.add_argument("command", choices=("serve", "show"))
    command = parser.parse_args(argv).command
    try:
        config = read_config(root)
    except Unusable as error:
        log(str(error))
        return 2
    if command == "show":
        read = leases(root, config)
        if read is None:
            log("Proxmox's configuration cannot be read")
            return 1
        print(read[0], end="")
        for note in read[1]:
            print(f"# {note}")
        return 0
    server = Server(root, config)
    while server.step():
        time.sleep(POLL_S)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
