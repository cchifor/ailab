#!/usr/bin/env python3
"""Gates for the OpenBao dsh provisioning Job.

WHY THIS EXISTS. The Job replaces a live OpenBao policy with a breakglass
token. Two failure shapes matter, and neither is visible to `kustomize build`
or `kubeconform`:

  * IT CAN WEDGE ITSELF. The script refuses to run when the live policy grants
    a path its allow-list does not know, so that a grant added by hand is never
    silently dropped. If someone adds a path to the policy heredoc without
    adding it to that allow-list, the Job succeeds once, writes the new grant,
    and then refuses every subsequent run -- because the grant it wrote is now
    "unknown" drift. The allow-list must therefore be a SUPERSET of what the
    policy writes.

  * IT CAN CAUSE AN OUTAGE SEVERAL DAYS LATER. `bao policy write` replaces the
    document. Dropping the estate/litellm grant stops dsh-litellm syncing, and
    because a Secret change never reaches an already-running container's
    environment, dsh keeps working on a stale credential until it is revoked.
    The grant must be present in the heredoc, asserted here rather than assumed.

Run:

    python3 -m unittest discover -s scripts/tests -p "test_*.py" -v
"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
MANIFEST = (
    ROOT
    / "kubernetes"
    / "apps"
    / "infrastructure"
    / "security"
    / "openbao"
    / "dsh-provision-job.yaml"
)

#: The SecretStore that logs in with the role, and its ServiceAccount.
ESO_MANIFEST = ROOT / "kubernetes" / "apps" / "apps" / "dsh" / "openbao-eso.yaml"
DSH_KUSTOMIZATION = ESO_MANIFEST.parent / "kustomization.yaml"

#: Grants that must survive any rewrite. dsh-litellm is the live model
#: credential; losing it is the delayed outage described above.
REQUIRED_GRANTS = {"af/data/estate/litellm", "af/metadata/estate/litellm"}

#: The grant the feature needs. ESO's `dataFrom.extract` reads the KV-v2 DATA
#: endpoint only, so no metadata grant is expected here.
FEATURE_GRANT = "af/data/dsh/credentials"

#: The fake `bao` the behaviour tests run the script against.
SHIM_DIR = pathlib.Path(__file__).resolve().parent / "fixtures" / "openbao-dsh-provision"

#: The policy exactly as the 2026-09-07 breakglass ceremony left it, read from
#: the live vault. Whitespace here is deliberately irregular in some tests: the
#: guard must not care.
LIVE_BASELINE = (
    'path "af/data/estate/litellm" { capabilities = ["read"] }\n'
    'path "af/metadata/estate/litellm" { capabilities = ["read", "list"] }\n'
)


#: The role as the Job creates it: `bao read -format=json`, captured from an openbao 2.6.6 dev server.
#: An empty audience is ABSENT from the output.
CREATED_ROLE = {
    "alias_name_source": "serviceaccount_uid",
    "bound_service_account_names": ["dsh-eso"],
    "bound_service_account_namespace_selector": "",
    "bound_service_account_namespaces": ["dsh"],
    "token_bound_cidrs": [],
    "token_explicit_max_ttl": 0,
    "token_max_ttl": 0,
    "token_no_default_policy": False,
    "token_num_uses": 0,
    "token_period": 0,
    "token_policies": ["af-app-dsh"],
    "token_strictly_bind_ip": False,
    "token_ttl": 3600,
    "token_type": "default",
}

#: The live role also shows the old names of two fields: the 2026-09-07 ceremony wrote policies= and ttl=.
LIVE_ROLE = {**CREATED_ROLE, "policies": ["af-app-dsh"], "ttl": 3600}


def _role_json(base=LIVE_ROLE, **changed):
    return json.dumps(
        {"request_id": "x", "lease_duration": 0, "data": {**base, **changed}, "warnings": None}, indent=2)


def _script():
    for doc in yaml.safe_load_all(MANIFEST.read_text()):
        if doc and doc.get("kind") == "ConfigMap":
            return doc["data"]["provision.sh"]
    raise AssertionError("no ConfigMap carrying provision.sh")


def _code(script):
    """The script with full-line comments removed.

    Assertions about what the script DOES must not be satisfied or broken by
    what it SAYS: this file's own comments name `kv patch` precisely to explain
    why it is absent, which a raw substring check reads as its presence.
    """
    return "\n".join(
        line for line in script.splitlines() if not line.lstrip().startswith("#")
    )


def _policy_body(script):
    """Raw lines of the `bao policy write` heredoc."""
    return script.split("<<'EOF'", 1)[1].split("\nEOF", 1)[0].strip().splitlines()


def _policy_paths(script):
    """Paths inside the `bao policy write` heredoc."""
    return set(re.findall(r'path "([^"]+)"', "\n".join(_policy_body(script))))


def _normalised(text):
    return "".join(text.split())


def _guard_constant(script, name):
    m = re.search(rf"^{name}='([^']*)'", script, re.M)
    assert m, f"{name} not found in the script"
    return m.group(1)


class ProvisionScript(unittest.TestCase):
    def setUp(self):
        self.script = _script()

    def test_shell_parses(self):
        sh = shutil.which("sh")
        if sh is None:
            self.skipTest("no /bin/sh")
        with tempfile.NamedTemporaryFile("w", suffix=".sh") as f:
            f.write(self.script)
            f.flush()
            proc = subprocess.run([sh, "-n", f.name], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_required_grants_survive(self):
        self.assertTrue(REQUIRED_GRANTS <= _policy_paths(self.script))

    def test_feature_grant_present(self):
        self.assertIn(FEATURE_GRANT, _policy_paths(self.script))

    def test_desired_constant_matches_what_the_policy_writes(self):
        # THE self-wedge invariant. The guard accepts only two documents: the
        # reviewed baseline and DESIRED. If DESIRED drifts from the heredoc, the
        # Job writes the heredoc once and then refuses every later run, because
        # it reads back its own output as unreviewed drift.
        self.assertEqual(
            _normalised("\n".join(_policy_body(self.script))),
            _guard_constant(self.script, "DESIRED"),
        )

    def test_baseline_constant_is_the_live_policy(self):
        # The guard's pre-ownership arm has to match what is actually in the
        # vault, or the very first run refuses.
        self.assertEqual(
            _guard_constant(self.script, "BASELINE"), _normalised(LIVE_BASELINE)
        )

    def test_guard_compares_whole_documents_not_path_names(self):
        # A capability ADDED to an already-allowed path is invisible to a
        # path-name check and would be silently removed by the rewrite. The
        # comparison must be over the whole normalised document.
        self.assertIn("tr -d '[:space:]'", self.script)
        self.assertNotIn("grep -oE 'path", self.script)

    def test_kv_contents_are_not_seeded_from_git(self):
        # The point of the feature is that a credential added in OpenBao reaches
        # dsh with no per-machine step. A `kv patch` here would make the Job
        # reassert git contents daily and defeat that.
        code = _code(self.script)
        self.assertNotIn("kv patch", code)
        self.assertIn("-cas=0", code)

    def test_no_secret_on_a_command_line(self):
        self.assertNotIn("BAO_TOKEN", _code(self.script))
        self.assertNotIn("-token", _code(self.script))


class RoleMatchesSecretStore(unittest.TestCase):
    """The role the Job writes is the one ESO logs in with, both parsed."""

    def setUp(self):
        docs = [d for d in yaml.safe_load_all(ESO_MANIFEST.read_text()) if d]
        self.store = next(d for d in docs if d["kind"] == "SecretStore")
        self.accounts = {d["metadata"]["name"] for d in docs if d["kind"] == "ServiceAccount"}
        self.login = self.store["spec"]["provider"]["vault"]["auth"]["kubernetes"]
        code = _code(_script())
        shell = dict(re.findall(r"^([A-Z_]+)=(\S+)$", code, re.M))
        call = re.search(r'bao write "\$ROLE" ((?:.*\\\n)+.*)', code).group(1)
        self.path = shell["ROLE"]
        self.policy = shell["POLICY"]
        self.fields = {}
        for name, value in re.findall(r"(\w+)=(\S*)", call):
            value = value.strip('"')
            self.fields[name] = shell[value[1:]] if value.startswith("$") else value

    def test_role_name_and_mount(self):
        self.assertEqual(self.path, f"auth/{self.login['mountPath']}/role/{self.login['role']}")

    def test_service_account(self):
        name = self.login["serviceAccountRef"]["name"]
        self.assertEqual(self.fields["bound_service_account_names"], name)
        self.assertIn(name, self.accounts)

    def test_namespace(self):
        # A SecretStore uses a ServiceAccount of its own namespace, which the dsh kustomization sets.
        namespace = yaml.safe_load(DSH_KUSTOMIZATION.read_text())["namespace"]
        self.assertEqual(self.fields["bound_service_account_namespaces"], namespace)

    def test_audience(self):
        # A role with an audience refuses every token that does not carry it.
        audiences = self.login["serviceAccountRef"].get("audiences") or [""]
        self.assertIn(self.fields["audience"], audiences)

    def test_policy_and_every_field(self):
        self.assertEqual(self.fields["token_policies"], self.policy)
        self.assertEqual(
            {k: v for k, v in self.fields.items() if k not in (
                "bound_service_account_names", "bound_service_account_namespaces", "audience",
                "token_policies")},
            {"bound_service_account_namespace_selector": "", "token_bound_cidrs": "",
             "token_ttl": "1h", "alias_name_source": "serviceaccount_uid"},
        )


class JobShape(unittest.TestCase):
    def setUp(self):
        self.job = [
            d for d in yaml.safe_load_all(MANIFEST.read_text()) if d and d.get("kind") == "Job"
        ][0]

    def test_breakglass_secret_is_not_optional(self):
        env = self.job["spec"]["template"]["spec"]["containers"][0]["env"]
        tok = [e for e in env if e["name"] == "BAO_TOKEN"][0]
        ref = tok["valueFrom"]["secretKeyRef"]
        self.assertEqual((ref["name"], ref["key"]), ("openbao-breakglass-token", "root_token"))
        self.assertIs(ref["optional"], False)

    def test_force_annotation_present(self):
        # A Job's spec.template is immutable; without this a script edit fails
        # "field is immutable" and takes the whole openbao Kustomization False.
        self.assertEqual(
            self.job["metadata"]["annotations"].get("kustomize.toolkit.fluxcd.io/force"),
            "enabled",
        )


class GuardBehaviour(unittest.TestCase):
    """Run provision.sh against a fake `bao` and assert what it actually does.

    The structural tests above prove the script SAYS the right things. These
    prove it DOES them -- in particular the one property that matters most:
    a guard failure must never reach `bao policy write`, because that write
    replaces the live document.
    """

    def _run(self, policy=LIVE_BASELINE, role=None, role_after_write=None, **fake):
        sh = shutil.which("sh")
        if sh is None:
            self.skipTest("no /bin/sh")
        with tempfile.TemporaryDirectory() as tmp:
            work = pathlib.Path(tmp)
            state = work / "state"
            state.mkdir()
            if policy is not None:
                (state / "policy").write_text(policy)
            (state / "role").write_text(role or _role_json())
            (state / "role-after-write").write_text(role_after_write or _role_json(CREATED_ROLE))
            script = work / "provision.sh"
            script.write_text(_script())
            log = work / "log"
            log.touch()
            env = {
                "PATH": f"{SHIM_DIR}:{os.environ['PATH']}",
                "FAKE_LOG": str(log),
                "FAKE_STATE": str(state),
                "HOME": str(work),
            }
            env.update({k: str(v) for k, v in fake.items()})
            proc = subprocess.run(
                [sh, str(script)], capture_output=True, text=True, env=env, timeout=60
            )
            return proc, log.read_text()

    def assertNoPolicyWrite(self, log):
        self.assertNotIn(
            "policy write", log, "the guard failed but the policy was replaced anyway"
        )

    # --- the two states the guard must accept -------------------------------
    def test_pre_ownership_baseline_proceeds(self):
        proc, log = self._run(FAKE_KV_EXISTS=0)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("policy write", log)
        self.assertIn("kv put", log)

    def test_second_run_over_its_own_output_proceeds(self):
        desired = "\n".join(_policy_body(_script())) + "\n"
        proc, log = self._run(policy=desired, FAKE_KV_EXISTS=1)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("policy write", log)
        # The path already exists, so its operator-owned contents are untouched.
        self.assertNotIn("kv put", log)

    # --- the drift cases, which are the point -------------------------------
    def test_added_capability_on_an_allowed_path_aborts(self):
        # Invisible to a path-name check; this is the bug the first guard had.
        drifted = LIVE_BASELINE.replace(
            'path "af/data/estate/litellm" { capabilities = ["read"] }',
            'path "af/data/estate/litellm" { capabilities = ["read", "list"] }',
        )
        proc, log = self._run(policy=drifted)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("REFUSING", proc.stderr)
        self.assertNoPolicyWrite(log)

    def test_new_path_written_with_tabs_aborts(self):
        # Evades any fixed `path "..."` pattern; normalised comparison does not care.
        drifted = LIVE_BASELINE + 'path\t"af/data/estate/codex"\t{ capabilities = ["read"] }\n'
        proc, log = self._run(policy=drifted)
        self.assertEqual(proc.returncode, 1)
        self.assertNoPolicyWrite(log)

    def test_removed_grant_aborts(self):
        proc, log = self._run(
            policy='path "af/data/estate/litellm" { capabilities = ["read"] }\n'
        )
        self.assertEqual(proc.returncode, 1)
        self.assertNoPolicyWrite(log)

    def test_irregular_whitespace_on_the_baseline_still_proceeds(self):
        # The guard must reject DRIFT, not formatting.
        reformatted = (
            'path   "af/data/estate/litellm"{capabilities=["read"]}\n\n'
            '\tpath "af/metadata/estate/litellm" {\n'
            '\t  capabilities = [ "read" , "list" ]\n'
            "\t}\n"
        )
        proc, log = self._run(policy=reformatted, FAKE_KV_EXISTS=1)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("policy write", log)

    # --- read failures must not look like absence ---------------------------
    def test_unreadable_existing_policy_aborts_without_writing(self):
        proc, log = self._run(policy=None, FAKE_READ_FAIL=1)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("could not be read", proc.stderr)
        self.assertNoPolicyWrite(log)

    def test_failed_policy_list_aborts_without_writing(self):
        proc, log = self._run(FAKE_LIST_FAIL=1)
        self.assertEqual(proc.returncode, 1)
        self.assertNoPolicyWrite(log)

    def test_absent_policy_is_created(self):
        # A genuinely fresh vault: absence established from the LIST, not from a
        # failed read.
        proc, log = self._run(
            policy=None, FAKE_POLICY_LIST='["default"]', FAKE_KV_EXISTS=0
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("policy write", log)

    # --- the remaining fail-closed paths ------------------------------------
    def test_rejected_token_aborts(self):
        proc, log = self._run(FAKE_TOKEN_FAIL=1)
        self.assertEqual(proc.returncode, 1)
        self.assertNoPolicyWrite(log)

    # --- the auth role ------------------------------------------------------
    ROLE_WRITE = "\nwrite auth/kubernetes/role/af-app-dsh "

    def test_live_role_is_never_written(self):
        """The role as the cluster has it, old names included: left as it is, and nothing is written to it."""
        proc, log = self._run(role=_role_json(LIVE_ROLE), FAKE_KV_EXISTS=1)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("left as it is", proc.stdout + proc.stderr)
        self.assertNotIn(self.ROLE_WRITE, log)

    def test_absent_role_is_created_with_every_field(self):
        proc, log = self._run(FAKE_ROLE_MISSING=1)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            self.ROLE_WRITE + "bound_service_account_names=dsh-eso bound_service_account_namespaces=dsh "
            "bound_service_account_namespace_selector= audience= token_bound_cidrs= "
            "token_policies=af-app-dsh token_ttl=1h alias_name_source=serviceaccount_uid\n", log)
        # The role comes first, then the policy and the document.
        self.assertLess(log.index(self.ROLE_WRITE), log.index("policy write"))
        self.assertLess(log.index("policy write"), log.index("kv put"))

    def test_a_role_that_differs_is_refused_before_any_write(self):
        # `af-app-dsh-ro` authenticates fine and then reads nothing this Job grants; the others
        # change who may log in or for how long.
        for field, value in {
            "token_policies": ["af-app-dsh-ro"],
            "bound_service_account_names": ["dsh-eso", "other"],
            "bound_service_account_namespaces": ["*"],
            "bound_service_account_namespace_selector": '{"matchLabels":{"a":"b"}}',
            "audience": "vault",
            "token_bound_cidrs": ["10.0.0.0/8"],
            "token_ttl": 36000,
            "alias_name_source": "serviceaccount_name",
            "token_max_ttl": 86400,
            "token_explicit_max_ttl": 86400,
            "token_period": 3600,
            "token_num_uses": 1,
            "token_type": "batch",
            "token_no_default_policy": True,
            "token_strictly_bind_ip": True,
            "policies": ["other"],
            "ttl": 60,
        }.items():
            with self.subTest(field=field):
                proc, log = self._run(role=_role_json(**{field: value}))
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertRegex(proc.stderr, rf'differs from the reviewed form in: "{field}"\n')
                self.assertNoPolicyWrite(log)
                self.assertNotIn(self.ROLE_WRITE, log)
                self.assertNotIn("kv put", log)

    def test_a_policy_list_that_only_resembles_the_reviewed_one_is_refused(self):
        # Whitespace inside a string is part of the name; a quote or bracket in one ends nothing.
        for policies in (["default", "af-app-dsh"], ["af-app- dsh"], ["af-app-dsh "], [" af-app-dsh"],
                         ['af-app-dsh"]'], ["af-app-dsh", ""], []):
            with self.subTest(policies=policies):
                proc, log = self._run(role=_role_json(token_policies=policies))
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn('reviewed form in: "token_policies"\n', proc.stderr)
                self.assertNoPolicyWrite(log)

    def test_a_reviewed_value_inside_another_string_does_not_count(self):
        proc, log = self._run(role=_role_json(token_ttl=60, note='x","token_ttl":3600,"y":"\\'))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn('reviewed form in: "token_ttl"\n', proc.stderr)
        self.assertNoPolicyWrite(log)

    def test_a_missing_field_is_refused(self):
        role = {k: v for k, v in LIVE_ROLE.items() if k != "token_max_ttl"}
        proc, log = self._run(role=_role_json(role))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNoPolicyWrite(log)

    def test_key_order_layout_and_missing_legacy_keys_do_not_matter(self):
        ttl_last = dict(sorted(CREATED_ROLE.items(), key=lambda item: item[0] == "token_ttl"))
        for name, role in {
            "reversed": json.dumps({"data": dict(reversed(LIVE_ROLE.items()))}, indent=2),
            "token_ttl last": json.dumps({"data": ttl_last}),
            "compact": json.dumps({"data": LIVE_ROLE}, separators=(",", ":")),
            "no legacy keys": _role_json(CREATED_ROLE),
        }.items():
            with self.subTest(name=name):
                proc, log = self._run(role=role, FAKE_KV_EXISTS=1)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertNotIn(self.ROLE_WRITE, log)

    def test_a_field_outside_data_does_not_count(self):
        role = {k: v for k, v in LIVE_ROLE.items() if k != "token_max_ttl"}
        doc = json.dumps({"data": role, "auth": {"token_max_ttl": 0}}, indent=2)
        proc, log = self._run(role=doc)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNoPolicyWrite(log)

    def test_unreadable_role_is_not_an_absent_one(self):
        proc, log = self._run(FAKE_ROLE_READ_FAIL=1)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("cannot read", proc.stderr)
        self.assertIn("does the auth/kubernetes mount exist?", proc.stderr)
        self.assertNoPolicyWrite(log)
        self.assertNotIn(self.ROLE_WRITE, log)

    def test_a_refused_role_write_stops_the_job(self):
        proc, log = self._run(FAKE_ROLE_MISSING=1, FAKE_ROLE_WRITE_FAIL=1)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("does the auth/kubernetes mount exist?", proc.stderr)
        self.assertNoPolicyWrite(log)
        self.assertNotIn("kv put", log)

    def test_role_not_as_written_aborts_before_touching_kv(self):
        proc, log = self._run(
            FAKE_ROLE_MISSING=1, role_after_write=_role_json(CREATED_ROLE, token_max_ttl=60))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("not as written", proc.stderr)
        self.assertNotIn("kv put", log)

    def test_soft_deleted_kv_path_fails_loudly(self):
        # `bao kv get` returns exit 0 for a soft-deleted current version, with
        # "data": null -- verified against the live vault. Reading that as
        # healthy would report success while ESO can read nothing.
        proc, log = self._run(FAKE_KV_DELETED=1)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("operator action needed", proc.stderr)
        # Attempting `-cas=0` here is correct and harmless: version history
        # exists, so the real CLI refuses with exit 2 and nothing is written.
        # What must not happen is reporting success.
        self.assertIn("kv put", log)
        self.assertNotIn("created", proc.stdout)

    def test_undeletable_kv_path_fails_loudly(self):
        # Version history but no readable version: -cas=0 can never succeed
        # again, so this needs a human rather than a silent skip.
        proc, log = self._run(FAKE_KV_EXISTS=0, FAKE_KV_PUT_FAIL=1)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("operator action needed", proc.stderr)
