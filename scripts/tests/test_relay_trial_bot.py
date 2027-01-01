"""scripts/relay_trial_bot.sh and the commands of its runbook against fakes: kubectl, bao, curl, node, sleep and the owner operation.
Nothing real is called. The forge's database is an sqlite one, so the script's own statements run."""
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/relay_trial_bot.sh"
PRESETS = ROOT / "scripts/owner-ops"
PAGE = ROOT / "docs/runbooks/relay-trial.md"
CREDENTIALS = ROOT / "docs/runbooks/owner-credentials.md"

# The names stand in the script, in the paths of the presets and in two pages. This is the place that holds them together.
BOT, REPO, DOC, FIELD, SCOPES = "relay-trial-bot", "cchifor/relay-trial", "relay-agents/forge-relay-trial", "token", "write:repository"
TOOLS = ("kubectl", "bao", "curl", "node", "sleep", "env")  # `env`: nothing here starts it. It would get the login of `bao`
OLD = "relay-trial-1-1"

# What the script reads of the forge's tables. A boolean is a word, as PostgreSQL writes it. Somebody else has a repository and a
# token of such a name, both older than everything here. `document` is OpenBao's.
TABLES = """
create table "user" (id integer primary key, lower_name text, email text, is_restricted text, is_admin text, is_active text,
                     prohibit_login text, created_unix integer);
create table repository (id integer primary key, owner_id integer, lower_name text, created_unix integer);
create table collaboration (user_id integer, repo_id integer, mode integer);
create table access_token (id integer primary key autoincrement, uid integer, name text unique, value text);
create table team_user (uid integer);
create table public_key (owner_id integer);
create table document (version integer primary key, value text);
insert into "user" values (1, 'cchifor', '', 'false', 'false', 'true', 'false', 10), (2, 'another', 'a@example.invalid', 'false', 'false', 'true', 'false', 10);
insert into repository values (1, 1, 'ailab', 10), (2, 2, 'relay-trial', 10);
insert into access_token values (1, 2, 'relay-trial-of-another', 'not ours');
"""
ACCOUNT = f"insert into \"user\" values (3, '{BOT}', '{BOT}@noreply.git.chifor.me', 'true', 'false', 'true', 'false', 500)"
REPOSITORY = "insert into repository values (3, 1, 'relay-trial', {})"
TOKEN = "insert into access_token (uid, name, value) select 3, '{}', printf('%040x', max(id) + 1) from access_token"
# The caller's environment: `bao` knows its login by two names, and the second one counts when the first is not there or empty.
LOGINS = [{"BAO_TOKEN": first, "VAULT_TOKEN": second} for first in ("of-the-operator", "", None) for second in ("of-an-older-login", "", None)]

