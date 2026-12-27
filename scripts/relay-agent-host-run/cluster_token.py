#!/usr/bin/env python3
"""Asks the cluster for ONE ten-minute token of ONE ServiceAccount, hands it over, and does nothing else.

It is the program of the services `token` and `token-identity` of compose.yaml in this directory, one for each of the two accounts.
Nobody starts it in another way: `run` starts the first, and `run-identity` the second. The service `look` starts it as well, with the
word `look`, for one question: is the kubeconfig one that this program uses? It asks no cluster and makes no token. That service has no
network. The answer is `yes`, or which word of the file is wrong, and never a value of it. So this is known before the first real run,
and not from it.
Relay VM-per-agent provider, relay issue 1051. Runbook: docs/runbooks/relay-agent-bootstrap.md, "From another machine".

WHY IT IS A PROGRAM AND A CONTAINER OF ITS OWN: no container has the key that logs in to a host and a login to the cluster
together. This one has the kubeconfig and not the key; scripts/relay_agent_host_run.py has the key and not the kubeconfig. They
meet in two directories that are in memory only and are gone with the two containers:

    /ask      the other side writes `ready` when everything is checked and it is about to connect to the host, and `done` when it
              has read the answer, or when it ends without one. Read-only here
    /answer   the token, or the reason why there is none, with the connections that were made for it. This program writes it in one
              move and deletes it when it was read. Read-only on the other side

So a run that is refused asks for no token, and the ten minutes begin when the token is needed.

WHAT IT RUNS: `kubectl config view`, which connects to nothing, and then one command, `kubectl create token`, for the account that
compose.yaml names. It knows two accounts, and any argument beyond that one name is refused: the words that somebody adds to
`docker compose run token`, `token-identity` or `look` arrive here as such arguments.

WHERE IT CONNECTS: to the API of the cluster, and nowhere else. What holds it to that:
  - the kubeconfig has to name that API. One with another server, a proxy, another name for the certificate, a certificate that is
    not checked, or a program for the login is refused before anything connects. The authority in it is taken as it is, and kubectl checks
    the certificate of the API against that one: the file is the administrator's own;
  - kubectl gets the two variables of ENVIRONMENT and nothing else of this container. Docker puts the proxy variables of its own
    settings into every container, so compose.yaml alone would not keep them away.
WHAT THIS DOES NOT HOLD: a kubectl that does not do what it is told, and a redirect by the API server itself, which kubectl would
follow as far as the certificate of the cluster's own CA goes. The network of the container reaches every address that this computer
reaches. And whoever types another line, with `--entrypoint`, `-e` or `-v`, starts something else than this.

It never prints the token. Each connection is printed before it is made, so the log of the container has it whatever comes after that.
Exit: 0 also when nobody asked, and for a `yes`; 2 for every refusal, and for a `NO`.
"""
import json
import os
import pathlib
import re
import subprocess
import sys
import time

# `python3 -I` looks into no directory by itself. This one comes behind Python's own library: no file here stands for a module of that.
sys.path.append(str(pathlib.Path(__file__).resolve().parent))
import places  # noqa: E402

ACCOUNTS = ("relay-agent-release-key-read", "relay-agent-iac-bootstrap")
NAMESPACE = "relay-agent-bootstrap"  # of the two accounts, and the audience that a token of theirs is for
CONTEXT, DURATION = "admin@ai", "10m"
KUBECTL, KUBECONFIG = "/usr/bin/kubectl", "/login/kubeconfig"
ENVIRONMENT = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}
ASK, ANSWER = pathlib.Path("/ask"), pathlib.Path("/answer")
WAIT_S, TAKE_S = 900, 60  # until somebody asks: main is fetched before that. Until the answer is read
# What a kubeconfig of this cluster says. Each other word could lead kubectl somewhere else, or start another program.
CLUSTER_WORDS = {"server", "certificate-authority-data"}
USER_WORDS = {"client-certificate-data", "client-key-data"}
FAULTS = (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError)


class KubectlFailed(places.Refused):
    """With kubectl's own words, which may name what it read."""


