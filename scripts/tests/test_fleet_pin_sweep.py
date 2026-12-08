"""scripts/fleet-pin-sweep.sh and scripts/fleet_pin_sweep.py: the W8 fleet-pin hold's detective sweep (ailab#2191).

One model of platform (World: main's first-parent history after the frozen point, the merged PRs, raw files at a
commit, the commits API's ancestry answers, and a content-addressed registry.chifor.me) answers both levels:
  - the driver tests feed fleet_pin_sweep.step()'s read requests from it directly;
  - the script tests run fleet-pin-sweep.sh with fake `git` and `curl` first on PATH (the fakes of
    test_gitea_owner_merge.py), whose responder answers from the same model, pickled. Nothing leaves the process.
"""
import hashlib
import importlib.util
import json
import os
import pathlib
import pickle
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest

from test_fleet_pin_hold import (AFTER, BEFORE, FROZEN, I_AFTER, I_BEFORE, OLD, REG, VALUES, VALUES_BASE, WORKER,
                                 WORKER_BASE, D1, hold, values_pin, worker_pin)
from test_gitea_owner_merge import FAKE_CURL, FAKE_GIT, WS_TOKEN

TESTS = pathlib.Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("fleet_pin_sweep", TESTS.parent / "fleet_pin_sweep.py")
sweep_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sweep_mod)
hold_mod = sweep_mod.hold
SCRIPT = str(TESTS.parent / "fleet-pin-sweep.sh")
BASH = shutil.which("bash")
API = "/repos/cchifor/platform"


def sha_of(name):
    return hashlib.sha1(name.encode()).hexdigest()