FAKE = r'''#!@PYTHON@
"""One fake for each tool: it does what the scenario says and writes down each call, and whether what came on stdin is right."""
import json, os, re, signal, sqlite3, subprocess, sys, time
tool, args = os.path.basename(sys.argv[0]), sys.argv[1:]
D, line, VALUE = os.environ["FAKE_DIR"], " ".join(args), re.compile(r"\b[0-9a-f]{40}\b")
SC = json.load(open(D + "/scenario.json"))
forge = sqlite3.connect(D + "/forge.db", isolation_level=None, timeout=30)
def rows(statement, *values): return forge.execute(statement, values).fetchall()
KIND = None
def log(kind, *what):
    """Before the first call of the kind that the scenario names, another run of the script goes from its begin to its end (`meanwhile`),
    or somebody else changes the forge (`somebody`)."""
    global KIND
    KIND = kind
    if kind in SC.get("somebody", {}): rows(SC["somebody"][kind])
    at, *other = SC.get("meanwhile", [None])
    if kind == at and not os.path.exists(D + "/other"):
        open(D + "/other", "w").close()
        ran = subprocess.run(["bash", D + "/root/scripts/relay_trial_bot.sh", *other], stdin=subprocess.DEVNULL, capture_output=True,
                             env={**os.environ, "OTHER": "1", "BAO_TOKEN": SC["admin"]}, text=True)
        with open(D + "/other", "w") as f: json.dump([ran.returncode, ran.stdout + ran.stderr], f)
    with open(D + "/calls", "a") as f: f.write(" ".join((["other"] if "OTHER" in os.environ else []) + [kind, *what]) + "\n")
def interrupt(name="TERM"):
    """To the script and not to this one: `timeout` gave it a process group of its own."""
    os.killpg(os.getsid(0), signal.Signals["SIG" + name])
def called(kind):
    """Wait until a call of this kind is written down. After ten seconds the test fails, and this program does nothing more."""
    end = time.monotonic() + 10
    while f"\n{kind}" not in open(D + "/calls").read():
        if time.monotonic() > end: log("LATE", kind); done(99)
        time.sleep(0.02)
def done(code=0, out="", err=""):
    if KIND in SC.get("interrupted", {}): interrupt(SC["interrupted"][KIND])  # its work is done, and the script does not know it yet
    sys.stderr.write(err); sys.stdout.write(out); sys.exit(code)
def held(): return (rows("select version, value from document order by version desc limit 1") or [(0, None)])[0]
if VALUE.search(line) or any(map(VALUE.search, os.environ.values())): log("LEAK", tool)
if [os.environ.get(name) or "" for name in ("BAO_TOKEN", "VAULT_TOKEN")] != [SC["admin"] if tool == "bao" else "", ""]: log("LEAK", tool, "and the login of bao")
if tool == "gitea-owner-op.sh":
    log("OPS", line)
    preset, there = os.path.basename(args[0]), bool(rows("select 1 from repository where id = 3"))
    if "--execute" not in args or preset in SC.get("ops", {}): done(SC.get("ops", {}).get(preset, 0))
    if preset == "relay-trial-create.ops":
        if there: done(4, err="POST -> HTTP 409, expected 201\n")
        rows("insert into repository values (3, 1, 'relay-trial', 600)"); done()
    if not there: done(4, err="PATCH -> HTTP 404, expected 200\n")
    if not rows("select 1 from collaboration where user_id = 3 and repo_id = 3"): rows("insert into collaboration values (3, 3, 2)")
    done()
if tool == "sleep":
    log("SLEEP", line)
    if SC.get("signal"): called("MADE")  # as long as a slow mint takes
    done(SC.get("slept", 0))
if tool == "bao":
    if args[:2] == ["token", "lookup"]: done(SC.get("login", 0))
    if args[:3] == ["kv", "metadata", "get"]:
        log("VERSION", line)
        if SC.get("bao_down"): done(2, err="connection refused\n")
        if not held()[0]: done(2, err="No value found at af/metadata/x\n")
        done(0, json.dumps({"data": {"cas_required": False, "current_version": held()[0], "versions": {"1": {}}}}, indent=2) + "\n")
    if args[:2] == ["kv", "get"]:
        log("READ", line)
        done(2) if SC.get("store") == "unread" or not held()[0] else done(0, held()[1])
    value, wanted = sys.stdin.read(), re.search(r" -cas=(\d+) ", line)
    with open(f"/proc/{os.getppid()}/cmdline") as f: starter = f.read().split("\0")[:4]
    log("STORE", line, "right" if VALUE.fullmatch(value) else "WRONG", "under", *starter)
    if SC.get("store") == "refuses": done(1)
    if wanted and int(wanted[1]) != held()[0]: done(2, err="check-and-set parameter did not match the current version\n")
    rows("insert into document values (?, ?)", held()[0] + 1, value[::-1] if SC.get("store") == "other" else value)
    done(1 if SC.get("store") == "silent" else 0)
if tool == "curl":
    path, token = args[-1].split("/repos/")[1], re.fullmatch(r"Authorization: token ([0-9a-f]{40})\n", sys.stdin.read())
    log("ASK", path, "with" if token else "WITHOUT")
    if not rows("select 1 from access_token where value = ?", token[1]): done(0, '{"message": "no such token"}\n401')
    done(0, SC.get({"@REPO@": "own", "@REPO@/branches/main": "main"}.get(path, "foreign")) or SC["answers"].get(path, '{}\n404'))
if tool == "node":
    if "--check" in args:
        log("CHECK", args[0]); done()
    file = args[args.index("--login-file") + 1]
    log("NODE", args[0], args[args.index("--repository") + 1], file, oct(os.stat(file).st_mode & 0o777),
        "right" if open(file).read() == held()[1] else "WRONG")
    if SC.get("killed"): os.kill(os.getppid(), signal.SIGTERM)
    done(SC.get("node", 0))
if " get pod" in " " + line:
    done(0, "pod/db-1\n" if "infra-pg" in line else "pod/forge-1\n")
if "admin user create" in line:
    log("CREATE", line)
    if rows("select 1 from \"user\" where id = 3"): done(1, err="user already exists\n")
    rows("insert into \"user\" values (3, ?, ?, ?, 'false', 'true', 'false', 500)", args[args.index("--username") + 1],
         args[args.index("--email") + 1], "true" if "--restricted" in args else "false")
    done(0, "generated random password is 'nobody-reads-this'\n")
if "generate-access-token" in line:
    log("MINT", args[args.index("--username") + 1], args[args.index("--scopes") + 1], line.split(" -- ")[1].split(" gitea ")[0])
    if SC.get("signal"): interrupt(); called("SLEEP")  # the script has stopped, and waits
    ((number,),) = rows("insert into access_token (uid, name) values (3, ?) returning id", args[args.index("--token-name") + 1])
    rows("update access_token set value = ? where id = ?", "%040x" % number, number)
    if SC.get("signal"): log("MADE")
    done(SC.get("mint", 0), SC.get("minted", "%040x" % number) + "\r\n")
if "psql" in line:
    statement = " ".join(sys.stdin.read().split())
    kind = next(kind for word, kind in (("delete ", "DELETE"), ("max(id)", "LAST"), ("is_restricted", "ACCOUNT"), ("from repository where", "THERE"),
                                        ("select name ", "TOKENS"), ("|| email", "WHOSE")) if word in statement)
    log(kind, statement)
    if kind in SC.get("database_down", ()): done(1)
    if kind == "LAST" and SC.get("taken"):
        rows("insert into access_token (uid, name, value) values (3, ?, 'of another run')", re.search(r"name='([^']+)'", statement)[1])
    done(0, "".join("|".join(map(str, row)) + "\n" for row in rows(statement)))
log("UNKNOWN", tool, line); done(99)
'''


def own(**changes):
    """What the forge says to the bot of its repository, with CHANGES."""
    said = {"private": True, "has_actions": False, "allow_merge_commits": False, "allow_rebase": False, "allow_rebase_explicit": False,
            "allow_fast_forward_only_merge": False, "allow_squash_merge": True, **changes}
    return json.dumps({**said, "permissions": {"admin": changes.get("admin", False), "push": changes.get("push", True), "pull": True}}) + "\n200"


