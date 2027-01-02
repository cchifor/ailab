#!/usr/bin/env python3
"""relay_agent_policy_signer.py: the in-cluster signer of the policy of Relay's agents.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-runtime.md, "Who signs the policy". One command, the CronJob of
kubernetes/apps/relay-agent-release/policy-signer-cronjob.yaml:

    python3 relay_agent_policy_signer.py

WHAT IS SIGNED is one file of one commit: kubernetes/components/relay-fleet-policy/policy-request.json of the commit of main whose
signature source-controller has checked (scripts/relay_agent_host_signer.py, "THE VERIFIED MAIN"). THE BYTES COME FROM NOWHERE ELSE: no
argument, no setting and no ConfigMap holds one, and there is no word that would. The mirror gives the file by the commit's id, and the
id is made of the content, so it can give no other. While that source is not ready nothing is read, and nobody logs in.

WHAT IT REFUSES, before it logs in to OpenBao, each with its reason in the report:
  * a file that is not, byte for byte, what this repository's own tool writes, or a policy that is not of the narrow form of
    scripts/relay_agent_fleet_policy.py, or that is for another site than the approved one;
  * dates that are over, or of which less than half is left;
  * an epoch below the highest one that was taken, and another policy under an epoch that was. RELAY DOES NOT GUARD AGAINST GOING BACK.
    Going back is a newer request with the older content;
and after the login:
  * a key with another setting than the provision Job gives it, or whose public half is not the committed one. The signature is asked of the
    version that was compared, and of no other;
  * its own signature, when the committed half does not verify it.

ITS MEMORY is the ConfigMap that it publishes: the highest epoch with the digest of its bytes, and when it is there the signature, the
version of the key and the commit. It is in the cluster's etcd, on no volume of one node. The signed policy in Git is the second memory:
when the committed half verifies it and the ConfigMap has no epoch or a lower one, the ConfigMap takes its epoch and digest. Before the
first policy it publishes epoch 0: whoever makes the next policy counts on from the last epoch, and a report that is missing does not say
that there was none. With an empty ConfigMap and a signed policy that does not verify it says nothing of an epoch, and the run fails.

AN EPOCH IS TAKEN BEFORE THE SIGNATURE IS ASKED FOR: the ConfigMap has the epoch and the digest then, and no signature. So no signature can
exist whose epoch nobody remembers, and an epoch stands for one policy, unless the ConfigMap is lost and the merge of the request is taken
back before the signed policy is merged.

THE PUBLIC HALF IT PUBLISHES IS THE ONE OF THE KEY THAT IS THERE. A key can be lost with OpenBao's storage, and the provision Job makes
another one. So the half is read again when it was read more than an hour ago, and in every run until one is committed: the merge that
commits it takes it from this report. Only a merged policy that is refused ends the run before that.

A RUN THAT ENDS IN THE MIDDLE leaves the epoch that it took, or nothing. The next one finds it, makes the same signature, byte for byte
(Ed25519 has no random part), and publishes it, or refuses another policy of that epoch. Each write is one request to the API server that
names the version that was read, so of two runs one is refused.

IT NEVER WRITES INTO THE HUB. scripts/relay_agent_policy_request.py proposes the signed file as a pull request.

One JSON object per line on stdout: the commit, the epoch, the digest, the version of the key, the outcome. Never a token, never a response
body. Exit 0 done or nothing to do, 1 refused with a reason in the report, 2 not able to say. Standard library only, plus `git` and
`kubectl`.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import relay_agent_fleet_policy as policy  # noqa: E402
import relay_agent_host_signer as host  # noqa: E402

SETTINGS = ("RELEASE_MIRROR_URL", "OPENBAO_ADDR", "OPENBAO_CA", "OPENBAO_ROLE", "OPENBAO_TOKEN_FILE", "RESULT_NAMESPACE", "RESULT_CONFIGMAP",
            "SOURCE_NAMESPACE", "SOURCE_NAME", "WORK_DIR")
#: What is published. With the time at which OpenBao said the half these are the only names in the ConfigMap.
SIGNATURE, HALF, REFUSED, READ_AT = "signature.json", "public-key.pem", "refused.json", "read-at"
#: The first of the three while no epoch was taken.
NOTHING = {"version": 1, "epoch": 0}
FILES = (policy.REQUEST, policy.SIGNED, policy.PUBLIC, policy.APPROVALS)
MAX_BYTES = 256 * 1024
#: The settings of the key, as the provision Job makes it. OpenBao says each of them of every key. An imported one was made elsewhere, so
#: somebody else can have it. One that renews itself has another public half one day than the committed one; 0 seconds is never.
KEY = {"type": "ed25519", "exportable": False, "allow_plaintext_backup": False, "deletion_allowed": False, "imported_key": False,
       "auto_rotate_period": 0}

Refusal = host.Refusal


class Refused(Exception):
    """The merged request is not signed, and the report says why."""


def settings(environ):
    found = {name: environ.get(name, "") for name in SETTINGS}
    empty = sorted(name for name, value in found.items() if not value)
    if empty:
        raise Refusal("not decided: " + ", ".join(empty))
    if not found["OPENBAO_ADDR"].startswith("https://"):
        raise Refusal("OPENBAO_ADDR is not https")
    return found


class Tree(host.Mirror):
    """The files of one commit of the public mirror. The commit is asked for by its id, and git compares every object with its id."""

    def fetch(self, commit):
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        self.git("init", "--quiet", "--bare", ".")
        self.git("remote", "add", "origin", self.url)
        self.git("fetch", "--quiet", "--no-tags", "--depth=1", "--filter=blob:none", "origin", commit)
        self.git("rev-parse", "--verify", "--quiet", commit + "^{commit}")

    def file(self, commit, path):
        name = f"{commit}:{path}"
        size = self.git("cat-file", "-s", name)[1].strip()
        if not size.isdigit() or int(size) > MAX_BYTES:
            raise Refusal(f"{path} is longer than this signer reads")
        try:  # as bytes: `git` above gives a text, and no carriage return is left in it
            done = subprocess.run(["git", "-C", self.directory, "cat-file", "blob", name], capture_output=True, timeout=600, env=self.environ,
                                  check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise Refusal("git cat-file did not finish") from None
        if done.returncode:
            raise Refusal(f"git cat-file failed with exit {done.returncode}")
        try:
            text = done.stdout.decode("utf-8")
        except UnicodeDecodeError:
            raise Refused(f"{path} is not UTF-8") from None
        if "\r" in text:
            raise Refused(f"{path} has a carriage return")
        return text


class Bao(host.Bao):
    """One login, two paths: read the key's public half, and sign with it."""

    def half(self):
        """(the newest version, its public half as PEM). Refuses a key with another setting, by the name of the setting."""
        data = self.call("GET", f"transit/keys/{policy.KEY}").get("data") or {}
        other = [name for name, want in KEY.items() if data.get(name) != want]
        if other:
            raise Refused(f"the key {policy.KEY} has another {', '.join(other)} than the provision Job gives it")
        version = data.get("latest_version")
        if type(version) is not int:
            raise Refusal(f"OpenBao does not say the version of the key {policy.KEY}")
        return version, policy.public_pem(((data.get("keys") or {}).get(str(version)) or {}).get("public_key"))

    def signature(self, message, version):
        """By that VERSION of the key. Without one OpenBao takes the newest, which can be another one than `half` has read."""
        answer = self.call("POST", f"transit/sign/{policy.KEY}", {"input": base64.b64encode(message).decode("ascii"), "key_version": version})
        return policy.signature_of((answer.get("data") or {}).get("signature"))


