"""Pins the Renovate lookup fixes (renovate.json, the renovate-config ConfigMap, ansible/requirements.yml).

Each of these failed silently before: Renovate logs a lookup failure or drops a rule without failing
its run, and renovate-config-validator accepts every one of them.
"""
import fnmatch
import json
import pathlib
import re
import subprocess
import unittest

REPO = pathlib.Path(__file__).resolve().parents[2]
CONFIGMAP = REPO / 'kubernetes/apps/apps/renovate/config-configmap.yaml'
TAGLESS_PINS = {
    'registry.chifor.me/llm-router/router',
    'registry.chifor.me/relay/control-plane',
    'registry.chifor.me/headlamp-k8s/headlamp-plugin-flux',
}


def config_js():
    text = CONFIGMAP.read_text(encoding='utf-8')
    return text.split('config.js: |', 1)[1]


def reject_duplicate_keys(pairs):
    keys = [k for k, _ in pairs]
    dupes = sorted({k for k in keys if keys.count(k) > 1})
    if dupes:
        raise ValueError('duplicate JSON keys: %s' % dupes)
    return dict(pairs)


def _path_matches(path, pattern):
    """Whether a matchFileNames entry might match a repo path. Renovate uses minimatch; where this cannot model
    it, the answer is True (a negation `!...`, or a brace set `{a,b}`), so could_apply() never drops a rule that
    might apply."""
    if pattern.startswith('!') or '{' in pattern:
        return True
    pure = pathlib.PurePosixPath(path)
    if hasattr(pure, 'full_match'):  # Python 3.13+: '**' matches zero or more segments, as in minimatch
        return pure.full_match(pattern)
    # Older Pythons: fnmatch's '*' also crosses '/', which widens the match; '/**/' needs a directory there, so
    # the zero-directory form is tried too.
    return fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(path, pattern.replace('/**/', '/'))


def _name_matches(package, pattern):
    """Whether a matchPackageNames entry might match a package: '/regex/' (with an `i` flag or none), a glob, or
    an exact name; a glob or an exact name in any case, as Renovate matches them case-insensitively. A negation
    (`!name`, `!/regex/`) or a regex with any other flag is answered True, so could_apply() never drops a rule
    that might apply."""
    if pattern.startswith('!'):
        return True
    regex = re.fullmatch(r'/(.+)/([a-z]*)', pattern)
    if regex:
        if regex.group(2) not in ('', 'i'):
            return True
        return re.search(regex.group(1), package, re.IGNORECASE if regex.group(2) else 0) is not None
    if any(c in pattern for c in '*?['):
        return fnmatch.fnmatchcase(package.lower(), pattern.lower())
    return package.lower() == pattern.lower()


def could_apply(rule, path, package=None):
    """Whether a packageRule can apply to `path` (and `package`, when given), judged by its file and package
    matchers only. Any other matcher (managers, update types, ...) can only narrow a rule, and a pattern this
    cannot model counts as a match, so a rule dropped here is one that cannot apply."""
    files = rule.get('matchFileNames')
    if files and not any(_path_matches(path, f) for f in files):
        return False
    names = rule.get('matchPackageNames')
    if package is not None and names and not any(_name_matches(package, n) for n in names):
        return False
    return True


