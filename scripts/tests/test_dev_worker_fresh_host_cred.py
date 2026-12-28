"""A fresh dev worker's first converge through tasks/openbao.yml (ansible role dev_worker, ADR 0020/0028).

    python3 -m unittest scripts.tests.test_dev_worker_fresh_host_cred -v

On 2026-12-28 the first converge of two new VMs (dev-worker-5 and dev-worker-6) stopped at "Check that the
vault is reachable under this host's own AppRole": it ran /usr/local/bin/cred, which the role installed
only further down. And once installed, `cred` reads the bao agent's sink token, which a fresh host
does not have until openbao_switch.yml first starts the agent. These tests hold:

- the cred helper is installed before every task that runs /usr/local/bin/cred, imported files included;
- the vault check defers ("deferred: ...", exit 0, `cred` never run) only on a host whose agent was never
  configured: no agent.hcl and no readable sink token. The probe is then skipped and the platform fact is
  false, so this run renders no platform stanza;
- everywhere else it still runs `cred list`, and an unreachable vault fails the play: an outage must never
  remove the platform stanzas from a working agent.hcl.

The check's shell is rendered from the task with jinja2 and run with bash against a stub cred and fixture
paths. Nothing here touches a vault or a host.
"""

import os
import pathlib
import re
import shlex
import subprocess
import tempfile
import unittest

import jinja2
import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
TASKS = REPO / "ansible/roles/dev_worker/tasks"
DEFAULTS = yaml.safe_load((REPO / "ansible/roles/dev_worker/defaults/main.yml").read_text(encoding="utf-8"))
CRED = "/usr/local/bin/cred"
CHECK = "Check that the vault is reachable under this host's own AppRole"
PROBE = "Probe this host's platform_* KV fields"
RECORD = "Record whether this host has its platform credentials yet"

ENV = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True, keep_trailing_newline=True)
ENV.filters["quote"] = lambda s: shlex.quote(str(s))  # ansible's `quote` is shlex.quote
ENV.filters["bool"] = lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
ENV.tests["succeeded"] = lambda r: not r.get("failed", False)  # ansible's `succeeded`: not failed
ENV.tests["search"] = lambda v, pat: re.search(pat, str(v)) is not None  # ansible's `search` test


def flatten(items):
    """Every task of a task list, block/rescue/always flattened, in file order."""
    out = []
    for t in items or []:
        out.append(t)
        for k in ("block", "rescue", "always"):
            out.extend(flatten(t.get(k)))
    return out


def tasks(name):
    return flatten(yaml.safe_load((TASKS / name).read_text(encoding="utf-8")))


def task(name, prefix):
    hits = [t for t in tasks(name) if str(t.get("name", "")).startswith(prefix)]
    assert len(hits) == 1, "%s has %d tasks named %r" % (name, len(hits), prefix)
    return hits[0]


def runs_cred(t, seen=()):
    """Does this task, or a task file it imports or includes, reference the cred helper?"""
    body = dict(t)
    body.pop("name", None)
    if CRED in yaml.safe_dump(body):
        return True
    for key in ("ansible.builtin.import_tasks", "ansible.builtin.include_tasks", "import_tasks", "include_tasks"):
        sub = t.get(key)
        if isinstance(sub, str) and sub not in seen and (TASKS / sub).exists():
            if any(runs_cred(x, seen + (sub,)) for x in tasks(sub)):
                return True
    return False


def is_cred_install(t):
    copy = t.get("ansible.builtin.copy") or {}
    return copy.get("src") == "cred" and copy.get("dest") == CRED


def when_list(t):
    w = t.get("when", [])
    return w if isinstance(w, list) else [w]


def holds(expr, **v):
    return ENV.from_string("{{ (" + expr + ") | bool }}").render(**v) == "True"


class CredHelperOrderTest(unittest.TestCase):
    def test_cred_is_installed_before_every_task_that_runs_it(self):
        ts = tasks("openbao.yml")
        installs = [i for i, t in enumerate(ts) if is_cred_install(t)]
        self.assertEqual(len(installs), 1, "openbao.yml must install %s exactly once" % CRED)
        users = [(i, t.get("name")) for i, t in enumerate(ts) if not is_cred_install(t) and runs_cred(t)]
        self.assertTrue(any(n == CHECK for _, n in users), "the vault check no longer runs %s?" % CRED)
        early = [n for i, n in users if i < installs[0]]
        self.assertEqual(early, [], "these tasks run %s before it is installed" % CRED)

    def test_the_install_is_unchanged(self):
        copy = next(t for t in tasks("openbao.yml") if is_cred_install(t))["ansible.builtin.copy"]
        self.assertEqual(copy, {"src": "cred", "dest": CRED, "owner": "root", "group": "root", "mode": "0755"})


class VaultCheckDeferralTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.check = task("openbao.yml", CHECK)
        # The agent's config is where openbao_switch.yml writes it; the check must look there.
        cls.hcl = task("openbao_switch.yml", "Lay down the bao agent config")["ansible.builtin.template"]["dest"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = pathlib.Path(self.tmp.name)
        self.fix_hcl, self.sink, self.calls = d / "agent.hcl", d / "sink-token", d / "cred-calls"
        stub = d / "cred"
        stub.write_text('#!/bin/sh\necho "$*" >>"$STUB_CALLS"\n[ "$1" = list ] || exit 2\n'
                        '[ -n "$STUB_VAULT_UP" ] || { echo "cred: vault unreachable" >&2; exit 1; }\n'
                        'printf "Keys\\n----\\ncommon\\n"\n', encoding="utf-8")
        stub.chmod(0o755)
        self.stub = str(stub)

    def run_check(self, hcl, sink, vault_up):
        if hcl:
            self.fix_hcl.write_text("vault { address = \"https://openbao.invalid:8200\" }\n", encoding="utf-8")
        if sink:
            self.sink.write_text("stub-sink", encoding="utf-8")
        sh = self.check["ansible.builtin.shell"]
        self.assertIn(self.hcl, sh, "the check does not look for the agent config at %s" % self.hcl)
        script = ENV.from_string(sh).render(dev_worker_openbao_sink_token=str(self.sink))
        script = script.replace(self.hcl, str(self.fix_hcl)).replace(CRED, self.stub)
        env = dict(os.environ, STUB_CALLS=str(self.calls), STUB_VAULT_UP="1" if vault_up else "")
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
        called = self.calls.exists() and self.calls.read_text(encoding="utf-8").strip() != ""
        return r.returncode, r.stdout, r.stderr, called

    def test_the_task_fails_closed(self):
        c = self.check
        self.assertEqual(c.get("register"), "dev_worker_cred_list")
        self.assertIs(c.get("check_mode"), False, "read-only: it must run in check mode too")
        self.assertIs(c.get("changed_when"), False)
        for k in ("failed_when", "ignore_errors", "when"):
            self.assertNotIn(k, c, "a non-zero exit must fail the play, on every host")

    def test_a_never_configured_agent_defers_without_running_cred(self):
        rc, out, err, called = self.run_check(hcl=False, sink=False, vault_up=False)
        self.assertEqual(rc, 0, (out, err))
        self.assertTrue(out.startswith("deferred: "), out)
        self.assertFalse(called, "cred has no sink token to read with on such a host")

    def test_an_existing_agent_config_still_fails_closed(self):
        for sink in (False, True):
            with self.subTest(sink_token=sink):
                self.calls.unlink(missing_ok=True)
                self.sink.unlink(missing_ok=True)
                rc, out, err, called = self.run_check(hcl=True, sink=sink, vault_up=False)
                self.assertNotEqual(rc, 0, "an unreachable vault must fail the play (%r)" % out)
                self.assertTrue(called and not out.startswith("deferred"), (out, err))

    def test_a_readable_sink_token_without_agent_config_still_fails_closed(self):
        rc, out, err, called = self.run_check(hcl=False, sink=True, vault_up=False)
        self.assertNotEqual(rc, 0, out)
        self.assertTrue(called, "a host with a sink token has a running agent: ask the vault")

    def test_a_reachable_vault_is_listed(self):
        for hcl, sink in ((True, True), (True, False), (False, True)):
            with self.subTest(agent_hcl=hcl, sink_token=sink):
                for p in (self.calls, self.sink, self.fix_hcl):
                    p.unlink(missing_ok=True)
                rc, out, err, called = self.run_check(hcl=hcl, sink=sink, vault_up=True)
                self.assertEqual(rc, 0, err)
                self.assertTrue(called and out.startswith("Keys"), out)

    def test_the_sink_token_is_the_one_cred_reads(self):
        cred_sink = re.search(r"CRED_TOKEN_FILE:-([^}]+)\}", (REPO / "ansible/roles/dev_worker/files/cred")
                              .read_text(encoding="utf-8")).group(1)
        self.assertEqual(DEFAULTS["dev_worker_openbao_sink_token"], cred_sink)
        self.assertIn("dev_worker_openbao_sink_token", self.check["ansible.builtin.shell"])


class DeferredProbeTest(unittest.TestCase):
    """A deferred check skips the probe and leaves the platform fact false; a real list still probes."""

    def test_the_probe_is_skipped_when_the_check_deferred(self):
        probe = task("openbao.yml", PROBE)
        self.assertIs(probe.get("check_mode"), False)
        deferred = {"rc": 0, "failed": False, "stdout": "deferred: the bao agent has never been configured"}
        listed = {"rc": 0, "failed": False, "stdout": "Keys\n----\ncommon"}
        cond = " and ".join("(%s)" % w for w in when_list(probe))
        self.assertFalse(holds(cond, dev_worker_cred_list=deferred), "the probe must not run on a deferred check")
        self.assertTrue(holds(cond, dev_worker_cred_list=listed), "the probe must run after a real list")

    def test_a_skipped_probe_records_no_platform_fields(self):
        expr = task("openbao.yml", RECORD)["ansible.builtin.set_fact"]["dev_worker_platform_fields_present"]
        skipped = {"changed": False, "skipped": True, "skip_reason": "Conditional result was False"}
        self.assertEqual(ENV.from_string(expr).render(dev_worker_platform_probe=skipped).strip(), "False")
        self.assertEqual(ENV.from_string(expr).render(dev_worker_platform_probe={"rc": 0}).strip(), "True")


if __name__ == "__main__":
    unittest.main()
