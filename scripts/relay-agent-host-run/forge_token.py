#!/usr/bin/env python3
"""Makes ONE forge token for ONE run of `identity`, hands it over, and deletes it when that run is over, however the run ends.

IT IS SWITCHED OFF until that is approved: APPROVED below, and only a reviewed change of that line switches it on. Until then it answers
that, and connects to nothing.

BEFORE THAT LINE IS CHANGED: two `run-identity` at the same time from TWO CHECKOUTS are tried, with stand-ins in the place of what connects,
and the container `forge-token` of the first one is still the same one afterwards. The second run is refused by its program, but Docker
Compose looks at the containers beside it before that. For another checkout, or another AILAB_MAIN, the paths of the mounts are others,
and Compose may put a container of its own in the place of this one: then this one deletes the token while the first run is at work. When
that is what happens, it is closed first. Until it was tried, all runs of a day are started from one checkout.
    The same trial looks at one thing more: this program ends by its time while a run is held before its question, the line is typed once
more, and it is seen whether the old `gone` is still in /answer when this program has started again. If it is, removing it at the start of
main() closes that.

It is the program of the service `forge-token` of compose.yaml in this directory, and `run-identity` starts it. Relay VM-per-agent
provider, relay issue 1051. Runbook: docs/runbooks/relay-agent-bootstrap.md, "From another machine".

WHAT THE TOKEN IS FOR: the script on the host reads the merge rule of main with it, once, before its first change. It has the one scope
read:repository, and nobody types or sees it.

As cluster_token.py, it has the kubeconfig and not the key that logs in to a host. The other side has the key and not the kubeconfig. They
meet in two directories that are in memory only:

    /ask      the other side makes the file `held` and keeps a lock on it, then writes `ready` when everything is checked, `taken` when it
              has read the answer, and `done` when the run is over. The lock is gone when that program is gone, whatever ended it, and
              this one looks at both. Read-only here
    /answer   `answer`: the token, or the reason why there is none; then `gone`: whether the token is proven gone, and alone when nobody
              asked in time. Each with the token's name, which is empty when none was tried, and with the connections that were made
              for it, and each in one move. Read-only on the other side

WHAT IT DOES in the cluster, all of it with kubectl and one kubeconfig, which has to name the API of this cluster and nothing else
(cluster_token.py says what it accepts):
  - it looks for the forge's pod and for the primary of the forge's database. Who cannot delete a token makes none;
  - it deletes what an earlier run of this program left behind: tokens with its own name and a time more than an hour ago. That happens
    when this computer itself went down in the middle of a run;
  - it makes the token in the forge's pod, under a name that says when;
  - when the run is over, or after HOLD_S at the latest, it deletes that name in the database and counts it. A signal makes that come
    earlier, and does not stop it.
Then ONE CONNECTION TO THE FORGE, git.chifor.me, port 443: the next use of the token has to be refused with 401. No proxy and no redirect:
behind a redirect somebody else could answer 401, and would have the token.

It never prints the token. Each connection is printed before it is made. Exit: 0 also when nobody asked; 2 for every refusal; 5 when the
token is not proven gone; 143 when it was stopped and the token is gone.
"""
import contextlib
import datetime
import fcntl
import http.client
import pathlib
import re
import secrets
import signal
import socket
import ssl
import subprocess  # noqa: F401  (for cluster_token.py. It looks for a module that Linux does not have, so it comes before the next line)
import sys
import time

sys.path.append(str(pathlib.Path(__file__).resolve().parent))  # behind Python's own library, as in cluster_token.py
import cluster_token as cluster  # noqa: E402
import places  # noqa: E402

APPROVED = False  # only a reviewed change of this line switches it on
OWNER, SCOPE, PREFIX = "chifor", "read:repository", "relay-agent-host-run-"
MINE = f"(select id from \"user\" where name='{OWNER}')"
HOLD_S = 2000  # the run gives up after 1900 s
USE = "/api/v1/repos/cchifor/ailab/branch_protections/main"