class GlobalConfigTest(unittest.TestCase):
    def test_single_host_rules_key(self):
        # A JS object literal keeps only the LAST of two equal keys, so a second `hostRules:` would
        # silently drop the registry.chifor.me grant (or the other rules). Add host rules to the one array.
        keys = re.findall(r'''^\s*['"]?hostRules['"]?\s*:''', config_js(), re.M)
        self.assertEqual(len(keys), 1, 'config.js must define hostRules exactly once')

    def test_registry_grant_is_scoped_to_docker(self):
        self.assertRegex(
            config_js(),
            r"\{\s*matchHost:\s*'registry\.chifor\.me',\s*hostType:\s*'docker',\s*allowInternal:\s*true\s*\}")

    def test_topic_discovery_keeps_a_repository_floor(self):
        # Discovery by topic alone fails silently: a broken topic search or a lost grant makes Renovate run zero
        # repositories and exit 0. With `repositories` next to it, an empty discovery keeps that list instead.
        js = config_js()
        self.assertRegex(js, r"(?m)^\s*autodiscover:\s*true,")
        self.assertRegex(js, r"(?m)^\s*autodiscoverTopics:\s*\['renovate'\],")
        m = re.search(r"(?m)^\s*repositories:\s*\[([^\]]*)\],", js)
        self.assertIsNotNone(m, 'config.js must keep a repositories floor next to autodiscover')
        self.assertIn("'cchifor/ailab'", m.group(1))
        for key in ('autodiscover', 'repositories'):
            self.assertEqual(len(re.findall(r"(?m)^\s*%s:" % key, js)), 1, key)


