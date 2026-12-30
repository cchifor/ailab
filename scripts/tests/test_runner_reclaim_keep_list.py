#!/usr/bin/env python3
"""Unit tests for the runner reclaim keep-list and the cleanup exclusion plumbing (github_runner and gitea_runner
roles). No Docker/SSH/live cluster: docker, systemctl and logger are stubs.

These cases came from scripts/tests/test_dsh_validator_pin.py, which also covered the dsh validator pin on
ci-runner-1. The pin was removed on 2026-12-30 (dsh is retired); the roles it relied on stay, so their tests stay
here, with a generic fixture container in place of the pin. CI runs this file in script-tests (.gitea/workflows/script-tests.yaml
runs every scripts/tests/test_*.py), so no workflow names it."""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


BASE_DIR = Path(__file__).resolve().parents[2]
RUNNER_DEFAULTS_PATH = BASE_DIR / 'ansible' / 'roles' / 'gitea_runner' / 'defaults' / 'main.yml'
GITEA_CLEANUP_PATH = BASE_DIR / 'ansible' / 'roles' / 'gitea_runner' / 'files' / 'gitea-runner-cleanup.sh'
GITEA_TEMPLATES = BASE_DIR / 'ansible' / 'roles' / 'gitea_runner' / 'templates'
GITEA_REAPER_PATH = BASE_DIR / 'ansible' / 'roles' / 'gitea_runner' / 'files' / 'gitea-runner-reap.py'
GITHUB_RECLAIM_TEMPLATE = BASE_DIR / 'ansible' / 'roles' / 'github_runner' / 'templates' / 'runner-reclaim.sh.j2'
GITHUB_RECLAIM_DEFAULTS = BASE_DIR / 'ansible' / 'roles' / 'github_runner' / 'defaults' / 'main.yml'

# A container a host could keep with github_runner_reclaim_keep_re (the shape the dsh pin had).
KEEP_IMAGE = 'sha256:' + '0' * 64
KEEP_NAME = 'infra-keep-fixture'
KEEP_RE = ' /' + KEEP_NAME + '$'


class TestExclusionPlumbing(unittest.TestCase):

    def test_reaper_env_renders_the_same_exemption_as_the_cleanup(self):
        """gitea-runner-reap.py (the job-boundary reaper) reads GITEA_CLEANUP_INFRA_EXCLUDE_RE from the RECLAIM
        env file. It must be rendered there from the same role var as in the cleanup env, or a host's exclusion
        would protect a container from one reaper and not the other."""
        line = 'GITEA_CLEANUP_INFRA_EXCLUDE_RE="{{ gitea_runner_cleanup_infra_exclude_re }}"'
        for name in ('gitea-runner-cleanup.env.j2', 'gitea-runner-reclaim.env.j2'):
            with self.subTest(template=name):
                self.assertIn(line, (GITEA_TEMPLATES / name).read_text(encoding='utf-8').splitlines())
        reaper = GITEA_REAPER_PATH.read_text(encoding='utf-8')
        self.assertIn('cfg("GITEA_CLEANUP_INFRA_EXCLUDE_RE"', reaper)
        self.assertIn("f\"{c['image']} /{c['name']}\"", reaper, 'the reaper must match the same <image> /<name> shape')

    def test_github_keep_list_is_empty_fleet_wide(self):
        defaults = yaml.safe_load(GITHUB_RECLAIM_DEFAULTS.read_text(encoding='utf-8'))
        self.assertEqual(defaults['github_runner_reclaim_keep_re'], '', 'the keep-list must stay a per-host opt-in')

    def test_both_reclaim_loops_match_against_the_same_metadata_shape(self):
        """The exemption regexes are written for `<image> <name>`; if either script changes the
        inspect format an anchored name stops matching and a kept container is silently reaped."""
        meta_format = "'{{.Config.Image}} {{.Name}}'"
        self.assertIn(meta_format, GITEA_CLEANUP_PATH.read_text(encoding='utf-8'))
        rendered = GITHUB_RECLAIM_TEMPLATE.read_text(encoding='utf-8').replace('{% raw %}', '').replace('{% endraw %}', '')
        self.assertIn(meta_format, rendered)


