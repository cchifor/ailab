#!/usr/bin/env python3
"""Makes ONE forge token for ONE run of `identity`, hands it over, and deletes it when that run is over, however the run ends.

APPROVED below says that this may be done, and only a reviewed change of that line switches it off, or on again. With False it answers that
it is not approved, and connects to nothing.

A RUN GETS ONE TOKEN AND NO SECOND ONE. When `run-identity` is typed a second time while one is at work, its program refuses it, but Docker
Compose looks at the containers beside it before that. From the same checkout it leaves this one as it is. For another checkout, or another
AILAB_MAIN, the paths of the mounts are others, and Compose puts a container of its own in the place of this one: tried on 2026-12-27, with
stand-ins in the place of what connects. Then this one deletes its token while the first run is at work. The one in its place finds what was
said before, and makes none. So all runs of a day are started from one checkout.
    A container that is killed says nothing any more. So the name is written down before the token is made, and taken away when it is said what
became of it. One that starts beside the same run, before that run has its token, and finds that name makes none and says it in the place of the
killed one. So the run need not wait until its time is up. The same when it finds a word that it cannot read, but then without a name.
    What is in the two directories stays as long as a container uses them. When this program has ended by its time while a run was held before
its question, and starts again beside that run, its own word that nobody asked is still there. It takes that away first.

WITH THE WORD `sweep` IT ONLY TAKES AWAY what a run left behind, for whoever finds a token of this program after the last run. It makes none,
so APPROVED does not count for it. It is typed only when no run is at work. The token of one that is at work is too young for it, but only as
long as the clock of this computer is right: the time in the name and the hour are both from there.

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
              asked in time, or when a container before this one was killed. Each with the token's name, which is empty when none was
              tried, and with the connections that were made for it, and each in one move. `tried`: the name alone, from before the token
              is made until `gone` is there. Read-only on the other side, which does not read `tried`

WHAT IT DOES in the cluster, all of it with kubectl and one kubeconfig, which has to name the API of this cluster and nothing else
(cluster_token.py says what it accepts):
  - it looks for the forge's pod and for the primary of the forge's database. Who cannot delete a token makes none;
  - it deletes what an earlier run of this program left behind: tokens with its own name and a time more than an hour ago. That happens
    when this computer itself went down in the middle of a run;
  - it makes the token in the forge's pod, under a name that says when. The program there ends after POD_S, whatever becomes of kubectl;
  - when the run is over, or after HOLD_S at the latest, it deletes that name in the database and counts it. A signal makes that come
    earlier, and does not stop it. When the forge gave it no token, it waits for the end of the program in the pod first, and does it twice.
Then ONE CONNECTION TO THE FORGE, git.chifor.me, port 443: the next use of the token has to be refused with 401. No proxy and no redirect:
behind a redirect somebody else could answer 401, and would have the token.

It never prints the token. Each connection is printed before it is made. Exit: 0 also when nobody asked; 2 for every refusal; 5 when the
token is not proven gone, also one of a container before this one, and when `sweep` has not seen that none is left; 143 when it was stopped and
the token is gone.
"""
import contextlib
import datetime
import fcntl
import http.client
import json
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

