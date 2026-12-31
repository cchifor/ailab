#!/usr/bin/env python3
"""The docker.io on-demand sync in the Zot registry must never match a namespace we publish.

Subject: ansible/roles/registry_zot/templates/config.json.j2 + defaults/main.yml.

WHY (ailab#420, recurred 2026-09-26). The mirror.gcr.io / registry-1.docker.io sync entry had
`"content": [{"prefix": "**"}]`, which also matches `strive/**` and every other namespace CI
pushes. Every TAG lookup of our own images then starts an upstream on-demand sync for something
that cannot exist upstream (9,036 `failed to sync image` in one day, almost all `strive/*`), and a
sync that never settles wedges every later request for that reference ("image already demanded,
waiting on channel"): tag-manifest reads hang while `/v2/` stays green (cchifor/platform#788). The
allowlist that fixed it on 2026-08-26 was applied by hand and silently lost when the role re-rendered
the config on 2026-09-25. These tests pin it in the IaC. Zot content filters have no negation, so an
explicit allowlist is the only way to express "never proxy our own namespaces".

Run:

    python3 -m unittest discover -s scripts/tests -p "test_*.py" -v
"""
import json
import re
import unittest

from test_registry_zot_retention import _first_retention_policy, _load_defaults, _render_config

#: Namespaces CI/agents PUSH to registry.chifor.me (checked against the live store 2026-09-26).
#: None may ever be eligible for docker.io on-demand sync.
LOCAL_NAMESPACES = {
    "strive", "agentforge", "testpool", "trueswarm", "trueswarm-admin", "muse-stream", "test",
}

#: Docker Hub namespaces the platform/ailab stacks pull through the mirror today (the live store
#: plus every docker.io reference in both repos). Dropping one makes that image 404 on the mirror
#: and fall back to anonymous Docker Hub (the 429 ADR 0014 exists to avoid).
MUST_MIRROR = [
    "library/**", "pgvector/**", "rustfs/**", "valkey/**", "grafana/**", "prom/**", "qdrant/**",
    "curlimages/**", "dpage/**", "minio/**", "nginxinc/**", "testcontainers/**", "moby/**",
    "docker/**", "openbao/**", "gitea/**", "verdaccio/**", "koalaman/**", "headlamp-k8s/**",
    "alpine/**", "cloudflare/**",
    # root-level repos pulled by explicit short path (registry.chifor.me/debian, …/postgres)
    "debian", "postgres",
]


#: Same pattern tasks/main.yml asserts on each prefix's first path component.
NAMESPACE_RE = r"^[a-z0-9][a-z0-9._-]*$"


def _dockerhub_entry(parsed: dict) -> dict:
    for reg in parsed["extensions"]["sync"]["registries"]:
        if "https://mirror.gcr.io" in reg["urls"]:
            return reg
    raise AssertionError("no mirror.gcr.io sync registry in the rendered config")


def parse_config(text: str) -> dict:
    """The rendered config; a key that one object has twice is an error, where json.loads would keep the last."""
    def unique(pairs):
        repeated = sorted({k for k, _ in pairs if [key for key, _ in pairs].count(k) > 1})
        if repeated:
            raise ValueError("repeated key in one object of the zot config: %s" % repeated)
        return dict(pairs)

    return json.loads(text, object_pairs_hook=unique)


def repeated_upstreams(parsed: dict) -> list:
    """Upstreams that more than one sync entry (or one entry twice) names, however the URL is written."""
    urls = [u.lower().rstrip("/") for r in parsed["extensions"]["sync"]["registries"] for u in r["urls"]]
    return sorted({u for u in urls if urls.count(u) > 1})