class RepoConfigTest(unittest.TestCase):
    def setUp(self):
        text = (REPO / 'renovate.json').read_text(encoding='utf-8')
        self.config = json.loads(text, object_pairs_hook=reject_duplicate_keys)

    def test_tagless_registry_pins_are_disabled(self):
        disabled = set()
        for rule in self.config['packageRules']:
            if rule.get('enabled') is False and not rule.get('matchFileNames'):
                disabled.update(rule.get('matchPackageNames', []))
        self.assertLessEqual(TAGLESS_PINS, disabled)

    def test_tagged_registry_mirrors_stay_tracked(self):
        for rule in self.config['packageRules']:
            if rule.get('enabled') is False:
                for name in rule.get('matchPackageNames', []):
                    self.assertFalse(name in ('registry.chifor.me/**', '/^registry\\.chifor\\.me\\//'),
                                     'a rule disables the whole registry: %s' % name)


    def test_campaign_freeze_holds_relay_paths(self):
        # The Relay qualification campaign freeze (R1 to the canary): the last rule disables every
        # Relay, Router, journal, ledger and researcher path, so no earlier rule re-enables them.
        rule = self.config['packageRules'][-1]
        # No other matcher may narrow it (matchManagers, matchDatasources, matchUpdateTypes, ...).
        self.assertEqual(set(rule), {'description', 'matchFileNames', 'enabled'})
        self.assertIs(rule['enabled'], False)
        frozen = {'kubernetes/apps/apps/relay/**', 'kubernetes/apps/apps/llm-router/**',
                  'kubernetes/apps/relay-*/**', 'kubernetes/components/relay-*/**',
                  'kubernetes/components/llm-router-*/**', 'kubernetes/optional/relay-*/**'}
        # The two OpenBao Jobs that provision the Relay budget and Router credentials: an image bump would
        # re-run a provisioning Job inside the campaign.
        jobs = {'kubernetes/apps/infrastructure/security/openbao/relay-budget-provision-job.yaml',
                'kubernetes/apps/infrastructure/security/openbao/relay-router-provision-job.yaml'}
        self.assertEqual(set(rule['matchFileNames']), frozen | jobs)
        for path in sorted(jobs):
            self.assertTrue((REPO / path).is_file(), path)
        # Every pattern must match real manifests, so a typo or a rename cannot lift the freeze quietly.
        for pattern in sorted(frozen):
            # pathlib's trailing '**' yields directories only; '**/*' yields the files under them.
            files = REPO.glob(pattern[:-2] + '**/*')
            self.assertTrue(any(f.is_file() and f.suffix in ('.yaml', '.yml') for f in files),
                            'no manifest matches %s' % pattern)
        # The files Renovate #1932 changed (relay-postgres and backup-database) are inside the freeze.
        for path in ('kubernetes/apps/apps/relay/postgres.yaml', 'kubernetes/apps/apps/relay/backup.yaml',
                     'kubernetes/apps/apps/relay/relay.yaml'):
            self.assertTrue((REPO / path).is_file(), path)
            self.assertTrue(path.startswith('kubernetes/apps/apps/relay/'))

    def test_open_webui_digest_bumps_disabled(self):
        # Owner decision 2026-11-27 (closing #2004): Open WebUI's moving `main` digest runs one-way migrations on the
        # shared openwebui database, so Renovate never proposes it; repins are deliberate and by hand.
        rules = [r for r in self.config['packageRules']
                 if r.get('matchPackageNames') == ['ghcr.io/open-webui/open-webui'] and r.get('enabled') is False]
        self.assertEqual(len(rules), 1)
        rule = rules[0]
        self.assertEqual(rule['matchUpdateTypes'], ['digest'])
        self.assertEqual(rule['matchFileNames'], ['kubernetes/apps/apps/ai/open-webui.yaml'])
        self.assertTrue((REPO / rule['matchFileNames'][0]).is_file())
        # It must not be the last rule: the campaign freeze stays last (test_campaign_freeze_holds_relay_paths).
        self.assertIsNot(rule, self.config['packageRules'][-1])

    def test_litellm_held_at_its_audited_minor(self):
        # LiteLLM 1.110 changes the chatgpt/ route's wire body and drops accounting tables (#1968): the hold
        # stays until that audit lands, and the three gateway manifests stay on a tag the hold allows.
        holds = [r for r in self.config['packageRules'] if r.get('matchPackageNames') == ['ghcr.io/berriai/litellm']]
        self.assertEqual(len(holds), 1)
        self.assertEqual(set(holds[0]), {'description', 'matchPackageNames', 'allowedVersions'})
        allowed = holds[0]['allowedVersions']
        self.assertTrue(allowed.startswith('/') and allowed.endswith('/'), allowed)
        pattern = re.compile(allowed[1:-1])
        for name in ('litellm.yaml', 'litellm-local.yaml', 'litellm-vkeys.yaml'):
            text = (REPO / 'kubernetes/apps/apps/ai' / name).read_text(encoding='utf-8')
            tags = re.findall(r'ghcr\.io/berriai/litellm:([^@\s]+)@sha256:[0-9a-f]{64}', text)
            self.assertTrue(tags, name)
            for tag in tags:
                self.assertRegex(tag, pattern, '%s pins %s outside the hold' % (name, tag))
        self.assertIsNone(pattern.search('1.110.3'), 'the hold must exclude the unaudited 1.110 line')
        self.assertIsNone(pattern.search('v1.110.3'), 'the hold must exclude the unaudited 1.110 line')

    def test_negative_tests_follow_the_probe_freeze(self):
        # The cell's negative admission tests run the S2S probe's python image (test_workbricks_c1_images requires the
        # two equal), and the probe's image is frozen, so Renovate must not move the negative tests alone (#2709).
        package = 'mirror.gcr.io/library/python'
        rules = self.config['packageRules']
        for path in ('kubernetes/apps/infrastructure/s2s-phase4-probe/job.yaml',
                     'kubernetes/apps/infrastructure/workbricks-c1-images/negative-tests.yaml'):
            images = re.findall(r'(?m)^\s*image:\s*(\S+)', (REPO / path).read_text(encoding='utf-8'))
            self.assertTrue(images, path)
            for image in images:
                self.assertTrue(image.startswith(package + ':'), (path, image))
            holds = [i for i, r in enumerate(rules)
                     if r.get('matchFileNames') == [path] and r.get('matchPackageNames') == [package]]
            self.assertEqual(len(holds), 1, path)
            rule = rules[holds[0]]
            self.assertEqual(set(rule), {'description', 'matchFileNames', 'matchPackageNames', 'enabled'}, path)
            self.assertIs(rule['enabled'], False, path)
            self.assertTrue(could_apply(rule, path, package), path)
            # Later packageRules win: no later rule that can apply to this file and package may turn updates back on.
            self.assertEqual([r.get('description', '')[:80] for r in rules[holds[0] + 1:]
                              if r.get('enabled') is True and could_apply(r, path, package)], [], path)

    def test_vendored_agent_sandbox_tree_is_never_edited(self):
        # ADR 0050 (Upgrades) moves an agent-sandbox release only by re-vendoring its manifest and updating the sha256
        # and digest pins together. Renovate's bump of the manifest's image tag alone broke the byte-for-byte pin
        # (test_agent_sandbox) and changed nothing that runs (#2691).
        tree = 'kubernetes/apps/infrastructure/agent-sandbox/**'
        rules = self.config['packageRules']
        holds = [i for i, r in enumerate(rules) if tree in r.get('matchFileNames', [])]
        self.assertEqual(len(holds), 1)
        rule = rules[holds[0]]
        self.assertEqual(rule, {'description': rule['description'], 'matchFileNames': [tree], 'enabled': False})
        # The pattern covers the vendored manifest whose image line Renovate edited.
        directory = REPO / tree[:-len('/**')]
        manifests = sorted(p.name for p in directory.glob('sandbox-v*.yaml'))
        self.assertEqual(len(manifests), 1, manifests)
        self.assertIn('/agent-sandbox-controller:v', (directory / manifests[0]).read_text(encoding='utf-8'))
        # Every file of the tree is held, and later packageRules win: no later rule that can apply to one of them
        # (any package) may turn updates back on.
        files = sorted(p.relative_to(REPO).as_posix() for p in directory.rglob('*') if p.is_file())
        self.assertIn(directory.relative_to(REPO).as_posix() + '/' + manifests[0], files)
        for path in files:
            self.assertTrue(could_apply(rule, path), path)
            self.assertEqual([r.get('description', '')[:80] for r in rules[holds[0] + 1:]
                              if r.get('enabled') is True and could_apply(r, path)], [], path)

    def _hold(self, paths, package, keys):
        """The one rule that holds `package` in exactly `paths`, with nothing but `keys`, and the versions it allows."""
        rules = self.config['packageRules']
        holds = [i for i, r in enumerate(rules)
                 if r.get('matchPackageNames') == [package] and set(paths) & set(r.get('matchFileNames', []))]
        self.assertEqual(len(holds), 1, 'renovate.json needs exactly one rule that holds %s in %s' % (package, paths))
        rule = rules[holds[0]]
        files = rule['matchFileNames']
        self.assertEqual(sorted(files), sorted(paths), 'matchFileNames of the rule that holds %s lacks %s and has too many: %s'
                         % (package, sorted(set(paths) - set(files)), sorted(set(files) - set(paths))))
        self.assertEqual(set(rule), {'description', 'matchFileNames', 'matchPackageNames', 'allowedVersions'} | keys)
        for path in paths:
            # Later packageRules win: none that can apply here may allow other versions. And none switches the updates
            # off, so what the hold allows still comes.
            self.assertEqual([r.get('description', '')[:80] for r in rules[holds[0] + 1:]
                              if 'allowedVersions' in r and could_apply(r, path, package)], [], path)
            self.assertEqual([r.get('description', '')[:80] for r in rules
                              if r.get('enabled') is False and could_apply(r, path, package)], [], path)
        self.assertTrue(rule['allowedVersions'].startswith('/') and rule['allowedVersions'].endswith('/'))
        return rule, re.compile(rule['allowedVersions'][1:-1])

    def test_opentofu_in_ci_stays_in_the_series_of_the_appliers_runner(self):
        # CI validates the modules and writes the lock files for the in-cluster applier, so it stays in the OpenTofu series
        # of the applier's runner. #2987 proposed 1.13.14 while that runner had 1.12.1.
        workflows = sorted(p for p in (REPO / '.gitea/workflows').glob('*.y*ml')
                           if 'opentofu/setup-opentofu@' in p.read_text(encoding='utf-8'))
        self.assertTrue(workflows)
        # The package is the name that Renovate's github-actions manager gives `tofu_version` (its depName is `opentofu`,
        # which matchPackageNames does not look at). A new workflow that installs OpenTofu belongs into the rule too.
        rule, allowed = self._hold([p.relative_to(REPO).as_posix() for p in workflows], 'opentofu/opentofu',
                                   {'extractVersion'})
        # The OpenTofu of an image cannot be read here, so the comment above the runner's tag says it. Both are held
        # together: a new runner is red until somebody has read what it has.
        runner = re.search(r'bundles OpenTofu (\d+\.\d+\.\d+)\.\s+tag: "([^"@]+)@sha256:[0-9a-f]{64}"',
                           (REPO / 'kubernetes/apps/tofu-controller/helmrelease.yaml').read_text(encoding='utf-8'))
        self.assertIsNotNone(runner, "helmrelease.yaml says right above the runner's tag which OpenTofu that image has")
        self.assertEqual((runner[2], runner[1]), ('v0.17.0', '1.12.1'),
                         "another runner image, or another OpenTofu in it: read ARG TOFU_VERSION in runner.Dockerfile at the "
                         "runner's tag, correct the comment in helmrelease.yaml and this pair, and move or lift the rule in "
                         "renovate.json if the series is a new one")
        major, minor = (int(part) for part in runner[1].split('.')[:2])

        def offered(tag):
            """What Renovate writes for a release: its tag without the `v`, which these files do not have."""
            found = re.search(rule['extractVersion'].replace('(?<', '(?P<'), tag)
            return found['version'] if found and allowed.search(found['version']) else None

        self.assertEqual(offered('v%d.%d.16' % (major, minor)), '%d.%d.16' % (major, minor))
        for other in ('v%d.%d.0' % (major, minor + 1), 'v%d.%d0.0' % (major, minor), 'v%d.0.0' % (major + 1)):
            self.assertIsNone(offered(other), other)
        for path in workflows:
            pins = re.findall(r'(?m)^\s*tofu_version:\s*"([^"]+)"', path.read_text(encoding='utf-8'))
            self.assertTrue(pins, path.name)
            for pin in pins:
                self.assertRegex(pin, allowed, path.name)

    def test_the_host_run_containers_python_stays_in_its_tested_series(self):
        # scripts/relay_agent_host_run.py was tested with Python 3.13 (its test runs in Debian 13). #3015 proposed 3.15.
        path, package = 'scripts/relay-agent-host-run/compose.yaml', 'docker.io/library/python'
        # No matcher for update types and no `enabled`: new digests of the held tag go on coming.
        _, allowed = self._hold([path], package, set())
        tags = re.findall(r'(?m)^\s*image:\s*%s:([^@\s]+)@sha256:[0-9a-f]{64}\s*$' % re.escape(package),
                          (REPO / path).read_text(encoding='utf-8'))
        self.assertTrue(tags)
        for tag in tags + ['3.13.9-bookworm']:
            self.assertRegex(tag, allowed)
        for tag in ('3.14-bookworm', '3.15-bookworm', '3.130-bookworm', '4.13-bookworm'):
            self.assertNotRegex(tag, allowed)

    def test_could_apply_reads_file_and_package_matchers(self):
        # The precedence checks above are only as good as this filter: it must keep a rule that names the path or
        # the package by glob, regex or exact name, and drop one scoped elsewhere.
        path = 'kubernetes/apps/infrastructure/agent-sandbox/sandbox-v1.0.7.yaml'
        package = 'mirror.gcr.io/library/python'
        self.assertTrue(could_apply({'enabled': True}, path, package))
        self.assertTrue(could_apply({'matchFileNames': ['kubernetes/apps/infrastructure/**']}, path))
        self.assertTrue(could_apply({'matchFileNames': [path], 'matchPackageNames': ['/^mirror\\.gcr\\.io\\//']},
                                    path, package))
        self.assertTrue(could_apply({'matchPackageNames': ['mirror.gcr.io/**']}, path, package))
        self.assertTrue(could_apply({'matchPackageNames': [package]}, path, package))
        self.assertFalse(could_apply({'matchFileNames': ['kubernetes/apps/apps/relay/**']}, path))
        self.assertFalse(could_apply({'matchPackageNames': ['docker.io/library/node']}, path, package))
        self.assertFalse(could_apply({'matchPackageNames': ['/^ghcr\\.io\\//']}, path, package))
        # What it cannot model counts as a match: negations, brace sets, regexes with flags other than `i`.
        self.assertTrue(could_apply({'matchPackageNames': ['!docker.io/library/node']}, path, package))
        self.assertTrue(could_apply({'matchPackageNames': ['!/^ghcr\\.io\\//']}, path, package))
        self.assertTrue(could_apply({'matchPackageNames': ['/^MIRROR\\.GCR/i']}, path, package))
        self.assertTrue(could_apply({'matchPackageNames': ['/^ghcr/m']}, path, package))
        self.assertTrue(could_apply({'matchFileNames': ['!kubernetes/apps/apps/relay/**']}, path))
        self.assertTrue(could_apply({'matchFileNames': ['kubernetes/apps/{apps,infrastructure}/**']}, path))
        # '/**/' also matches zero directories, as in minimatch.
        self.assertTrue(could_apply({'matchFileNames': ['kubernetes/**/agent-sandbox/sandbox-v1.0.7.yaml']},
                                    'kubernetes/agent-sandbox/sandbox-v1.0.7.yaml'))
        self.assertFalse(could_apply({'matchPackageNames': ['/^ghcr/i']}, path, package))
        # Globs and exact names match in any case.
        self.assertTrue(could_apply({'matchPackageNames': ['Mirror.GCR.io/Library/Python']}, path, package))
        self.assertTrue(could_apply({'matchPackageNames': ['MIRROR.gcr.io/**']}, path, package))


