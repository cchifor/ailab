"""The step of .gitea/workflows/script-tests.yaml that runs every module of this directory, each in its own process.

    python3 -m unittest scripts.tests.test_script_tests_workflow -v

The step's own text is run here, with bash, in a small checkout with made-up modules. No network, no other program.
"""
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest

if os.name != "nt":
    import pty

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".gitea/workflows/script-tests.yaml"
DOCUMENT = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
STEP = next(step["run"] for step in DOCUMENT["jobs"]["tests"]["steps"] if step.get("name") == "Script unit tests")
# The modules that the offline check of the Relay agent leaves to this step.
LEFT_TO_IT = re.search(r"(?m)^there=\(\n([^)]*)\n\)$", (ROOT / "scripts/relay-agent-offline-check.sh").read_text(encoding="utf-8"))[1].split()
CASE = "import os, pathlib, signal, time, unittest\n\n\nclass Case(unittest.TestCase):\n"
GOOD = CASE + "    def test_one(self):\n        pass\n\n    def test_two(self):\n        pass\n"
SKIPPED = CASE + "    @classmethod\n    def setUpClass(cls):\n        raise unittest.SkipTest('not here')\n\n    def test_one(self):\n        pass\n"
NOTED = CASE + """    def test_one(self):
        with open("order", "a") as order:
            order.write("begin %s\\n" % pathlib.Path(__file__).stem)
        with open("order", "a") as order:
            order.write("end %s\\n" % pathlib.Path(__file__).stem)
"""
MEETS = CASE + """    def test_one(self):
        pathlib.Path(pathlib.Path(__file__).stem).touch()
        end = time.monotonic() + 60
        while len(list(pathlib.Path().glob("test_meets_*"))) < 2:
            self.assertLess(time.monotonic(), end, "no other module runs beside this one")
            time.sleep(0.01)
        self.assertEqual(len(pathlib.Path("order").read_text().splitlines()), LINES, "a module of `alone` had not ended")
"""
KILLS_ITS_SHELL = CASE + """    def test_one(self):
        above = os.getppid()  # `timeout`; the shell started the process that started it
        for _ in range(2):
            above = int(pathlib.Path("/proc/%d/stat" % above).read_text().rpartition(")")[2].split()[1])
        os.kill(above, signal.SIGKILL)
"""
WAITS = CASE + """    def test_one(self):
        end = time.monotonic() + 60
        while not pathlib.Path("the_queued_one_ran").exists():
            self.assertLess(time.monotonic(), end, "nothing took the place of the module that failed")
            time.sleep(0.01)
"""
INNER = CASE + "    def test_one(self):\n        os.write(2, b'\\nRan 9 tests in 0.001s\\n\\nOK\\n')\n"
LEAVES = CASE.replace("signal, ", "signal, subprocess, ") + """    def test_one(self):
        child = subprocess.Popen(["sh", "-c", "trap '' TERM; exec sleep 100"])
        pathlib.Path("begun").write_text("%d %d" % (os.getpid(), child.pid))
        pathlib.Path("begun").rename("running")
"""
HANGS = LEAVES + "        time.sleep(100)\n"
RED = {  # what a module does -> what its log must say of it
    "fails": (CASE + "    def test_one(self):\n        self.fail('a made-up reason')\n", "a made-up reason"),
    "cannot_be_imported": ("import there_is_no_such_module\n", "there_is_no_such_module"),
    "is_killed": (CASE + "    def test_one(self):\n        os.kill(os.getpid(), signal.SIGKILL)\n", "test_one"),
    "ends_the_process": (CASE + "    def test_one(self):\n        os._exit(0)\n", "test_one"),
    "ends_the_process_after_a_good_inner_run": (INNER + "        os._exit(0)\n", "Ran 9 tests in 0.001s\n\nOK\n"),
    "fails_and_then_ends_with_0": (CASE.replace("signal, ", "signal, atexit, ") + "    def test_one(self):\n"
                                   "        atexit.register(os._exit, 0)\n        self.fail('a made-up reason')\n", "a made-up reason"),
    "has_no_test": ("import unittest\n", "Ran 0 tests"),
}


def named(variable):
    """The modules that the step names in one of its lists."""
    return re.search(rf'(?m)^{variable}="([^"]+)"$', STEP)[1].split()


