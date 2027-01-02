#!/usr/bin/env python3
"""relay_agent_report.py: read the cluster's public report of the Relay agent VM automation, over verified TLS.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-automation.md, "The release signature" and
"Approving a plan". Run by the forge's workflows. It sends no credential and needs none: the server
(kubernetes/apps/relay-agent-release/report-server.yaml) serves public files only.

    python scripts/relay_agent_report.py signature --tag TAG --out FILE [--wait SECONDS]
        the message of the signature tag of release tag TAG; waits until the in-cluster signer has made it
    python scripts/relay_agent_report.py public-key --out FILE
    python scripts/relay_agent_report.py approvals --out FILE
    python scripts/relay_agent_report.py policy-key --out FILE
        the public half of the key that signs the policy of Relay's agents, for `scripts/relay_agent_runtime.py on --policy-key FILE`

NOTHING ABOUT THE SERVER IS TYPED HERE. The port is the `nodePort` of the Service, the name its certificate must
carry is the first name of the Certificate (both in report-server.yaml), the CA is the committed
ansible/roles/openbao_agent/files/ailab-root-ca.crt, and the addresses are those of the cluster's nodes that every
LAN client of the cluster already uses (`openbao_agent_hosts_entries` of ansible/roles/openbao_agent/defaults).
They are tried in turn; the certificate is verified for the NAME whatever address answered.

FAIL CLOSED: no insecure mode; an answer that is not HTTP 200, breaks off, does not say where it ends, is too long or is not
of its form is an error, and FILE is not written. Exit 0 done, 1 the report could not be read or does not hold it.
"""
import argparse
import http.client
import ipaddress
import json
import pathlib
import socket
import ssl
import sys
import time

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_fleet_policy as fleet  # noqa: E402

SERVER = "kubernetes/apps/relay-agent-release/report-server.yaml"
NODES = "ansible/roles/openbao_agent/defaults/main.yml"
CA_FILE = "ansible/roles/openbao_agent/files/ailab-root-ca.crt"
MAX_BYTES = 2 * 1024 * 1024
POLICY_KEY = "/v1/fleet-policy-key.pem"
USER_AGENT = "relay-agent-report/1"


class Problem(Exception):
    """The report cannot be read, or is not what this tool expects."""


class Refused(Problem):
    """The signer refused the tag. No other error is one: the next request may be answered."""


def endpoint(root=ROOT):
    """(addresses, port, the certificate's name, CA file), from the committed files that own them."""
    try:
        docs = [d for d in yaml.safe_load_all((root / SERVER).read_text(encoding="utf-8")) if d]
        (service,) = [d for d in docs if d["kind"] == "Service"]
        (certificate,) = [d for d in docs if d["kind"] == "Certificate"]
        (port,) = service["spec"]["ports"]
        rows = yaml.safe_load((root / NODES).read_text(encoding="utf-8"))["openbao_agent_hosts_entries"]
        addresses = [str(ipaddress.IPv4Address(row.split()[0])) for row in rows]
        return addresses, int(port["nodePort"]), certificate["spec"]["dnsNames"][0], root / CA_FILE
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, yaml.YAMLError) as error:
        raise Problem(f"the report's address cannot be read from {SERVER} and {NODES}: {type(error).__name__}") from None


class _Connection(http.client.HTTPSConnection):
    """Dials ADDRESS and verifies the certificate for the host NAME."""

    def __init__(self, address, name, port, context):
        super().__init__(name, port, timeout=15, context=context)
        self.address = address

    def connect(self):
        plain = socket.create_connection((self.address, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(plain, server_hostname=self.host)
        except BaseException:
            plain.close()
            raise


def fetch(path, where=None):
    """The bytes of one report file. Every node is tried; a wrong certificate on one is not hidden by another."""
    addresses, port, name, ca_file = where or endpoint()
    context, reasons = ssl.create_default_context(cafile=str(ca_file)), []
    for address in addresses:
        connection = _Connection(address, name, port, context)
        try:
            connection.request("GET", path, headers={"User-Agent": USER_AGENT})
            response = connection.getresponse()
            # One byte more than the limit, so that a longer answer is seen and not held. With an amount http.client says nothing
            # about an answer that breaks off: what is left of its length does. One with neither a length nor chunks ends where the
            # connection does, and nobody can know that it is whole.
            body, left = response.read(MAX_BYTES + 1), response.length
            if len(body) <= MAX_BYTES and (left or left is None and not response.chunked):
                raise http.client.IncompleteRead(body, left)
        except ssl.SSLCertVerificationError as error:
            raise Problem(f"the certificate of the report is not valid for {name}: {error.verify_message}") from None
        except (OSError, http.client.HTTPException) as error:
            reasons.append(type(error).__name__)
            continue
        finally:
            connection.close()
        if response.status == 200 and len(body) <= MAX_BYTES:
            return body
        reasons.append(f"HTTP {response.status}" if response.status != 200 else "too long")
    raise Problem(f"{path} could not be read from any node ({', '.join(reasons)})")


def fetch_json(path, where=None):
    """A name that comes twice is no JSON here either."""
    try:
        document = json.loads(fetch(path, where), object_pairs_hook=fleet._once)
    except (ValueError, fleet.Problem):
        raise Problem(f"{path} is not JSON") from None
    if not isinstance(document, dict):
        raise Problem(f"{path} is not a JSON object")
    return document


def signature(tag, wait=0.0, where=None, sleep=time.sleep, clock=time.monotonic):
    """The signature tag's message of TAG. A tag the signer refused is a failure at once, with its reason."""
    deadline = clock() + wait
    while True:
        reason = "the signer has not signed it yet"
        try:
            message = fetch_json("/v1/signatures.json", where).get(tag)
            if isinstance(message, str) and message:
                return message
            refused = fetch_json("/v1/refused.json", where).get(tag)
            if isinstance(refused, str):
                raise Refused(f"the in-cluster signer refused {tag}: {refused}")
        except Refused:
            raise
        except Problem as problem:
            reason = str(problem)
        if clock() >= deadline:
            raise Problem(f"no signature of {tag}: {reason}")
        sleep(30)


def main(argv=None, where=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("signature")
    one.add_argument("--tag", required=True)
    one.add_argument("--wait", type=float, default=0.0)
    for each in (one, sub.add_parser("public-key"), sub.add_parser("policy-key"), sub.add_parser("approvals")):
        each.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "signature":
            body = signature(args.tag, args.wait, where).encode("ascii")
        elif args.command == "public-key":
            body = fetch("/v1/public-key.pem", where)
        elif args.command == "policy-key":
            body = fetch(POLICY_KEY, where)
            if not fleet.PEM.fullmatch(body.decode("ascii", "replace")):
                raise Problem(f"{POLICY_KEY} is not one public Ed25519 key, and nothing was written")
        else:
            body = json.dumps(fetch_json("/v1/approvals.json", where), sort_keys=True).encode("utf-8")
    except (Problem, UnicodeEncodeError) as error:
        print(f"relay_agent_report: {error}", file=sys.stderr)
        return 1
    pathlib.Path(args.out).write_bytes(body)
    print(f"relay_agent_report: wrote {args.command} ({len(body)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