class ProxmoxProviderGroupTest(unittest.TestCase):
    def test_proxmox_provider_moves_as_one_reviewed_group(self):
        # The 0.127 bump split across two PRs a day apart (75dc361d, then #2525) while versions.tf requires one
        # shared pin; every module now moves in one PR that only a human merges (Renovate automerge off, and the
        # no-automerge label, which is what holds a PR at the reviewers' merge engine).
        config = json.loads((REPO / 'renovate.json').read_text(encoding='utf-8'), object_pairs_hook=reject_duplicate_keys)
        rules = config['packageRules']
        mine = [i for i, r in enumerate(rules) if 'bpg/proxmox' in r.get('matchPackageNames', [])]
        self.assertEqual(len(mine), 1)
        rule = rules[mine[0]]
        self.assertEqual(rule['matchPackageNames'], ['bpg/proxmox'])
        self.assertEqual(rule['matchManagers'], ['terraform'])
        self.assertTrue(rule['groupName'])
        self.assertIs(rule['automerge'], False)
        self.assertIn('no-automerge', rule['addLabels'])
        self.assertNotIn('allowedVersions', rule)
        self.assertNotIn('matchFileNames', rule, 'the group must cover every module, not a path subset')
        # Renovate applies packageRules in order and later matches win: only the Relay campaign freeze may follow,
        # and it is scoped to Relay paths (pinned by test_campaign_freeze_holds_relay_paths), so nothing can undo
        # the hold or the group for these modules.
        self.assertEqual(mine[0], len(rules) - 2, 'the proxmox group must be the last rule before the freeze')
        self.assertEqual(set(rules[-1]), {'description', 'matchFileNames', 'enabled'})

        # Every tracked module declaring the provider, in any .tf file (OpenTofu reads required_providers from all).
        tracked = subprocess.run(['git', '-C', str(REPO), 'ls-files', '*.tf'], capture_output=True, text=True,
                                 check=True).stdout.split()
        modules = sorted({str(pathlib.PurePosixPath(f).parent) for f in tracked
                          if re.search(r'source\s*=\s*"bpg/proxmox"', (REPO / f).read_text(encoding='utf-8'))})
        self.assertEqual(modules, ['kubernetes/infra', 'kubernetes/infra/agent-nodes', 'kubernetes/infra/dev-workers',
                                   'kubernetes/infra/registry-lxc', 'kubernetes/infra/relay-agent-firewall',
                                   'kubernetes/infra/relay-agent-pool', 'kubernetes/infra/relay-agent-sdn',
                                   'kubernetes/infra/relay-agent-template', 'kubernetes/infra/reviewers',
                                   'kubernetes/infra/runners', 'tofu'])
        # No ignorePaths glob may hide a module's files from Renovate (matched like Renovate's minimatch globs).
        for module in modules:
            for name in ('versions.tf', '.terraform.lock.hcl'):
                path = pathlib.PurePosixPath(module, name)
                for pattern in config.get('ignorePaths', []):
                    hit = path.full_match(pattern) if hasattr(path, 'full_match') else fnmatch.fnmatch(str(path), pattern)
                    self.assertFalse(hit, '%s hides %s' % (pattern, path))