def runs(pid):
    try:
        return pathlib.Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


class Names(unittest.TestCase):
    def test_the_check_keeps_its_name(self):
        """`script-tests / script unit tests`: whoever waits for a check of another name waits for ever."""
        self.assertEqual(DOCUMENT["name"], "script-tests")
        self.assertEqual({key: (job["name"], "strategy" in job) for key, job in DOCUMENT["jobs"].items()},
                         {"tests": ("script unit tests", False)})

    def test_a_merge_does_not_cancel_the_run_of_the_commit_before_it(self):
        """The forge counts a cancelled run as failed, and a host release needs a green one on exactly its commit."""
        expression = re.fullmatch(r"script-tests-\$\{\{ (.+) \}\}", DOCUMENT["concurrency"]["group"])[1]

        def group(event, ref, sha):  # `&&` and `||` give one of their two sides there, as `and` and `or` do here
            github = types.SimpleNamespace(event_name=event, ref=ref, sha=sha)
            return eval(expression.replace("&&", "and").replace("||", "or"), {"github": github})

        def pull_request(number, sha):
            return group("pull_request", f"refs/pull/{number}/head", sha)

        self.assertEqual(DOCUMENT[True]["push"], {"branches": ["main"]}, "a push is always one of main")  # `on` is True in YAML 1.1
        self.assertNotEqual(group("push", "refs/heads/main", "1" * 40), group("push", "refs/heads/main", "2" * 40))
        self.assertIs(DOCUMENT["concurrency"]["cancel-in-progress"], True)
        self.assertEqual(pull_request(7, "1" * 40), pull_request(7, "2" * 40), "a new push still cancels the run before it")
        self.assertNotEqual(pull_request(7, "1" * 40), pull_request(8, "1" * 40))

    def test_every_name_in_a_list_is_a_module(self):
        for variable in ("alone", "slow"):
            for module in named(variable):
                self.assertTrue((ROOT / f"scripts/tests/{module}.py").is_file(), f"{variable} names {module}")

    def test_no_module_is_where_the_step_does_not_look(self):
        """The step lists only this directory. `unittest discover` also goes into a package below it, once for each module."""
        self.assertEqual(list((ROOT / "scripts/tests").glob("*/__init__.py")), [])

    def test_a_module_that_makes_files_in_the_checkout_runs_alone(self):
        """Others list the checkout and walk through it: a file that goes away meanwhile fails them now and then.

        One call is let through, in `scratch` of test_relay_agent_release_manifests, which comes with the infrastructure of the Relay
        agent VMs. It makes its directory in the checkout only with RELAY_AGENT_KUSTOMIZE=docker, for a container that need not see this
        machine's /tmp. That is for a step of manifests.yaml that comes with the module. In script-tests nothing sets it, so here the
        module makes nothing in the checkout. With another condition, or a second place, the module is no exception any more. In `alone`
        it needs none: then it is a module like every other one."""
        makes = re.compile(r"(?:TemporaryDirectory|NamedTemporaryFile|mkdtemp|mkstemp)\([^)]*\bdir=(?:str\()?(?:ROOT|REPO|HERE)\b")
        exception = "test_relay_agent_release_manifests"
        condition = ('\nKUSTOMIZE = (["docker"] if os.environ.get("RELAY_AGENT_KUSTOMIZE") == "docker" else\n'
                     '             ["kustomize", "build"] if shutil.which("kustomize") else\n'
                     '             ["kubectl", "kustomize"] if shutil.which("kubectl") else None)\n')
        call = ("\n    return tempfile.TemporaryDirectory"  # in two parts, or the search finds this file
                '(prefix=".relay-agent-render-", dir=ROOT if KUSTOMIZE == ["docker"] else None)\n')
        excepted = exception not in named("alone")
        if excepted:
            self.assertNotIn("RELAY_AGENT_KUSTOMIZE", WORKFLOW.read_text(encoding="utf-8"), f"with it {exception} has to run alone")
            # The step runs this module with the same environment as that one, so this sees what came another way than through the file.
            self.assertNotEqual(os.environ.get("RELAY_AGENT_KUSTOMIZE"), "docker", f"with it {exception} has to run alone")
        found = set()
        for path in (ROOT / "scripts/tests").glob("test_*.py"):
            text = path.read_text(encoding="utf-8")
            if excepted and path.stem == exception:
                advice = f"{exception} may run beside the others only with these two, each once:\n{condition}{call}\nOtherwise put it into `alone`."
                self.assertEqual((text.count(condition), text.count(call)), (1, 1), advice)
                # Any other line that names a directory, or does more with KUSTOMIZE than compare it or hand it on.
                others = re.findall(r"(?m)^.*(?:\bdir=|\bKUSTOMIZE\b(?! == |, )).*$", text.replace(condition, "\n").replace(call, "\n"))
                self.assertEqual(others, [], advice)
            elif makes.search(text):
                found.add(path.stem)
        self.assertLessEqual(found, set(named("alone")))
        self.assertTrue(found, "the pattern finds none any more")