class World:
    """platform as the sweep reads it. Each merge() puts a PR's merge commit on top of main."""

    def __init__(self, hold_doc, root=FROZEN):
        self.hold, self.root, self.main = hold_doc, root, root
        self.commits = []      # newest first, as the commits API lists them
        self.pulls = {}        # merge commit -> the merged PR
        self.prs = {}          # number -> (PR, files)
        self.raw = {}          # (ref, path) -> text
        self.ancestors = {OLD, BEFORE}  # pin commits that are ancestors of FROZEN
        self.registry = dict(REG.bodies)  # registry.chifor.me: path -> body
        self.own = {}          # commit -> its own changed files (GET /git/commits/<sha>?files=true)
        self.fail = set()      # path fragments whose read fails with HTTP 502
        self.reads = []

    def reach(self, sha):
        """Every commit reachable from SHA (the commits before the root are not modelled)."""
        parents = {c["sha"]: [p["sha"] for p in c["parents"]] for c in self.commits}
        seen, todo = set(), [sha]
        while todo:
            c = todo.pop()
            if c not in seen:
                seen.add(c)
                todo.extend(parents.get(c, []))
        return seen

    def merge(self, number, changes, unmapped=False, title=None, extra=()):
        """CHANGES: [(path, text before, text merged)], and the PR head's text when it differs (a branch merged
        while behind main): (path, before, merged, at the PR head). EXTRA: changes the merge commit makes that its
        PR does not list (a direct push marked as the PR's manual merge): (path, before, merged)."""
        first, prhead, m = self.main, sha_of(f"head-{number}"), sha_of(f"merge-{number}")
        # the commit's own files, as Gitea lists them against its first parent
        self.own[m] = [{"filename": c[0], "status": "added" if c[1] is None else "modified"}
                       for c in list(changes) + list(extra) if c[1] != c[2]]
        for path, before, merged in extra:
            self.raw[(first, path)], self.raw[(m, path)] = before, merged
        self.commits[:0] = [{"sha": m, "parents": [{"sha": first}, {"sha": prhead}]},
                            {"sha": prhead, "parents": [{"sha": sha_of(f"branch-point-{number}")}]}]
        self.main = m
        pr = {"number": number, "title": title or f"deploy: change {number}", "merged": True, "state": "closed",
              "head": {"sha": prhead}, "merge_base": sha_of(f"branch-point-{number}"), "changed_files": len(changes),
              "merge_commit_sha": m}
        files = [{"filename": c[0], "status": "changed",
                  "raw_url": f"https://git.chifor.me/cchifor/platform/raw/commit/{prhead}/{c[0]}"} for c in changes]
        self.prs[number] = (pr, files)
        if not unmapped:
            self.pulls[m] = pr
        for change in changes:
            path, before, merged = change[:3]
            if self.raw.get((first, path), before) != before:
                raise AssertionError(f"{path} before #{number} is not what the previous merge left on main")
            self.raw[(first, path)], self.raw[(m, path)] = before, merged
            self.raw[(prhead, path)] = change[3] if len(change) > 3 else merged
        return m

    def answer(self, kind, path):
        self.reads.append(f"{kind} {path}")
        if any(frag in path for frag in self.fail):
            return None, "HTTP 502"
        if kind == "REG":
            body = self.registry.get(path)
            return (body, None) if body is not None else (None, "HTTP 404")
        if path == hold_mod.HOLD_READ:
            return json.dumps(self.hold), None
        if path == f"{API}/branches/main":
            return json.dumps({"name": "main", "commit": {"id": self.main}}), None
        m = re.fullmatch(re.escape(API) + r"/commits/([0-9a-f]{40})/pull", path)
        if m:
            pr = self.pulls.get(m.group(1))
            return (json.dumps(pr), None) if pr else (None, "HTTP 404")
        m = re.fullmatch(re.escape(API) + r"/git/commits/([0-9a-f]{40})\?stat=false&verification=false&files=true", path)
        if m:
            files = self.own.get(m.group(1))
            return (json.dumps({"sha": m.group(1), "files": files}), None) if files is not None else (None, "HTTP 404")
        m = re.fullmatch(re.escape(API) + r"/pulls/(\d+)(/files)?", path)
        if m and int(m.group(1)) in self.prs:
            pr, files = self.prs[int(m.group(1))]
            return json.dumps(files if m.group(2) else pr), None
        if path.startswith(f"{API}/raw/"):
            name, _, ref = path[len(API) + 5:].partition("?ref=")
            text = self.raw.get((ref, name))
            return (text, None) if text is not None else (None, "HTTP 404")
        if path.startswith(f"{API}/commits?"):
            q = dict(kv.split("=", 1) for kv in path.split("?", 1)[1].split("&"))
            known = self.reach(self.main) | {self.root}
            if q["sha"] not in known | self.ancestors | {AFTER}:
                return None, "HTTP 404"
            if q.get("limit") == "1":  # an ancestry question: is sha `not`, or an ancestor of it?
                if q["not"] == self.main:  # the sweep's own SINCE
                    return json.dumps([] if q["sha"] in known else [{"sha": q["sha"]}]), None
                return json.dumps([] if q["sha"] in self.ancestors or q["sha"] == q["not"] else [{"sha": q["sha"]}]), None
            if q["sha"] == self.main:  # the range main..not, newest first
                gone = self.reach(q["not"])
                return json.dumps([c for c in self.commits if c["sha"] not in gone]), None
            raise AssertionError(f"unexpected range {path}")
        raise AssertionError(f"unexpected read {kind} {path}")


def held_change(sha=AFTER, digest=I_AFTER):
    return (WORKER, WORKER_BASE, WORKER_BASE.replace(worker_pin(D1, OLD), worker_pin(digest, sha)))


def clean_change():
    return (VALUES, VALUES_BASE, VALUES_BASE.replace("  replicas: 1", "  replicas: 2"))