class TestGithubReclaimKeepList(unittest.TestCase):
    """runner-reclaim.sh (github_runner role) `docker rm -f`s every container at every boot and every
    ephemeral cycle of the co-located GitHub agent. Only its docker block is exercised: the script's
    tail writes a live node-exporter beacon and chowns the runner home, neither of which a unit test
    may touch on a CI runner. The block is everything up to the first top-level `fi`."""

    IDS = ['aaa111', 'bbb222', 'ccc333']
    META = {
        'aaa111': 'node:24 /platform-e2e-web-1',
        'bbb222': KEEP_IMAGE + ' /' + KEEP_NAME,
        'ccc333': 'moby/buildkit:buildx-stable-1 /buildx_buildkit_builder0',
    }

    def render_docker_block(self, keep_re, home):
        text = GITHUB_RECLAIM_TEMPLATE.read_text(encoding='utf-8')
        values = {'github_runner_dir': home + '/actions-runner', 'github_runner_home': home,
                  'github_runner_reclaim_keep_re': keep_re,
                  'github_runner_reclaim_gitea_unit': 'gitea-act-runner.service'}
        text = text.replace('{% raw %}', '').replace('{% endraw %}', '')
        text = re.sub(r'\{\{\s*(\w+)\s*\}\}', lambda m: values.get(m.group(1), m.group(0)), text)
        lines = text.splitlines()
        end = next(i for i, ln in enumerate(lines) if ln == 'fi')
        block = '\n'.join(lines[:end + 1]) + '\nexit 0\n'
        self.assertIn('docker rm -f', block, 'the docker block moved; teach this test where it went')
        # Go templates ({{.Config.Image}}) legitimately survive; an ansible variable ({{ name }}) must not.
        self.assertIsNone(re.search(r'\{\{\s*\w+\s*\}\}', block), 'an unrendered template variable survived')
        return block

    def run_block(self, keep_re, failing_inspect=(), gitea_enabled=False, gitea_active=False):
        with tempfile.TemporaryDirectory() as tmp:
            binp = Path(tmp) / 'bin'; binp.mkdir()
            log = Path(tmp) / 'docker.log'
            meta_case = '\n'.join('    %s) %s ;;' % (cid, 'exit 1' if cid in failing_inspect else 'printf %%s "%s"' % m)
                                  for cid, m in self.META.items())
            fake = ('#!/usr/bin/env bash\n'
                    'printf "%s\\n" "$*" >> "' + str(log).replace('\\', '/') + '"\n'
                    'case "$1 $2" in\n'
                    '  "ps -aq") printf "%s\\n" ' + ' '.join(self.IDS) + ' ;;\n'
                    '  "inspect -f") case "$4" in\n' + meta_case + '\n    *) exit 1 ;;\n  esac ;;\n'
                    'esac\nexit 0\n')
            (binp / 'docker').write_text(fake, encoding='utf-8')
            os.chmod(binp / 'docker', 0o755)
            # These tests run ON the runner VMs, where gitea-act-runner IS enabled: the real systemctl
            # would answer for the host, not for the case under test. logger is stubbed so a test run
            # never writes into the runner's journal.
            fake_systemctl = ('#!/usr/bin/env bash\n'
                              'printf "%s\\n" "systemctl $*" >> "' + str(log).replace('\\', '/') + '"\n'
                              'case "$1" in\n'
                              '  is-enabled) exit ' + ('0' if gitea_enabled else '1') + ' ;;\n'
                              '  is-active) exit ' + ('0' if gitea_active else '3') + ' ;;\n'
                              'esac\nexit 1\n')
            (binp / 'systemctl').write_text(fake_systemctl, encoding='utf-8')
            (binp / 'logger').write_text('#!/usr/bin/env bash\nexit 0\n', encoding='utf-8')
            os.chmod(binp / 'systemctl', 0o755)
            os.chmod(binp / 'logger', 0o755)
            script = Path(tmp) / 'reclaim.sh'
            script.write_text(self.render_docker_block(keep_re, tmp), encoding='utf-8')
            env = dict(os.environ, PATH=str(binp) + os.pathsep + os.environ.get('PATH', ''))
            proc = subprocess.run(['bash', str(script)], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return log.read_text(encoding='utf-8').splitlines() if log.exists() else []

    def test_kept_container_survives_and_everything_else_is_still_removed(self):
        calls = self.run_block(KEEP_RE)
        rm = [c for c in calls if c.startswith('rm -f ')]
        self.assertEqual(len(rm), 1, calls)
        removed = set(rm[0].split()[2:])
        self.assertEqual(removed, {'aaa111', 'ccc333'}, calls)

    def test_inspect_failure_keeps_rather_than_removes(self):
        """A failed inspect yields no metadata to match against; that container is kept this cycle,
        never defaulted into the rm -f list (a kept container's protection would hinge on one inspect)."""
        calls = self.run_block(KEEP_RE, failing_inspect=('aaa111',))
        rm = [c for c in calls if c.startswith('rm -f ')]
        self.assertEqual(len(rm), 1, calls)
        self.assertEqual(set(rm[0].split()[2:]), {'ccc333'}, calls)

    def test_empty_keep_list_is_the_unchanged_ephemeral_contract(self):
        calls = self.run_block('')
        rm = [c for c in calls if c.startswith('rm -f ')]
        self.assertEqual(len(rm), 1, calls)
        self.assertEqual(set(rm[0].split()[2:]), set(self.IDS), calls)
        self.assertFalse([c for c in calls if c.startswith('inspect ')], 'no per-container inspect when nothing is kept')

    def test_enabled_gitea_unit_skips_the_whole_docker_block(self):
        """On a host where gitea-act-runner is enabled, this reclaim cannot know whether a Gitea job is
        mid-flight (it fires at agent start, not between Gitea jobs), so it must not touch docker at all:
        no rm -f, no buildx rm, no prune of any kind."""
        calls = self.run_block(KEEP_RE, gitea_enabled=True)
        self.assertIn('systemctl is-enabled --quiet gitea-act-runner.service', calls, calls)
        self.assertEqual([c for c in calls if not c.startswith('systemctl ')], [], calls)

    def test_guard_names_the_unit_the_gitea_role_installs(self):
        """The guard and the gitea_runner role must agree on the unit name, or the skip silently never fires."""
        gh = yaml.safe_load(GITHUB_RECLAIM_DEFAULTS.read_text(encoding='utf-8'))
        gt = yaml.safe_load(RUNNER_DEFAULTS_PATH.read_text(encoding='utf-8'))
        self.assertEqual(gh['github_runner_reclaim_gitea_unit'], gt['gitea_runner_service'])

    def test_active_but_disabled_gitea_unit_also_skips_docker(self):
        """`systemctl disable` without --now leaves the daemon running with jobs in flight: still skip."""
        calls = self.run_block('', gitea_enabled=False, gitea_active=True)
        self.assertIn('systemctl is-active --quiet gitea-act-runner.service', calls, calls)
        self.assertEqual([c for c in calls if not c.startswith('systemctl ')], [], calls)

    def test_disabled_gitea_unit_keeps_the_ephemeral_contract(self):
        calls = self.run_block('', gitea_enabled=False, gitea_active=False)
        self.assertTrue([c for c in calls if c.startswith('rm -f ')], calls)
        self.assertTrue([c for c in calls if c.startswith('volume prune')], calls)


if __name__ == '__main__':
    unittest.main()