@unittest.skipIf(os.name == "nt" or not all(map(shutil.which, ("bash", "xargs", "setpriv", "timeout"))), "needs bash, xargs, setpriv and timeout")
class Step(unittest.TestCase):
    def setUp(self):
        self.checkout = pathlib.Path(tempfile.mkdtemp(prefix="script-tests-step-"))
        self.addCleanup(shutil.rmtree, self.checkout, True)
        (self.checkout / "scripts/tests").mkdir(parents=True)
        (self.checkout / "bin").mkdir()
        (self.checkout / "bin/python3").symlink_to(sys.executable)
        (self.checkout / "tmp").mkdir()
        for variable, text in (("alone", NOTED), ("slow", GOOD)):
            for module in named(variable):
                self.module(module, text)

    def module(self, name, text):
        (self.checkout / f"scripts/tests/{name}.py").write_text(text, encoding="utf-8")

    def environment(self):
        return {**os.environ, "PATH": f"{self.checkout / 'bin'}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(self.checkout / "tmp")}

    def assert_ended(self):
        """The module LEAVES or HANGS and the program it started: neither runs any more, within ten seconds."""
        pids = (self.checkout / "running").read_text().split()
        end = time.monotonic() + 10
        while left := [pid for pid in pids if runs(pid)]:
            if time.monotonic() > end:
                for pid in left:
                    os.kill(int(pid), signal.SIGKILL)
                self.fail(f"of the module and its child {pids}, {left} still ran")
            time.sleep(0.05)

    def run_step(self, step=STEP):
        with subprocess.Popen(["bash", "-c", step], cwd=self.checkout, env=self.environment(), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, start_new_session=True) as done:
            try:
                out, _ = done.communicate(timeout=120)
            except subprocess.TimeoutExpired:
                os.killpg(done.pid, signal.SIGKILL)  # with every module that still runs
                raise
        self.assertEqual(list((self.checkout / "tmp").iterdir()), [], "nothing is left behind")
        return done.returncode, out

    def test_every_module_runs_once_and_is_counted(self):
        good = [*(f"test_good_{number}" for number in range(8)), *LEFT_TO_IT]
        for module in good:
            self.module(module, GOOD)
        self.module("test_skipped", SKIPPED)
        self.module("test_inner", INNER.replace("os.write(2, b", "print("))  # in the log it comes after the module's own end
        self.module("test_leaves", LEAVES)
        code, out = self.run_step()
        self.assertEqual(code, 0, out)
        self.assert_ended()
        modules = sorted(path.stem for path in (self.checkout / "scripts/tests").glob("test_*.py"))
        self.assertEqual(sorted(re.findall(r"(?m)^ok (\S+) \d+s$", out)), modules, "one line for each, with its time")
        tests = len(named("alone")) + 2 * len(named("slow")) + 2 * len(good) + 2  # and not the nine that `test_inner` prints
        self.assertEqual(out.splitlines()[-1], f"{tests} tests in {len(modules)} modules")

    def test_a_module_without_a_good_end_makes_the_step_red(self):
        self.module("test_zz_good", GOOD)
        for name, (text, said) in RED.items():
            with self.subTest(name):
                self.module("test_red", text)
                code, out = self.run_step()
                self.assertEqual(code, 1, out)
                self.assertRegex(out, r"(?m)^FAILED test_red \d+s$")
                self.assertRegex(out, r"(?m)^ok test_zz_good \d+s$")
                log = out.partition("\n=== FAILED.test_red\n")[2]
                self.assertIn(said, log)
                self.assertNotIn("\n=== ", log, "the log of what failed is the last one")
                self.assertEqual(out.splitlines()[-1], "NOT OK: test_red")

    def test_a_module_that_waits_its_turn_still_runs_after_another_one_failed(self):
        """Every place but one is taken until the last module has run: it can only have the place of the one that failed."""
        extra, least, most = map(int, re.search(
            r'places=\$\(\( \$\(nproc\) \+ (\d+) \)\); \[ "\$places" -ge (\d+) \] \|\| places=\2; '
            r'\[ "\$places" -le (\d+) \] \|\| places=\3\n', STEP).groups())
        self.assertIn(' | xargs -n 1 -P "$places" ', STEP)
        self.assertGreater(least, len(named("slow")) + 1, "a place for the one that fails, and one for the rest")
        cpus = int(subprocess.run(["nproc"], capture_output=True, text=True, check=True).stdout)
        places = min(max(cpus + extra, least), most)
        for module in (*named("slow"), *(f"test_waits_{number}" for number in range(places - len(named("slow")) - 1))):
            self.module(module, WAITS + "#" * 900)
        self.module("test_red", RED["fails"][0] + "#" * 600)
        self.module("test_queued", CASE + "    def test_one(self):\n        pathlib.Path('the_queued_one_ran').touch()\n")
        code, out = self.run_step()
        self.assertEqual((code, re.findall(r"(?m)^NOT OK: (\S+)$", out)), (1, ["test_red"]), out)
        self.assertLess(out.index("\nFAILED test_red "), out.index("\nok test_queued "))

    def test_a_module_without_an_end_makes_the_step_red_and_its_log_names_the_test(self):
        limit = " timeout -k 30 1500 "
        self.assertEqual(STEP.count(limit), 1)
        self.module("test_red", HANGS)
        code, out = self.run_step(STEP.replace(limit, " timeout -k 1 10 "))
        self.assertEqual((code, re.findall(r"(?m)^NOT OK: (\S+)$", out)), (1, ["test_red"]), out)
        self.assertIn("test_one", out.partition("\n=== FAILED.test_red\n")[2])
        self.assert_ended()

    def test_a_cancelled_run_leaves_no_module_behind(self):
        """The runner gives the step a terminal and kills only its shell. The system then hangs up on what belongs to it."""
        self.module("test_hangs", HANGS.replace("trap '' TERM; ", ""))  # a child that ignores it goes on here
        shell, terminal = pty.fork()
        if not shell:
            try:
                os.chdir(self.checkout)
                os.execvpe("bash", ["bash", "-c", STEP], self.environment())
            finally:
                os._exit(127)
        self.addCleanup(os.close, terminal)
        end = time.monotonic() + 60
        while not (self.checkout / "running").exists() and time.monotonic() < end:
            time.sleep(0.05)
        os.kill(shell, signal.SIGKILL)
        os.waitpid(shell, 0)
        self.assert_ended()

    def test_a_list_of_modules_that_is_not_whole_makes_the_step_red(self):
        self.module("test_zz_good", GOOD)
        ls = self.checkout / "bin/ls"
        ls.write_text(f'#!/bin/sh\n{shutil.which("ls")} "$@" | grep -v test_zz_good\nexit 2\n', encoding="utf-8")
        ls.chmod(0o755)
        code, out = self.run_step()
        self.assertEqual(code, 2, out)

    def test_a_module_whose_shell_is_killed_too_is_named_with_every_one_that_never_began(self):
        """As when the machine runs out of memory: xargs then begins no other module."""
        module = named("alone")[0]
        self.module(module, KILLS_ITS_SHELL)
        code, out = self.run_step()
        self.assertEqual(code, 1, out)
        self.assertEqual(re.findall(r"(?m)^NOT OK: (\S+)$", out), named("alone"))

    def test_nothing_runs_beside_a_module_that_makes_files_in_the_checkout(self):
        for number in range(2):
            self.module(f"test_meets_{number}", MEETS.replace("LINES", str(2 * len(named("alone")))))
        code, out = self.run_step()
        self.assertEqual(code, 0, out)
        self.assertEqual((self.checkout / "order").read_text().splitlines(),
                         [f"{what} {module}" for module in named("alone") for what in ("begin", "end")])


if __name__ == "__main__":
    unittest.main()
