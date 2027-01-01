#!/usr/bin/env python3
"""relay_agent_fleet_policy.py: the policy of Relay's agents: its form, its bytes, its dates, and the two forms of its key.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-runtime.md, "Who signs the policy". A module without a command.
Three read it, so that they cannot differ: the tool that composes a request (scripts/relay_agent_policy_request.py), the check of
the committed files (scripts/relay_agent_runtime.py), and the signer in the cluster (scripts/relay_agent_policy_signer.py), which
gets a byte-identical copy. Standard library only, and neither a program nor a network: the signer's image has no `openssl`.

THE FORM IS NARROWER THAN RELAY'S (packages/infrastructure-protocol/fleet-policy.ts there): one site, one fleet, one agent, no
budget, and EVERY limit written out. Relay fills two of them in when they are absent, `maxUses` with four starts for the whole life
of the policy, and nobody would see it in the file.

A REFUSAL NAMES A FORM BY ITS LENGTH AND ITS FIRST CHARACTERS, and never prints a key or a signature whole.
"""
from __future__ import annotations

import base64
import binascii
import datetime
import hashlib
import json
import re
import uuid

COMPONENT = "kubernetes/components/relay-fleet-policy"
REQUEST = f"{COMPONENT}/policy-request.json"  # as the owner merges it
SIGNED = f"{COMPONENT}/policy.json"  # the same with its signature
PUBLIC = f"{COMPONENT}/policy-public-key.pub"
APPROVALS = "kubernetes/components/relay-vm-site-approvals/approvals.json"
KEY = "relay-fleet-policy"  # in OpenBao (kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml)
SCHEMA = "relay.standard-fleets/v1"
PLACEHOLDER = "OPERATOR-FILLS"
NO_KEY = "OWNER-FILLS"  # how the file of the public half begins while there is none
NO_LIMIT = 1_000_000_000  # Relay's number for "no token limit": the one that `vm seed` prints for a site with a local model only
#: How an agent in a VM runs, in Relay's words. The name is from packages/contracts/fleet-inference.ts there, which has one for a VM. `vm seed`
#: does not print it, and Relay takes a policy with the name of another kind of agent too: then the site is connected and offers nothing to
#: start. So look it up there at each release of the hub: no check here sees that it was renamed.
PROFILE = "devvm-standard-v1"
MAX_EPOCH = 10**15
MAX_DAYS, MAX_RUN_ON_DAYS = 31, 7  # from the first to the last start, and from there to the end of the last agent

#: An Ed25519 key, the one kind that Relay takes for a policy: the first 12 of its 44 bytes say so.
PREFIX = bytes.fromhex("302a300506032b6570032100")
PEM = re.compile(r"-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA[A-Za-z0-9+/]{43}=\n-----END PUBLIC KEY-----\n")
SIGNATURE = re.compile(r"[0-9a-f]{128}")
DIGEST = r"[0-9a-f]{64}"


class Problem(Exception):
    """A policy, a key or a signature that is not of its form. The text is this module's own."""


# ---- the bytes -------------------------------------------------------------------------------------------------------