class Forge(http.client.HTTPSConnection):
    """The forge at one address. The certificate has to be the one of its name."""

    def __init__(self, address, name, port):
        super().__init__(name, port, timeout=30, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        self.sock = self._context.wrap_socket(socket.create_connection((self.address, self.port), self.timeout), server_hostname=self.host)


class Token:
    """One token of the forge, from its name to its end. KNOWN writes each connection down."""

    def __init__(self, known):
        self.known, self.tried, self.value = known, False, ""
        self.name = f"{PREFIX}{datetime.datetime.now(datetime.timezone.utc):%Y%m%d%H%M%S}-{secrets.token_hex(4)}"

    def kubectl(self, step, *words, said=b""):
        self.known.connection(step, *places.CLUSTER)
        return cluster.kubectl(*words, said=said).decode(errors="replace")

    def pod(self, step, namespace, labels):
        names = self.kubectl(step, "get", "pod", f"--namespace={namespace}", f"--selector={labels}",
                             "--field-selector=status.phase=Running", "--output=name").split()
        if not names:
            raise places.Refused(f"found no running pod {labels} in {namespace}")
        return names[0]

    def sql(self, step, text):
        """On the primary of the forge's database, which is looked up each time: it may have moved. -> what it answers."""
        primary = self.pod(step, "databases", "cnpg.io/cluster=infra-pg,cnpg.io/instanceRole=primary")
        return self.kubectl(step, "exec", "--stdin", primary, "--namespace=databases", "--container=postgres", "--", "psql", "-U", "postgres",
                            "-d", "gitea", "-tAq", "-v", "ON_ERROR_STOP=1", "-f", "-", said=text.encode()).split()

    def make(self):
        """-> how many of earlier runs it deleted first."""
        forge = self.pod("look for the forge", "gitea", "app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea")
        before = f"{PREFIX}{datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1):%Y%m%d%H%M%S}"
        left, = self.sql("delete the forge tokens of earlier runs",
                         f"with gone as (delete from access_token where uid={MINE} and name like '{PREFIX}%' and name < '{before}' returning 1) "
                         "select count(*) from gone;\n")
        self.tried = True
        print(f"now it makes the forge token {self.name}", flush=True)  # who ends this program in the next line leaves its name here
        try:
            found = self.kubectl("make the forge token", "exec", forge, "--namespace=gitea", "--container=gitea", "--", "gitea", "admin", "user",
                                 "generate-access-token", "--username", OWNER, "--token-name", self.name, "--scopes", SCOPE, "--raw").strip()
        except (places.Refused, *cluster.FAULTS):
            found = ""
        if not re.fullmatch(r"[0-9a-f]{40}", found):
            raise places.Refused("the forge made no token")  # and not what it said instead
        self.value = found
        return int(left)

    def status(self):
        """The HTTP status that a use of the token gets, or None when the forge did not answer, or not in HTTP."""
        try:
            address = self.known.connection("prove that the forge token is gone", *places.FORGE)
            with contextlib.closing(Forge(address, *places.FORGE)) as connection:
                connection.request("GET", USE, headers={"Authorization": f"token {self.value}", "User-Agent": "relay-agent-forge-token/1"})
                return connection.getresponse().status
        except (places.Refused, OSError, ValueError, http.client.HTTPException):
            return None

    def delete(self):
        """By its name, and then the proof: the database lists it no more, and its next use is refused. -> what is not proven, or ''."""
        try:
            left = self.sql("delete the forge token", f"delete from access_token where uid={MINE} and name='{self.name}';\n"
                                                      f"select count(*) from access_token where uid={MINE} and name='{self.name}';\n")
            if left != ["0"]:
                return "the database still lists it"
            if not self.value:
                return "it is not known whether the forge made it after all"
            answered = self.status()
            return "" if answered == 401 else f"its next use was answered with {answered}, and not with 401"
        except (places.Refused, *cluster.FAULTS) as error:
            return f"the forge's database did not answer ({type(error).__name__})"


def over():
    """The run has said that it is over, or the program that asked is gone: then nobody holds the lock."""
    if (cluster.ASK / "done").exists():
        return True
    with open(cluster.ASK / "held", encoding="utf-8") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def hold(stopped):
    """Until the run is over, or this program is STOPPED. The other side needs the answer once, so it is not kept longer than that."""
    end = time.monotonic() + HOLD_S
    while not stopped and not over():
        if (cluster.ASK / "taken").exists():
            (cluster.ANSWER / "answer").unlink(missing_ok=True)
        if time.monotonic() >= end:
            print(f"the run was not over after {HOLD_S} s", flush=True)
            return
        time.sleep(0.2)


def main(words):
    if words:
        print("REFUSED: this program takes no words", file=sys.stderr)
        return 2
    entries, stopped = [], []

    def say(entry):
        entries.append(entry)
        print(places.line(entry), flush=True)

    def tell(where, **told):
        cluster.write({**told, "connections": entries[:]}, where)
        entries.clear()

    if cluster.waited(cluster.WAIT_S, "done", "ready") != "ready":
        print("nobody asked for a forge token, and none was made")
        tell("gone", name="", problem="")  # who asks after this knows it at once
        return 0
    # A signal ends the waiting below and nothing else: neither the first nor a second one stops the deletion.
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, lambda number, _: stopped.append(number))
    token, refused, problem, swept = Token(places.Places((places.CLUSTER, places.FORGE), say)), "", "", 0
    try:
        try:
            if not APPROVED:
                raise places.Refused("that a forge token is made for `identity` is not approved yet (APPROVED of forge_token.py)")
            if (server := cluster.server_of_the_kubeconfig()) != places.CLUSTER:
                places.Places((places.CLUSTER,), say).connection("look for the forge", *server)  # refuses it, and writes that down
            swept = token.make()
        except places.Refused as error:
            refused = str(error)
        except cluster.FAULTS as error:
            refused = f"the forge made no token: {type(error).__name__}"
        tell("answer", token=token.value, name=token.name if token.tried else "", swept=swept, refused=refused)
        print(refused or f"forge token {token.name} made, scope {SCOPE}", flush=True)
        hold(stopped)
    finally:
        (cluster.ANSWER / "answer").unlink(missing_ok=True)
        if token.tried:
            problem = token.delete()
            print(f"forge token {token.name} " + (f"IS NOT PROVEN GONE: {problem}" if problem else "deleted, and refused at its next use"), flush=True)
        tell("gone", name=token.name if token.tried else "", problem=problem)
    return 5 if problem else 128 + stopped[0] if stopped else 2 if refused else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
