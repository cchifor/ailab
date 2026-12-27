#!/usr/bin/env python3
"""What the owner-only list begins to protect is what was reviewed (scripts/relay_agent_final_cut.py).

Offline: the forge and the cluster are stand-ins. That the bootstrap asks before the first token is held by
scripts/tests/test-relay-agent-owner-bootstrap.sh, section 4b."""
import contextlib
import io
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_final_cut as cut  # noqa: E402
import relay_agent_merge_rule as gate  # noqa: E402

TOKEN = "CANARYforgeTOKEN0123456789abcdef0123456789"
RULE = {"enable_merge_whitelist": True, "merge_whitelist_usernames": ["reviewer-claude", "reviewer-codex", "chifor"],
        "enable_approvals_whitelist": True, "approvals_whitelist_username": ["reviewer-claude", "reviewer-codex", "chifor"],
        "required_approvals": 1,
        "enable_status_check": True, "status_check_contexts": ["one check"], "enable_push": False,
        "enable_force_push": False, "enable_bypass_allowlist": False}
ENTRIES = ["kubernetes/apps/relay-agent-iac/", "scripts/relay_agent_x.py"]


def sha(number):
    return f"{number:040x}"


BEFORE = {"scripts/relay_agent_x.py": "100755 " + "a" * 40, "kubernetes/apps/relay-agent-iac/a.yaml": "100644 " + "b" * 40,
          "kubernetes/apps/infrastructure/monitoring/relay-agent-x.test.yaml": "100644 " + "c" * 40,
          "docs/runbooks/relay-agent-x.md": "100644 " + "d" * 40, "justfile": "100644 " + "e" * 40}
X = sha(10)


def manifest(**change):
    files, others = cut.covered(BEFORE, ENTRIES)
    return {"version": 1, "repository": "cchifor/ailab", "commit": X, "entries": ENTRIES, "files": files, "others": others, **change}


class Forge:
    """main of both repositories: [(commit, hour, tree)], the oldest first; a negative hour: pushed, not merged. Between two
    of them stands a branch's own commit."""

    def __init__(self, ailab, coordination=(), tests="success", rule=RULE):
        self.lines = {gate.REPOSITORY: ailab, cut.COORDINATION: coordination}
        self.tests, self.rule, self.asked, self.dsh = tests, rule, [], ""

    def commits(self, repository):
        rows, parent = [], None
        for commit, hour, _ in self.lines[repository]:
            when = f"2026-12-26T{abs(hour):02d}:00:00+02:00"
            branch = "f" + commit[1:]
            rows.append({"sha": branch, "parents": [{"sha": sha(1)}], "commit": {"committer": {"date": "2026-12-26T23:59:00Z"}}})
            rows.append({"sha": commit, "parents": [{"sha": p} for p in (parent, branch if hour > 0 else None) if p] if parent else [],
                         "commit": {"committer": {"date": when}}})
            parent = commit
        return rows[::-1]

    def answer(self, url):
        path, _, query = url.removeprefix(cut.API).partition("?")
        args = dict(part.split("=") for part in query.split("&") if part)
        repository = "/".join(path.split("/")[:2])
        rest = path.removeprefix(repository + "/")
        line = self.lines[repository]
        if rest == f"raw/{gate.DSH}":
            if self.dsh is None:
                raise urllib.error.HTTPError(url, 404, "no", {}, io.BytesIO(b"{}"))
            return "kind: ServiceAccount\n" + self.dsh
        if rest == f"raw/{gate.OWNER_ONLY}" and self.dsh is None:
            return (ROOT / gate.OWNER_ONLY).read_text(encoding="utf-8")
        if rest.startswith("branch_protections/"):
            return self.rule
        if rest == "commits":
            page = int(args["page"])
            return self.commits(repository)[(page - 1) * 3:page * 3]  # more than one page
        if rest.endswith("/statuses"):
            return [{"context": "script-tests / script unit tests (push)", "status": self.tests},
                    {"context": "script-tests / script unit tests (push)", "status": "pending"},
                    {"context": "other / x (push)", "status": "failure"}]
        ref = args.get("ref") or rest.removeprefix("git/trees/")
        tree = line[-1][2] if ref == "main" else next(t for c, _, t in line if c == ref)
        if rest.startswith("raw/"):
            return tree[rest.removeprefix("raw/")]
        if repository == cut.COORDINATION:
            return {"tree": [{"path": name, "mode": "100644", "type": "blob", "sha": str(hash(json.dumps(body, sort_keys=True)))}
                             for name, body in tree.items()]}
        rows = sorted(tree.items())
        page, last = int(args["page"]), len(rows)
        part = rows[(page - 1) * 2:page * 2]
        return {"tree": [{"path": "scripts", "type": "tree", "mode": "040000", "sha": "0" * 40}] * (page == 1) + [
            {"path": p, "type": "blob", "mode": v.split()[0], "sha": v.split()[1]} for p, v in part], "truncated": page * 2 < last}

    def __call__(self, request, timeout):
        self.asked.append((request.get_method(), request.full_url))
        assert TOKEN not in request.full_url
        answer = self.answer(request.full_url)
        return contextlib.closing(io.BytesIO((answer if isinstance(answer, str) else json.dumps(answer)).encode()))


def policy(entries):
    return {"epoch": 1, "owner_approval_paths_by_repo": {"cchifor/ailab": list(entries)}}