def canonical(value):
    """The bytes a digest of Relay is taken over: members in name order, no spaces."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def message(policy):
    """What is signed: the schema, a zero byte, the policy."""
    return (SCHEMA + "\0" + canonical(policy)).encode("utf-8")


def digest(policy):
    return hashlib.sha256(message(policy)).hexdigest()


def installation_of(public_key):
    """The id of a site's installation, which Relay makes of the site's public key (`clusterInstallationId`). Relay's own answer for one key
    is in scripts/relay-agent-chart-contract.json, and scripts/relay_agent_chart_contract.py compares it with this."""
    half = bytearray(hashlib.sha256(f"relay.cluster/v1/installation-id\0{public_key}".encode("ascii")).digest()[:16])
    half[6], half[8] = half[6] & 0x0F | 0x40, half[8] & 0x3F | 0x80
    return str(uuid.UUID(bytes=bytes(half)))


def _once(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise Problem("a member is there twice")
    return found


def document(text, name):
    """The JSON object of one committed file, or None for its placeholder. A member twice is no JSON here: two readers could read two
    different policies."""
    try:
        found = json.loads(text, object_pairs_hook=_once)
    except Problem as error:
        raise Problem(f"{name}: {error}") from None
    except (ValueError, RecursionError):
        raise Problem(f"{name} is not JSON") from None
    if not isinstance(found, dict):
        raise Problem(f"{name} is not a JSON object")
    return None if set(found) == {PLACEHOLDER} else found


def pretty(value):
    """How a policy stands in Git: the members in name order, two spaces, a newline at the end."""
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def ours(text, name):
    """`document` of a file that has to be, byte for byte, what `pretty` makes of it. Other white space, another order and a member twice are
    refused: nobody writes these files by hand. The check of a pull request and the signer read with this. The placeholder may look as it does."""
    found = document(text, name)
    try:
        if found is None or text == pretty(found):
            return found
    except RecursionError:
        pass
    raise Problem(f"{name} is not written as scripts/relay_agent_policy_request.py writes it")


# ---- the form --------------------------------------------------------------------------------------------------------

def _is(kind):
    return lambda value: type(value) is kind


def _in(low, high):
    return lambda value: type(value) is int and low <= value <= high


def _like(pattern):
    return lambda value: isinstance(value, str) and re.fullmatch(pattern, value) is not None


_UUID = _like(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")

#: The owner's limits: the member of the policy -> (whether a value is one, what is asked for). kubernetes/infra/relay-agent-identity/
#: site.yaml, section `agent_policy`, says them (scripts/relay_agent_policy_request.py).
LIMITS = {
    "maxLifetimeSeconds": (_in(300, 604800), "300 to 604800 seconds"),
    "turnMinutes": (_in(1, 720), "1 to 720 minutes"),
    "maxUses": (_in(1, 1_000_000), "a number of starts for the whole life of the policy; absent it would be four"),
    "maxReplacements": (_in(0, 255), "0 to 255"),
    "allowNewBus": (_is(bool), "true or false"),
    "maxBuses": (_in(0, 256), "0 to 256, and it counts every bus that this site ever made"),
}
#: `vm seed` of the hub says these of the site.
PINS = {
    "templateId": (_UUID, "an id"),
    "templateDigest": (_like(DIGEST), "a digest"),
    "inferenceDigest": (_like(DIGEST), "a digest"),
    "runtimeImage": (_like(r"[a-z0-9./:_-]{1,440}@sha256:" + DIGEST), "an image by its digest"),
    "tokenLimit": (_in(NO_LIMIT, NO_LIMIT), f"{NO_LIMIT}, which stands for no token limit: this site has no budget"),
}
_TIME = (_in(1_700_000_000_000, 10**13), "a time in milliseconds")
POLICY = {
    "schema": (lambda value: value == SCHEMA, SCHEMA),
    "epoch": (_in(1, MAX_EPOCH - 1), "a number above 0"),
    "validFrom": _TIME, "expiresAt": _TIME, "runExpiresAt": _TIME,
    "installations": (lambda value: isinstance(value, list) and len(value) == 1, "one site"),
}
PLACEMENT = {
    "tenantId": (_UUID, "an id"), "installationId": (_UUID, "an id"), "ownerId": (_UUID, "an id"),
    "maxFleets": (_in(1, 1), "1: one fleet"), "maxAgents": (_in(1, 1), "1: one VM agent may vouch for its own VM, not for more"),
    "busIds": (lambda value: value == [], "an empty list"),
    "templates": (lambda value: isinstance(value, list) and len(value) == 1, "one template"),
    **LIMITS,
}
TEMPLATE = {**PINS, "profile": (lambda value: value == PROFILE, PROFILE)}


def _members(value, wanted, where):
    if not isinstance(value, dict):
        return [f"{where} is not an object"]
    found = [f"{where} has no {name}" for name in wanted if name not in value]
    found += [f"{where} has {name}, which no policy of this estate has" for name in sorted(set(value) - set(wanted))]
    return found + [f"{where}: {name} must be {words}" for name, (fine, words) in wanted.items() if name in value and not fine(value[name])]


def problems_of_the_form(policy):
    """Every member that is missing, that is one too many, or that has another value than such a policy may have."""
    found = _members(policy, POLICY, "the policy")
    if found:
        return found
    if not policy["validFrom"] < policy["expiresAt"] <= policy["runExpiresAt"]:
        found.append("the policy: validFrom comes before expiresAt, and expiresAt not after runExpiresAt")
    found += _members(policy["installations"][0], PLACEMENT, "its site")
    return found or _members(policy["installations"][0]["templates"][0], TEMPLATE, "its template")


def milliseconds(at):
    return int(at.timestamp() * 1000)


def ended(policy, now):
    """Whether nothing may start by this policy any more at NOW, a datetime."""
    return milliseconds(now) >= policy["expiresAt"]


def problems_of_the_dates(policy, now):
    """What is wrong with the dates AT THIS MOMENT, a datetime. So only a pull request that brings a request and the signer ask it, and no
    check of main does: main would turn red by itself one day."""
    day = 86_400_000
    begins, ends, at = policy["validFrom"], policy["expiresAt"], milliseconds(now)
    if ends - begins > MAX_DAYS * day or policy["runExpiresAt"] - ends > MAX_RUN_ON_DAYS * day:
        return [f"the policy runs for longer than {MAX_DAYS} days, or its agents for more than {MAX_RUN_ON_DAYS} days after it"]
    if begins > at + day:
        return ["the policy begins later than in a day"]
    if ended(policy, now):
        return ["the policy has ended"]
    if (ends - at) * 2 < ends - begins:
        return ["less than half of the policy's time is left: it needs a newer request"]
    return []


# ---- the key and the signature ---------------------------------------------------------------------------------------

def shown(value):
    """How a refusal names something that is not of its form."""
    if not isinstance(value, str):
        return f"no text ({type(value).__name__})"
    return f"{len(value)} characters that begin with {value[:10]!r}"


def _bytes(text, size, what):
    try:
        raw = base64.b64decode(text.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error):
        raise Problem(f"{what} is not base64: {shown(text)}") from None
    if len(raw) != size:
        raise Problem(f"{what} is {len(raw)} bytes and not {size}: {shown(text)}")
    return raw


def public_pem(answer):
    """The public half as OpenBao says it of an ed25519 key, 32 bytes in base64, in the form that this repository and Relay have."""
    if not isinstance(answer, str):
        raise Problem(f"the public half of the key is {shown(answer)}")
    body = base64.b64encode(PREFIX + _bytes(answer, 32, "the public half of the key")).decode("ascii")
    return f"-----BEGIN PUBLIC KEY-----\n{body}\n-----END PUBLIC KEY-----\n"


def key_of(text, name=PUBLIC):
    """The committed public half as a PEM text, or None while the file says that there is none."""
    if "PRIVATE" in text:
        raise Problem(f"{name} is not a public key")
    if text.startswith(NO_KEY):
        return None
    if not PEM.fullmatch(text):
        raise Problem(f"{name} is not one PEM public key")
    return text


def signature_of(answer):
    """OpenBao's signature, `vault:v<version of the key>:` and 64 bytes in base64 -> (version, the 128 hex digits that Relay reads)."""
    match = re.fullmatch(r"vault:v([1-9][0-9]{0,8}):([^:]+)", answer) if isinstance(answer, str) else None
    if match is None:
        raise Problem(f"the signature is not `vault:v<version>:` and base64: {shown(answer)}")
    try:
        return int(match[1]), _bytes(match[2], 64, "the signature").hex()
    except Problem:
        size = len(match[2])
        raise Problem(f"the signature behind vault:v{match[1]}: is not 64 bytes in base64: {size} characters that begin with "
                      f"{match[2][:10]!r}") from None