APPROVED = True  # only a reviewed change of this line switches it off, or on again
OWNER, SCOPE, PREFIX = "chifor", "read:repository", "relay-agent-host-run-"
MINE = f"(select id from \"user\" where name='{OWNER}')"
HOLD_S = 2000  # the run gives up after 1900 s
# A kubectl that is cut off does not end the program that it began in the forge's pod. That one could make the token when its name was deleted
# already. So `timeout` ends it there after POD_S, and by force KILL_S later. When this program has no token to show, it waits before it deletes
# the name: so long that also one which began at the last moment of kubectl has ended, with 5 s for the way. And it deletes it twice, because the
# database may still write a row that it was told before.
#     THE LIMIT OF THIS: nothing says how long the cluster may take to start a program whose request was on its way when kubectl ended, or how long
# the database may take for a row that it was told before. When that is more than the 5 s, the token can still come after both. So this ends with 5
# and the name in any case, and an hour later `sweep` sees it.
POD_S, KILL_S = 30, 5
ENDED_S = (POD_S + KILL_S + 5, 5)  # before the first time and before the second
# THE LONGEST WAY, with the 60 s that each kubectl has at most (cluster_token.py):
#   from the question to `answer`       five of them: 300 s
#   from the end of the run to `gone`   two, and three waits of 30 s for the forge: 210 s. Without a token to show four, and ENDED_S: 285 s
# FORGE_S of relay_agent_host_run.py is longer than each of the two, and stop_grace_period of compose.yaml longer than both together. The look-up
# of the forge's name has no time of its own here: with a token to show, both limits leave more than a minute for it.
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

    def sweep(self):
        """What earlier runs left: the names of this program with a time more than an hour ago. -> how many it deleted, and how many of all
        its names the database has after that."""
        before = f"{PREFIX}{datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1):%Y%m%d%H%M%S}"
        gone, left = self.sql("delete the forge tokens of earlier runs",
                              f"with gone as (delete from access_token where uid={MINE} and name like '{PREFIX}%' and name < '{before}' returning 1) "
                              f"select count(*) from gone;\nselect count(*) from access_token where uid={MINE} and name like '{PREFIX}%';\n")
        return int(gone), int(left)

    def make(self):
        """-> how many of earlier runs it deleted first."""
        forge = self.pod("look for the forge", "gitea", "app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea")
        # younger ones stop no run: a killed one left them, and the next need not wait an hour for that. Each run deletes its own by its name. A run
        # at work is seen in /ask and /answer, which every checkout shares: one project name, so the same volumes (compose.yaml)
        swept, _ = self.sweep()
        cluster.write({"name": self.name}, "tried")
        self.tried = True
        print(f"now it makes the forge token {self.name}", flush=True)  # who ends this program in the next line leaves its name here
        try:
            found = self.kubectl("make the forge token", "exec", forge, "--namespace=gitea", "--container=gitea", "--",
                                 "timeout", "-k", str(KILL_S), str(POD_S), "gitea", "admin", "user", "generate-access-token",
                                 "--username", OWNER, "--token-name", self.name, "--scopes", SCOPE, "--raw").strip()
        except (places.Refused, *cluster.FAULTS):
            found = ""
        if not re.fullmatch(r"[0-9a-f]{40}", found):
            raise places.Refused("the forge made no token")  # and not what it said instead
        self.value = found
        return swept

    def status(self):
        """The HTTP status that a use of the token gets, or None when the forge did not answer, or not in HTTP."""
        try:
            address = self.known.connection("prove that the forge token is gone", *places.FORGE)
            with contextlib.closing(Forge(address, *places.FORGE)) as connection:
                connection.request("GET", USE, headers={"Authorization": f"token {self.value}", "User-Agent": "relay-agent-forge-token/1"})
                return connection.getresponse().status
        except (places.Refused, *cluster.FAULTS, http.client.HTTPException):
            return None

    def unlisted(self):
        """Deletes it by its name, once. -> what is wrong, or '' when the database lists it no more."""
        try:
            left = self.sql("delete the forge token", f"delete from access_token where uid={MINE} and name='{self.name}';\n"
                                                      f"select count(*) from access_token where uid={MINE} and name='{self.name}';\n")
            return "" if left == ["0"] else "the database still lists it"
        except (places.Refused, *cluster.FAULTS) as error:
            return f"the forge's database did not answer ({type(error).__name__})"

    def delete(self):
        """By its name, and then the proof: the database lists it no more, and its next use is refused. Without the token there is no such use, so
        that is never proven. -> what is not proven, or ''."""
        if self.value:
            if problem := self.unlisted():
                return problem
            answered = self.status()
            return "" if answered == 401 else f"its next use was answered with {answered}, and not with 401"
        print(f"it is not known whether the forge made {self.name}. Its name is deleted in {ENDED_S[0]} s, and once more after that", flush=True)
        first = last = ""
        for seconds in ENDED_S:
            time.sleep(seconds)  # a signal does not end it, and no signal takes the second time away
            first, last = last, self.unlisted()
        times = "once, and before that in vain" if first else f"twice, the first time {ENDED_S[0]} s after that kubectl had ended"
        return last or f"it is not known whether the forge made it after all. It was deleted by its name {times}, and the database does not list it"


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


def sweep():
    """The word `sweep`. It says what it deleted and what is left, and ends with 0 only when the database has none of these names any more."""
    token = Token(places.Places((places.CLUSTER,), lambda entry: print(places.line(entry), flush=True)))
    try:
        if (server := cluster.server_of_the_kubeconfig()) != places.CLUSTER:
            token.known.connection("delete the forge tokens of earlier runs", *server)  # refuses it, and writes that down
        gone, left = token.sweep()
    except Exception as error:  # whatever it was: nobody has seen that none is left
        said = error if isinstance(error, places.Refused) else type(error).__name__
        print(f"IT IS NOT KNOWN WHETHER A FORGE TOKEN IS LEFT: {said}", file=sys.stderr)
        return 5
    print(f"{gone} forge token(s) of earlier runs deleted, " + (
        f"{left} STILL THERE. One of less than an hour ago stays, because its run may be at work. Type the same line again when it is older"
        if left else "and the database has none of this program any more"), flush=True)
    return 5 if left else 0


def name_in(place):
    return json.loads(place.read_text(encoding="utf-8"))["name"]


def main(words):
    if words == ["sweep"]:
        return sweep()
    if words:
        print("REFUSED: this program takes no word but `sweep`", file=sys.stderr)
        return 2
    gone, tried = cluster.ANSWER / "gone", cluster.ANSWER / "tried"
    try:
        had = (cluster.ASK / "taken").exists() or gone.exists() and name_in(gone) != ""
        left = "" if had or not tried.exists() else name_in(tried)  # `ready` alone is no reason: a run may have asked before this program came so far
    except cluster.FAULTS:
        had, left = False, None
    if had:
        print("REFUSED: a run had its forge token already, from a container before this one. It gets no second one, and none was made. "
              "When that run is over, the same line typed again works", file=sys.stderr)
        return 2
    with contextlib.suppress(OSError):  # a killed one was at work on it. It is no word yet, and it would be in the way of the next one
        (cluster.ANSWER / ".gone").unlink()
    if left != "":
        print("REFUSED: a container before this one " + (f"began to make the forge token {left}, and ended before it said what became of it" if left else
                                                         "left a word that cannot be read") +
              ". None is made now. When the run beside it is over, the same line typed again works. When a token of this program is there after the "
              "last run, the word `sweep` takes it away, an hour after the time in its name", file=sys.stderr)
        with contextlib.suppress(OSError):  # without that word the run waits until its time is up, and ends in the same way
            cluster.write({"name": left, "problem": "the container that began to make it ended before it said what became of it", "connections": []}, "gone")
        return 5
    gone.unlink(missing_ok=True)  # that nobody had asked. Who asks now would take it for the answer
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
        tried.unlink(missing_ok=True)
    return 5 if problem else 128 + stopped[0] if stopped else 2 if refused else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