def main(**changes):
    return json.dumps({"name": "main", "protected": True, "user_can_push": False, "user_can_merge": False, **changes}) + "\n200"


@unittest.skipIf(os.name == "nt", "runs in Linux")
class WithFakes(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        (self.dir / "bin").mkdir()
        (self.dir / "root/scripts").mkdir(parents=True)
        self.script = self.dir / "root/scripts/relay_trial_bot.sh"
        shutil.copy(SCRIPT, self.script)
        for path in (*(self.dir / "bin" / name for name in TOOLS), self.dir / "root/scripts/gitea-owner-op.sh"):
            path.write_text(FAKE.replace("@PYTHON@", sys.executable).replace("@REPO@", REPO), encoding="utf-8")
            path.chmod(0o755)

    def forge(self, *statements):
        database = sqlite3.connect(self.dir / "forge.db", isolation_level=None)
        try:
            return [database.execute(statement).fetchall() for statement in statements][-1]
        finally:
            database.close()

    def start(self, command, *, before=(), stored=False, env=(), deaf=None, **scenario):
        """Run COMMAND. BEFORE: statements that make the forge as it is found. STORED: OpenBao holds the newest token.
        The caller has the login of `bao` in its environment, by both names, unless ENV says another (None: not there). Each fake looks
        whether it has one: only `bao` may, and by the first name. DEAF: no message can be written. "/dev/full" refuses each, as a terminal
        that is gone; "pipe" has no reader any more, as `2>&1 | tee` after Ctrl+C, and there a write is a signal to the script as well."""
        for name in ("forge.db", "other"):
            (self.dir / name).unlink(missing_ok=True)
        self.forge(*filter(str.strip, TABLES.split(";")), *before)
        if stored:
            self.forge("insert into document select 1, printf('%040x', max(id)) from access_token")
        answers = {REPO: own(), f"{REPO}/branches/main": main()}
        env = {"PATH": f"{self.dir / 'bin'}:{os.environ['PATH']}", "FAKE_DIR": str(self.dir), "HOME": str(self.dir),
               "BAO_TOKEN": "of-the-operator", "VAULT_TOKEN": "of-an-older-login", **dict(env)}
        env = {name: value for name, value in env.items() if value is not None}
        admin = env.get("BAO_TOKEN") or env.get("VAULT_TOKEN") or ""
        (self.dir / "scenario.json").write_text(json.dumps({"answers": answers, "admin": admin, **scenario}))
        (self.dir / "calls").write_text("")
        found = subprocess.run(["bash", "-c", "command -v " + " ".join(TOOLS)], env=env, capture_output=True, text=True).stdout
        self.assertEqual(found.split(), [str(self.dir / "bin" / name) for name in TOOLS])
        if deaf == "pipe":
            reader, messages = os.pipe()
            os.close(reader)
        else:
            messages = os.open(deaf, os.O_WRONLY) if deaf else subprocess.PIPE
        try:
            result = subprocess.run(["bash", *command], env=env, stdout=subprocess.PIPE, stderr=messages, text=True, timeout=120, start_new_session=True)
        finally:
            if deaf:
                os.close(messages)
        result.stderr = result.stderr or ""
        end = time.monotonic() + 10  # a program that goes on after the script
        while scenario.get("signal") and "MADE" not in (self.dir / "calls").read_text() and time.monotonic() < end:
            time.sleep(0.05)
        every = (self.dir / "calls").read_text().splitlines()
        self.calls = [call for call in every if not call.startswith("other ")]
        self.tokens = [name for name, in self.forge("select name from access_token where uid = 3 order by id")]
        # Whether the forge still knows what OpenBao holds.
        self.held = bool(self.forge("select 1 from access_token where value = (select value from document order by version desc limit 1)"))
        self.assertEqual(len(self.forge("select 1 from access_token where uid = 2")), 1, "somebody else's")
        self.assertNotRegex(result.stdout + result.stderr, r"[0-9a-f]{40}")
        self.assertFalse([c for c in every if re.search(r"^(other )?(LEAK|UNKNOWN|LATE)|WITHOUT$|WRONG", c)], every)
        return result


class TrialBot(WithFakes):
    def run_it(self, *args, account=None, repository=None, tokens=(), also=(), **more):
        """ACCOUNT: the bot is there, as it is for every way but the first. REPOSITORY: when that was made."""
        account = bool({"--bot-exists", "--rotate", "--revoke"} & set(args)) if account is None else account
        before = [ACCOUNT] * account + [REPOSITORY.format(repository)] * (repository is not None) + [TOKEN.format(name) for name in tokens]
        return self.start([str(self.script), *args], before=[*before, *also], **more)

    def kinds(self):
        return [call.split()[0] for call in self.calls]

    def test_without_execute_it_calls_nothing(self):
        for mode in ((), ("--bot-exists",), ("--rotate",), ("--revoke",)):
            result = self.run_it(*mode)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("DRY RUN", result.stdout)
            self.assertEqual(self.calls, [] if mode in (("--rotate",), ("--revoke",)) else
                             ["OPS scripts/owner-ops/relay-trial-create.ops", "OPS scripts/owner-ops/relay-trial.ops"])

    def test_wrong_words_are_refused(self):
        for args in (("--rotate", "--revoke"), ("--yes",), ("--execute", "x")):
            self.assertEqual(self.run_it(*args).returncode, 2)
            self.assertEqual(self.calls, [])

    def test_the_first_run(self):
        result = self.run_it("--execute")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.kinds(), ["VERSION", "THERE", "CREATE", "ACCOUNT", "OPS", "OPS", "LAST", "MINT", "ASK", "ASK", "ASK", "STORE", "READ", "TOKENS"])
        self.assertIn("--restricted", self.calls[2])
        self.assertIn(f"--username {BOT} ", self.calls[2])
        self.assertEqual(self.calls[4:6], [f"OPS scripts/owner-ops/{name}.ops --execute" for name in ("relay-trial-create", "relay-trial")])
        # The program in the forge's pod has its own end, before kubectl's: `undo` waits for that one.
        self.assertEqual(self.calls[7], f"MINT {BOT} {SCOPES} timeout -k 5 30")
        self.assertEqual([call.split()[1] for call in self.calls[8:11]], [REPO, f"{REPO}/branches/main", "cchifor/ailab"])
        # A signal does nothing while this runs, so it has an end of its own.
        self.assertEqual(self.calls[11], f"STORE kv put -cas=0 -mount=af {DOC} {FIELD}=- right under timeout -k 5 60")
        self.assertEqual((len(self.tokens), self.held), (1, True))
        self.assertRegex(result.stdout, rf"(?m)^created {BOT} at \d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIn(f"{BOT} has this one token, relay-trial-", result.stdout)
        self.assertNotIn("nobody-reads-this", result.stdout + result.stderr)

    def test_a_variable_of_the_caller_does_not_carry_the_token_out(self):
        """Nor the login of `bao` to another program. Every fake looks at its environment. Without a login there `bao` has its own."""
        for args, more in (((), {}), (("--rotate",), {"stored": True, "tokens": [OLD]})):
            for login in LOGINS:
                with self.subTest(args, login=login):
                    result = self.run_it(*args, "--execute", env={"TOKEN": "x", "SHELLOPTS": "allexport", **login}, **more)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_an_account_that_exists_is_not_taken_over(self):
        result = self.run_it("--execute", account=True)
        self.assertEqual((result.returncode, self.kinds()), (2, ["VERSION", "THERE", "CREATE"]), result.stderr)
        self.assertNotIn("nobody-reads-this", result.stdout + result.stderr)
        result = self.run_it("--bot-exists", "--execute")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("CREATE", self.kinds())

    def test_an_account_that_is_not_as_the_script_makes_it_gets_nothing(self):
        change = 'update "user" set {} where id = 3'
        for strange in (change.format("is_restricted = 'false'"), change.format("is_admin = 'true'"), change.format("is_active = 'false'"),
                        change.format("prohibit_login = 'true'"), change.format("email = 'somebody@example.invalid'"),
                        "insert into team_user values (3)", "insert into public_key values (3)",
                        "insert into collaboration values (3, 1, 2)",  # another repository of ours
                        "insert into collaboration values (3, 2, 2)",  # one of the same name, and not ours
                        "insert into collaboration values (3, 3, 3)",  # administrator of the right one
                        "insert into repository values (4, 3, 'x', 600)",  # one that it owns
                        TOKEN.format("whose"), 'delete from "user" where id = 3'):
            for mode, stored, kinds in (("--bot-exists", False, ["VERSION", "THERE", "ACCOUNT"]), ("--rotate", True, ["VERSION", "ACCOUNT"])):
                with self.subTest(strange, mode=mode):
                    result = self.run_it(mode, "--execute", stored=stored, repository=600, tokens=[OLD], also=[strange])
                    self.assertEqual((result.returncode, self.kinds()), (2, kinds), result.stderr)
                    self.assertIn(f"the account {BOT} gets nothing", result.stderr)
        # After the account is made it is read too.
        self.script.write_text(self.script.read_text().replace("    --restricted >/dev/null", "    >/dev/null"))
        self.assertEqual((self.run_it("--execute").returncode, self.kinds()), (2, ["VERSION", "THERE", "CREATE", "ACCOUNT"]))

    def test_a_repository_that_this_script_did_not_make_is_not_changed(self):
        for made in (50, 5000):
            result = self.run_it("--execute", repository=made)
            self.assertEqual((result.returncode, self.kinds()), (2, ["VERSION", "THERE"]), result.stderr)
            self.assertIn(f"{REPO} is there already", result.stderr)
        # The account is of second 500, and the script makes the repository after it.
        result = self.run_it("--bot-exists", "--execute", repository=499)
        self.assertEqual((result.returncode, self.kinds()), (2, ["VERSION", "THERE", "ACCOUNT"]), result.stderr)
        self.assertRegex(result.stderr, r"is: .* older repository 1\n")
        for made in (500, 600):
            result = self.run_it("--bot-exists", "--execute", repository=made, also=["insert into collaboration values (3, 3, 2)"])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([call for call in self.calls if call.startswith("OPS")], ["OPS scripts/owner-ops/relay-trial.ops --execute"])

    def test_a_repository_that_appears_during_the_run_stays_as_it_was(self):
        """Somebody makes it after the script has looked and before it makes its own."""
        for args, at, kinds in ((("--execute",), "CREATE", ["VERSION", "THERE", "CREATE", "ACCOUNT", "OPS"]),
                                (("--bot-exists", "--execute"), "ACCOUNT", ["VERSION", "THERE", "ACCOUNT", "OPS"])):
            with self.subTest(args):
                result = self.run_it(*args, somebody={at: REPOSITORY.format(600)})
                self.assertEqual((result.returncode, self.kinds(), self.tokens), (1, kinds, []), result.stderr)
                self.assertEqual(self.calls[-1], "OPS scripts/owner-ops/relay-trial-create.ops --execute")
                self.assertEqual(self.forge("select user_id from collaboration where repo_id = 3"), [])
                self.assertIn("After HTTP 409 somebody else made one: change nothing", result.stderr)

    def test_a_token_that_exists_is_not_replaced_by_the_way(self):
        for mode in ((), ("--bot-exists",)):
            self.assertEqual(self.run_it(*mode, "--execute", stored=True).returncode, 2)
            self.assertEqual(self.kinds(), ["VERSION"])
        self.assertEqual(self.run_it("--rotate", "--execute").returncode, 2)
        self.assertEqual(self.kinds(), ["VERSION"])

    def test_an_answer_that_is_not_clear_stops_it(self):
        for scenario, code, kinds in (({"login": 2}, 2, []), ({"bao_down": True}, 1, ["VERSION"]),
                                      ({"database_down": ["THERE"]}, 1, ["VERSION", "THERE"]),
                                      ({"database_down": ["ACCOUNT"]}, 1, ["VERSION", "THERE", "CREATE", "ACCOUNT"])):
            self.assertEqual((self.run_it("--execute", **scenario).returncode, self.kinds()), (code, kinds))
        result = self.run_it("--rotate", "--execute", stored=True, tokens=[OLD], database_down=["LAST"])
        self.assertEqual((result.returncode, self.kinds()), (1, ["VERSION", "ACCOUNT", "LAST"]))

    def test_a_token_that_does_not_pass_is_deleted_and_never_stored(self):
        for scenario in ({"mint": 1}, {"minted": "Command error"}, {"own": own(admin=True)}, {"own": own(push=False)},
                         {"own": own(private=False)}, {"own": own(has_actions=True)}, {"own": own(allow_merge_commits=True)},
                         {"own": own(allow_rebase=True)}, {"own": own(allow_rebase_explicit=True)},
                         {"own": own(allow_fast_forward_only_merge=True)}, {"own": own(allow_squash_merge=False)},
                         {"own": "no\n401"}, {"own": "{}\n200"}, {"main": main(protected=False)}, {"main": main(user_can_push=True)},
                         {"main": main(user_can_merge=True)}, {"main": "\n404"}, {"foreign": own(push=False)}, {"foreign": "\n000"}):
            with self.subTest(scenario):
                result = self.run_it("--execute", **scenario)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertNotIn("STORE", self.kinds())
                self.assertEqual(self.tokens, [])
                self.assertIn("is deleted again", result.stderr)
        result = self.run_it("--execute", mint=1, database_down=["DELETE"])
        self.assertIn("DELETE THE TOKEN", result.stderr)

    def test_a_signal_while_the_token_is_made(self):
        """The program in the forge's pod goes on, and makes it after the script has stopped."""
        result = self.run_it("--execute", signal=True)
        self.assertEqual((result.returncode, self.tokens), (143, []), result.stderr)
        self.assertEqual(self.kinds()[-5:], ["MINT", "DELETE", "SLEEP", "MADE", "DELETE"])
        self.assertIn("SLEEP 35", self.calls)  # the whole time of `timeout -k 5 30`, from the end of the script's own work on
        self.assertRegex(result.stderr, r"can still make relay-trial-\S+\. Its time is over in 35 s: waiting")
        self.assertIn("is deleted again", result.stderr)
        # A wait that fails is none: the second deletion is tried all the same, and nobody is told that the token is gone.
        result = self.run_it("--execute", signal=True, slept=1)
        self.assertEqual((result.returncode, self.kinds()[-5:]), (143, ["MINT", "DELETE", "SLEEP", "MADE", "DELETE"]), result.stderr)
        self.assertNotIn("is deleted again", result.stderr)
        self.assertRegex(result.stderr, r"DELETE THE TOKEN relay-trial-\S+ of ")

    def test_a_terminal_that_is_gone_changes_nothing(self):
        """A message that cannot be written ends neither the decision which token lives, nor the wait for one that comes late."""
        for deaf in ("/dev/full", "pipe"):
            with self.subTest(deaf):
                result = self.run_it("--rotate", "--execute", deaf=deaf, store="silent", stored=True, tokens=[OLD])
                self.assertEqual((result.returncode, len(self.tokens), self.held), (0, 1, True))
                self.assertNotIn(OLD, self.tokens)
                result = self.run_it("--execute", deaf=deaf, signal=True)
                self.assertEqual((result.returncode, self.tokens), (143, []))
                self.assertEqual(self.kinds()[-5:], ["MINT", "DELETE", "SLEEP", "MADE", "DELETE"])

    def test_a_signal_while_openbao_has_the_token(self):
        """After it has stored the token, or given it back, and before the script knows: the signal does nothing. After that it ends the
        script again, and the token that is stored lives."""
        for args, more in ((("--execute",), {}), (("--rotate", "--execute"), {"stored": True, "tokens": [OLD]})):
            for at, code in (("STORE", 0), ("READ", 0), *([("DELETE", 143)] if more else [])):
                with self.subTest(args, at=at):
                    result = self.run_it(*args, interrupted={at: "TERM"}, **more)
                    self.assertEqual((result.returncode, len(self.tokens), self.held), (code, 1, True), result.stderr)
                    self.assertNotIn(OLD, self.tokens)
        # The answer is lost as well: what OpenBao holds decides, and a later Ctrl+C ends the script as ever.
        result = self.run_it("--rotate", "--execute", interrupted={"STORE": "TERM", "DELETE": "INT"}, store="silent", stored=True, tokens=[OLD])
        self.assertEqual((result.returncode, len(self.tokens), self.held), (130, 1, True), result.stderr)
        self.assertNotIn(OLD, self.tokens)
        self.assertIn("OpenBao did not say that it took the token. Reading what it holds", result.stderr)
        self.assertTrue(result.stdout.startswith(f"stored in OpenBao af/{DOC}, field {FIELD}: "), result.stdout)
        # OpenBao holds another token than the new one: the new one goes, and the older one lives.
        result = self.run_it("--rotate", "--execute", interrupted={"STORE": "TERM", "READ": "INT"}, store="refuses", stored=True, tokens=[OLD])
        self.assertEqual((result.returncode, self.tokens, self.held), (1, [OLD], True), result.stderr)

    def test_what_openbao_holds_is_read_before_an_old_token_is_deleted(self):
        result = self.run_it("--rotate", "--execute", stored=True, tokens=[OLD], store="refuses")
        self.assertEqual((result.returncode, self.tokens), (1, [OLD]), result.stderr)
        self.assertIn("OpenBao does not give back the new token", result.stderr)
        self.assertIn(f"OpenBao af/{DOC} can hold it.", result.stderr)

    def test_a_token_that_openbao_took_is_not_deleted_when_it_cannot_be_read(self):
        for args, more, tokens in ((("--execute",), {}, 1), (("--rotate", "--execute"), {"stored": True, "tokens": [OLD]}, 2)):
            for store in ("unread", "other"):
                with self.subTest(args, store=store):
                    result = self.run_it(*args, store=store, **more)
                    self.assertEqual((result.returncode, self.kinds()[-2:], len(self.tokens)), (1, ["STORE", "READ"], tokens), result.stderr)
                    self.assertEqual(self.held, store == "unread")
                    self.assertIn("Nothing is deleted: run --rotate --execute", result.stderr)

    def test_an_answer_of_openbao_that_is_lost_changes_nothing(self):
        for args, more in ((("--execute",), {}), (("--rotate", "--execute"), {"stored": True, "tokens": [OLD]})):
            result = self.run_it(*args, store="silent", **more)
            self.assertEqual((result.returncode, len(self.tokens), self.held), (0, 1, True), result.stderr)
            self.assertIn("did not say that it took the token", result.stderr)

    def test_a_name_that_is_taken_is_left_alone(self):
        result = self.run_it("--execute", taken=True)
        self.assertEqual((result.returncode, self.kinds()[-1], len(self.tokens)), (1, "LAST", 1), result.stderr)

    def test_a_repository_that_is_not_ready_gets_no_token(self):
        for preset, asked in (("relay-trial-create.ops", 1), ("relay-trial.ops", 2)):
            result = self.run_it("--execute", ops={preset: 4})
            self.assertEqual((result.returncode, self.kinds()[4:]), (1, ["OPS"] * asked))
            self.assertIn("exit 4 of the owner operation", result.stderr)

    def test_a_rotation_deletes_the_old_tokens_after_the_new_one_is_stored(self):
        result = self.run_it("--rotate", "--execute", stored=True, tokens=[OLD, "relay-trial-1-2"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.kinds(), ["VERSION", "ACCOUNT", "LAST", "MINT", "ASK", "ASK", "ASK", "STORE", "READ", "DELETE", "TOKENS"])
        self.assertTrue(self.calls[7].startswith(f"STORE kv put -cas=1 -mount=af {DOC} {FIELD}=- right "), self.calls[7])
        self.assertEqual((len(self.tokens), self.held), (1, True))
        self.assertRegex(self.tokens[0], r"^relay-trial-\d{14}-\d+$")
        result = self.run_it("--rotate", "--execute", stored=True, tokens=[OLD], own="no\n401")
        self.assertEqual((result.returncode, self.tokens, self.held), (1, [OLD], True))

    def test_two_runs_at_the_same_time_leave_one_token_and_openbao_holds_it(self):
        """The other one goes from its begin to its end before the named call of this one."""
        rotate = ("--rotate", "--execute")
        for at, code in (("VERSION", 0), ("ACCOUNT", 1), ("LAST", 1), ("MINT", 1), ("ASK", 1), ("STORE", 1), ("READ", 1), ("DELETE", 1), ("TOKENS", 1)):
            with self.subTest(at):
                result = self.run_it(*rotate, stored=True, tokens=[OLD], meanwhile=[at, *rotate])
                other, said = json.loads((self.dir / "other").read_text())
                self.assertEqual((other, result.returncode), (0, code), said + result.stderr)
                self.assertEqual((len(self.tokens), self.held), (1, True))
        first = ("--bot-exists", "--execute")
        result = self.run_it(*first, meanwhile=["MINT", *first])
        self.assertEqual((json.loads((self.dir / "other").read_text())[0], result.returncode, len(self.tokens), self.held), (0, 1, 1, True))

    def test_a_revoke_beside_a_rotation(self):
        """As the runbook says it: before the other run makes its token, it comes too early."""
        for at, code, tokens in (("MINT", 0, 1), ("ASK", 1, 0), ("STORE", 1, 0), ("TOKENS", 1, 0)):
            with self.subTest(at):
                result = self.run_it("--rotate", "--execute", stored=True, tokens=[OLD], meanwhile=[at, "--revoke", "--execute"])
                self.assertEqual(json.loads((self.dir / "other").read_text())[0], 0)
                self.assertEqual((result.returncode, len(self.tokens)), (code, tokens), result.stderr)
                self.assertEqual("is deleted already" in result.stderr, at in ("STORE", "TOKENS"))

    def test_a_first_run_says_so_when_the_bot_has_other_tokens(self):
        result = self.run_it("--bot-exists", "--execute", tokens=[OLD])
        self.assertEqual(result.returncode, 1)
        self.assertIn("other tokens too", result.stderr)

    def test_the_stop_button_needs_only_the_database(self):
        result = self.run_it("--revoke", "--execute", stored=True, tokens=["a", "b"], login=2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.kinds(), self.tokens), (["WHOSE", "DELETE", "TOKENS"], []))
        for down in ("WHOSE", "DELETE"):
            result = self.run_it("--revoke", "--execute", tokens=["a"], database_down=[down])
            self.assertEqual((result.returncode, self.tokens), (1, ["a"]), result.stderr)

    def test_the_stop_button_works_in_every_state_of_the_account(self):
        change = 'update "user" set {} where id = 3'
        states = (change.format("is_restricted = 'false'"), change.format("is_admin = 'true'"), change.format("is_active = 'false'"),
                  change.format("prohibit_login = 'true'"), "insert into team_user values (3)", "insert into public_key values (3)",
                  "insert into collaboration values (3, 1, 3)", "insert into repository values (4, 3, 'x', 100)",
                  "alter table \"user\" add full_name text default 'Somebody Else'")
        for strange in (*([state] for state in states), states):  # each alone, and all at once
            with self.subTest(strange):
                result = self.run_it("--revoke", "--execute", tokens=[OLD, "whose"], also=[*strange])
                self.assertEqual((result.returncode, self.tokens), (0, []), result.stderr)

    def test_an_address_that_changes_meanwhile_hides_no_token(self):
        """The number of the account that was looked at counts, for the stop button and for a new token that does not pass."""
        change = "update \"user\" set email = 'somebody@example.invalid' where id = 3"
        for args, more, code, kinds in ((("--revoke", "--execute"), {"tokens": [OLD, "whose"], "somebody": {"DELETE": change}}, 0, ["WHOSE", "DELETE", "TOKENS"]),
                                        (("--execute",), {"foreign": own(push=False), "somebody": {"ASK": change}}, 1, ["MINT", "ASK", "ASK", "ASK", "DELETE"])):
            with self.subTest(args):
                result = self.run_it(*args, **more)
                self.assertEqual((result.returncode, self.tokens, self.kinds()[-len(kinds):]), (code, [], kinds), result.stderr)
                self.assertEqual(self.forge('select email from "user" where id = 3'), [("somebody@example.invalid",)])

    def test_the_stop_button_leaves_the_account_of_somebody_else_alone(self):
        """Another address is another account. The one command that it prints is for a person who has looked."""
        for address in ("somebody@example.invalid", "", f"{BOT}@example.invalid"):
            with self.subTest(address):
                other = f"update \"user\" set email = '{address}' where id = 3"
                result = self.run_it("--revoke", "--execute", tokens=[OLD, "whose"], also=[other])
                self.assertEqual((result.returncode, self.kinds(), self.tokens), (2, ["WHOSE"], [OLD, "whose"]), result.stderr)
                self.assertIn("Nothing was deleted", result.stderr)
                by_hand, = re.findall(r"^  kubectl --context admin@ai -n databases exec db-1 -c postgres -- psql -U postgres -d gitea -c '(.*)'$",
                                      result.stderr, re.M)
                self.forge(by_hand)
                self.assertEqual(self.forge("select uid from access_token"), [(2,)])
        result = self.run_it("--revoke", "--execute", account=False)
        self.assertEqual((result.returncode, self.kinds()), (2, ["WHOSE"]), result.stderr)
        self.assertNotIn("kubectl", result.stderr)


class TheLoginFile(WithFakes):
    """The runbook's own block, as it stands there: from OpenBao into a file for relay's program, and the file is gone afterwards."""

    def test_the_look_without_a_login_has_none(self):
        block, = re.findall(r"^```bash\nREPORT=.*\n((?:.*\\\n)*.* --check\)\n)```$", PAGE.read_text(encoding="utf-8"), re.M)
        for login in LOGINS:
            self.assertEqual(self.start(["-c", block], env={"REPORT": "/none/report.json", **login}).returncode, 0)
            self.assertEqual(self.calls, ["CHECK scripts/report-to-pr.mjs"])

    def test_only_the_program_has_it_and_it_is_gone_however_that_ends(self):
        block, = re.findall(r"^```bash\n(\(\n.*?^\)\n)", PAGE.read_text(encoding="utf-8"), re.M | re.S)
        for scenario, status, login in (*(({}, 0, login) for login in LOGINS), ({"node": 1}, 1, {}), ({"killed": True}, 143, {})):
            with self.subTest(scenario, login=login):
                result = self.start(["-x", "-c", block], before=[ACCOUNT, TOKEN.format(OLD)], stored=True,
                                    env={"REPORT": "/none/report.json", **login}, **scenario)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertNotRegex(result.stdout + result.stderr, "of-the-operator|of-an-older-login")
                self.assertEqual(self.calls[0], f"READ kv get -mount=af -field={FIELD} {DOC}")
                found = re.fullmatch(rf"NODE scripts/report-to-pr\.mjs {REPO} (/dev/shm/relay-trial\.\w+) 0o600 right", self.calls[1])
                self.assertTrue(found, self.calls)
                self.assertFalse(Path(found[1]).exists())
        result = self.start(["-c", block], env={"REPORT": "/none/report.json"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([call.split()[0] for call in self.calls], ["READ"])
        self.assertEqual(list(Path("/dev/shm").glob("relay-trial.*")), [])


class WhatItMakes(unittest.TestCase):
    def test_the_names_are_the_same_everywhere(self):
        script, page, credentials = (path.read_text(encoding="utf-8") for path in (SCRIPT, PAGE, CREDENTIALS))
        self.assertIn(f"\nBOT={BOT} REPO={REPO} DOC={DOC} FIELD={FIELD}\nSCOPES={SCOPES}\n", script)
        for words in (f"| `{BOT}` |", f"| `{REPO}` |", f"the scope `{SCOPES}` and no other. OpenBao `af/{DOC}`, field `{FIELD}`",
                      f"u.lower_name = '{BOT}'", "o.lower_name = '{}' and r.lower_name = '{}'".format(*REPO.split("/")), f"--repository {REPO} ",
                      f"gitea admin user delete --username {BOT}\n", f"bao kv metadata delete -mount=af {DOC}`"):
            self.assertIn(words, page)
        row, = (line for line in credentials.splitlines() if line.startswith(f"| `{BOT}` |"))
        for words in (f"(`{SCOPES}` only)", f"`af/{DOC}` field `{FIELD}`", f"`{REPO}`", "`docs/runbooks/relay-trial.md`"):
            self.assertIn(words, row)
        self.assertIn("\n| `relay-trial-create.ops`, then `relay-trial.ops`, run by `scripts/relay_trial_bot.sh` after it has created the bot | ", credentials)

    def test_the_presets(self):
        create, lines = ([line for line in (PRESETS / f"{name}.ops").read_text(encoding="utf-8").splitlines()
                          if line.startswith("# scopes:") or not line.startswith("#")] for name in ("relay-trial-create", "relay-trial"))
        # A repository that is there is not the script's: the one file stops at it, and the other makes none.
        self.assertEqual(create, ["# scopes: write:organization,write:repository", "POST /orgs/cchifor/repos relay-trial-create.json 201"])
        self.assertEqual(lines, [
            "# scopes: write:repository",
            f"PATCH /repos/{REPO} relay-trial-settings.json 200",
            f"POST /repos/{REPO}/branch_protections relay-trial-protection.json 201,403",
            f"PATCH /repos/{REPO}/branch_protections/main relay-trial-protection.json 200",
            f"PUT /repos/{REPO}/collaborators/{BOT} relay-trial-collaborator.json 204"])
        body = {name: json.loads((PRESETS / f"relay-trial-{name}.json").read_text(encoding="utf-8"))
                for name in ("create", "settings", "protection", "collaborator")}
        self.assertEqual((body["create"]["name"], body["create"]["private"]), (REPO.split("/")[1], True))
        self.assertIs(body["settings"]["private"], True)
        # A workflow file in an agent's branch would run on the estate's own runners.
        self.assertIs(body["settings"]["has_actions"], False)
        merges = {name: value for name, value in body["settings"].items() if name.startswith("allow_")}
        self.assertEqual([name for name, value in merges.items() if value], ["allow_squash_merge"])
        # The token reads back what came of each, and of the two others.
        script = SCRIPT.read_text(encoding="utf-8")
        for name, value in {**merges, "private": True, "has_actions": False}.items():
            self.assertRegex(script, rf" {name}={value}\b")
        rule = body["protection"]
        self.assertEqual((rule["rule_name"], rule["enable_push"], rule["enable_force_push"]), ("main", False, False))
        self.assertEqual((rule["enable_merge_whitelist"], rule["merge_whitelist_usernames"]), (True, ["chifor"]))
        # A PATCH leaves what it does not name as it is (owner-credentials.md, "What the call sends, and what it must not touch").
        self.assertEqual((rule["merge_whitelist_teams"], rule["unprotected_file_patterns"], rule["enable_bypass_allowlist"]), ([], "", False))
        self.assertEqual(body["collaborator"], {"permission": "write"})
        for path in PRESETS.glob("relay-trial*"):
            self.assertNotIn(b"\r", path.read_bytes(), path)

    def test_the_real_helper_takes_the_presets(self):
        if os.name == "nt":
            self.skipTest("runs in Linux")
        with tempfile.TemporaryDirectory() as empty:
            for name in ("kubectl", "curl"):
                Path(empty, name).write_text("#!/bin/sh\necho CALLED >&2; exit 99\n")
                Path(empty, name).chmod(0o755)
            for name, calls, scopes in (("relay-trial-create", 1, "write:organization,write:repository"), ("relay-trial", 4, "write:repository")):
                result = subprocess.run(["bash", str(ROOT / "scripts/gitea-owner-op.sh"), str(PRESETS / f"{name}.ops")], text=True, timeout=60,
                                        env={**os.environ, "PATH": f"{empty}:{os.environ['PATH']}"}, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("CALLED", result.stderr)
                self.assertIn(f": {calls} call(s) ", result.stdout)
                self.assertRegex(result.stdout, re.compile(rf", scopes {scopes}$", re.M))


if __name__ == "__main__":
    unittest.main()
