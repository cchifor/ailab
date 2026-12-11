#!/usr/bin/env python3
"""Shape test for the ExternalSecrets in strive-pg-harness/eso.yaml.

The harness service's HARNESS_DATABASE_URL comes from `strive-pg-harness-dsn` (key `database-url` ONLY),
rendered from the same OpenBao password the bootstrap Job applies. Program-cutover D4 decisions A and B
(platform #3563) add one OpenBao document per service role, each rendered twice the same way: a
`password` Secret the bootstrap Job reads (and keycloak's KC_DB_PASSWORD), and, for the roles whose
consumers take a URL, a `database-url` Secret. Each of those new Secrets also carries a literal
`username` key with the exact role name, and is named `strive-pg-<role>` (`_` written `-`, which a
Secret name cannot hold) or `strive-pg-<role>-dsn`: the platform's D4 credential class decides which
role a strive-pg-* Secret belongs to by its `username` key first, then the user in a URL, then the
name. Nothing here talks to a cluster.
"""
import pathlib
import unittest
from urllib.parse import urlsplit

import yaml

TREE = pathlib.Path(__file__).resolve().parents[2] / "kubernetes/apps/infrastructure/strive-pg-harness"
ESO = TREE / "eso.yaml"
HOST = "strive-pg-rw.strive-ailab.svc.cluster.local:5432"
DSN = (
    "postgres://harness:{{ .password | urlquery }}"
    "@strive-pg-rw.strive-ailab.svc.cluster.local:5432/harness"
)
#: name -> OpenBao document. Each renders key `password` (and, for a service role, `username`).
PASSWORDS = {
    "strive-pg-harness": "strive/pg-harness",
    "strive-pg-keycloak": "strive/pg-keycloak",
    "strive-pg-hatchet": "strive/pg-hatchet",
    "strive-pg-airlock-owner": "strive/pg-airlock-owner",
    "strive-pg-workflow-owner": "strive/pg-workflow-owner",
}
#: name -> (OpenBao document, the rendered `database-url`). Each renders key `database-url` (and, for
#: a service role, `username`).
#: The schemes are the ones the services read today (deploy/secrets/ailab/SECRETS.md in the platform
#: repo): asyncpg for the airlock and workflow admin DSN, plain libpq for hatchet.
DSNS = {
    "strive-pg-harness-dsn": ("strive/pg-harness", DSN),
    "strive-pg-hatchet-dsn": (
        "strive/pg-hatchet",
        "postgresql://hatchet:{{ .password | urlquery }}@" + HOST + "/hatchet?sslmode=require",
    ),
    "strive-pg-airlock-owner-dsn": (
        "strive/pg-airlock-owner",
        "postgresql+asyncpg://airlock_owner:{{ .password | urlquery }}@" + HOST + "/airlock",
    ),
    "strive-pg-workflow-owner-dsn": (
        "strive/pg-workflow-owner",
        "postgresql+asyncpg://workflow_owner:{{ .password | urlquery }}@" + HOST + "/workflow",
    ),
}
#: The service roles' Secrets (program-cutover D4): name -> the role named by its `username` key.
SERVICE_ROLE_OF = {
    "strive-pg-keycloak": "keycloak",
    "strive-pg-hatchet": "hatchet",
    "strive-pg-hatchet-dsn": "hatchet",
    "strive-pg-airlock-owner": "airlock_owner",
    "strive-pg-airlock-owner-dsn": "airlock_owner",
    "strive-pg-workflow-owner": "workflow_owner",
    "strive-pg-workflow-owner-dsn": "workflow_owner",
}


def docs():
    with open(ESO, encoding="utf-8") as f:
        return [d for d in yaml.safe_load_all(f) if d]


def external_secret(name):
    found = [d for d in docs() if d["kind"] == "ExternalSecret" and d["metadata"]["name"] == name]
    assert len(found) == 1, "exactly one %s ExternalSecret, found %d" % (name, len(found))
    return found[0]