class AlloyGroupTest(unittest.TestCase):
    CHART = 'kubernetes/apps/infrastructure/monitoring/alloy.yaml'
    OTLP = 'kubernetes/apps/infrastructure/observability/alloy-otlp.yaml'
    SOURCE = 'kubernetes/apps/infrastructure/sources/grafana.yaml'
    GATEWAY = 'kubernetes/apps/infrastructure/loki-push-gateway/deployment.yaml'
    COPY = 'kubernetes/apps/infrastructure/log-store-check/expected-gateway.json'
    IMAGE = 'docker.io/grafana/alloy'

    def setUp(self):
        self.config = json.loads((REPO / 'renovate.json').read_text(encoding='utf-8'),
                                 object_pairs_hook=reject_duplicate_keys)

    def read(self, path):
        return (REPO / path).read_text(encoding='utf-8')

    def test_alloy_chart_and_gateway_image_move_as_one_group(self):
        # #3116 moved the gateway's Alloy alone, six minor versions past the node collector, against the comment above
        # its image ("move both together"), and both reviewers held it. One group now, opened only with all its updates.
        rules = self.config['packageRules']
        mine = [i for i, r in enumerate(rules) if self.IMAGE in r.get('matchPackageNames', [])]
        self.assertEqual(len(mine), 1)
        rule = rules[mine[0]]
        # No other matcher: one (managers, datasources, update types, ...) could drop an update, and the group would
        # then never reach its size.
        self.assertEqual(set(rule), {'description', 'matchFileNames', 'matchPackageNames', 'groupName',
                                     'minimumGroupSize', 'separateMajorMinor'})
        self.assertEqual(rule['matchPackageNames'], ['alloy', self.IMAGE])
        self.assertEqual(rule['matchFileNames'], [self.CHART, self.OTLP, self.GATEWAY, self.COPY])
        self.assertTrue(rule['groupName'])
        self.assertIs(rule['separateMajorMinor'], False, 'a major of one and a minor of the other would split the PR')
        # Both releases of the grafana/alloy chart, at one version: alloy-otlp.yaml says to keep it in lockstep with
        # the node collector.
        versions = []
        for path in (self.CHART, self.OTLP):
            m = re.search(r'(?m)^\s+chart: alloy\n\s+version: "([^"]+)"[^\n]*\n\s+sourceRef:\n\s+kind: HelmRepository\n'
                          r'\s+name: grafana\n\s+namespace: (\S+)$', self.read(path))
            self.assertIsNotNone(m, path)
            versions.append(m[1])
            # Renovate's flux manager resolves the chart by the sourceRef's kind, name and namespace; a mismatch
            # skips it as an unknown registry, and the group never reaches its size.
            self.assertEqual(m[2], 'flux-system', path)
        self.assertEqual(versions[0], versions[1], 'alloy-otlp.yaml: keep in lockstep with monitoring/alloy.yaml')
        self.assertRegex(self.read(self.SOURCE),
                         r'\AapiVersion: source\.toolkit\.fluxcd\.io/v1\nkind: HelmRepository\nmetadata:\n  name: grafana\n'
                         r'  namespace: flux-system\n')
        # That repository is HTTP, not OCI, so the chart's packageName is its name, `alloy`, which
        # matchPackageNames matches.
        self.assertRegex(self.read(self.SOURCE), r'(?m)^  url: https://')
        self.assertNotRegex(self.read(self.SOURCE), r'(?m)^\s+type: oci')
        # Renovate's flux manager reads only gotk-components.yaml by default: it reads these two HelmReleases and the
        # HelmRepository that resolves their chart, and no other file.
        patterns = self.config['flux']['managerFilePatterns']
        self.assertEqual(len(patterns), 3)
        for pattern, path in zip(patterns, (self.CHART, self.OTLP, self.SOURCE)):
            self.assertTrue(pattern.startswith('/^') and pattern.endswith('$/'), pattern)
            self.assertRegex(path, pattern[1:-1])
        # minimumGroupSize counts updates, one per file that names the package. It is all of them, so that neither the
        # chart nor the image opens the PR alone.
        charts = [m for path in (self.CHART, self.OTLP) for m in re.findall(r'(?m)^\s+chart: alloy$', self.read(path))]
        images = [m for path in (self.GATEWAY, self.COPY)
                  for m in re.findall(re.escape(self.IMAGE) + r':[^@"\s]+@sha256:[a-f0-9]{64}', self.read(path))]
        self.assertEqual((len(charts), len(images)), (2, 2))
        self.assertEqual(len(set(images)), 1, 'the gateway and its reviewed copy name one Alloy')
        self.assertEqual(rule['minimumGroupSize'], len(charts) + len(images))
        # Later rules win: none may apply to these files and packages.
        for later in rules[mine[0] + 1:]:
            for path in (self.CHART, self.OTLP, self.GATEWAY, self.COPY):
                for package in ('alloy', self.IMAGE):
                    self.assertFalse(could_apply(later, path, package), later['description'][:80])

    def test_the_gateway_copy_is_tracked_with_the_deployments_images(self):
        # The kubernetes manager reads YAML only. Without a manager for the reviewed copy, a gateway image bump changes
        # the Deployment alone and fails test_log_store_check (the copy must equal the Deployment).
        def covers(pattern):  # a '/regex/' or a glob, as Renovate takes either
            if len(pattern) > 1 and pattern.startswith('/') and pattern.endswith('/'):
                return re.search(pattern[1:-1], self.COPY) is not None
            return _path_matches(self.COPY, pattern)
        managers = [m for m in self.config['customManagers'] if any(covers(p) for p in m['managerFilePatterns'])]
        self.assertEqual(len(managers), 1)
        manager = managers[0]
        self.assertEqual(manager['datasourceTemplate'], 'docker')
        text = self.read(self.COPY)
        found = []
        for js in manager['matchStrings']:
            for m in re.finditer(re.sub(r'\(\?<(\w+)>', r'(?P<\1>', js), text):
                found.append('%s:%s@%s' % (m['depName'], m['currentValue'], m['currentDigest']))
        copied = json.loads(text)['images']
        self.assertEqual(sorted(found), sorted(copied.values()), 'each image of the copy, and nothing else')
        deployment = set(re.findall(r'(?m)^\s+image: (\S+)$', self.read(self.GATEWAY)))
        self.assertEqual(set(found), deployment, 'the same names as the Deployment, so the updates share a PR')
        self.assertIn(copied['alloy'], found)
        # Each rule that can apply to a Deployment image applies to the copy's too, under either manager: else the two
        # could get different targets or PRs, and test_log_store_check would fail Renovate's PR.
        for rule in self.config['packageRules']:
            for image in sorted(deployment):
                name = image.split('@')[0].rsplit(':', 1)[0]
                if could_apply(rule, self.GATEWAY, name):
                    with self.subTest(rule=rule['description'][:60], image=name):
                        self.assertTrue(could_apply(rule, self.COPY, name))
                        self.assertIn('custom.regex', rule.get('matchManagers', ['custom.regex']))


class AnsibleRequirementsTest(unittest.TestCase):
    def test_no_trailing_comment_on_name_lines(self):
        # Renovate's ansible-galaxy manager takes the rest of the `name:` line as the collection name.
        text = (REPO / 'ansible/requirements.yml').read_text(encoding='utf-8')
        for line in text.splitlines():
            if re.match(r'\s*-?\s*name:', line):
                self.assertNotIn('#', line, line)


if __name__ == '__main__':
    unittest.main()
