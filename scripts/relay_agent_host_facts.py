#!/usr/bin/env python3
"""relay_agent_host_facts.py: the public facts of the Proxmox hosts, from the host to a reviewed file.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-automation.md, "Host facts".

THE PATH, and nobody copies anything on it:
    1. the owner bootstrap reads the CA certificate of the hosts' API and the cluster's link networks on the node,
       checks that the API answers with a certificate of that CA, and writes them to OpenBao
       (af/relay-agent-iac/host-facts) with its one-time token (scripts/relay_agent_bootstrap_lib.py);
    2. the in-cluster signer, whose login may read that one document, publishes it in its report
       (scripts/relay_agent_host_signer.py, /v1/host-facts.json);
    3. scripts/relay_agent_plan_review.py fetches the report over verified TLS and opens a pull request that writes
       kubernetes/infra/relay-agent-identity/host-facts.yaml and what is generated from it.
The same file records the host release the VM image is built from: the first tag the signer signed.

This module is the ONE definition of what a fact may look like; each step above checks with `problems`, so that a
value that is not a certificate, a network or a tag never travels further. NOTHING HERE IS A SECRET, and an unknown
key is refused, so that nothing else can ride along.

    python scripts/relay_agent_host_facts.py check      the committed file is of its form (CI, the offline check)

Standard library only, except that `check` and `committed` read YAML: a copy of this file runs in the signer's pod.
"""
import argparse
import ipaddress
import json
import pathlib
import re
import sys

FILE = "kubernetes/infra/relay-agent-identity/host-facts.yaml"
OPENBAO = ("af", "relay-agent-iac/host-facts")
# What a host reports. `image_release_tag` is in the committed file only: the signer's own report decides it.
REPORTED = ("captured_at", "proxmox_ca_certificate", "corosync_link_networks", "migration_networks")
KEYS = (*REPORTED, "image_release_tag")
CERTIFICATE = re.compile(r"-----BEGIN CERTIFICATE-----\n(?:[A-Za-z0-9+/=]{1,64}\n)+-----END CERTIFICATE-----\n")
TIME = re.compile(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
MAX_CERTIFICATE = 16 * 1024

HEADER = """\
# PUBLIC FACTS OF THE HOSTS, AS THE AUTOMATION REPORTED THEM. Written by scripts/relay_agent_plan_review.py in a pull
# request it opens (.gitea/workflows/relay-agent-plan-review.yaml); a person reviews it and types nothing here.
# docs/runbooks/relay-agent-automation.md, "Host facts". Nothing here is a secret.
#
#   captured_at               when the owner bootstrap read the hosts (UTC)
#   proxmox_ca_certificate    /etc/pve/pve-root-ca.pem: the CA of the hosts' API certificates. The bootstrap read it on
#                             the host and checked that the node's API answers with a certificate it signed
#   corosync_link_networks    the networks of the corosync rings: an agent /24 may not overlap one
#   migration_networks        the network live migration uses
#   image_release_tag         the signed host release the VM image is built from. The automation proposes it once the host
#                             with the build seed has applied it, and proposes a later one only when the image has to be
#                             built again: a build that failed, or another relay release pinned on main
#
# An empty value is "not reported yet". While the certificate is empty no runner and no Job can reach the Proxmox API,
# and while the tag is empty the template module refuses its plan.
version: 1
"""


class Problem(Exception):
    """A document that is not a set of host facts."""


def problems(facts, keys=KEYS):
    """What is wrong with the form of FACTS, which must hold exactly KEYS. An empty value is "not reported yet"."""
    if not isinstance(facts, dict) or set(facts) != set(keys):
        return [f"expected exactly the keys {list(keys)}"]
    out = []
    if not isinstance(facts["captured_at"], str) or (facts["captured_at"] and not TIME.fullmatch(facts["captured_at"])):
        out.append("captured_at is not a UTC time")
    pem = facts["proxmox_ca_certificate"]
    if not isinstance(pem, str) or len(pem) > MAX_CERTIFICATE or (pem and not CERTIFICATE.fullmatch(pem)):
        out.append("proxmox_ca_certificate is not one PEM certificate block")
    for key in ("corosync_link_networks", "migration_networks"):
        rows = facts[key]
        try:
            good = isinstance(rows, list) and len(rows) <= 32 and rows == sorted({str(ipaddress.IPv4Network(row))
                                                                                  for row in rows})
        except (ValueError, TypeError):
            good = False
        if not good:
            out.append(f"{key} is not a sorted list of IPv4 networks")
    if "image_release_tag" in keys:
        tag = facts["image_release_tag"]
        if not isinstance(tag, str) or (tag and not TAG.fullmatch(tag)):
            out.append("image_release_tag is not a tag name")
    return out


def reported(document):
    """A complete set of reported facts from DOCUMENT (OpenBao's, or the report's), or Problem."""
    found = problems(document, REPORTED)
    if not found and not all(document[key] for key in REPORTED):
        found = ["a fact is empty: the bootstrap reports all of them or none"]
    if found:
        raise Problem("the host facts are not of their form: " + "; ".join(found))
    return {key: document[key] for key in REPORTED}


def text(facts):
    """The committed file that holds FACTS."""
    found = problems(facts)
    if found:
        raise Problem("; ".join(found))
    lines = []
    for key in KEYS:
        value = facts[key]
        if key == "proxmox_ca_certificate" and value:
            lines += [f"{key}: |", *(f"  {line}" for line in value.splitlines())]
        else:
            lines.append(f"{key}: {json.dumps(value)}")
    return HEADER + "\n".join(lines) + "\n"


def committed(root):
    """The facts of the checkout, each in its form."""
    import yaml

    try:
        doc = yaml.safe_load((pathlib.Path(root) / FILE).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise Problem(f"{FILE}: cannot be read: {type(error).__name__}") from None
    if not isinstance(doc, dict) or doc.pop("version", None) != 1:
        raise Problem(f"{FILE}: expected version 1")
    found = problems(doc)
    if found:
        raise Problem(f"{FILE}: " + "; ".join(found))
    return {key: doc[key] for key in KEYS}


def main(argv=None, root=pathlib.Path(__file__).resolve().parents[1]):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_subparsers(dest="command", required=True).add_parser("check")
    parser.parse_args(argv)
    try:
        facts = committed(root)
        if (pathlib.Path(root) / FILE).read_text(encoding="utf-8") != text(facts):
            raise Problem(f"{FILE} is not as the automation writes it")
    except Problem as problem:
        print(f"relay_agent_host_facts: {problem}", file=sys.stderr)
        return 1
    empty = [key for key in KEYS if not facts[key]]
    print("relay_agent_host_facts: OK" + (f" (not reported yet: {', '.join(empty)})" if empty else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