class DsnExternalSecret(unittest.TestCase):
    def setUp(self):
        self.es = external_secret("strive-pg-harness-dsn")

    def test_api_namespace_store(self):
        self.assertEqual(self.es["apiVersion"], "external-secrets.io/v1")
        self.assertEqual(self.es["metadata"]["namespace"], "strive-ailab")
        self.assertEqual(self.es["spec"]["secretStoreRef"], {"name": "strive-pg-harness-store", "kind": "SecretStore"})

    def test_data_is_the_password_only(self):
        self.assertEqual(
            self.es["spec"]["data"],
            [{"secretKey": "password", "remoteRef": {"key": "strive/pg-harness", "property": "password"}}],
        )

    def test_template_has_exactly_one_key(self):
        tgt = self.es["spec"]["target"]
        self.assertEqual(tgt["name"], "strive-pg-harness-dsn")
        self.assertEqual(tgt["creationPolicy"], "Owner")
        tpl = tgt["template"]
        self.assertEqual(tpl["engineVersion"], "v2")
        self.assertEqual(tpl["mergePolicy"], "Replace")
        self.assertEqual(tpl["data"], {"database-url": DSN})

    def test_existing_objects_untouched(self):
        kinds = sorted((d["kind"], d["metadata"]["name"]) for d in docs())
        self.assertEqual(
            kinds,
            sorted(
                [
                    ("ServiceAccount", "strive-pg-harness-eso"),
                    ("Certificate", "strive-pg-harness-openbao-ca"),
                    ("SecretStore", "strive-pg-harness-store"),
                ]
                + [("ExternalSecret", name) for name in list(PASSWORDS) + list(DSNS)]
            ),
        )


class ServiceRoleExternalSecrets(unittest.TestCase):
    """The four service roles' Secrets: the same store, one OpenBao document each."""

    def _common(self, es, name, document):
        self.assertEqual(es["apiVersion"], "external-secrets.io/v1")
        self.assertEqual(es["metadata"]["namespace"], "strive-ailab")
        self.assertEqual(es["spec"]["secretStoreRef"], {"name": "strive-pg-harness-store", "kind": "SecretStore"})
        self.assertEqual(es["spec"]["refreshInterval"], "1h")
        self.assertEqual(
            es["spec"]["data"],
            [{"secretKey": "password", "remoteRef": {"key": document, "property": "password"}}],
        )
        self.assertEqual(es["spec"]["target"]["name"], name)
        self.assertEqual(es["spec"]["target"]["creationPolicy"], "Owner")

    def test_password_secrets_render_the_password_and_the_role(self):
        for name, document in PASSWORDS.items():
            with self.subTest(name=name):
                es = external_secret(name)
                self._common(es, name, document)
                if name not in SERVICE_ROLE_OF:  # the harness's, unchanged
                    self.assertNotIn("template", es["spec"]["target"])
                    continue
                tpl = es["spec"]["target"]["template"]
                self.assertEqual(tpl["engineVersion"], "v2")
                self.assertEqual(tpl["mergePolicy"], "Replace")
                self.assertEqual(tpl["data"], {"username": SERVICE_ROLE_OF[name], "password": "{{ .password }}"})

    def test_dsn_secrets_render_database_url_and_the_role(self):
        for name, (document, url) in DSNS.items():
            with self.subTest(name=name):
                es = external_secret(name)
                self._common(es, name, document)
                tpl = es["spec"]["target"]["template"]
                self.assertEqual(tpl["engineVersion"], "v2")
                self.assertEqual(tpl["mergePolicy"], "Replace")
                expected = {"database-url": url}
                if name in SERVICE_ROLE_OF:
                    expected["username"] = SERVICE_ROLE_OF[name]
                self.assertEqual(tpl["data"], expected)

    def test_service_role_secrets_are_named_for_their_role(self):
        """strive-pg-<role>, or strive-pg-<role>-dsn, with `_` written `-`; the username key and a
        URL's user name the same role."""
        rendered = {d["spec"]["target"]["name"] for d in docs() if d["kind"] == "ExternalSecret"}
        self.assertEqual({n for n in rendered if n not in ("strive-pg-harness", "strive-pg-harness-dsn")},
                         set(SERVICE_ROLE_OF))
        for name, role in SERVICE_ROLE_OF.items():
            with self.subTest(name=name):
                stem = "strive-pg-" + role.replace("_", "-")
                self.assertIn(name, (stem, stem + "-dsn"))
                if name in DSNS:
                    self.assertIn("://%s:" % role, DSNS[name][1])

    def test_each_dsn_names_the_role_and_database_of_its_document(self):
        roles = {
            "strive/pg-harness": ("harness", "harness"),
            "strive/pg-hatchet": ("hatchet", "hatchet"),
            "strive/pg-airlock-owner": ("airlock_owner", "airlock"),
            "strive/pg-workflow-owner": ("workflow_owner", "workflow"),
        }
        for name, (document, url) in DSNS.items():
            role, database = roles[document]
            with self.subTest(name=name):
                self.assertIn("://%s:" % role, url)
                rendered = external_secret(name)["spec"]["target"]["template"]["data"]["database-url"]
                expected = urlsplit(url.replace("{{ .password | urlquery }}", "test-password"))
                parsed = urlsplit(rendered.replace("{{ .password | urlquery }}", "test-password"))
                self.assertEqual(parsed.netloc, "%s:test-password@%s" % (role, HOST))
                self.assertEqual(parsed.path, "/" + database)
                self.assertEqual(parsed.query, expected.query)
                self.assertEqual(parsed.fragment, "")