# ---- Ed25519, RFC 8032: only the check -------------------------------------------------------------------------------
# The signer looks at its own signature before it publishes it, and its image has no program for that. The checks of the forge do the
# same with `openssl` (scripts/relay_agent_runtime.py): two programs that share no line. A test holds this one against the vectors of the
# RFC, and against openssl.

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, -1, _P) % _P
_ROOT = pow(2, (_P - 1) // 4, _P)


def _x_of(y, sign):
    if y >= _P:
        return None
    square = (y * y - 1) * pow(_D * y * y + 1, -1, _P) % _P
    x = pow(square, (_P + 3) // 8, _P)
    if (x * x - square) % _P:
        x = x * _ROOT % _P
    if (x * x - square) % _P or not x and sign:
        return None
    return _P - x if x & 1 != sign else x


def _point(raw):
    number = int.from_bytes(raw, "little")
    y, sign = number & (1 << 255) - 1, number >> 255
    x = _x_of(y, sign)
    return None if x is None else (x, y, 1, x * y % _P)


def _add(one, other):
    a = (one[1] - one[0]) * (other[1] - other[0]) % _P
    b = (one[1] + one[0]) * (other[1] + other[0]) % _P
    c, d = 2 * one[3] * other[3] * _D % _P, 2 * one[2] * other[2] % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _times(number, point):
    found = (0, 1, 1, 0)
    while number:
        if number & 1:
            found = _add(found, point)
        point, number = _add(point, point), number >> 1
    return found


_BASE_Y = 4 * pow(5, -1, _P) % _P
_BASE = (_x_of(_BASE_Y, 0), _BASE_Y, 1, _x_of(_BASE_Y, 0) * _BASE_Y % _P)


def verifies(pem, signed, signature):
    """Whether SIGNATURE, 128 hex digits, is the one of the key PEM over the bytes SIGNED."""
    if not PEM.fullmatch(pem) or not SIGNATURE.fullmatch(signature):
        return False
    key, whole = base64.b64decode(pem.split("\n")[1])[len(PREFIX):], bytes.fromhex(signature)
    holder, first, scalar = _point(key), _point(whole[:32]), int.from_bytes(whole[32:], "little")
    if holder is None or first is None or scalar >= _L:
        return False
    challenge = int.from_bytes(hashlib.sha512(whole[:32] + key + signed).digest(), "little") % _L
    one, other = _times(scalar, _BASE), _add(first, _times(challenge, holder))
    return (one[0] * other[2] - other[0] * one[2]) % _P == 0 and (one[1] * other[2] - other[1] * one[2]) % _P == 0


def now():
    return datetime.datetime.now(datetime.timezone.utc)
