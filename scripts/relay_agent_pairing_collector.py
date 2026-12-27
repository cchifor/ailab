#!/usr/bin/env python3
"""relay_agent_pairing_collector.py: publish what a VM site asks to be approved with.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-automation.md, "Pairing a site by a commit". The
CronJob of kubernetes/apps/relay-agent-pairing. The installer of a site writes its entry, without an approver, as
`approval.json` of ONE ConfigMap in the agent's namespace. This copies it into the ConfigMap that the read-only report of
kubernetes/apps/relay-agent-release serves, where the forge's scheduled job finds it.

IT PUBLISHES SIX MEMBERS AND NOTHING ELSE. An entry with another member, or a value of another form, is refused and only
the reason is published: whatever got into that ConfigMap by mistake stays in the cluster.

IT DECIDES NOTHING. The entry becomes a pull request (scripts/relay_agent_pairing.py) that a person merges.

Exit: 0 published (also: the site asks for nothing), 1 the entry was refused, 2 a setting or the API. One JSON object per
line on stdout, of this script's own words; never the token and never a body. Standard library only.
"""
import datetime
import http.client
import json
import os
import re
import ssl
import sys

REQUEST_CONFIGMAP, REQUEST_KEY = "relay-vm-site-approval-request", "approval.json"  # the relay repository's names
RESULT_KEY = "pairing.json"
SETTINGS = ("REQUEST_NAMESPACE", "RESULT_NAMESPACE", "RESULT_CONFIGMAP", "KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT")
IDENTITY = "/var/run/secrets/kubernetes.io/serviceaccount"
MAX_ENTRY = 4096
LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
# The members of an entry (packages/contracts/vm-site-approvals.ts of the relay repository, VmSiteApprovalRequest). The
# hub's own reader, which the review runs, has the last word on them.
ENTRY = {
    "name": LABEL,
    "publicKey": re.compile(r"[A-Za-z0-9_-]{43}"),
    "clusterUid": re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"),
    "substrate": LABEL,
    "slots": range(1, 17),
    "sizeProfile": LABEL,
}


class Refusal(Exception):
    """A setting, an answer or an entry this script does not act on. The text is this script's own."""


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, sort_keys=True), flush=True)


def _once(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise Refusal("a member is there twice")
    return found


def entry(value):
    """VALUE, once it is exactly an entry without an approver. Also the review's reader of the report."""
    if not isinstance(value, dict) or set(value) != set(ENTRY):
        raise Refusal("it does not have exactly the members " + ", ".join(ENTRY))
    for member, form in ENTRY.items():
        given = value[member]
        fits = (type(given) is int and given in form if isinstance(form, range)
                else isinstance(given, str) and form.fullmatch(given) is not None)
        if not fits:
            raise Refusal(f"{member} is not of its form")
    return {member: value[member] for member in ENTRY}


def request_of(text):
    """The entry in the installer's own text."""
    if not isinstance(text, str) or len(text) > MAX_ENTRY:
        raise Refusal(f"{REQUEST_KEY} is missing or too long")
    try:
        return entry(json.loads(text, object_pairs_hook=_once))
    except ValueError:
        raise Refusal(f"{REQUEST_KEY} is not JSON") from None


class Api:
    """The Kubernetes API, as this pod's ServiceAccount: verified TLS, two calls."""

    def __init__(self, host, port, identity=IDENTITY):
        self.host, self.port, self.identity = host, int(port), identity

    def __call__(self, method, path, body=None):
        with open(os.path.join(self.identity, "token"), encoding="utf-8") as handle:
            headers = {"Authorization": "Bearer " + handle.read().strip(), "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/merge-patch+json"
        connection = http.client.HTTPSConnection(self.host, self.port, timeout=20, context=ssl.create_default_context(
            cafile=os.path.join(self.identity, "ca.crt")))
        try:
            connection.request(method, path, body=None if body is None else json.dumps(body).encode("utf-8"), headers=headers)
            response = connection.getresponse()
            return response.status, response.read(1024 * 1024)
        finally:
            connection.close()


def collect(environ, api=None, now=None):
    config = {name: environ.get(name, "") for name in SETTINGS}
    wrong = sorted(name for name in SETTINGS[:3] if not LABEL.fullmatch(config[name]))
    if wrong or not config["KUBERNETES_SERVICE_HOST"] or not config["KUBERNETES_SERVICE_PORT"].isdigit():
        raise Refusal("not decided: " + ", ".join(wrong or SETTINGS[3:]))
    api = api or Api(config["KUBERNETES_SERVICE_HOST"], config["KUBERNETES_SERVICE_PORT"])
    status, body = api("GET", f"/api/v1/namespaces/{config['REQUEST_NAMESPACE']}/configmaps/{REQUEST_CONFIGMAP}")
    if status not in (200, 404):
        raise Refusal(f"the API answered HTTP {status} for the request")
    request = refused = None
    if status == 200:
        try:
            request = request_of((json.loads(body).get("data") or {}).get(REQUEST_KEY))
        except Refusal as error:
            refused = str(error)
        except (ValueError, AttributeError):
            raise Refusal("the API's answer is no ConfigMap") from None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    document = {"version": 1, "updated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "request": request, "refused": refused}
    status, _ = api("PATCH", f"/api/v1/namespaces/{config['RESULT_NAMESPACE']}/configmaps/{config['RESULT_CONFIGMAP']}",
                    {"data": {RESULT_KEY: json.dumps(document, sort_keys=True)}})
    if status != 200:
        raise Refusal(f"the API answered HTTP {status} for the result")
    emit("published", request=request is not None, refused=refused)
    return 1 if refused else 0


def main(environ=None, api=None):
    try:
        return collect(os.environ if environ is None else environ, api)
    except Refusal as error:
        emit("refused", reason=str(error))
    except (OSError, http.client.HTTPException) as error:
        emit("refused", reason=f"unexpected {type(error).__name__}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