class RegistryZotSyncAllowlistTest(unittest.TestCase):
    def setUp(self):
        self.parsed = parse_config(_render_config())
        self.prefixes = [c["prefix"] for c in _dockerhub_entry(self.parsed)["content"]]

    def test_no_catch_all(self):
        for p in self.prefixes:
            self.assertFalse(p.startswith("*"), f"wildcard-leading prefix {p!r} matches everything")

    def test_namespace_is_literal(self):
        # A glob in the namespace (`str*/**`) would dodge the membership check below and still
        # match strive/*; tasks/main.yml asserts the same pattern at apply time.
        for p in self.prefixes:
            self.assertRegex(p.split("/", 1)[0], NAMESPACE_RE, f"{p!r}: namespace must be literal")

    def test_literal_rule_rejects_a_wildcard_namespace(self):
        for bad in ("**", "*", "str*/**", "stri?e/**", "[s]trive/**"):
            self.assertIsNone(re.match(NAMESPACE_RE, bad.split("/", 1)[0]), bad)

    def test_no_local_namespace_is_synced(self):
        for p in self.prefixes:
            self.assertNotIn(
                p.split("/", 1)[0], LOCAL_NAMESPACES, f"{p!r} would sync a namespace we publish"
            )

    def test_every_pulled_through_namespace_is_kept(self):
        missing = [p for p in MUST_MIRROR if p not in self.prefixes]
        self.assertEqual(missing, [], "these would 404 on the mirror and fall back to Docker Hub")

    def test_local_namespaces_are_declared_in_defaults(self):
        # The role asserts against this list at apply time; keep the two in step.
        self.assertEqual(set(_load_defaults()["registry_zot_local_namespaces"]), LOCAL_NAMESPACES)

    def test_other_upstreams_unchanged(self):
        regs = {r["urls"][0]: [c["prefix"] for c in r["content"]]
                for r in self.parsed["extensions"]["sync"]["registries"]}
        self.assertEqual(regs["https://quay.io"], ["keycloak/**"])
        self.assertEqual(regs["https://mcr.microsoft.com"], ["playwright", "playwright/**"])
        # ADR 0050: exactly the agent-sandbox controller, the one registry.k8s.io image the cluster pulls.
        self.assertEqual(regs["https://registry.k8s.io"], ["agent-sandbox/agent-sandbox-controller"])
        # Exactly six: cosign (ADR 0051, the Workbricks image signer), the applier's two images and its chart (ADR 0052),
        # and the Workbricks cell's CloudNativePG database and pooler images (ADR 0051, the cell's allowlist).
        self.assertEqual(regs["https://ghcr.io"], ["sigstore/cosign/cosign", "flux-iac/tofu-controller",
                                                   "flux-iac/tf-runner", "flux-iac/charts/tofu-controller",
                                                   "cloudnative-pg/postgresql", "cloudnative-pg/pgbouncer"])
        self.assertEqual(set(regs), {"https://quay.io", "https://mcr.microsoft.com", "https://registry.k8s.io",
                                     "https://ghcr.io", "https://mirror.gcr.io"})

    def test_every_upstream_url_is_in_one_entry_only(self):
        """test_other_upstreams_unchanged keys the entries by URL, so a second block for the same upstream (two PRs
        each adding an https://ghcr.io entry, say) would be invisible there. One entry per URL, holding every name."""
        self.assertEqual(repeated_upstreams(self.parsed), [])
        registries = self.parsed["extensions"]["sync"]["registries"]
        for again in ("https://ghcr.io", "https://ghcr.io/", "https://GHCR.io"):
            registries.append({"urls": [again], "content": [{"prefix": "**"}]})
            self.assertEqual(repeated_upstreams(self.parsed), ["https://ghcr.io"])
            registries.pop()

    def test_a_second_content_key_in_one_entry_is_refused(self):
        """Two PRs that each fill the one https://ghcr.io entry can also merge into two "content" lines in it. json.loads
        keeps the last one and says nothing, so the list below would be right whatever the first one holds."""
        text = _render_config()
        content, = re.findall(r'^ *"content": \[.*"sigstore/cosign/cosign".*\]$', text, re.M)
        twice = text.replace(content, '          "content": [{ "prefix": "**" }],\n' + content)
        self.assertEqual(json.loads(twice), self.parsed)  # what the other tests would have seen
        with self.assertRaisesRegex(ValueError, "repeated key.*content"):
            parse_config(twice)

    def test_agent_sandbox_is_not_a_local_namespace(self):
        self.assertNotIn("agent-sandbox", LOCAL_NAMESPACES)

    def test_flux_iac_is_not_a_local_namespace(self):
        self.assertNotIn("flux-iac", LOCAL_NAMESPACES)

    def test_sigstore_is_not_a_local_namespace(self):
        self.assertNotIn("sigstore", LOCAL_NAMESPACES)

    def test_cloudnative_pg_is_not_a_local_namespace(self):
        self.assertNotIn("cloudnative-pg", LOCAL_NAMESPACES)

    def test_every_ghcr_repository_keeps_its_untagged_manifests(self):
        """The ghcr.io repositories are pulled by digest alone, so their manifests carry no tag. The first retention
        policy that matches each must keep untagged manifests and every tag, or GC drops a pinned digest that zot cannot
        sync again by digest."""
        policies = self.parsed["storage"]["retention"]["policies"]
        ghcr, = (r for r in self.parsed["extensions"]["sync"]["registries"] if r["urls"] == ["https://ghcr.io"])
        for repo in (c["prefix"] for c in ghcr["content"]):
            policy = _first_retention_policy(policies, repo)
            self.assertIs(policy["deleteUntagged"], False, repo)
            self.assertEqual(policy["keepTags"], [{"patterns": [".*"]}], repo)

    def test_the_ghcr_entry_restarts_zot_and_the_runbook_says_so(self):
        """A sync entry is not reload-safe: the helper classes adding the ghcr.io one as a restart (a registry outage),
        and the signer's unsuspend condition names the run that accepts it."""
        import copy, importlib.util, pathlib
        root = pathlib.Path(__file__).resolve().parents[2]
        spec = importlib.util.spec_from_file_location(
            "zot_config_apply_sync", root / "ansible/roles/registry_zot/files/zot-config-apply.py")
        zca = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(zca)
        before = copy.deepcopy(self.parsed)
        regs = before["extensions"]["sync"]["registries"]
        regs[:] = [r for r in regs if r["urls"] != ["https://ghcr.io"]]
        mode, paths, _ = zca.classify(before, self.parsed)
        self.assertEqual(mode, "restart")
        self.assertTrue(paths and all(p.startswith("extensions.sync") for p in paths), paths)
        runbook = (root / "docs/runbooks/workbricks-cell.md").read_text()
        # The restart does not wait for the flag: the next run restarts zot, whether or not it is set.
        flat = " ".join(runbook.split())
        self.assertIn("3. A `just registry` run has applied the `ghcr.io` sync entry", flat)
        self.assertIn("**Since #2688 merged (2026-12-26), the NEXT `just registry` run restarts zot, whether or not "
                      "`registry_zot_config_allow_restart` is set**", flat)
        self.assertIn("The operator plans ONE run, with notice, after the owner's answer", flat)
        self.assertIn("about 43 s", flat)
        lines = (root / "ansible/roles/registry_zot/defaults/main.yml").read_text().splitlines()
        defaults = " ".join(" ".join(line.lstrip("# ") for line in lines).split())
        self.assertIn("the NEXT `just registry` run RESTARTS zot, whether or not registry_zot_config_allow_restart is set",
                      defaults)


if __name__ == "__main__":
    unittest.main()