def taken(epoch, digest, **signed):
    """The memory of an epoch, for the ConfigMap: without SIGNED while it has no signature."""
    return json.dumps({"version": 1, "epoch": epoch, "digest": digest, **signed}, sort_keys=True)


def remembered(data):
    """What this signer published of the highest epoch, or None. Another content than its own ends the run: it is the memory."""
    raw = data.get(SIGNATURE)
    if raw is None:
        return None
    try:
        found = policy.document(raw, SIGNATURE)
        numbers = {type(found["version"]), type(found["epoch"])} == {int}  # for Python `true` is 1, and `false` is 0
        if numbers and found == NOTHING:
            return None
        more = set(found) - {"version", "epoch", "digest"}
        fine = numbers and more in (set(), {"signature", "key_version", "commit"}) and found["version"] == 1 \
            and re.fullmatch(policy.DIGEST, found["digest"]) and (not more or policy.SIGNATURE.fullmatch(found["signature"]))
    except (policy.Problem, TypeError, KeyError):
        fine = False
    if not fine:
        raise Refusal(f"{SIGNATURE} of the result ConfigMap is not what this signer writes, and it is its memory of the highest epoch")
    return found


def merged(text, public):
    """(epoch, digest, signature) of the signed policy in Git, or None for its placeholder. A signature that PUBLIC does not verify is None."""
    found = policy.ours(text, policy.SIGNED)
    if found is None:
        return None
    body, given = found.get("policy"), found.get("signature")
    if set(found) != {"policy", "signature"} or not isinstance(body, dict) or type(body.get("epoch")) is not int:
        raise Refused(f"{policy.SIGNED} is not a signed policy")
    good = public is not None and isinstance(given, str) and policy.verifies(public, policy.message(body), given)
    return body["epoch"], policy.digest(body), given if good else None