class Check(unittest.TestCase):
    def setUp(self):
        for name, value in (("required_contexts", lambda: ["one check"]), ("our_paths", lambda: list(ENTRIES))):
            patched = mock.patch.object(gate, name, value)
            patched.start()
            self.addCleanup(patched.stop)

    def run_check(self, forge, given=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), tempfile.TemporaryDirectory() as tmp:
            args = ["compare"]
            if given is not None:
                (pathlib.Path(tmp) / "m.json").write_text(json.dumps(given), encoding="utf-8")
                args += ["--manifest", str(pathlib.Path(tmp) / "m.json")]
            code = cut.main(args, io.StringIO(TOKEN + "\n"), forge)
        self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
        self.assertEqual({method for method, _ in forge.asked} - {"GET"}, set())
        return code, out.getvalue() + err.getvalue()

    CHANGES = {
        "changed: scripts/relay_agent_x.py": {"scripts/relay_agent_x.py": "100755 " + "9" * 40},
        "changed: kubernetes/apps/relay-agent-iac/a.yaml": {"kubernetes/apps/relay-agent-iac/a.yaml": "120000 " + "b" * 40},
        "missing: scripts/relay_agent_x.py": {"scripts/relay_agent_x.py": None},
        "added: kubernetes/apps/relay-agent-iac/sdn/extra.yaml": {"kubernetes/apps/relay-agent-iac/sdn/extra.yaml": "100644 " + "9" * 40},
        "added, with our name: kubernetes/apps/clusters/ai/relay-agent-extra.yaml": {
            "kubernetes/apps/clusters/ai/relay-agent-extra.yaml": "100644 " + "9" * 40}}
    HARMLESS = {"justfile": "100644 " + "9" * 40, "docs/runbooks/relay-agent-new.md": "100644 " + "9" * 40, "scripts/other.py": "100644 " + "9" * 40}

    @staticmethod
    def changed(change):
        return {path: value for path, value in {**BEFORE, **change}.items() if value}

    def test_before_the_act_main_has_to_be_the_final_cut_file_by_file(self):
        old = (sha(9), 1, {})
        code, said = self.run_check(Forge([old, (X, 2, BEFORE), (sha(11), 3, self.changed(self.HARMLESS))]), manifest())
        self.assertEqual(code, 0, said)
        self.assertRegex(said, rf"SHA-256 [0-9a-f]{{64}}, final cut {X}")
        for name, change in self.CHANGES.items():
            with self.subTest(name):
                code, said = self.run_check(Forge([old, (X, 2, BEFORE), (sha(11), 3, self.changed(change))]), manifest())
                self.assertEqual((code, said.count("REFUSED")), (1, 1), said)
                self.assertIn("REFUSED: " + name, said)

    def test_before_the_act_the_merge_rule_is_live_and_the_tests_are_green(self):
        line = [(sha(9), 1, {}), (X, 2, BEFORE)]
        for forge, reason in ((Forge(line, rule={**RULE, "enable_merge_whitelist": False}), "no merge whitelist"),
                              (Forge(line, rule={**RULE, "enable_approvals_whitelist": False}), "no approvals whitelist"),
                              (Forge(line, rule={**RULE, "enable_status_check": False}), "no status check"),
                              (Forge(line, tests="failure"), "are not green"), (Forge(line, tests="pending"), "are not green")):
            code, said = self.run_check(forge, manifest())
            self.assertEqual((code, reason in said), (1, True), said)

    def test_an_agent_that_administers_the_cluster_stands_against_it(self):
        forge = Forge([(sha(9), 1, {}), (X, 2, BEFORE)])
        self.assertEqual(self.run_check(forge, manifest())[0], 0)
        for role in ("cluster-admin", "view"):
            forge.dsh = f"---\nkind: ClusterRoleBinding\nroleRef:\n  kind: ClusterRole\n  name: {role}\n"
            code, said = self.run_check(forge, manifest())
            self.assertEqual((code, said.count("REFUSED")), (1, 1), said)
            self.assertIn(f"name: {role}", said)
        forge.dsh = None  # dsh is retired
        code, said = self.run_check(forge, manifest())
        self.assertEqual((code, said.count("REFUSED")), (0, 0), said)
        self.assertIn(f"{gate.DSH} is gone", said)

    def act(self, ailab, *coordination):
        return Forge([(sha(9), 1, {}), (X, 2, BEFORE), *ailab], [(sha(20), 1, {"policy.json": policy([])}), *coordination])

    def test_after_the_act_main_is_judged_as_it_was_then(self):
        done = (sha(21), 5, {"policy.json": policy(ENTRIES), cut.FILE: manifest()})
        later = (sha(22), 9, {"policy.json": policy([*ENTRIES, "another/"]), cut.FILE: manifest()})
        for name, change in self.CHANGES.items():
            with self.subTest(name):
                bad = self.changed(change)
                # Merged before the act, by a bot: refused, also when it was taken back after it.
                code, said = self.run_check(self.act([(sha(11), 4, bad), (sha(12), 7, BEFORE)], done, later))
                self.assertEqual(code, 1, said)
                self.assertIn("REFUSED: " + name, said)
                # Merged after it, with the owner's approval: shown, and no reason.
                code, said = self.run_check(self.act([(sha(11), 4, BEFORE), (sha(12), 7, bad)], done, later))
                self.assertEqual(code, 0, said)
                self.assertIn("with the owner's approval: " + name, said)

    def test_the_act_counts_from_when_both_files_were_there(self):
        early = (sha(21), 3, {"policy.json": policy(ENTRIES[:1]), cut.FILE: manifest()})
        done = (sha(22), 6, {"policy.json": policy(ENTRIES), cut.FILE: manifest()})
        bad = self.changed(self.CHANGES["changed: scripts/relay_agent_x.py"])
        code, said = self.run_check(self.act([(sha(11), 5, bad)], early, done))
        self.assertEqual(code, 1, said)
        code, said = self.run_check(self.act([], early))
        self.assertEqual(code, 2, said)
        self.assertIn("no policy that holds every entry", said)

    def test_a_date_that_its_author_wrote_moves_nothing_behind_the_act(self):
        done = (sha(21), 5, {"policy.json": policy(ENTRIES), cut.FILE: manifest()})
        bad = self.changed(self.CHANGES["changed: scripts/relay_agent_x.py"])
        code, said = self.run_check(self.act([(sha(11), -9, bad)], done))  # pushed, "later" than the act
        self.assertEqual(code, 1, said)
        code, said = self.run_check(self.act([(sha(11), 9, bad), (sha(12), 4, BEFORE)], done))  # a merge from the future
        self.assertEqual(code, 0, said)
        code, said = self.run_check(self.act([], (sha(21), -5, done[2])))
        self.assertEqual((code, "is no merge commit" in said), (2, True), said)
        code, said = self.run_check(self.act([], (sha(21), 1, done[2])))
        self.assertEqual((code, "before the owner's act" in said), (2, True), said)

    def test_what_is_no_answer_is_a_no(self):
        line = [(sha(9), 1, {}), (X, 2, BEFORE)]
        for bad in (manifest(commit=sha(99)), manifest(files={}), manifest(version=2), manifest(entries=[]), manifest(repository="a/b"), []):
            self.assertEqual(self.run_check(Forge(line), bad)[0], 2)

    def test_the_offline_check_does_not_take_it_for_one_of_its_own(self):
        # scripts/relay-agent-offline-check.sh runs `check` of every program that has one, without a network.
        self.assertNotIn('"check"', (ROOT / "scripts/relay_agent_final_cut.py").read_text(encoding="utf-8"))

    def test_a_program_that_a_host_runs_needs_no_other_package(self):
        done = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, 'scripts'); import relay_agent_final_cut; print('yaml' in sys.modules)"],
                              cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(done.stdout.strip(), "False", done.stderr)