def kubectl(*words, said=b""):
    """-> what it writes. SAID goes to its standard input, and is no argument."""
    done = subprocess.run([KUBECTL, f"--kubeconfig={KUBECONFIG}", f"--context={CONTEXT}", *words], env=ENVIRONMENT, input=said,
                          capture_output=True, timeout=60)
    if done.returncode:
        raise KubectlFailed(f"kubectl {words[0]}: " + done.stderr.decode(errors="replace").strip())
    return done.stdout


def server_of_the_kubeconfig():
    """-> its name and port, when the file says nothing that this program does not know. It connects to nothing, and prints no secret."""
    view = json.loads(kubectl("config", "view", "--minify", "--output=json"))
    if [len(view.get(part) or ()) for part in ("clusters", "users")] != [1, 1]:
        raise places.Refused(f"the kubeconfig has no context {CONTEXT} with a cluster and a user")
    cluster, user = view["clusters"][0].get("cluster") or {}, view["users"][0].get("user") or {}
    if strange := sorted((set(cluster) - CLUSTER_WORDS) | (set(user) - USER_WORDS)):
        raise places.Refused(f"the kubeconfig says more than this program knows: {', '.join(strange)}")
    if missing := sorted((CLUSTER_WORDS - set(cluster)) | (USER_WORDS - set(user))):
        raise places.Refused(f"the kubeconfig does not say: {', '.join(missing)}")
    found = re.fullmatch(r"https://([\w.-]+):(\d+)", cluster["server"])
    return (found[1], int(found[2])) if found else (cluster["server"], 0)


def asked(account, known):
    """-> the one token."""
    known.connection("ask the cluster for a token", *server_of_the_kubeconfig())
    return json.loads(kubectl("create", "token", account, f"--namespace={NAMESPACE}", f"--audience={NAMESPACE}", f"--duration={DURATION}",
                              "--output=json"))["status"]["token"]


def write(told, name="answer"):
    """In one move, so that the other side never reads half of it."""
    new = ANSWER / f".{name}"
    with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        json.dump(told, file)
    new.rename(ANSWER / name)


def waited(seconds, *names):
    """-> the first of NAMES that is there, or None when the time is up."""
    end = time.monotonic() + seconds
    while True:
        for name in names:
            if (ASK / name).exists():
                return name
        if time.monotonic() >= end:
            return None
        time.sleep(0.2)


def look():
    """`yes`, or which word of the kubeconfig is wrong. It connects to nothing and prints no value of the file."""
    api = "https://{}:{}".format(*places.CLUSTER)
    try:
        wrong = "" if server_of_the_kubeconfig() == places.CLUSTER else f"its server is not {api}"
    except KubectlFailed:
        wrong = f"kubectl cannot read it, or it has no context {CONTEXT}"
    except places.Refused as error:
        wrong = str(error)
    except FAULTS as error:
        wrong = f"it cannot be read: {type(error).__name__}"
    print(f"NO: {wrong}" if wrong else f"yes: the kubeconfig has the context {CONTEXT}, the server {api}, and no word that this program does not know")
    return 2 if wrong else 0


def main(words):
    if words == ["look"]:
        return look()
    if len(words) != 1 or words[0] not in ACCOUNTS:
        print("REFUSED: compose.yaml names the one account, and this program takes nothing else", file=sys.stderr)
        return 2
    if waited(WAIT_S, "done", "ready") != "ready":
        print("nobody asked for a token, and none was made")
        return 0
    told = {"token": "", "refused": "", "connections": []}

    def say(entry):
        told["connections"].append(entry)
        print(places.line(entry), flush=True)

    try:
        told["token"] = asked(words[0], places.Places((places.CLUSTER,), say))
    except places.Refused as error:
        told["refused"] = str(error)
    except FAULTS as error:
        told["refused"] = f"kubectl gave no token: {type(error).__name__}"
    write(told)
    print(f"{words[0]}: {told['refused'] or 'a token for ' + DURATION}", flush=True)
    waited(TAKE_S, "done")
    (ANSWER / "answer").unlink()
    return 2 if told["refused"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
