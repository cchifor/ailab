"""The places that the bootstrap from another machine connects to, and the line that each connection leaves in the record of the run.

Relay VM-per-agent provider, relay issue 1051. Used by scripts/relay_agent_host_run.py and by cluster_token.py and forge_token.py in this
directory. They get an address from `Places.connection` and from nowhere else. It refuses every place that the program was not started for, and it writes each
connection down before it is made, a refused one too. What makes the connection is then told to use this one address, and no proxy, no
redirect and no settings of anybody else: how, stands where git, ssh and kubectl are started.

Names are looked up by the resolver of the container, which is Docker's. That is no connection of these programs, and no line of the record.
"""
import datetime
import socket

# There are four places. The fourth is port SSH of the one host that `--host` names.
GITHUB = ("github.com", 443)  # main, from the public mirror, without a login
CLUSTER = ("192.168.2.40", 6443)  # the API of the cluster: `cluster_vip` of kubernetes/infra/variables.tf
FORGE = ("git.chifor.me", 443)  # that the forge token of forge_token.py is refused after its end
SSH = 22


class Refused(Exception):
    """It ended before it connected, or because it may not connect."""


def look_up(name, port):
    """-> the first IPv4 address. An address is its own."""
    return socket.getaddrinfo(name, port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]


def line(entry):
    """What the record of the run has of one connection."""
    return (f"connection {entry['time']} {entry['step']}: {entry['name']} {entry['address'] or '-'}:{entry['port']}"
            + (f" REFUSED: {entry['refused']}" if entry["refused"] else ""))


class Places:
    """KNOWN: (name, port) of each place that this start of a program may connect to. SAY gets the entry of each connection."""

    def __init__(self, known, say):
        self.known, self.say = tuple(known), say

    def connection(self, step, name, port):
        """-> the address to connect to. An entry stands for one connection, or for one that was refused."""
        entry = {"time": f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ}", "step": step, "name": name, "address": "",
                 "port": port, "refused": ""}
        if (name, port) not in self.known:
            entry["refused"] = "it is none of " + ", ".join(f"{known}:{number}" for known, number in self.known)
        else:
            try:
                entry["address"] = look_up(name, port)
            except OSError as error:
                entry["refused"] = f"the name has no address: {error}"
        self.say(entry)
        if entry["refused"]:
            raise Refused(f"{name}:{port} is not connected to: {entry['refused']}")
        return entry["address"]
