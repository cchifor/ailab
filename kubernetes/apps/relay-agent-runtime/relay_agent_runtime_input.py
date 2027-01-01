#!/usr/bin/env python3
"""relay_agent_runtime_input.py: put the hub's recovery generation into the reviewed input of the VM site.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-runtime.md, "The recovery generation". An init container
of the installer's Job (kubernetes/apps/relay-agent-runtime/installer.yaml):

    relay_agent_runtime_input.py <the reviewed input> <the hub's ConfigMap> <where to write the completed input>

WHY. The site's pin holds the recovery generation of the hub, and the hub refuses another one. The estate keeps that value
out of Git (docs/runbooks/relay-researcher-hub-upgrade.md), and a restore of the hub makes a new one. So the reviewed input
says null there. The init container before this one reads the hub's own ConfigMap with `kubectl`, and nobody copies the value.
This one has no token and asks nobody.

IT CHANGES THAT ONE MEMBER. An input that is a placeholder, or that names a generation itself, is refused.

Exit: 0 written, 1 refused. One JSON object per line on stdout, of this script's own words, never a part of what it read.
Standard library only.
"""
import json
import re
import sys

NAMESPACE, CONFIGMAP, KEY = "relay", "relay-recovery-generation", "generation.json"  # ../components/relay-restore-fencing
UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
MAX_INPUT = 2 * 1024 * 1024  # what the installer reads


class Refusal(Exception):
    """An input or a ConfigMap this script does not act on. The text is this script's own."""


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, sort_keys=True), flush=True)


def generation_of(text):
    """The generation in the ConfigMap, as `kubectl get --output json` prints it."""
    try:
        found = json.loads(text)
        document = json.loads(found["data"][KEY])
        generation = document["generation"]
    except (ValueError, KeyError, TypeError):
        raise Refusal(f"ConfigMap {NAMESPACE}/{CONFIGMAP} holds no {KEY} of the known form") from None
    if set(document) != {"version", "generation"} or document["version"] != 1 or not isinstance(generation, str) \
            or not UUID.fullmatch(generation):
        raise Refusal(f"{KEY} of ConfigMap {NAMESPACE}/{CONFIGMAP} is not of the known form")
    return generation


def completed(text, generation):
    """The reviewed input with the generation in the place that is null."""
    try:
        document = json.loads(text)
        issuer = document["fleetBinding"]["issuer"]
        given = issuer["recoveryGeneration"]
    except (ValueError, KeyError, TypeError):
        raise Refusal("the reviewed input is a placeholder, or no input of a VM site") from None
    if given is not None:
        raise Refusal("the reviewed input names a recovery generation: that value is never in Git")
    issuer["recoveryGeneration"] = generation
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def read(path):
    with open(path, "rb") as handle:
        raw = handle.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        raise Refusal("a file is too long")
    return raw.decode("utf-8")


def main(argv=None):
    try:
        source, configmap, target = sys.argv[1:] if argv is None else argv
        out = completed(read(source), generation_of(read(configmap)))
        with open(target, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(out)
    except Refusal as error:
        emit("refused", reason=str(error))
        return 1
    except (OSError, ValueError) as error:
        emit("refused", reason=f"unexpected {type(error).__name__}")
        return 1
    emit("site_input_completed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