class BootstrapJobPasswords(unittest.TestCase):
    """The bootstrap Job reads each role's password from that role's `password` Secret, optionally (an
    absent Secret skips the role), under the env name bootstrap.py reads."""

    EXPECTED = {
        "HARNESS_PASSWORD": "strive-pg-harness",
        "KEYCLOAK_PASSWORD": "strive-pg-keycloak",
        "HATCHET_PASSWORD": "strive-pg-hatchet",
        "AIRLOCK_OWNER_PASSWORD": "strive-pg-airlock-owner",
        "WORKFLOW_OWNER_PASSWORD": "strive-pg-workflow-owner",
    }

    def test_job_env_maps_each_password_secret_optionally(self):
        job = yaml.safe_load((TREE / "bootstrap-job.yaml").read_text(encoding="utf-8"))
        (container,) = job["spec"]["template"]["spec"]["containers"]
        refs = {
            e["name"]: e["valueFrom"]["secretKeyRef"]
            for e in container["env"]
            if "secretKeyRef" in e.get("valueFrom", {}) and e["valueFrom"]["secretKeyRef"]["name"] != "strive-pg-superuser"
        }
        self.assertEqual(
            refs, {env: {"name": name, "key": "password", "optional": True} for env, name in self.EXPECTED.items()}
        )
        self.assertEqual(job["metadata"]["name"], "strive-pg-harness-bootstrap", "a new Job would be a 7th D4 object")

    def test_bootstrap_reads_the_same_names(self):
        text = (TREE / "bootstrap.py").read_text(encoding="utf-8")
        for env, secret in self.EXPECTED.items():
            with self.subTest(env=env):
                self.assertIn('"env": "%s", "secret": "%s"' % (env, secret), text)

    def test_every_password_secret_is_rendered_here(self):
        rendered = {d["spec"]["target"]["name"] for d in docs() if d["kind"] == "ExternalSecret"}
        self.assertLessEqual(set(self.EXPECTED.values()), rendered)


class OwnershipPhase(unittest.TestCase):
    """Decision B's transition (program-cutover D4, platform #3563): the bootstrap Job names its phase
    explicitly, and pg-sync makes each database's dedicated owner a default-privilege grantor, so a
    table hatchet creates is readable by the dw read-only roles at once (also while pg-sync is
    suspended in the cutover window). keycloak is never a pg-sync database."""

    PHASE = "transition"
    GRANTORS = "airlock=airlock_owner workflow=workflow_owner hatchet=hatchet"

    def test_job_names_its_phase(self):
        job = yaml.safe_load((TREE / "bootstrap-job.yaml").read_text(encoding="utf-8"))
        (container,) = job["spec"]["template"]["spec"]["containers"]
        env = {e["name"]: e.get("value") for e in container["env"]}
        self.assertEqual(env.get("OWNERSHIP_PHASE"), self.PHASE)

    def test_pg_sync_maps_every_dedicated_owner(self):
        path = TREE.parent / "platform-access/pg-sync.yaml"
        values = []
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if not doc or doc.get("kind") not in ("CronJob", "Job"):
                continue
            spec = doc["spec"]
            pod = (spec["jobTemplate"]["spec"] if doc["kind"] == "CronJob" else spec)["template"]["spec"]
            for c in pod["containers"]:
                for e in c.get("env", []):
                    if e["name"] == "PG_OWNER_DEFAULT_PRIV_GRANTORS":
                        values.append((doc["kind"], e["value"]))
        self.assertEqual(sorted(k for k, _ in values), ["CronJob", "Job"])
        for kind, value in values:
            with self.subTest(kind=kind):
                self.assertEqual(value, self.GRANTORS)


if __name__ == "__main__":
    unittest.main()