class SweepDriverTest(unittest.TestCase):
    def run_sweep(self, world, since=None):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        for _ in range(40):
            out = sweep_mod.step(d, since)
            if not out[0].startswith(sweep_mod.REQUESTS):
                self.assertTrue(out[-1].startswith("EXIT "), out)
                return out[:-1], int(out[-1].split()[1])
            for line in out:
                kind, name, path = line.split(" ", 2)
                body, err = world.answer(kind, path)
                data = (err or body).encode() if isinstance(err or body, str) else body
                with open(os.path.join(d, name + (".failed" if err else "")), "wb") as f:
                    f.write(data)
        self.fail("no report after 40 passes")

    def test_clean_held_allowed_and_designated_merges(self):
        allow = [{"sha": AFTER, "reason": "W7-compatible fix", "approved": "2026-12-08 owner"}]
        w = World(hold(fleet_pin_pr=14, allow=[]))
        m11 = w.merge(11, [clean_change()])
        m12 = w.merge(12, [held_change()])
        after11 = clean_change()[2]  # the designated W8 fleet pin: past the frozen point, and verified
        w.merge(14, [(VALUES, after11, after11.replace(values_pin(D1, OLD), values_pin(I_AFTER, AFTER)))])
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 1, lines)
        self.assertTrue(lines[0].startswith(f"SWEEP ailab#2191 is ACTIVE: 3 commit(s) on platform main after {FROZEN}"),
                        lines)
        self.assertTrue(lines[1].startswith(f"OK #11 {m11[:12]} deploy: change 11:"), lines[1])
        self.assertIn("the PR changes no fleet pin line", lines[1])
        self.assertTrue(lines[2].startswith(f"HELD #12 {m12[:12]} deploy: change 12:"), lines[2])
        self.assertIn(f"{WORKER}:3 sha-{AFTER} is not frozen_main or an ancestor of it", lines[2])
        self.assertIn("rule: while the hold is active", lines[2])
        self.assertTrue(lines[3].startswith("OK #14 "), lines[3])
        self.assertIn("#14 is the designated W8 fleet-pin PR", lines[3])
        self.assertIn("1 in the W8 fleet pin", lines[3])
        self.assertEqual(lines[4], "SUMMARY 2 OK, 1 not OK")
        # the same pin, allow-listed, passes
        w.hold = hold(fleet_pin_pr=14, allow=allow)
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 0, lines)
        self.assertIn("1 allow-listed", lines[2])
        self.assertEqual(lines[-1], "SUMMARY 3 OK, 0 not OK")

    def test_the_designated_pr_still_needs_its_digests_verified(self):
        w = World(hold(fleet_pin_pr=14))
        w.merge(14, [held_change(sha=AFTER, digest=I_BEFORE)])
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 1)
        self.assertIn(f"revision={BEFORE}, not the provenance sha-{AFTER}", lines[1])

    def test_a_failed_read_fails_closed_and_the_other_merges_are_still_judged(self):
        w = World(hold())
        w.merge(11, [clean_change()])
        m12 = w.merge(12, [held_change(sha=BEFORE, digest=I_BEFORE)])
        w.fail.add(f"?ref={m12}")
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 1, lines)
        self.assertTrue(lines[1].startswith("OK #11 "), lines)
        self.assertTrue(lines[2].startswith("READFAIL #12 "), lines)
        self.assertIn("HTTP 502", lines[2])
        for frag in ("w8-fleet-pin-hold.json", "/branches/main", f"not={FROZEN}&"):
            w2 = World(hold())
            w2.merge(11, [clean_change()])
            w2.fail.add(frag)
            lines, code = self.run_sweep(w2)
            self.assertEqual(code, 1, (frag, lines))
            self.assertTrue(lines[0].startswith("READFAIL "), (frag, lines))

    def test_judges_what_the_merge_put_on_main_not_the_stale_branch(self):
        # The branch was cut before main gained a pin of another service; the merge keeps it. Against the PR head
        # that newer pin would look removed; against the merge commit only the PR's own change is there.
        newer = VALUES_BASE + "web:\n" + values_pin(I_BEFORE, BEFORE) + "\n"
        w = World(hold())
        m = w.merge(11, [(VALUES, newer, newer.replace("  replicas: 1", "  replicas: 2"),
                          VALUES_BASE.replace("  replicas: 1", "  replicas: 2"))])
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 0, lines)
        self.assertIn("the PR changes no fleet pin line", lines[1])
        raw = [r for r in w.reads if f"{API}/raw/" in r]
        self.assertTrue(raw and all(r.endswith((f"?ref={m}", f"?ref={FROZEN}")) for r in raw), raw)

    def test_a_main_commit_without_a_merged_pr_is_unmapped(self):
        w = World(hold())
        m = w.merge(11, [held_change()], unmapped=True)
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 1)
        self.assertTrue(lines[1].startswith(f"UNMAPPED {m}: no merged platform PR"), lines)

    def test_a_commit_whose_pr_was_merged_as_another_commit_is_unmapped(self):
        # reviewer-codex on #2207: GET /commits/<sha>/pull proves an association, not that this commit IS the merge.
        w = World(hold())
        m11 = w.merge(11, [clean_change()])
        m12 = w.merge(12, [(WORKER, WORKER_BASE, WORKER_BASE.replace("    - name: x", "    - name: y"))])
        w.pulls[m12] = w.prs[11][0]  # the lookup answers PR #11, which was merged as m11
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 1, lines)
        self.assertTrue(lines[1].startswith(f"OK #11 {m11[:12]} "), lines)
        self.assertEqual(lines[2], f"UNMAPPED {m12}: the commit's PR #11 is merged as {m11}, so this main commit is "
                                   "not its merge; judge it by hand")
        self.assertEqual(lines[-1], "SUMMARY 1 OK, 1 not OK")
        self.assertFalse([r for r in w.reads if f"?ref={m12}" in r], "nothing of PR #11 is judged against m12")

    def test_a_commit_whose_pr_is_not_merged_is_unmapped(self):
        w = World(hold())
        m = w.merge(11, [held_change()])
        w.pulls[m] = dict(w.prs[11][0], merged=False, state="open", merge_commit_sha=None)
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 1, lines)
        self.assertEqual(lines[1], f"UNMAPPED {m}: the commit's PR #11 is not merged, so this main commit is not its "
                                   "merge; judge it by hand")
        self.assertFalse([r for r in w.reads if "/pulls/11" in r], "an unmerged PR is not judged")

    def test_a_commit_that_changes_files_outside_its_pr_is_held(self):
        # reviewer-claude on #2207: "mark as manually merged" can attach a directly pushed commit to a benign PR
        # (merge_commit_sha matches). The commit's own files are judged, and any file its PR does not list holds it.
        w = World(hold())
        m = w.merge(11, [clean_change()], extra=[held_change()])
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 1, lines)
        self.assertTrue(lines[1].startswith(f"HELD #11 {m[:12]} deploy: change 11: rule: commit changes files outside "
                                            f"its PR ({WORKER}), so it is not that PR's merge alone"), lines[1])
        self.assertIn(f"{WORKER}:3 sha-{AFTER} is not frozen_main or an ancestor of it", lines[1])  # its pin, judged
        self.assertEqual(lines[-1], "SUMMARY 0 OK, 1 not OK")
        # an extra file with nothing held in it is still held: the commit is not the PR's merge alone
        w = World(hold())
        w.merge(11, [clean_change()], extra=[held_change(sha=BEFORE, digest=I_BEFORE)])
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 1, lines)
        self.assertIn("rule: commit changes files outside its PR", lines[1])
        self.assertIn("1 before the frozen point", lines[1])

    def test_a_merge_whose_files_are_its_prs_is_judged_over_its_own_files(self):
        w = World(hold())
        m = w.merge(11, [clean_change(), held_change(sha=BEFORE, digest=I_BEFORE)])
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 0, lines)
        self.assertTrue(lines[1].startswith(f"OK #11 {m[:12]} "), lines)
        self.assertIn(f"GET {API}/git/commits/{m}?stat=false&verification=false&files=true", w.reads)
        self.assertNotIn("outside its PR", lines[1])

    def test_the_fleet_pin_pr_exemption_does_not_cover_files_outside_the_pr(self):
        w = World(hold(fleet_pin_pr=11))
        w.merge(11, [held_change()])  # the designated PR's own post-freeze pin: exempt
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 0, lines)
        self.assertIn("1 in the W8 fleet pin", lines[1])
        w = World(hold(fleet_pin_pr=11))
        w.merge(11, [held_change()],  # the same PR, but its merge commit also changes ailab.yaml
                extra=[(VALUES, VALUES_BASE, VALUES_BASE.replace("  replicas: 1", "  replicas: 3"))])
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 1, lines)
        self.assertIn(f"rule: commit changes files outside its PR ({VALUES})", lines[1])
        self.assertNotIn("#11 is the designated W8 fleet-pin PR", lines[1])  # the exemption is withheld
        self.assertIn(f"{WORKER}:3 sha-{AFTER} is not frozen_main or an ancestor of it", lines[1])

    def test_each_merge_is_judged_in_its_own_place(self):
        w = World(hold())
        m11 = w.merge(11, [clean_change()])
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        for _ in range(40):
            out = sweep_mod.step(d)
            if not out[0].startswith(sweep_mod.REQUESTS):
                break
            for line in out:
                kind, name, path = line.split(" ", 2)
                body, err = w.answer(kind, path)
                with open(os.path.join(d, name + (".failed" if err else "")), "wb") as f:
                    f.write(((err or body).encode() if isinstance(err or body, str) else body))
        self.assertEqual(sorted(e for e in os.listdir(d) if os.path.isdir(os.path.join(d, e))), [f"pr-11-{m11}"])

    def test_the_report_is_utf8_whatever_the_console_code_page(self):
        # Windows Python writes a pipe in the ANSI code page: a PR title outside it must not crash the report.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "hold.json"), "w", encoding="utf-8") as f:
            json.dump(dict(hold("armed"), record="ailab#2191 → W8"), f)
        for script, args in (("fleet_pin_sweep.py", [d]), ("fleet_pin_hold.py", [d, "7", "a" * 40])):
            r = subprocess.run([sys.executable, str(TESTS.parent / script), *args], capture_output=True,
                               env=dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONUTF8="0"), timeout=60)
            self.assertEqual(r.returncode, 0, (script, r.stderr))
            self.assertIn("ailab#2191 → W8 is armed", r.stdout.decode("utf-8"), script)

    def test_an_inactive_record_sweeps_nothing(self):
        for state in ("armed", "released"):
            w = World(hold(state))
            w.merge(11, [held_change()])
            lines, code = self.run_sweep(w)
            self.assertEqual((lines, code), ([f"OFF ailab#2191 is {state}: nothing to sweep"], 0))
            self.assertEqual(w.reads, [f"GET {hold_mod.HOLD_READ}"])

    def test_nothing_merged_since_the_frozen_point(self):
        lines, code = self.run_sweep(World(hold()))
        self.assertEqual(code, 0)
        self.assertEqual(lines, [f"SWEEP ailab#2191 is ACTIVE: 0 commit(s) on platform main after {FROZEN}, up to "
                                 f"{FROZEN}", "SUMMARY 0 OK, 0 not OK"])

    def test_since_moves_the_start_and_must_be_on_main(self):
        w = World(hold())
        m11 = w.merge(11, [held_change()])
        w.merge(12, [clean_change()])
        lines, code = self.run_sweep(w, since=m11)  # starts after the held merge
        self.assertEqual(code, 0, lines)
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[1].startswith("OK #12 "), lines)
        lines, code = self.run_sweep(w, since=sha_of("head-11"))  # a branch commit: not on main's first parents
        self.assertEqual(code, 1)
        self.assertIn("main's first-parent history does not reach", lines[0])
        lines, code = self.run_sweep(w, since="c" * 40)  # not an ancestor of main
        self.assertEqual(code, 1)

    def test_a_malformed_record_fails_closed(self):
        w = World(dict(hold(), frozen_main="not-a-sha"))
        lines, code = self.run_sweep(w)
        self.assertEqual(code, 1)
        self.assertTrue(lines[0].startswith("ERROR scripts/owner-ops/w8-fleet-pin-hold.json on ailab main is "
                                            "malformed"), lines)