def wanted(request, files, known, public, now):
    """Whether REQUEST is to be signed now. KNOWN are the (epoch, digest, signature) of the two memories."""
    if public is None:
        raise Refused(f"{policy.PUBLIC} holds no key yet: its merge comes before the first request")
    left = policy.problems_of_the_form(request)
    if left:
        raise Refused(f"{policy.REQUEST}: " + "; ".join(left))
    epoch, digest = request["epoch"], policy.digest(request)
    for at, other, _ in known:
        if at == epoch and other != digest:
            raise Refused(f"epoch {epoch} was taken by another policy: a change is a request with a higher epoch")
        if at > epoch:
            raise Refused(f"epoch {epoch} is below {at}, the highest that was taken. Going back is a newer request with the older content")
    if any(at == epoch and signature and policy.verifies(public, policy.message(request), signature) for at, _, signature in known):
        return False
    rows = (policy.document(files[policy.APPROVALS], policy.APPROVALS) or {}).get("approvals")
    try:
        sites = [policy.installation_of(row["publicKey"]) for row in rows]
    except (TypeError, KeyError, UnicodeEncodeError):
        raise Refused(f"{policy.APPROVALS} is not of its form") from None
    if sites != [request["installations"][0]["installationId"]]:
        raise Refused(f"{policy.REQUEST} is not for the one site that {policy.APPROVALS} approves")
    left = policy.problems_of_the_dates(request, now)
    if left:
        raise Refused(f"{policy.REQUEST}: " + "; ".join(left))
    return True


def read_result(config):
    """(the ConfigMap, its data), whatever `remembered` says of it."""
    try:
        document = json.loads(host.kubectl(["--namespace", config["RESULT_NAMESPACE"], "get", "configmap", config["RESULT_CONFIGMAP"], "-o", "json"]))
        version = document["metadata"]["resourceVersion"]
    except (ValueError, KeyError, TypeError):
        raise Refusal("the result ConfigMap cannot be read") from None
    if not version:
        raise Refusal("the result ConfigMap has no version")
    return document, document.get("data") or {}


