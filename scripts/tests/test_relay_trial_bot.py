"""scripts/relay_trial_bot.sh and the commands of its runbook against fakes: kubectl, bao, curl, node and the owner operation.
Nothing real is called."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/relay_trial_bot.sh"
PRESETS = ROOT / "scripts/owner-ops"
PAGE = ROOT / "docs/runbooks/relay-trial.md"
CREDENTIALS = ROOT / "docs/runbooks/owner-credentials.md"

# The names stand in the script, in the paths of the preset and in two pages. This is the place that holds them together.
BOT, REPO, DOC, FIELD, SCOPES = "relay-trial-bot", "cchifor/relay-trial", "relay-agents/forge-relay-trial", "token", "write:repository"
TOOLS = ("kubectl", "bao", "curl", "node")

FAKE = r'''#!@PYTHON@
"""One fake for five tools: it does what the scenario says and writes down each call and what came on stdin."""
import json, os, re, signal, sys
tool, args = os.path.basename(sys.argv[0]), sys.argv[1:]
D = os.environ["FAKE_DIR"]
SC = json.load(open(D + "/scenario.json"))
state = json.load(open(D + "/state.json"))
TOKEN = SC["token"]
def log(*what):
    with open(D + "/calls", "a") as f: f.write(" ".join(what) + "\n")
def done(code=0, out=""):
    json.dump(state, open(D + "/state.json", "w"))
    sys.stdout.write(out); sys.exit(code)
line = " ".join(args)
if TOKEN in line or any(TOKEN in v for v in os.environ.values()): log("LEAK", tool)
if tool == "gitea-owner-op.sh":
    log("OPS", line); done(SC.get("ops", 0))
if tool == "bao":
    if args[:2] == ["token", "lookup"]: done(SC.get("login", 0))
    if args[:3] == ["kv", "metadata", "get"]:
        if SC.get("bao_down"): done(2, "connection refused\n")
        done(0, "version 1\n") if state["stored"] else done(2, "No value found at af/metadata/x\n")
    if args[:2] == ["kv", "get"]:
        log("READ", line); done(0, TOKEN) if state["stored"] else done(2)
    value = sys.stdin.read()
    log("STORE", line, "right" if value == TOKEN else "WRONG")
    if SC.get("store_fails"): done(1)
    state["stored"] = True; done()
if tool == "curl":
    head, path = sys.stdin.read(), args[-1].split("/repos/")[1]
    log("ASK", path, "with" if head == f"Authorization: token {TOKEN}\n" else "WITHOUT")
    if path == "@REPO@":
        done(0, SC.get("own", '{"private": true, "has_actions": false, "permissions": {"admin": false, "push": true, "pull": true}}\n200'))
    if path == "@REPO@/branches/main":
        done(0, SC.get("main", '{"name": "main", "protected": true, "user_can_push": false, "user_can_merge": false}\n200'))
    done(0, SC.get("foreign", '{"message": "not found"}\n404'))
if tool == "node":
    file = args[args.index("--login-file") + 1]
    log("NODE", args[0], args[args.index("--repository") + 1], file, oct(os.stat(file).st_mode & 0o777),
        "right" if open(file).read() == TOKEN else "WRONG", "ADMIN" if "BAO_TOKEN" in os.environ else "alone")
    if SC.get("killed"): os.kill(os.getppid(), signal.SIGTERM)
    done(SC.get("node", 0))
if " get pod" in " " + line:
    done(0, "pod/db-1\n" if "infra-pg" in line else "pod/forge-1\n")
if "admin user create" in line:
    log("CREATE", line)
    print("generated random password is 'nobody-reads-this'")
    done(1 if SC.get("exists") else 0)
if "generate-access-token" in line:
    name = args[args.index("--token-name") + 1]
    log("MINT", args[args.index("--username") + 1], args[args.index("--scopes") + 1], line.split(" -- ")[1].split(" gitea ")[0])
    state["tokens"].append(name)
    done(SC.get("mint", 0), SC.get("minted", TOKEN) + "\r\n")
if "psql" in line:
    sql = sys.stdin.read().strip()
    log("SQL", sql)
    if sql.startswith("delete"):
        if SC.get("delete_fails"): done(1)
        condition = sql.split(" and ", 1)[1]
        name = (re.search(r"'([^']+)'", condition) or [None, None])[1]
        state["tokens"] = [t for t in state["tokens"] if condition != "true;" and (t == name) == ("<>" in condition)]
        done()
    done(0, "".join(t + "\n" for t in state["tokens"]))
log("UNKNOWN", tool, line); done(99)
'''


def own(admin="false", push="true", private="true", actions="false"):
    return f'{{"private": {private}, "has_actions": {actions}, "permissions": {{"admin": {admin}, "push": {push}, "pull": true}}}}\n200'


@unittest.skipIf(os.name == "nt", "runs in Linux")
class WithFakes(unittest.TestCase):
    token = "ab" * 20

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

    def start(self, command, stored, tokens, scenario, **more):
        (self.dir / "scenario.json").write_text(json.dumps({"token": self.token, **scenario}))
        (self.dir / "state.json").write_text(json.dumps({"stored": stored, "tokens": list(tokens)}))
        (self.dir / "calls").write_text("")
        env = {"PATH": f"{self.dir / 'bin'}:{os.environ['PATH']}", "FAKE_DIR": str(self.dir), "HOME": str(self.dir), **more}
        found = subprocess.run(["bash", "-c", "command -v " + " ".join(TOOLS)], env=env, capture_output=True, text=True).stdout
        self.assertEqual(found.split(), [str(self.dir / "bin" / name) for name in TOOLS])
        result = subprocess.run(["bash", *command], env=env, capture_output=True, text=True, timeout=60)
        self.calls = (self.dir / "calls").read_text().splitlines()
        self.state = json.loads((self.dir / "state.json").read_text())
        self.assertNotIn(self.token, result.stdout + result.stderr)
        self.assertFalse([c for c in self.calls if c.startswith(("LEAK", "UNKNOWN")) or "WITHOUT" in c or "WRONG" in c], self.calls)
        return result


class TrialBot(WithFakes):
    def run_it(self, *args, stored=False, tokens=(), **scenario):
        return self.start([str(self.script), *args], stored, tokens, scenario)

    def kinds(self):
        return [call.split()[0] for call in self.calls]

    def test_without_execute_it_calls_nothing(self):
        for mode in ((), ("--bot-exists",), ("--rotate",), ("--revoke",)):
            result = self.run_it(*mode)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("DRY RUN", result.stdout)
            self.assertEqual(self.calls, [] if mode in (("--rotate",), ("--revoke",)) else ["OPS scripts/owner-ops/relay-trial.ops"])

    def test_wrong_words_are_refused(self):
        for args in (("--rotate", "--revoke"), ("--yes",), ("--execute", "x")):
            self.assertEqual(self.run_it(*args).returncode, 2)
            self.assertEqual(self.calls, [])

    def test_the_first_run(self):
        result = self.run_it("--execute")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.kinds(), ["CREATE", "OPS", "MINT", "ASK", "ASK", "ASK", "STORE", "SQL"])
        self.assertIn("--restricted", self.calls[0])
        self.assertIn(f"--username {BOT} ", self.calls[0])
        self.assertEqual(self.calls[1], "OPS scripts/owner-ops/relay-trial.ops --execute")
        # The program in the forge's pod has its own end, before kubectl's: else it could make the token after its name was deleted.
        self.assertEqual(self.calls[2], f"MINT {BOT} {SCOPES} timeout -k 5 30")
        self.assertEqual([call.split()[1] for call in self.calls[3:6]], [REPO, f"{REPO}/branches/main", "cchifor/ailab"])
        self.assertEqual(self.calls[6], f"STORE kv put -cas=0 -mount=af {DOC} {FIELD}=- right")
        self.assertEqual(len(self.state["tokens"]), 1)
        self.assertRegex(result.stdout, rf"(?m)^created {BOT} at \d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIn(f"{BOT} has this one token, relay-trial-", result.stdout)
        self.assertNotIn("nobody-reads-this", result.stdout + result.stderr)

    def test_an_account_that_exists_is_not_taken_over(self):
        result = self.run_it("--execute", exists=True)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.kinds(), ["CREATE"])
        self.assertNotIn("nobody-reads-this", result.stdout + result.stderr)
        result = self.run_it("--bot-exists", "--execute", exists=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("CREATE", self.kinds())

    def test_a_token_that_exists_is_not_replaced_by_the_way(self):
        for mode in ((), ("--bot-exists",)):
            self.assertEqual(self.run_it(*mode, "--execute", stored=True).returncode, 2)
            self.assertEqual(self.calls, [])
        self.assertEqual(self.run_it("--rotate", "--execute").returncode, 2)
        self.assertEqual(self.calls, [])

    def test_an_answer_that_is_not_clear_stops_it(self):
        self.assertNotEqual(self.run_it("--execute", bao_down=True).returncode, 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.run_it("--execute", login=2).returncode, 2)
        self.assertEqual(self.calls, [])

    def test_a_token_that_does_not_pass_is_deleted_and_never_stored(self):
        main = '{"protected": %s, "user_can_push": %s, "user_can_merge": %s}\n200'
        for scenario in ({"mint": 1}, {"minted": "Command error"}, {"own": own(admin="true")}, {"own": own(push="false")},
                         {"own": own(private="false")}, {"own": own(actions="true")}, {"own": "no\n401"}, {"own": "{}\n200"},
                         {"main": main % ("false", "true", "true")}, {"main": main % ("true", "true", "false")},
                         {"main": main % ("true", "false", "true")}, {"main": "\n404"}, {"foreign": own(push="false")},
                         {"foreign": "\n000"}):
            with self.subTest(scenario):
                result = self.run_it("--execute", **scenario)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertNotIn("STORE", self.kinds())
                self.assertEqual(self.state["tokens"], [])
                self.assertIn("is deleted again", result.stderr)
        result = self.run_it("--execute", store_fails=True)
        self.assertEqual((result.returncode, self.state["tokens"]), (1, []))
        result = self.run_it("--execute", store_fails=True, delete_fails=True)
        self.assertIn("DELETE THE TOKEN", result.stderr)

    def test_a_repository_that_is_not_ready_gets_no_token(self):
        result = self.run_it("--execute", ops=4)
        self.assertEqual(result.returncode, 1)
        self.assertIn("exit 4 of the owner operation", result.stderr)
        self.assertNotIn("MINT", self.kinds())

    def test_a_rotation_deletes_the_old_tokens_after_the_new_one_is_stored(self):
        result = self.run_it("--rotate", "--execute", stored=True, tokens=["old", "older"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.kinds(), ["MINT", "ASK", "ASK", "ASK", "STORE", "SQL", "SQL"])
        self.assertEqual(self.calls[4], f"STORE kv patch -mount=af {DOC} {FIELD}=- right")
        self.assertEqual(len(self.state["tokens"]), 1)
        self.assertRegex(self.state["tokens"][0], r"^relay-trial-\d{14}-\d+$")
        result = self.run_it("--rotate", "--execute", stored=True, tokens=["old"], own="no\n401")
        self.assertEqual((result.returncode, self.state["tokens"]), (1, ["old"]))

    def test_a_first_run_says_so_when_the_bot_has_other_tokens(self):
        result = self.run_it("--bot-exists", "--execute", tokens=["whose"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("other tokens too", result.stderr)

    def test_the_stop_button_needs_only_the_database(self):
        result = self.run_it("--revoke", "--execute", stored=True, tokens=["a", "b"], login=2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.kinds(), self.state["tokens"]), (["SQL", "SQL"], []))
        self.assertEqual(self.run_it("--revoke", "--execute", tokens=["a"], delete_fails=True).returncode, 1)


class TheLoginFile(WithFakes):
    """The runbook's own block, as it stands there: from OpenBao into a file for relay's program, and the file is gone afterwards."""

    def test_only_the_program_has_it_and_it_is_gone_however_that_ends(self):
        block, = re.findall(r"^```bash\n(\(\n.*?^\)\n)", PAGE.read_text(encoding="utf-8"), re.M | re.S)
        for scenario, status in (({}, 0), ({"node": 1}, 1), ({"killed": True}, 143)):
            with self.subTest(scenario):
                result = self.start(["-c", block], True, [], scenario, REPORT="/none/report.json", BAO_TOKEN="of-the-operator")
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(self.calls[0], f"READ kv get -mount=af -field={FIELD} {DOC}")
                found = re.fullmatch(rf"NODE scripts/report-to-pr\.mjs {REPO} (/dev/shm/relay-trial\.\w+) 0o600 right alone", self.calls[1])
                self.assertTrue(found, self.calls)
                self.assertFalse(Path(found[1]).exists())
        result = self.start(["-c", block], False, [], {}, REPORT="/none/report.json")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([call.split()[0] for call in self.calls], ["READ"])
        self.assertEqual(list(Path("/dev/shm").glob("relay-trial.*")), [])


class WhatItMakes(unittest.TestCase):
    def test_the_names_are_the_same_everywhere(self):
        script, page, credentials = (path.read_text(encoding="utf-8") for path in (SCRIPT, PAGE, CREDENTIALS))
        self.assertIn(f"\nBOT={BOT} REPO={REPO} DOC={DOC} FIELD={FIELD}\nSCOPES={SCOPES}\n", script)
        for words in (f"| `{BOT}` |", f"| `{REPO}` |", f"the scope `{SCOPES}` and no other. OpenBao `af/{DOC}`, field `{FIELD}`",
                      f"u.lower_name = '{BOT}'", f"`{BOT}@noreply.git.chifor.me, ", f"--repository {REPO} ",
                      f"gitea admin user delete --username {BOT}\n", f"bao kv metadata delete -mount=af {DOC}`"):
            self.assertIn(words, page)
        row, = (line for line in credentials.splitlines() if line.startswith(f"| `{BOT}` |"))
        for words in (f"(`{SCOPES}` only)", f"`af/{DOC}` field `{FIELD}`", f"`{REPO}`", "`docs/runbooks/relay-trial.md`"):
            self.assertIn(words, row)
        self.assertIn("\n| `relay-trial.ops`, run by `scripts/relay_trial_bot.sh` after it has created the bot | ", credentials)

    def test_the_preset(self):
        lines = [line for line in (PRESETS / "relay-trial.ops").read_text(encoding="utf-8").splitlines()
                 if line.startswith("# scopes:") or not line.startswith("#")]
        self.assertEqual(lines, [
            "# scopes: write:organization,write:repository",
            "POST /orgs/cchifor/repos relay-trial-create.json 201,409",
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
        self.assertEqual([name for name, value in body["settings"].items() if name.startswith("allow_") and value], ["allow_squash_merge"])
        rule = body["protection"]
        self.assertEqual((rule["rule_name"], rule["enable_push"], rule["enable_force_push"]), ("main", False, False))
        self.assertEqual((rule["enable_merge_whitelist"], rule["merge_whitelist_usernames"]), (True, ["chifor"]))
        self.assertEqual(body["collaborator"], {"permission": "write"})
        for path in PRESETS.glob("relay-trial*"):
            self.assertNotIn(b"\r", path.read_bytes(), path)

    def test_the_real_helper_takes_the_preset(self):
        if os.name == "nt":
            self.skipTest("runs in Linux")
        with tempfile.TemporaryDirectory() as empty:
            for name in ("kubectl", "curl"):
                Path(empty, name).write_text("#!/bin/sh\necho CALLED >&2; exit 99\n")
                Path(empty, name).chmod(0o755)
            result = subprocess.run(["bash", str(ROOT / "scripts/gitea-owner-op.sh"), str(PRESETS / "relay-trial.ops")],
                                    env={**os.environ, "PATH": f"{empty}:{os.environ['PATH']}"}, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("CALLED", result.stderr)
        self.assertIn("5 call(s)", result.stdout)
        self.assertRegex(result.stdout, re.compile(r"scopes write:organization,write:repository$", re.M))


if __name__ == "__main__":
    unittest.main()