RESPOND = textwrap.dedent("""\
    import json, os, pickle, re, sys
    sys.path.insert(0, os.environ["FAKE_TESTS"])
    D = os.environ["FAKE_DIR"]
    with open(os.path.join(D, "world.pkl"), "rb") as f:
        W = pickle.load(f)
    url, hdrs = os.environ["FAKE_URL"], os.environ.get("FAKE_HEADERS", "")
    method = os.environ["FAKE_METHOD"]
    with open(os.path.join(D, "events"), "a", encoding="utf-8") as f:
        f.write(f"{method} {'auth' if 'Authorization' in hdrs else 'anon'} {url}\\n")
    def reply(code, body):
        sys.stdout.write(f"{code}\\n")
        sys.stdout.write(body.decode() if isinstance(body, bytes) else body)
        sys.exit(0)
    if method != "GET":
        reply(405, "{}")
    if url.startswith("https://registry.chifor.me/"):
        if "Authorization" in hdrs:
            reply(400, '{"message": "a credential was sent to the registry"}')
        body, err = W.answer("REG", url[len("https://registry.chifor.me"):])
    else:
        if f"Authorization: token {os.environ['FAKE_WS']}" not in hdrs:
            reply(401, '{"message": "invalid token"}')
        path = url.split("/api/v1", 1)[1]
        if path == "/user":
            reply(200, '{"login": "workstation-bot", "is_admin": false}')
        m = re.search(r"[?&]limit=50&page=(\\d+)$", path)
        if m:
            path = path[:m.start()]
            body, err = W.answer("PAGES", path)
            if not err and m.group(1) != "1":
                body = "[]"
        else:
            body, err = W.answer("GET", path)
    reply(int(err.split()[1]), "{}") if err else reply(200, body)
    """)