class Make(unittest.TestCase):
    def test_it_holds_every_file_below_the_new_entries_and_nothing_of_the_old_ones(self):
        head = "pr_reviewer_owner_approval_paths_by_repo:\n  cchifor/ailab:\n"
        named = ("scripts/relay_agent_host_run.py", "scripts/tests/relay-agent-host-run/")  # the list itself may be empty
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cut, "ROOT", pathlib.Path(tmp)), mock.patch.object(cut, "NAMED_BEFORE", named):
            def commit(files):
                for name, text in files.items():
                    path = pathlib.Path(tmp) / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(text, encoding="utf-8", newline="\n")
                cut.git("add", "--all")
                cut.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "x")
                return cut.git("rev-parse", "HEAD").strip()

            cut.git("init", "-q")
            before = commit({gate.OWNER_ONLY: head + "    - old/\n", "old/a": "1"})
            after = commit({gate.OWNER_ONLY: head + "    - old/\n    # why\n    - new/\n    - one.py\n    - docs/keys/relay-agent-x.pub\n",
                            "new/a/b.yaml": "2", "one.py": "3", "old/b": "4", "tests/relay-agent-x.yaml": "5"})
            before = cut.listed_at(before)
            made = cut.make("HEAD", before)
            self.assertEqual(cut.make("HEAD", ["old/", "one.py"])["entries"], ["docs/keys/relay-agent-x.pub", "new/"], "whatever is protected")
            self.assertEqual((made["commit"], sorted(made["files"]), made["others"]), (after, ["new/a/b.yaml", "one.py"], ["tests/relay-agent-x.yaml"]))
            self.assertEqual(made["entries"], ["docs/keys/relay-agent-x.pub", "new/", "one.py"])
            self.assertEqual(made["files"]["one.py"], "100644 " + cut.git("rev-parse", "HEAD:one.py").strip())
            commit({gate.OWNER_ONLY: head + "    - old/\n    - gone.py\n"})
            with self.assertRaisesRegex(gate.Problem, "gone.py"):
                cut.make("HEAD", before)
            # Those that are named before they exist are said, and none beside them passes: not by a prefix, not by a likeness.
            rows = "".join(f"    - {entry}\n" for entry in named)
            commit({gate.OWNER_ONLY: head + "    - old/\n    - one.py\n" + rows})
            said = io.StringIO()
            with contextlib.redirect_stderr(said):
                self.assertEqual(sorted(cut.make("HEAD", before)["files"]), ["one.py"])
            self.assertEqual(said.getvalue().splitlines(), [f"named before they exist: {entry}" for entry in named])
            for entry in ("scripts/relay_agent_host_runs.py", "scripts/relay_agent_host_run", "scripts/tests/relay-agent-host-run/x", "scripts/"):
                commit({gate.OWNER_ONLY: head + "    - old/\n    - one.py\n" + rows + f"    - {entry}\n"})
                with self.assertRaisesRegex(gate.Problem, "name nothing at [0-9a-f]{40}: " + re.escape(entry) + "$"):
                    cut.make("HEAD", before)
            # A place that must stay empty is listed because it is, and a file that appears there is not lost.
            commit({gate.OWNER_ONLY: head + f"    - old/\n    - one.py\n    - ansible/library/\n    - ansible.cfg\n    - {gate.DSH}\n"})
            self.assertEqual(sorted(cut.make("HEAD", before)["files"]), ["one.py"])
            commit({"ansible/library/x.py": "6"})
            self.assertEqual(sorted(cut.make("HEAD", before)["files"]), ["ansible/library/x.py", "one.py"])


    def test_what_is_named_before_it_exists_ends_with_its_files(self):
        """Whoever brings one of the files takes its name out of NAMED_BEFORE in the same pull request. From then on `make` refuses
        a typing error in its entry again."""
        listed = (ROOT / gate.OWNER_ONLY).read_text(encoding="utf-8")
        self.assertEqual([entry for entry in cut.NAMED_BEFORE if (ROOT / entry).exists()], [], "it is there: take it out of NAMED_BEFORE")
        self.assertLessEqual(set(cut.NAMED_BEFORE), set(gate.paths_of(listed)))
        self.assertEqual("NAMED_BEFORE" in listed, bool(cut.NAMED_BEFORE), "the list says that a file comes later exactly while one does")