def sign(environ, tree=None, bao=None, now=None):
    config = settings(environ)
    commit = host.verified_main(config["SOURCE_NAMESPACE"], config["SOURCE_NAME"])  # before anything is read, and before the login
    tree = tree or Tree(config["WORK_DIR"], config["RELEASE_MIRROR_URL"])
    tree.fetch(commit)
    result, data = read_result(config)
    last, epoch, new, reason = remembered(data), None, dict(data), None
    new.pop(REFUSED, None)
    now = now or policy.now()
    old = host.stale(data.get(READ_AT, ""), now)
    try:
        files = {path: tree.file(commit, path) for path in FILES}
        public = policy.key_of(files[policy.PUBLIC])
        signed = merged(files[policy.SIGNED], public)
        if signed and signed[2] and signed[0] > (last["epoch"] if last else 0):  # the ConfigMap was lost, or is an older one
            new[SIGNATURE] = taken(*signed[:2])
        elif SIGNATURE not in data and signed:
            raise Refused(f"which epoch was taken last is not known: none is remembered, and {policy.PUBLIC} does not verify {policy.SIGNED}")
        new.setdefault(SIGNATURE, json.dumps(NOTHING, sort_keys=True))
        request = policy.ours(files[policy.REQUEST], policy.REQUEST)
        known = [row for row in ((last["epoch"], last["digest"], last.get("signature")) if last else None, signed) if row]
        epoch = request and request.get("epoch")
        due = request is not None and wanted(request, files, known, public, now)
        if due or public is None or HALF not in data or old:
            bao = bao or Bao(config["OPENBAO_ADDR"], config["OPENBAO_CA"])
            with open(config["OPENBAO_TOKEN_FILE"], encoding="utf-8") as handle:
                bao.login(config["OPENBAO_ROLE"], handle.read().strip())
            version, new[HALF] = bao.half()
            if old or new[HALF] != data.get(HALF):  # not in every run that read it: it is a write to etcd
                new[READ_AT] = now.strftime(host.TIME_FORMAT)
        if public is not None and new[HALF] != public:  # in every run, also in one that did not read it again
            raise Refused(f"the key {policy.KEY} has another public half than {policy.PUBLIC}")
        if due:
            message, digest = policy.message(request), policy.digest(request)
            new[SIGNATURE] = taken(epoch, digest)
            if data.get(SIGNATURE) != new[SIGNATURE]:  # a run that was cut off may have taken it already
                host.write_result(config["RESULT_NAMESPACE"], result, new)
                result, data = read_result(config)  # the next write names the version of this one
                if data != new:
                    raise Refusal("another run wrote the result meanwhile")
            by, signature = bao.signature(message, version)
            if by != version or not policy.verifies(public, message, signature):
                raise Refused(f"the signature does not verify with {policy.PUBLIC}")
            new[SIGNATURE] = taken(epoch, digest, signature=signature, key_version=version, commit=commit)
            host.emit("signed", commit=commit, epoch=epoch, digest=digest, key_version=version)
    except (Refused, policy.Problem) as error:
        reason = str(error)
    if reason:
        new[REFUSED] = json.dumps({"commit": commit, "epoch": epoch if type(epoch) is int else None, "reason": reason}, sort_keys=True)
        host.emit("failed", commit=commit, epoch=epoch if type(epoch) is int else None, reason=reason)

    def but_its_commit(found):
        """That one moves with every merge: a refusal of the same epoch for the same reason is written once."""
        said = json.loads(found.get(REFUSED) or "{}")
        return {**found, REFUSED: (said.get("epoch"), said.get("reason"))}

    if but_its_commit(new) != but_its_commit(data):
        host.write_result(config["RESULT_NAMESPACE"], result, new)
        host.emit("published", names=sorted(new))
    if not reason:
        host.emit("done", commit=commit, epoch=epoch)
    return 1 if reason else 0


def main(argv=None, environ=None):
    if sys.argv[1:] if argv is None else argv:
        host.emit("refused", code="usage")  # nothing can be handed to it
        return 2
    try:
        return sign(os.environ if environ is None else environ)
    except Refusal as error:
        host.emit("refused", reason=str(error))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        host.emit("refused", reason=f"unexpected {type(error).__name__}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