@unittest.skipIf(BASH is None, "bash not available")
class SweepScriptTest(unittest.TestCase):
    """fleet-pin-sweep.sh end to end, against fakes; the harness proves bash resolves curl and git to them."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin, self.dir = os.path.join(self.tmp, "bin"), os.path.join(self.tmp, "fake")
        os.makedirs(self.bin)
        os.makedirs(self.dir)
        for name, src in (("git", FAKE_GIT), ("curl", FAKE_CURL)):
            p = os.path.join(self.bin, name)
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(src)
            os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        with open(os.path.join(self.dir, "respond.py"), "w", encoding="utf-8", newline="\n") as f:
            f.write(RESPOND)
        for name in ("argv.git", "argv.curl", "events"):
            open(os.path.join(self.dir, name), "w").close()

    def env(self):
        e = dict(os.environ)
        e["PATH"] = self.bin + os.pathsep + e["PATH"]
        e.update(FAKE_DIR=self.dir.replace("\\", "/"), FAKE_PY=sys.executable.replace("\\", "/"),
                 FAKE_TESTS=str(TESTS), FAKE_WS=WS_TOKEN, GIT_CONFIG_NOSYSTEM="1",
                 GIT_CONFIG_GLOBAL=os.path.join(self.tmp, "no-such-gitconfig"))
        for proxy in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            e[proxy] = "http://127.0.0.1:9"
        e.pop("NO_PROXY", None)
        e.pop("no_proxy", None)
        return e

    def run_script(self, world, *args):
        with open(os.path.join(self.dir, "world.pkl"), "wb") as f:
            pickle.dump(world, f)
        e = self.env()
        probe = ('for t in curl git; do p=$(command -v "$t") || p="<none>"; '
                 'if command -v cygpath >/dev/null 2>&1 && [ "$p" != "<none>" ]; then p=$(cygpath -m "$p"); fi; '
                 'echo "$t=$p"; done')
        tools = dict(line.split("=", 1) for line in subprocess.run(
            [BASH, "-c", probe], capture_output=True, text=True, env=e, timeout=30).stdout.splitlines() if "=" in line)
        for t in ("curl", "git"):
            got = os.path.normcase(os.path.normpath(os.path.dirname(tools.get(t, ""))))
            if got != os.path.normcase(os.path.normpath(self.bin)):
                raise RuntimeError(f"{t} resolves to {tools.get(t)}, not the fake: refusing to run the script")
        return subprocess.run([BASH, SCRIPT, *args], capture_output=True, text=True, env=e, timeout=300)

    def events(self):
        with open(os.path.join(self.dir, "events"), encoding="utf-8") as f:
            return f.read().splitlines()

    def test_a_held_merge_exits_1_with_its_line_and_only_reads_were_made(self):
        w = World(hold())
        w.merge(11, [clean_change()])
        w.merge(12, [held_change()])
        r = self.run_script(w)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        out = r.stdout.splitlines()
        self.assertTrue(out[0].startswith("SWEEP ailab#2191 is ACTIVE: 2 commit(s)"), out)
        self.assertTrue(out[1].startswith("OK #11 "), out)
        self.assertTrue(out[2].startswith("HELD #12 "), out)
        self.assertIn(f"{WORKER}:3 sha-{AFTER} is not frozen_main or an ancestor of it", out[2])
        self.assertEqual(out[-1], "SUMMARY 1 OK, 1 not OK")
        self.assertNotIn("EXIT", r.stdout)
        ev = self.events()
        self.assertTrue(ev and all(e.startswith(("GET auth https://git.chifor.me/api/v1/",
                                                 "GET anon https://registry.chifor.me/v2/")) for e in ev), ev)
        self.assertTrue([e for e in ev if "registry.chifor.me" in e], "the digest was verified")
        for argv in open(os.path.join(self.dir, "argv.curl"), encoding="utf-8").read().splitlines():
            self.assertTrue(argv.startswith("-q ") and "--proto =https" in argv and "--max-redirs 0" in argv, argv)
            self.assertNotIn(WS_TOKEN, argv)

    def test_all_clean_exits_0_and_an_inactive_record_exits_0(self):
        w = World(hold())
        w.merge(11, [clean_change()])
        r = self.run_script(w)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1], "SUMMARY 1 OK, 0 not OK")
        w = World(hold("armed"))
        r = self.run_script(w)
        self.assertEqual((r.returncode, r.stdout), (0, "OFF ailab#2191 is armed: nothing to sweep\n"),
                         r.stderr)

    def test_a_read_failure_exits_1(self):
        w = World(hold())
        w.merge(11, [held_change(sha=BEFORE, digest=I_BEFORE)])
        w.registry = {}  # the registry cannot confirm the digest: that pin is held, fail closed
        r = self.run_script(w)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("HELD #11 ", r.stdout)
        self.assertIn("did not serve strive/workflow manifests/", r.stdout)
        w = World(hold())
        w.merge(11, [clean_change()])
        w.fail.add("/branches/main")
        r = self.run_script(w)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith("READFAIL GET /repos/cchifor/platform/branches/main: HTTP 502"), r.stdout)

    def test_bad_arguments_exit_2_without_a_read(self):
        for args in (("--since",), ("--since", "abc"), ("--since", "A" * 40), ("extra",)):
            r = self.run_script(World(hold()), *args)
            self.assertEqual(r.returncode, 2, (args, r.stdout, r.stderr))
        self.assertEqual(self.events(), [])


if __name__ == "__main__":
    unittest.main()