class Live(unittest.TestCase):
    def ask(self, found, forbidden=(), verb="live", kubectl=None):
        out, err = io.StringIO(), io.StringIO()

        def stand_in(resource):
            if resource in forbidden:
                raise gate.Problem(f"{resource} cannot be listed: Forbidden")
            return found.get(resource.partition(".")[0], [])
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cut.main([verb], ask=kubectl or stand_in)
        return code, out.getvalue() + err.getvalue()

    @staticmethod
    def item(name="x", namespace="other", **rest):
        return {"metadata": {"name": name, "namespace": namespace}, **rest}

    def test_a_cluster_where_nothing_of_ours_runs_passes(self):
        unit = self.item("relay-agent-iac", "flux-system", spec={"suspend": True, "path": "./kubernetes/apps/relay-agent-iac"})
        self.assertEqual(self.ask({})[0], 0)
        code, said = self.ask({"kustomizations": [unit, self.item("flux-system", "flux-system", spec={"path": "./kubernetes/apps/clusters/ai"})],
                               "clusterpolicies": [self.item(spec={"rules": [{"match": {"kinds": ["*"], "names": ["dev-?"]}}]})],
                               "rolebindings": [self.item(subjects=[{"name": "relay-agent-vmx", "namespace": "relay"}])]})
        self.assertEqual(code, 0, said)

    def test_what_stands_against_the_first_unsuspend_is_named(self):
        for kind, item, reason in (
                ("namespaces", self.item("relay-agent-vm"), "relay-agent-vm exists already"),
                ("kustomizations", self.item("relay-agent-iac", "flux-system", spec={"path": "./kubernetes/apps/relay-agent-iac"}), "is not suspended"),
                ("kustomizations", self.item("y", spec={"suspend": True, "path": "./kubernetes/apps/relay-agent-iac/vm"}), "holds files of this work"),
                *(("kustomizations", self.item("y", spec={"path": path}), f"applies {path}, which holds files of this work")
                  for path in ("kubernetes/apps", "/kubernetes/apps/", "./kubernetes/x/../apps")),
                # The root of the source, in every way that Flux takes for it.
                *(("kustomizations", self.item("y", spec={"path": root}), f"applies {root}, which holds files of this work")
                  for root in ("./", ".", "/", "./.", "x/..")),
                *(("kustomizations", self.item("y", spec=root), "applies the root of its source, which holds files of this work")
                  for root in ({}, {"path": ""}, {"path": None})),
                ("kustomizations", self.item("y", spec={"path": "./x", "targetNamespace": "relay-agent-sdn"}), "aims at relay-agent-sdn"),
                ("rolebindings", self.item(subjects=[{"kind": "ServiceAccount", "namespace": "relay-agent-vm"}]), "aims at relay-agent-vm"),
                ("clusterrolebindings", self.item(subjects=[{"kind": "Group", "name": "system:serviceaccounts:relay-agent-vm"}]), "aims at"),
                ("networkpolicies", self.item(spec={"x": {"matchLabels": {"kubernetes.io/metadata.name": "relay-agent-vm-controller"}}}), "relay-agent-vm-controller"),
                ("clusterpolicies", self.item(spec={"match": {"namespaces": ["relay-agent-*"]}}), "aims at"),
                ("validatingadmissionpolicies", self.item(spec={"x": [{"expression": "namespace == 'relay-agent-gate'"}]}), "relay-agent-gate"),
                ("validatingadmissionpolicybindings", self.item(spec={"x": ["relay-agent-release"]}), "relay-agent-release")):
            with self.subTest(reason=reason, kind=kind):
                code, said = self.ask({kind: [item]})
                self.assertEqual(code, 1, said)
                self.assertIn(reason, said)

    def test_who_administers_the_cluster_is_flux_and_the_owner_and_nobody_else(self):
        def bound(role, *subjects, **meta):
            return self.item(**meta, roleRef={"name": role}, subjects=[dict(zip(("kind", "namespace", "name"), who)) for who in subjects])
        flux = [("ServiceAccount", "flux-system", name) for name in ("kustomize-controller", "helm-controller")]
        masters = {"metadata": {"name": "cluster-admin"}, "roleRef": {"name": "cluster-admin"}, "subjects": [{"kind": "Group", "name": "system:masters"}]}
        dsh = ("ServiceAccount", "dsh", "dsh-k8s-admin")
        well = {"clusterrolebindings": [masters, bound("cluster-admin", *flux), bound("view", dsh)], "rolebindings": [bound("x", dsh)]}  # it names administrators only
        self.assertEqual(self.ask(well, verb="administrators")[0], 0)
        for kind in well:
            for role in ("cluster-admin", "admin", "edit"):
                code, said = self.ask({**well, kind: [*well[kind], bound(role, flux[0], dsh)]}, verb="administrators")
                self.assertEqual((code, said.count("REFUSED")), (1, 1), said)
                self.assertIn(f"ServiceAccount dsh/dsh-k8s-admin holds {role}", said)
        self.assertEqual(self.ask(well, forbidden=(cut.AIMING[0],), verb="administrators")[0], 2)
        self.assertEqual(self.ask(well, forbidden=(cut.ROLES,), verb="administrators")[0], 2)

    OTHER = ("ServiceAccount", "somewhere", "somebody")
    RBAC, ADMISSION = "rbac.authorization.k8s.io", "admissionregistration.k8s.io"
    KUSTOMIZE, HELM, SOURCE = (f"{part}.toolkit.fluxcd.io" for part in ("kustomize", "helm", "source"))
    EVERY = (["*"], ["*"], ["*"])

    @staticmethod
    def role(name, *rules, place=None):
        """A ClusterRole, or a Role of PLACE. A rule: groups, kinds, verbs and, when it is for some names alone, the names."""
        return {"metadata": {"name": name, **({"namespace": place} if place else {})},
                "rules": [dict(zip(("apiGroups", "resources", "verbs", "resourceNames"), rule)) for rule in rules]}

    def bound(self, name, *subjects, kind="ClusterRole", place="other"):
        return self.item("b", place, roleRef={"kind": kind, "name": name},
                         subjects=[{key: value for key, value in zip(("kind", "namespace", "name"), who) if value} for who in subjects])

    def held(self, *rules, who=OTHER, how="clusterrolebindings", place="other", kind="ClusterRole", more=()):
        """What the check says when WHO holds a role with these rules."""
        role = self.role("r", *rules, place=place if kind == "Role" else None)
        found = {"clusterroles": list(more), how: [self.bound("r", who, kind=kind, place=place)]}
        found.setdefault(kind.lower() + "s", []).append(role)
        code, said = self.ask(found, verb="administrators")
        self.assertEqual(said.count("REFUSED"), code, said)
        return code, said

    def test_an_administrator_is_seen_by_the_rights_and_not_by_the_role_s_name(self):
        known = {"clusterroles": [self.role("kro-cluster-role", self.EVERY), self.role("reader", (["*"], ["*"], ["get", "list", "watch"]))],
                 "clusterrolebindings": [self.bound("cluster-admin", ("ServiceAccount", "velero", "velero-server")),
                                         self.bound("kro-cluster-role", ("ServiceAccount", "kro-system", "kro")), self.bound("reader", self.OTHER)]}
        self.assertEqual(self.ask(known, verb="administrators")[0], 0)
        for kind in ("clusterrolebindings", "rolebindings"):
            code, said = self.ask({**known, kind: [*known.get(kind, []), self.bound("kro-cluster-role", self.OTHER)]}, verb="administrators")
            self.assertEqual((code, said.count("REFUSED")), (1, 1), said)
            self.assertIn("ServiceAccount somewhere/somebody holds kro-cluster-role", said)
        # The binding names a role of its own namespace, which is not the ClusterRole of that name.
        self.assertEqual(self.ask({**known, "rolebindings": [self.bound("kro-cluster-role", self.OTHER, kind="Role")]}, verb="administrators")[0], 0)

    def test_every_right_that_makes_an_administrator_is_refused_with_its_reason(self):
        rbac, admission = [self.RBAC], [self.ADMISSION]
        both, wide = ("clusterrolebindings", "rolebindings"), ("clusterrolebindings",)
        gives, acts = "may give out rights", "may act as somebody else"
        policies, hooks, tokens = "may change admission policies", "may change webhook configurations", "may make tokens of service accounts"
        reaching = [self.role("far", (rbac, ["clusterroles"], ["bind"], ["edit"])), self.role("near", (rbac, ["clusterroles"], ["bind"], ["far"])),
                    self.role("full", self.EVERY), self.role("small", ([""], ["pods"], ["get"]))]
        for rule, reason, kinds in (
                (self.EVERY, "is a full administrator: every right on every kind", both), ((["*"], ["*"], ["get", "patch"]), "writes every kind", both),
                (([self.KUSTOMIZE], ["kustomizations"], ["get", "patch"]), "writes Flux's kustomizations", both),
                (([self.HELM], ["*"], ["create"]), "writes Flux's helmreleases", both), (([self.SOURCE], ["gitrepositories"], ["update"]), "writes Flux's sources", both),
                # One object counts like all of them.
                (([self.KUSTOMIZE], ["kustomizations"], ["patch"], ["apps"]), "writes Flux's kustomizations", both),
                (([self.HELM], ["helmreleases"], ["update"], ["kro"]), "writes Flux's helmreleases", both),
                ((rbac, ["clusterroles"], ["bind"]), gives, both), ((rbac, ["clusterroles"], ["*"]), gives, both), ((rbac, ["*"], ["*"]), gives, both),
                ((rbac, ["roles"], ["escalate"], ["one"]), gives, both), ((rbac, ["clusterroles"], ["*"], ["one"]), gives, both),
                ((rbac, ["clusterroles"], ["bind"], ["small", "cluster-admin"]), gives, both), ((rbac, ["clusterroles"], ["bind"], ["full"]), gives, both),
                ((rbac, ["clusterroles"], ["bind"], ["small", "near"]), gives, both),  # near -> far -> edit
                ((admission, ["validatingadmissionpolicies"], ["get", "delete"]), policies, both),
                ((admission, ["validatingadmissionpolicybindings"], ["patch"]), policies, both),
                ((admission, ["mutatingadmissionpolicies"], ["create"]), policies, both), ((admission, ["mutatingadmissionpolicybindings"], ["*"]), policies, both),
                ((["*"], ["*"], ["deletecollection"]), policies, both),
                ((admission, ["validatingadmissionpolicies"], ["patch"], ["relay-agent-guard-never"]), policies, both),
                ((admission, ["validatingadmissionpolicybindings"], ["delete"], ["relay-agent-guard-never"]), policies, both),
                ((admission, ["mutatingwebhookconfigurations"], ["create"]), hooks, wide), ((admission, ["validatingwebhookconfigurations"], ["*"]), hooks, wide),
                ((admission, ["validatingwebhookconfigurations"], ["patch"], ["one"]), hooks, wide),
                (([""], ["serviceaccounts"], ["*"]), acts, both), (([""], ["*"], ["*"]), acts, both), (([""], ["users", "groups"], ["impersonate"]), acts, both),
                (([""], ["groups"], ["impersonate"], ["a-group", "system:masters"]), acts, both),
                (([""], ["serviceaccounts"], ["impersonate"], ["kustomize-controller"]), acts, both),
                (([""], ["users"], ["*"], ["system:serviceaccount:velero:velero-server"]), acts, both),
                (([""], ["users"], ["impersonate"], ["system:kube-controller-manager"]), acts, both),
                (([""], ["serviceaccounts/token"], ["create"]), tokens, wide), (([""], ["*/token"], ["create"]), tokens, wide),
                (([""], ["*"], ["create"]), tokens, wide), (([""], ["serviceaccounts/token"], ["*"]), tokens, wide),
                (([""], ["serviceaccounts/token"], ["create"], ["x", "helm-controller"]), tokens, wide)):
            for how in both:
                with self.subTest(reason=reason, rule=rule, how=how):
                    code, said = self.held(rule, how=how, more=reaching)
                    self.assertEqual(code, 1 if how in kinds else 0, said)
                    self.assertEqual((f"REFUSED: ServiceAccount somewhere/somebody holds r by the {how} other/b" in said, reason in said), (how in kinds,) * 2, said)

    def test_what_only_reads_or_writes_other_things_is_no_reason(self):
        rbac, admission = [self.RBAC], [self.ADMISSION]
        for rule in ((admission, ["*"], ["get", "list", "watch"]), (admission, ["validatingadmissionpolicies"], ["get"], ["relay-agent-guard-never"]),
                     ([self.KUSTOMIZE], ["kustomizations"], ["get"], ["apps"]), ([self.KUSTOMIZE], ["kustomizations/status"], ["patch"]),
                     (rbac, ["clusterroles"], ["create", "update", "patch"]), (rbac, ["clusterrolebindings"], ["*"]), (rbac, ["rolebindings"], ["*"]),
                     ([""], ["serviceaccounts"], ["create", "update", "patch"]), ([""], ["serviceaccounts/token"], ["get"]), ([""], ["configmaps"], ["*"]),
                     ([""], ["configmaps"], ["impersonate"]), ([""], ["pods", "secrets"], ["*"])):
            with self.subTest(rule=rule):
                code, said = self.held(rule)
                self.assertEqual((code, said.count("for information")), (0, 0), said)

    def test_a_role_that_is_given_out_is_judged_by_its_kind_and_where_it_can_be_given_out(self):
        def bind(kind):
            return [self.RBAC], [kind], ["bind"], ["x"]
        writes, pod, reads = ([self.KUSTOMIZE], ["kustomizations"], ["patch"]), ([""], ["pods"], ["create"]), ([""], ["pods"], ["get"])
        in_flux, everywhere = self.role("x", writes, place="flux-system"), self.role("x", writes)
        for kind, roles, how, held_by, code in (
                ("roles", {"roles": [in_flux]}, "clusterrolebindings", "ClusterRole", 1),  # a role of the cluster gives out in every namespace
                ("roles", {"roles": [in_flux]}, "rolebindings", "Role", 0),  # a Role of velero does not reach there
                ("clusterroles", {"clusterroles": [self.role("x", pod)]}, "rolebindings", "Role", 1),  # a pod counts in velero
                ("roles", {"roles": [self.role("x", reads, place="velero")], "clusterroles": [everywhere]}, "rolebindings", "Role", 0),
                ("clusterroles", {"roles": [self.role("x", writes, place="velero")], "clusterroles": [self.role("x", reads)]}, "rolebindings", "Role", 0),
                ("*", {"clusterroles": [everywhere]}, "rolebindings", "Role", 1)):
            with self.subTest(kind=kind, roles=roles, how=how):
                giver = self.role("r", bind(kind), place="velero" if held_by == "Role" else None)
                found = {**roles, how: [self.bound("r", self.OTHER, kind=held_by, place="velero")]}
                found[held_by.lower() + "s"] = [*found.get(held_by.lower() + "s", []), giver]
                got, said = self.ask(found, verb="administrators")
                self.assertEqual((got, "may give out rights" in said, "may give out these roles alone: x" in said), (code, bool(code), not code), said)

    def test_a_service_account_without_a_namespace_is_one_of_the_binding_s(self):
        for place, code in (("velero", 0), ("other", 1)):
            found = {"roles": [self.role("r", self.EVERY, place=place)],
                     "rolebindings": [self.bound("r", ("ServiceAccount", None, "velero-server"), kind="Role", place=place)]}
            if place == "other":
                found["roles"] = [self.role("r", ([self.KUSTOMIZE], ["*"], ["*"]), place=place)]
            got, said = self.ask(found, verb="administrators")
            self.assertEqual((got, f"ServiceAccount {place}/velero-server" in said), (code, True), said)

    def test_a_controller_of_the_api_server_has_its_own_role_and_nobody_else_has_it(self):
        role = self.role("system:controller:generic-garbage-collector", (["*"], ["*"], ["delete", "get", "patch", "update"]))
        for who, code in ((("ServiceAccount", "kube-system", "generic-garbage-collector"), 0), (("ServiceAccount", "kube-system", "other"), 1), (self.OTHER, 1)):
            found = {"clusterroles": [role], "clusterrolebindings": [self.bound(role["metadata"]["name"], who)]}
            self.assertEqual(self.ask(found, verb="administrators")[0], code, who)
        # A role that is only called like one of a controller is judged by its rules: for an account that is no controller of an API server
        # 1.35.9, also for one that is it only with a feature gate, and for a controller's account with a Role instead of the ClusterRole.
        behind_a_gate = ("device-taint-eviction-controller", "kube-apiserver-serving-clustertrustbundle-publisher",
                         "podcertificaterequestcleaner", "storage-version-garbage-collector", "storage-version-migrator-controller")
        self.assertEqual(len(cut.CONTROLLERS), 37)
        for name, kind, code in (*((name, "ClusterRole", 0) for name in sorted(cut.CONTROLLERS)), ("generic-garbage-collector", "Role", 1),
                                 *((name, "ClusterRole", 1) for name in ("evil", *behind_a_gate))):
            with self.subTest(name=name, kind=kind):
                own, who = f"system:controller:{name}", ("ServiceAccount", "kube-system", name)
                found = {kind.lower() + "s": [self.role(own, self.EVERY, place="kube-system" if kind == "Role" else None)],
                         "clusterrolebindings" if kind == "ClusterRole" else "rolebindings": [self.bound(own, who, kind=kind, place="kube-system")]}
                got, said = self.ask(found, verb="administrators")
                self.assertEqual((got, f"REFUSED: ServiceAccount kube-system/{name} holds {own} by" in said), (code, bool(code)), said)
        # Its own role covers no second one: another binding of the same account is judged like anybody's.
        account = ("ServiceAccount", "kube-system", "generic-garbage-collector")
        for second in ("cluster-admin", "r", "system:controller:job-controller"):
            for how in ("clusterrolebindings", "rolebindings"):
                with self.subTest(second=second, how=how):
                    found = {"clusterroles": [role, self.role(second, self.EVERY)], "clusterrolebindings": [self.bound(role["metadata"]["name"], account)]}
                    found[how] = [*found.get(how, []), self.bound(second, account, place="kube-system")]
                    code, said = self.ask(found, verb="administrators")
                    self.assertEqual((code, said.count("REFUSED")), (1, 1), said)
                    self.assertIn(f"REFUSED: ServiceAccount kube-system/generic-garbage-collector holds {second} by the {how} kube-system/b", said)
        # To act as one of them alone counts too.
        found = {"clusterroles": [role, self.role("r", ([""], ["serviceaccounts"], ["impersonate"], ["generic-garbage-collector"]))],
                 "clusterrolebindings": [self.bound(role["metadata"]["name"], ("ServiceAccount", "kube-system", "generic-garbage-collector")), self.bound("r", self.OTHER)]}
        code, said = self.ask(found, verb="administrators")
        self.assertEqual((code, said.count("REFUSED")), (1, 1), said)

    def test_every_reason_of_an_account_is_said_in_one_run(self):
        policies, writes = ([self.ADMISSION], ["validatingadmissionpolicies"], ["update"]), ([self.KUSTOMIZE], ["kustomizations"], ["patch"])
        part = ("ServiceAccount", "flux-system", "source-controller")
        for rules in ((policies, writes), (writes, policies)):
            code, said = self.held(*rules)
            self.assertIn("writes Flux's kustomizations, which come from main alone, and may change admission policies", said)
            code, said = self.held(*rules, who=part)  # the one is its work and the other is not
            self.assertIn("REFUSED: ServiceAccount flux-system/source-controller holds r by the clusterrolebindings other/b: it may change admission policies\n", said)
        found = {"clusterroles": [self.role("one", policies), self.role("two", writes)],
                 "clusterrolebindings": [self.bound("one", self.OTHER, ("User", None, "a-person")), self.bound("two", self.OTHER), self.bound("edit", part)]}
        code, said = self.ask(found, verb="administrators")
        self.assertEqual((code, said.count("REFUSED: ")), (1, 4), said)

    def test_a_role_of_one_namespace_counts_where_an_administrator_s_account_lives_and_for_flux_everywhere(self):
        self.assertEqual(cut.HOMES, {"flux-system", "kro-system", "velero", "kube-system", "external-secrets"})
        flux, pod, tokens = "writes Flux's kustomizations", "may run a pod under the account of an administrator", "may make tokens of service accounts"
        for rule, reason, everywhere in (
                (self.EVERY, "is a full administrator", False), ((["*"], ["*"], ["create"]), "writes every kind", False),
                (([self.KUSTOMIZE], ["kustomizations"], ["patch"]), flux, True), (([self.KUSTOMIZE], ["*"], ["update"], ["one"]), flux, True),
                (([""], ["pods"], ["create"]), pod, False), (([""], ["pods/exec"], ["create"]), pod, False), (([""], ["pods/ephemeralcontainers"], ["patch"]), pod, False),
                ((["apps"], ["deployments"], ["patch"], ["kustomize-controller"]), pod, False), ((["batch"], ["*"], ["*"]), pod, False),
                (([""], ["serviceaccounts/token"], ["create"]), tokens, False), (([""], ["secrets"], ["create", "get"]), tokens, False),
                (([""], ["serviceaccounts/token"], ["create"], ["velero-server"]), tokens, False),
                (([""], ["serviceaccounts"], ["impersonate"]), "may act as somebody else", False),
                (([self.RBAC], ["roles"], ["escalate"]), "may give out rights", False), (([self.RBAC], ["clusterroles"], ["bind"], ["admin"]), "may give out rights", False)):
            for place in (*sorted(cut.HOMES), "other"):
                with self.subTest(rule=rule, place=place):
                    code, said = self.held(rule, how="rolebindings", place=place, kind="Role")
                    self.assertEqual(code, 1 if everywhere or place != "other" or "*" in rule[0] else 0, said)
                    if code:
                        self.assertIn(f"REFUSED: ServiceAccount somewhere/somebody holds r by the rolebindings {place}/b, for that namespace: it ", said)
                        self.assertIn(reason if place != "other" else flux, said)
        for rule in (([""], ["pods", "secrets"], ["get", "list", "watch"]), ([""], ["secrets"], ["patch"], ["a-key"]), (["coordination.k8s.io"], ["leases"], ["*"]),
                     ([self.KUSTOMIZE], ["kustomizations"], ["get"])):
            self.assertEqual(self.held(rule, how="rolebindings", place="flux-system", kind="Role")[0], 0, rule)
        # A ClusterRole that is bound there counts like a Role of that namespace, and bound for the whole cluster a pod is not asked for.
        self.assertEqual(self.held(([""], ["pods"], ["create"]), how="rolebindings", place="velero")[0], 1)
        self.assertEqual(self.held(([""], ["pods"], ["create"]))[0], 0)
        self.assertEqual(self.held(([""], ["serviceaccounts/token"], ["create"]), how="rolebindings", place="external-secrets")[0], 1)
        # Who is accepted has a role of its own namespace too.
        code, said = self.held(self.EVERY, how="rolebindings", place="velero", kind="Role", who=("ServiceAccount", "velero", "velero-server"))
        self.assertEqual((code, "every right on every kind, by r in the namespace velero alone. The reason: " in said), (0, True), said)

    def test_an_accepted_name_is_accepted_for_its_written_reason_and_no_other(self):
        every, full = self.EVERY, "is a full administrator: every right on every kind"
        policies = ([self.ADMISSION], ["validatingadmissionpolicies", "mutatingadmissionpolicies", "mutatingadmissionpolicybindings"], ["*"])
        hooks = ([self.ADMISSION], ["validatingwebhookconfigurations", "mutatingwebhookconfigurations"], ["patch", "update"])
        acts, tokens = ([""], ["users"], ["impersonate"]), ([""], ["serviceaccounts/token"], ["create"])
        kro, kyverno = ("kro-system", "kro"), ("kyverno", "kyverno-admission-controller")
        store, may_policies, may_hooks = ("external-secrets", "external-secrets"), "may change admission policies", "may change webhook configurations"
        for who, rules, refused in (
                (kro, [every], ""), (kro, [acts, every], ""), (kro, [policies], may_policies), (kro, [hooks], may_hooks), (kro, [(["*"], ["*"], ["create"])], "writes every kind"),
                (kro, [(["*"], ["*"], ["create", "update", "patch"]), acts], "writes every kind, and may act as somebody else"),
                (kro, [(*every, ["x"])], "writes every kind, and may give out rights that it does not have"),
                (("kro-system", "other"), [every], full), (("other", "kro"), [every], full), (("other", "kro"), [policies], may_policies),
                (kyverno, [policies], ""), (kyverno, [policies, hooks], ""), (kyverno, [acts, policies], "may act as somebody else"), (kyverno, [every], full),
                (("kyverno", "kyverno-background-controller"), [policies], may_policies), (("kyverno", "kyverno-background-controller"), [hooks], may_hooks),
                *((who, rules, refused) for who in (("cert-manager", "cert-manager-cainjector"), ("cnpg-system", "cnpg-operator-cloudnative-pg"),
                                                    ("external-secrets", "external-secrets-cert-controller"), ("kyverno", "kyverno-cleanup-controller"),
                                                    ("metallb-system", "metallb-controller"))
                  for rules, refused in (([hooks], ""), ([hooks, policies], may_policies), ([tokens, hooks], "may make tokens of service accounts"))),
                (("cert-manager", "cert-manager"), [hooks], may_hooks), (("other", "metallb-controller"), [hooks], may_hooks),
                (store, [tokens], ""), (store, [tokens, hooks], may_hooks), (("external-secrets", "external-secrets-webhook"), [tokens], "may make tokens of service accounts"),
                (("flux-system", "source-controller"), [tokens, ([self.HELM], ["*"], ["*"])], ""), (("flux-system", "other"), [tokens], "may make tokens of service accounts")):
            with self.subTest(who=who, rules=rules):
                code, said = self.held(*rules, who=("ServiceAccount", *who))
                self.assertEqual(code, 1 if refused else 0, said)
                if refused:
                    self.assertIn(f"REFUSED: ServiceAccount {who[0]}/{who[1]} holds r by the clusterrolebindings other/b: it {refused}\n", said)
                self.assertEqual(f"accepted: ServiceAccount {who[0]}/{who[1]} {full}, by r. The reason: " in said, not refused and every in rules, said)

    def test_the_user_of_the_control_plane_is_accepted_by_its_own_role_alone(self):
        """The rule is the one that an API server 1.35.9 writes. It is the one built-in name, beside the controllers, that has a reason."""
        name, rule = "system:kube-controller-manager", ([""], ["serviceaccounts/token"], ["create"])
        for who, role, rules, code in ((("User", None, name), name, [rule], 0), (("User", None, name), "other", [rule], 1), (("User", None, "system:other"), name, [rule], 1),
                                       (("Group", None, name), name, [rule], 1), (("User", None, name), name, [rule, ([""], ["groups"], ["impersonate"])], 1)):
            with self.subTest(who=who, role=role, rules=rules):
                got, said = self.ask({"clusterroles": [self.role(role, *rules)], "clusterrolebindings": [self.bound(role, who)]}, verb="administrators")
                self.assertEqual((got, said.count("REFUSED")), (code, code), said)

    def test_the_network_operator_is_accepted_by_one_role_of_one_namespace(self):
        """The rule is the one of the chart, Cilium 1.19.8, templates/cilium-operator/role.yaml."""
        operator, name, home = ("ServiceAccount", "kube-system", "cilium-operator"), "cilium-operator-ztunnel", "kube-system"
        rule, pod = (["apps"], ["daemonsets"], ["create", "delete", "get", "list", "watch"]), "it may run a pod under the account of an administrator\n"
        for who, role, kind, place, rules, refused in (
                (operator, name, "Role", home, [rule], ""), (operator, name, "Role", "flux-system", [rule], pod), (operator, name, "ClusterRole", home, [rule], pod),
                (operator, "other", "Role", home, [rule], pod), (("ServiceAccount", "other", "cilium-operator"), name, "Role", home, [rule], pod),
                (operator, name, "Role", home, [rule, ([""], ["serviceaccounts/token"], ["create"])], "it may make tokens of service accounts\n")):
            with self.subTest(who=who, role=role, kind=kind, place=place, rules=rules):
                code, said = self.ask({kind.lower() + "s": [self.role(role, *rules, place=place if kind == "Role" else None)],
                                       "rolebindings": [self.bound(role, who, kind=kind, place=place)]}, verb="administrators")
                self.assertEqual((code, said.count("REFUSED"), refused in said), (1 if refused else 0,) * 2 + (True,), said)

    def test_every_full_administrator_that_is_accepted_is_printed_once_with_its_reason(self):
        kro, velero = ("ServiceAccount", "kro-system", "kro"), ("ServiceAccount", "velero", "velero-server")
        flux = [("ServiceAccount", "flux-system", name) for name in ("kustomize-controller", "helm-controller")]
        found = {"clusterroles": [self.role("kro-cluster-role", self.EVERY)], "rolebindings": [self.bound("cluster-admin", velero)], "clusterrolebindings": [
            self.bound("kro-cluster-role", kro), self.bound("cluster-admin", *flux), self.bound("cluster-admin", velero), self.bound("edit", flux[0])]}
        code, said = self.ask(found, verb="administrators")
        self.assertEqual(code, 0, said)
        for (kind, namespace, name), role in ((kro, "kro-cluster-role"), (velero, "cluster-admin"), *((who, "cluster-admin") for who in flux)):
            self.assertEqual(said.count(f"accepted: {kind} {namespace}/{name} is a full administrator: every right on every kind, by {role}."), 1, said)
        self.assertEqual(said.count("accepted: "), 4, said)
        self.assertIn(cut.ACCEPTED_FOR[kro][cut.FULL], said)
        self.assertIn(cut.ADMINISTRATORS[velero], said)

    def test_what_is_only_worth_knowing_is_said_and_refuses_nothing(self):
        small = [self.role("small", ([""], ["pods"], ["get"]))]
        for rule, how, place, kind, note in (
                (([self.RBAC], ["clusterroles"], ["bind"], ["small", "other"]), "clusterrolebindings", "other", "ClusterRole", "may give out these roles alone: other, small"),
                (([""], ["users"], ["impersonate"], ["x", "a-person"]), "clusterrolebindings", "other", "ClusterRole", "may act as these alone: a-person, x"),
                (([""], ["serviceaccounts"], ["*"], ["x"]), "rolebindings", "other", "ClusterRole", "may act as these alone: x"),
                (([""], ["serviceaccounts"], ["impersonate"], ["x"]), "rolebindings", "flux-system", "Role", "may act as these alone: x"),
                (([""], ["serviceaccounts/token"], ["create"], ["x"]), "clusterrolebindings", "other", "ClusterRole", "may make tokens of these accounts alone: x"),
                (([""], ["serviceaccounts/token"], ["create"], ["x"]), "rolebindings", "velero", "Role", "may make tokens of these accounts alone: x"),
                (([""], ["serviceaccounts/token"], ["create"], ["x"]), "rolebindings", "other", "Role", None)):
            with self.subTest(rule=rule, how=how, place=place):
                code, said = self.held(rule, how=how, place=place, kind=kind, more=small)
                self.assertEqual((code, said.count("for information, no refusal")), (0, 1 if note else 0), said)
                there = ", for that namespace" if how == "rolebindings" else ""
                self.assertIn(f"for information, no refusal: ServiceAccount somewhere/somebody holds r by the {how} {place}/b{there}: it {note}\n" if note else "", said)
        # Beside the name, two headers that are nothing without the right to act as somebody.
        code, said = self.held(([""], ["users"], ["impersonate"], ["a-person"]), (["authentication.k8s.io"], ["userextras/scopes", "uids"], ["impersonate"]))
        self.assertEqual((code, said.count("for information, no refusal")), (0, 1), said)

    def test_each_run_says_that_it_is_no_audit(self):
        for found in ({}, {"clusterrolebindings": [self.bound("edit", self.OTHER)]}):
            self.assertEqual(self.ask(found, verb="administrators")[1].count("It is no audit of every right in the cluster."), 1)

    def test_an_accepted_name_that_holds_cluster_admin_is_refused(self):
        for namespace, name in (("kro-system", "kro"), ("kyverno", "kyverno-admission-controller"), ("flux-system", "source-controller")):
            found = {"clusterrolebindings": [self.item(roleRef={"name": "cluster-admin"}, subjects=[
                {"kind": "ServiceAccount", "namespace": namespace, "name": name}])]}
            self.assertEqual(self.ask(found, verb="administrators")[0], 1, name)

    def test_every_reason_and_every_accepted_name_stands_in_the_runbook_word_for_word(self):
        """One table for the reasons, one for who may have every right, one for who is accepted for some reasons."""
        page = (ROOT / "docs/runbooks/relay-agent-bootstrap.md").read_text(encoding="utf-8")
        page = page.partition("### No agent administers the cluster")[2].partition("\n## ")[0].replace("`", "").lower()
        rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in page.splitlines() if line.startswith("| ")]
        reasons = [cut.FULL, cut.EVERY_KIND, cut.GIVES, cut.ACTS, cut.POLICIES, cut.WEBHOOKS, cut.TOKENS, cut.RUNS, *cut.OF_FLUX]
        self.assertEqual([row[0] for row in rows if row[0] in map(str.lower, reasons)], [reason.lower() for reason in reasons])

        def names(cell):
            return re.findall(r"[\w:-]+/[\w-]+|system:[\w:-]+", cell)

        def called(who):
            return (who[2] if who[1] is None else f"{who[1]}/{who[2]}").lower()
        self.assertEqual({row[0]: row[1] for row in rows if len(row) == 2 and names(row[0]) and row[0] not in map(str.lower, reasons)},
                         {called(who): why.lower() for who, why in cut.ADMINISTRATORS.items()})
        said = {(name, reason, row[2]) for row in rows if len(row) == 3 and names(row[0]) for name in names(row[0]) for reason in row[1].split("; ")}
        self.assertEqual(said, {(called(who), reason.lower(), why.lower()) for who, whys in cut.ACCEPTED_FOR.items() for reason, why in whys.items()})
        for why in (*cut.ADMINISTRATORS.values(), *(why for whys in cut.ACCEPTED_FOR.values() for why in whys.values())):
            self.assertGreater(len(why), 20)

    def test_the_parts_of_flux_are_accepted_with_the_role_the_repository_installs(self):
        text = (ROOT / "kubernetes/apps/clusters/ai/flux-system/gotk-components.yaml").read_text(encoding="utf-8")
        docs = [yaml.safe_load(part) for part in text.split("\n---\n") if re.search(r"(?m)^kind: ClusterRole(Binding)?$", part)]
        found = {kind.lower() + "s": [doc for doc in docs if doc["kind"] == kind] for kind in ("ClusterRole", "ClusterRoleBinding")}
        every, = (doc for doc in found["clusterrolebindings"] if doc["metadata"]["name"] == "crd-controller-flux-system")
        names = {(one["kind"], one["namespace"], one["name"]) for one in every["subjects"]}
        self.assertEqual(names, cut.FLUX_PARTS | {who for who in cut.ADMINISTRATORS if who[1] == "flux-system"})
        code, said = self.ask(found, verb="administrators")
        self.assertEqual((code, said.count("accepted: ")), (0, 2), said)
        # Each reason that is accepted for them is one that this role gives, and somebody else with the same role is refused for all of them.
        code, said = self.ask({**found, "clusterrolebindings": [{**every, "subjects": [{"kind": "ServiceAccount", "namespace": "a", "name": "b"}]}]},
                              verb="administrators")
        self.assertEqual(code, 1)
        for who in cut.FLUX_PARTS:
            self.assertEqual([reason for reason in cut.ACCEPTED_FOR[who] if reason not in said], [])

    def test_a_kind_that_cannot_be_listed_is_a_no_that_names_the_right(self):
        code, said = self.ask({}, forbidden=(cut.AIMING[3],))
        self.assertEqual(code, 2)
        self.assertIn(cut.AIMING[3], said)
        self.assertNotIn("secrets", " ".join(cut.AIMING))

    def test_only_a_kind_the_cluster_does_not_serve_counts_as_none(self):
        for said, answer in (('error: the server doesn\'t have a resource type "policies"\n', []), ("Error from server (Forbidden): no", None),
                             ('E1 couldn\'t get resource list\nerror: the server doesn\'t have a resource type "x"\n', None)):
            with mock.patch.object(cut.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", said)):
                if answer is None:
                    self.assertRaises(gate.Problem, cut.kubectl, "x")
                else:
                    self.assertEqual(cut.kubectl("x"), answer)

    def test_a_cluster_without_roles_or_bindings_is_no_answer(self):
        self.assertEqual(self.ask({}, forbidden=(cut.NAMESPACED_ROLES,), verb="administrators")[0], 2)
        for kind in (cut.ROLES, cut.NAMESPACED_ROLES, "rolebindings.rbac.authorization.k8s.io", "clusterrolebindings.rbac.authorization.k8s.io"):
            for answer in ((1, "", f'error: the server doesn\'t have a resource type "{kind.partition(".")[0]}"\n'), (0, '{"items": []}', "")):
                with self.subTest(kind=kind, answer=answer), mock.patch.object(cut.subprocess, "run", return_value=subprocess.CompletedProcess([], *answer)):
                    self.assertRaisesRegex(gate.Problem, re.escape(kind), cut.kubectl, kind)
                    self.assertEqual(self.ask({}, verb="administrators", kubectl=cut.kubectl)[0], 2)
        with mock.patch.object(cut.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, '{"items": []}', "")):
            self.assertEqual(cut.kubectl("policyexceptions.kyverno.io"), [])

    def test_the_cluster_is_named_and_never_the_one_kubectl_has_chosen(self):
        with mock.patch.object(cut.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, '{"items": [1]}', "")) as run:
            self.assertEqual(cut.kubectl("namespaces"), [1])
        self.assertEqual(run.call_args.args[0][:5], ["kubectl", "--context", "admin@ai", "get", "namespaces"])

    def test_every_kind_the_repository_applies_that_could_reach_in_is_asked_for(self):
        kinds = set()
        for path in (ROOT / "kubernetes/apps").rglob("*.yaml"):
            kinds |= set(re.findall(r"(?m)^kind: (\w*(?:Binding|NetworkPolicy|ClusterPolicy|Policy|PolicyException|WebhookConfiguration))$",
                                    path.read_text(encoding="utf-8", errors="replace")))
        asked = {name.partition(".")[0] for name in cut.AIMING}
        missing = {kind for kind in kinds if kind.lower().removesuffix("y") + ("ies" if kind.endswith("y") else "s") not in asked}
        self.assertEqual(missing - {"PodSecurityPolicy"}, set())


if __name__ == "__main__":
    unittest.main()
