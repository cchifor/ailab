#!/usr/bin/env python3
"""Render the opt-in collector and run private-file setup in its pinned Node image."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import unittest
import uuid

import yaml
from test_relay_notifications import docker, KUSTOMIZE, KUBECONFORM, named, live_relay_components, relay_overlay_without

ROOT = Path(__file__).resolve().parents[3]
COMPONENT = ROOT / 'kubernetes/components/relay-control-monitoring'
# The monitoring components this fixture layers below (the wrapper is built from this list). Every
# render starts from the live Relay overlay without them (test_relay_notifications.relay_overlay_without),
# so each is layered once even where hub upgrade step H6 includes it live; a component that adds
# resources cannot be layered twice.
LAYERED = ['relay-control-monitoring', 'relay-worker-monitoring', 'relay-candidate-monitoring']


class Monitoring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.getuid() == 0:
            raise AssertionError('Run the fixture as an unprivileged user')
        (ROOT / 'out').mkdir(exist_ok=True)
        cls.scratch = tempfile.TemporaryDirectory(prefix='relay-metrics-', dir=ROOT / 'out')
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.root = Path(cls.scratch.name)
        wrapper = cls.root / 'render'
        wrapper.mkdir()
        base = ROOT / 'kubernetes/apps/apps/relay'
        overlay = relay_overlay_without(LAYERED, cls.root)
        cls.base_docs = list(yaml.safe_load_all(docker(
            'run', '--rm', '-v', f'{ROOT}:/work:ro', *overlay, '-w', '/work', KUSTOMIZE,
            'build', str(base.relative_to(ROOT))).stdout))
        (wrapper / 'kustomization.yaml').write_text(yaml.safe_dump({
            'apiVersion': 'kustomize.config.k8s.io/v1beta1', 'kind': 'Kustomization',
            'resources': [os.path.relpath(base, wrapper)],
            'components': [*(os.path.relpath(ROOT / 'kubernetes/components' / name, wrapper) for name in LAYERED),
                           os.path.relpath(ROOT / 'kubernetes/components/relay-notifications/relay', wrapper)],
        }))
        raw = docker('run', '--rm', '-v', f'{ROOT}:/work:ro', *overlay, '-w', '/work', KUSTOMIZE,
                     'build', str(wrapper.relative_to(ROOT))).stdout
        cls.docs = list(yaml.safe_load_all(raw))
        configuration = yaml.safe_load((wrapper / 'kustomization.yaml').read_text())
        configuration.setdefault('components', []).append(os.path.relpath(ROOT / 'kubernetes/components/relay-recovery-monitoring', wrapper))
        (wrapper / 'kustomization.yaml').write_text(yaml.safe_dump(configuration))
        cls.baseline_recovery_docs = list(yaml.safe_load_all(docker('run', '--rm', '-v', f'{ROOT}:/work:ro', *overlay, '-w', '/work', KUSTOMIZE,
            'build', str(wrapper.relative_to(ROOT))).stdout))
        configuration['components'].extend(os.path.relpath(ROOT / 'kubernetes/components' / component, wrapper) for component in ['relay-recovery-monitoring-schema43', 'relay-restore-fencing'])
        (wrapper / 'kustomization.yaml').write_text(yaml.safe_dump(configuration))
        cls.recovery_docs = list(yaml.safe_load_all(docker('run', '--rm', '-v', f'{ROOT}:/work:ro', *overlay, '-w', '/work', KUSTOMIZE,
            'build', str(wrapper.relative_to(ROOT))).stdout))
        cls.spec = named(cls.docs, 'Deployment', 'relay')['spec']['template']['spec']
        init = next(c for c in cls.spec['initContainers'] if c['name'] == 'metrics-files')
        cls.node_image = init['image']
        cm_name = next(v['configMap']['name'] for v in cls.spec['volumes'] if v['name'] == 'metrics-setup')
        cm = named(cls.docs, 'ConfigMap', cm_name)
        (cls.root / 'materialize.mjs').write_text(cm['data']['materialize.mjs'])
        checked = [d for d in [*cls.docs, *cls.baseline_recovery_docs, *cls.recovery_docs] if d['kind'] in ('Deployment', 'Service', 'ConfigMap', 'NetworkPolicy', 'PersistentVolumeClaim')]
        docker('run', '--rm', '-i', KUBECONFORM, '-strict', '-summary', data=yaml.safe_dump_all(checked).encode())
        for name in ['input', 'output', 'policy']:
            (cls.root / name).mkdir()
        cls.container = 'relay-metrics-test-' + uuid.uuid4().hex[:10]
        cls.addClassCleanup(lambda: docker('rm', '-fv', cls.container, check=False))
        docker('run', '--rm', '-d', '--name', cls.container, '--network', 'none', '--read-only',
               '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
               '--user', f'{os.getuid()}:{os.getgid()}',
               '-v', f'{cls.root}/materialize.mjs:/setup/materialize.mjs:ro',
               '-v', f'{cls.root}/input:/input:ro', '-v', f'{cls.root}/output:/output',
               '-v', f'{cls.root}/policy:/recovery-policy:ro',
               cls.node_image, 'node', '-e', 'setInterval(()=>{}, 1000)')

    def setUp(self):
        for name in ['input', 'output', 'policy']:
            for entry in (self.root / name).iterdir():
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
        self.config = dict(version=1, tenantId=str(uuid.uuid4()),
                           tokenSha256=hashlib.sha256(b'synthetic-collector-token-not-authority').hexdigest(),
                           expiresAt='2099-01-01T00:00:00Z')
        self.seed()

    def seed(self):
        for filename, key in [('tenant-id', 'tenantId'), ('token-sha256', 'tokenSha256'), ('expires-at', 'expiresAt')]:
            (self.root / 'input' / filename).write_text(self.config[key] + '\n')

    def run_setup(self, ok=True, recovery=''):
        result = docker('exec', '-e', 'RELAY_RECOVERY_EVIDENCE=' + recovery,
                       self.container, 'node', '/setup/materialize.mjs', check=False)
        output = (result.stdout + result.stderr).decode()
        for value in self.config.values():
            if isinstance(value, str):
                self.assertNotIn(value, output)
        self.assertNotIn('PRIVATE_CANARY', output)
        self.assertEqual(result.returncode == 0, ok, output)
        return result

    def test_private_atomic_setup_and_restart(self):
        # Follow kubelet symlinks on input only; output must be a regular file.
        real = self.root / 'input/tenant-real'
        (self.root / 'input/tenant-id').rename(real)
        (self.root / 'input/tenant-id').symlink_to(real.name)
        self.run_setup()
        directory = self.root / 'output/private'
        target = directory / 'config.json'
        self.assertEqual(json.loads(target.read_text()), self.config)
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual(target.stat().st_uid, os.getuid())
        self.assertEqual(target.stat().st_nlink, 1)
        self.assertFalse(target.is_symlink())
        (directory / 'config.json.new').write_text('interrupted')
        self.run_setup()
        self.assertEqual(json.loads(target.read_text()), self.config)
        self.assertFalse((directory / 'config.json.new').exists())

    def test_expired_verifier_does_not_block_application_restart(self):
        # The endpoint checks expiry on each scrape; old verifiers grant no access.
        self.config['expiresAt'] = '2000-01-01T00:00:00Z'
        self.seed()
        self.run_setup()
        self.assertEqual(json.loads((self.root / 'output/private/config.json').read_text()), self.config)

    def test_optional_recovery_policy_and_readonly_evidence_placement(self):
        spec = named(self.recovery_docs, 'Deployment', 'relay')['spec']['template']['spec']
        init = next(c for c in spec['initContainers'] if c['name'] == 'metrics-files')
        self.assertIn({'name': 'RELAY_RECOVERY_EVIDENCE', 'value': '1'}, init['env'])
        policy_name = next(v['configMap']['name'] for v in spec['volumes'] if v['name'] == 'recovery-policy')
        policy = named(self.recovery_docs, 'ConfigMap', policy_name)['data']
        self.assertRegex(policy['verifier-sha256'], r'^[a-f0-9]{64}$')
        self.assertEqual(policy['schema-version'], '43')
        for key, value in policy.items():
            (self.root / 'policy' / key).write_text(value)
        self.run_setup(recovery='1')
        expected = {**self.config, 'recoveryEvidence': {'path': '/run/relay-recovery/private/evidence.json',
                    'verifierSha256': policy['verifier-sha256'], 'schemaVersion': int(policy['schema-version'])}}
        target = self.root / 'output/private/config.json'
        self.assertEqual(json.loads(target.read_text()), expected)
        application = next(c for c in spec['containers'] if c['name'] == 'relay')
        mount = next(m for m in application['volumeMounts'] if m['name'] == 'recovery-evidence')
        self.assertEqual(mount, {'name': 'recovery-evidence', 'mountPath': '/run/relay-recovery', 'readOnly': True})
        self.assertNotIn('subPath', mount)
        self.assertNotIn('recovery-policy', {v['name'] for v in application['volumeMounts']})
        pvc = named(self.recovery_docs, 'PersistentVolumeClaim', 'relay-recovery-evidence')
        self.assertEqual(pvc['spec']['accessModes'], ['ReadWriteMany'])
        self.assertEqual(pvc['spec']['resources']['requests']['storage'], '1Mi')
        self.assertNotIn('relay-recovery-monitoring', (ROOT / 'kubernetes/apps/apps/relay/kustomization.yaml').read_text())
        for key, bad in [('verifier-sha256', 'PRIVATE_CANARY'), ('schema-version', '0'),
                         ('schema-version', '41\n42'), ('schema-version', '10000')]:
            for filename, value in policy.items():
                (self.root / 'policy' / filename).write_text(value)
            (self.root / 'policy' / key).write_text(bad)
            self.run_setup(False, recovery='1')
            self.assertEqual(json.loads(target.read_text()), expected)
        for filename, value in policy.items():
            (self.root / 'policy' / filename).write_text(value)
        self.run_setup(False, recovery='2')

    def test_restore_generation_is_external_canonical_readonly_and_live_since_h3(self):
        # Researcher hub upgrade H3 (relay-researcher-hub-upgrade.md) included relay-restore-fencing in the
        # live overlay; it stays there from then on (the H3 rollback and a restore keep it), so both the
        # live render and the recovery render must carry the external generation file the same way.
        overlay = yaml.safe_load((ROOT / 'kubernetes/apps/apps/relay/kustomization.yaml').read_text())
        self.assertIn('relay-restore-fencing', {Path(c).name for c in overlay.get('components', [])})
        for docs in (self.base_docs, self.recovery_docs):
            spec = named(docs, 'Deployment', 'relay')['spec']['template']['spec']
            application = next(c for c in spec['containers'] if c['name'] == 'relay')
            self.assertIn({'name': 'RELAY_RECOVERY_GENERATION_FILE', 'value': '/run/relay-restore/generation.json'}, application['env'])
            self.assertIn({'name': 'restore-generation', 'mountPath': '/run/relay-restore/generation.json',
                           'subPath': 'generation.json', 'readOnly': True}, application['volumeMounts'])
            self.assertIn({'name': 'restore-generation', 'configMap': {'name': 'relay-recovery-generation',
                           'defaultMode': 292, 'items': [{'key': 'generation.json', 'path': 'generation.json'}]}}, spec['volumes'])
            self.assertFalse(any(d['kind'] == 'ConfigMap' and d['metadata']['name'] == 'relay-recovery-generation' for d in docs))
            for init in spec.get('initContainers', []):
                self.assertNotIn('restore-generation', {m['name'] for m in init.get('volumeMounts', [])})
        self.assertNotIn('relay-recovery-monitoring-schema43', (ROOT / 'kubernetes/apps/apps/relay/kustomization.yaml').read_text())
        baseline = yaml.safe_load((ROOT / 'kubernetes/components/relay-recovery-monitoring/kustomization.yaml').read_text())
        self.assertIn('schema-version=42', baseline['configMapGenerator'][0]['literals'])
        baseline_spec = named(self.baseline_recovery_docs, 'Deployment', 'relay')['spec']['template']['spec']
        baseline_name = next(v['configMap']['name'] for v in baseline_spec['volumes'] if v['name'] == 'recovery-policy')
        self.assertEqual(named(self.baseline_recovery_docs, 'ConfigMap', baseline_name)['data']['schema-version'], '42')

    def test_invalid_inputs_fail_closed_and_keep_last_complete_file(self):
        self.run_setup()
        target = self.root / 'output/private/config.json'
        original = target.read_bytes()
        for filename, bad in [
            ('tenant-id', 'PRIVATE_CANARY'), ('tenant-id', '0' * 36),
            ('token-sha256', 'PRIVATE_CANARY'), ('token-sha256', 'a' * 129),
            ('expires-at', '2099-02-30T00:00:00Z'), ('expires-at', 'PRIVATE_CANARY'),
        ]:
            with self.subTest(filename=filename, case=len(bad)):
                self.seed()
                (self.root / 'input' / filename).write_text(bad)
                self.run_setup(False)
                self.assertEqual(target.read_bytes(), original)
        self.seed()
        (self.root / 'input/tenant-id').unlink()
        (self.root / 'input/tenant-id').mkdir()
        self.run_setup(False)

    def test_worker_rules_ride_with_the_collector_candidate_rules_stay_opt_in_and_no_journal_target(self):
        # 8 since 2026-11-22: RelayWorkerBudgetAlertJoinBroken guards the startup alert's kube-state-metrics join.
        self.assertEqual(len(named(self.docs, 'PrometheusRule', 'relay-worker-operations')['spec']['groups'][0]['rules']), 8)
        self.assertEqual(len(named(self.docs, 'PrometheusRule', 'relay-candidate-journal')['spec']['groups'][0]['rules']), 3)
        self.assertEqual([d['metadata']['name'] for d in self.docs if d['kind'] == 'ServiceMonitor'], ['relay-control-plane'])
        # Hub upgrade step H6 includes the worker rules in the live Relay overlay, once, with the collector
        # they read. The candidate journal rules stay opt-in, and the monitoring stack includes neither.
        self.assertEqual(live_relay_components().count('relay-worker-monitoring'), 1)
        self.assertNotIn('relay-candidate-monitoring', (ROOT / 'kubernetes/apps/apps/relay/kustomization.yaml').read_text())
        for component in ['relay-worker-monitoring', 'relay-candidate-monitoring']:
            self.assertNotIn(component, (ROOT / 'kubernetes/apps/infrastructure/monitoring/kustomization.yaml').read_text())

    def test_installation_silence_alerts_on_last_request_age(self):
        # 2026-12-09: RelayInfrastructureInstallationSilent alerts on the installation last-request age (Relay v0.19.0).
        rule = next(r for r in named(self.docs, 'PrometheusRule', 'relay-control-plane')['spec']['groups'][0]['rules']
                    if r['alert'] == 'RelayInfrastructureInstallationSilent')
        # The age is per hub process: the freshest instance decides, and only the hub's own series count.
        self.assertEqual(rule['expr'], 'min by (installation_id) (relay_control_installation_last_request_age_seconds'
                         '{job="relay-control-plane"}) > 300')
        self.assertEqual(rule['for'], '5m')

    def test_collector_has_separate_authority_and_fixed_placement(self):
        monitor = named(self.docs, 'ServiceMonitor', 'relay-control-plane')
        self.assertEqual(monitor['metadata']['namespace'], 'monitoring')
        self.assertEqual(monitor['metadata']['labels']['release'], 'kube-prometheus-stack')
        self.assertEqual(monitor['spec']['namespaceSelector'], {'matchNames': ['relay']})
        self.assertEqual(monitor['spec']['sampleLimit'], 200)
        # Relay's maximal render is 126 samples; reserve at least 20 percent.
        self.assertLessEqual(126, monitor['spec']['sampleLimit'] * 0.8)
        endpoint = monitor['spec']['endpoints'][0]
        self.assertEqual(endpoint['path'], '/metrics/agent-control-plane')
        self.assertFalse(endpoint['followRedirects'])
        self.assertEqual(endpoint['authorization'], {'type': 'Bearer', 'credentials': {'name': 'relay-control-collector', 'key': 'token'}})
        service = named(self.docs, 'Service', 'relay')
        for key, value in monitor['spec']['selector']['matchLabels'].items():
            self.assertEqual(service['metadata']['labels'][key], value)
        service_port = next(p for p in service['spec']['ports'] if p['name'] == endpoint['port'])
        application = next(c for c in self.spec['containers'] if c['name'] == 'relay')
        target_port = service_port.get('targetPort', service_port['port'])
        if isinstance(target_port, str):
            target_port = next(p['containerPort'] for p in application['ports'] if p['name'] == target_port)
        self.assertEqual(target_port, 8788)
        self.assertEqual(endpoint['relabelings'], [{'targetLabel': 'job', 'replacement': 'relay-control-plane'}])
        ingress = named(self.docs, 'NetworkPolicy', 'relay-control-metrics')['spec']
        self.assertEqual(ingress['podSelector'], {'matchLabels': {'app': 'relay'}})
        self.assertEqual(ingress['policyTypes'], ['Ingress'])
        source = ingress['ingress'][0]['from'][0]
        self.assertEqual(source['namespaceSelector']['matchLabels'], {'kubernetes.io/metadata.name': 'monitoring'})
        self.assertEqual(source['podSelector']['matchLabels']['app.kubernetes.io/instance'], 'kube-prometheus-stack-prometheus')
        self.assertEqual(ingress['ingress'][0]['ports'], [{'protocol': 'TCP', 'port': 8788}])

    def test_application_only_mounts_verifier_and_preserves_base_workloads(self):
        base = named(self.base_docs, 'Deployment', 'relay')['spec']['template']['spec']
        # Kubelet uses this fsGroup for 0440 projected Secret readability. The
        # native host-user fixture alone cannot establish cluster file ownership.
        self.assertEqual(base['securityContext']['fsGroup'], 1000)
        self.assertEqual(self.spec['securityContext']['fsGroup'], 1000)
        initializer = next(c for c in self.spec['initContainers'] if c['name'] == 'metrics-files')
        self.assertEqual(initializer['securityContext']['runAsUser'], 1000)
        self.assertEqual(initializer['securityContext']['runAsGroup'], 1000)
        self.assertEqual([c for c in self.spec['initContainers'] if c['name'] not in ('metrics-files', 'notification-files')], base['initContainers'])
        application = next(c for c in self.spec['containers'] if c['name'] == 'relay')
        self.assertEqual(application.get('securityContext', {}).get('runAsUser', self.spec['securityContext'].get('runAsUser')), 1000)
        self.assertEqual(application['image'], next(c for c in base['containers'] if c['name'] == 'relay')['image'])
        env = {e['name']: e.get('value') for e in application['env']}
        self.assertEqual(env['RELAY_CONTROL_METRICS_FILE'], '/run/relay-metrics/private/config.json')
        base_app = next(c for c in base['containers'] if c['name'] == 'relay')
        # Monitoring adds no managed flag and no router connection of its own: since hub upgrade step H6
        # the base carries both through their own components. The rendered layer keeps every base env
        # entry and volume as they are, adds only the metrics file and the notification file, and mounts
        # no Secret but those two layers' own (so never the Router connection's relay-router-files).
        for entry in base_app['env']:
            self.assertIn(entry, application['env'])
        self.assertEqual(set(env) - {e['name'] for e in base_app['env']},
                         {'RELAY_CONTROL_METRICS_FILE', 'RELAY_NOTIFICATION_DESTINATIONS_FILE'})
        patch = yaml.safe_load((COMPONENT / 'deployment.yaml').read_text())
        self.assertEqual([e['name'] for c in patch['spec']['template']['spec']['containers'] for e in c.get('env', [])],
                         ['RELAY_CONTROL_METRICS_FILE'])
        secrets = lambda pod: {v['secret']['secretName'] for v in pod['volumes'] if 'secret' in v}
        self.assertEqual(secrets(self.spec) - secrets(base), {'relay-control-metrics', 'relay-notifications'})
        for volume in base['volumes']:
            self.assertIn(volume, self.spec['volumes'])
        # Exactly the two layers' own volumes are added, so no second projection of a base Secret either.
        self.assertEqual({v['name'] for v in self.spec['volumes']} - {v['name'] for v in base['volumes']},
                         {'metrics-setup', 'metrics-input', 'metrics-files',
                          'notification-setup', 'notification-input', 'notification-files'})
        self.assertNotIn('metrics-input', {v['name'] for v in application['volumeMounts']})
        inputs = next(v['secret'] for v in self.spec['volumes'] if v['name'] == 'metrics-input')
        self.assertEqual(inputs['secretName'], 'relay-control-metrics')
        self.assertEqual({item['key'] for item in inputs['items']}, {'tenant-id', 'token-sha256', 'expires-at'})
        memory = next(v['emptyDir'] for v in self.spec['volumes'] if v['name'] == 'metrics-files')
        self.assertEqual(memory, {'medium': 'Memory', 'sizeLimit': '1Mi'})
        # Hub upgrade step H6 includes the collector in the live Relay overlay, once, as a component
        # (docs/runbooks/relay-control-monitoring.md, activation step 3); the monitoring stack never does.
        self.assertEqual(live_relay_components().count('relay-control-monitoring'), 1)
        self.assertNotIn('relay-control-monitoring', (ROOT / 'kubernetes/apps/infrastructure/monitoring/kustomization.yaml').read_text())


if __name__ == '__main__':
    unittest.main()
