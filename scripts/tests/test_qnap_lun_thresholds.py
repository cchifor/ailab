"""scripts/qnap-lun-thresholds.sh against a fake cluster and a fake NAS, through the real scripts/qnap-ssh.py --sudo.

The claims resolve through a fake `kubectl` that serves PVCs and PVs from a JSON file and filters label selectors. The
remote halves run under /bin/bash (what `qnap-ssh.py --sudo` hands them) with fake `sudo`, `zfs`, `getcfg`, `setcfg`,
`ps` and `netstat` on PATH. The zvols live in a JSON file; qzfs.conf, qzpool.conf and uLinux.conf are real ini files
under a temporary root, which the fake getcfg/setcfg read and write. A stub `paramiko` runs each command locally, with
/etc/config/ moved under that root, and returns its real exit status, so every case also checks that qnap-ssh.py hands
the remote exit code back as its own. Every write the fakes receive is logged, so "nothing written" is checked, not
assumed. The fakes can fail a write, commit it and then fail, write a wrong value, or change the cluster or the NAS
between the read and the writes.
"""
import itertools
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

REPO = pathlib.Path(__file__).resolve().parents[2]
PV5 = 'pvc-ac769eaf-c067-48ce-978a-61af5ebbdb8b'
PV6 = 'pvc-ac7d1aba-2345-44e4-83a2-cf9646bf5b7b'
PV7 = 'pvc-0e1f2a3b-4c5d-46e7-8f90-a1b2c3d4e5f6'   # a re-clone's new PV
PVD = 'pvc-f971c134-184a-4f2e-82ac-31d5ba337361'
LUN5, LUN6, LUN7, LUND = ('trident-' + pv for pv in (PV5, PV6, PV7, PVD))
VOLSIZE = 64424509440
CNPG = {'cnpg.io/cluster': 'infra-pg', 'cnpg.io/pvcRole': 'PG_DATA'}

FAKE_PARAMIKO = '''
import os, subprocess


class AutoAddPolicy:
    pass


class _Channel:
    def __init__(self, rc):
        self.rc = rc

    def recv_exit_status(self):
        return self.rc

    def shutdown_write(self):
        pass


class _Stream:
    def __init__(self, data=b'', rc=0):
        self.data, self.channel = data, _Channel(rc)

    def read(self):
        return self.data

    def write(self, _):
        pass

    def flush(self):
        pass


class SSHClient:
    def set_missing_host_key_policy(self, _):
        pass

    def connect(self, *a, **k):
        pass

    def exec_command(self, cmd, timeout=None):
        root = os.environ['MOCK_ROOT']
        cmd = cmd.replace('/etc/config/', root + '/etc/config/')
        p = subprocess.run(['/bin/sh', '-c', cmd], capture_output=True)
        return _Stream(), _Stream(p.stdout, p.returncode), _Stream(p.stderr, p.returncode)

    def close(self):
        pass
'''

# Python fakes: shared ini helpers, then one body per tool.
INI = '''
import os, sys, json
ROOT = os.environ['MOCK_ROOT']
def log(*a):
    with open(os.path.join(ROOT, 'writes'), 'a') as f:
        f.write(' '.join(a) + '\\n')
def opts(argv):
    pos, kw, i = [], {}, 0
    while i < len(argv):
        if argv[i] in ('-f', '-d'):
            kw[argv[i]] = argv[i + 1]; i += 2
        elif argv[i] in ('-c', '-u'):
            i += 1
        else:
            pos.append(argv[i]); i += 1
    return pos, kw
def read(path):
    with open(path) as f:
        return f.read().splitlines()
def find(lines, section, field):
    sec = None
    for n, l in enumerate(lines):
        s = l.strip()
        if s.startswith('[') and s.endswith(']'):
            sec = s[1:-1].lower(); continue
        if sec == section.lower() and '=' in s and s.split('=', 1)[0].strip().lower() == field.lower():
            return n
    return None
def calls(name, prefix):
    with open(os.path.join(ROOT, name), 'a') as f:
        f.write(' '.join(sys.argv[1:]) + '\\n')
    with open(os.path.join(ROOT, name)) as f:
        return sum(1 for l in f if l.startswith(prefix))
def swap_after(state, after_name, n):
    # the second read (session 2, or the second resolution) sees the "after" state, when a test provides one
    after = os.path.join(ROOT, after_name)
    if n >= 2 and os.path.exists(after):
        os.replace(after, state)
'''

PY_MOCKS = {
    'getcfg': INI + '''
pos, kw = opts(sys.argv[1:])
lines = read(kw['-f'])
n = find(lines, pos[0], pos[1])
if n is None:
    print(kw.get('-d', '')); sys.exit(0 if '-d' in kw else 1)
print(lines[n].split('=', 1)[1].strip())
''',
    'setcfg': INI + '''
pos, kw = opts(sys.argv[1:])
log('setcfg', *pos, '-f', os.path.basename(kw['-f']))
if os.environ.get('MOCK_SETCFG_FAIL'):
    sys.exit(1)
if os.environ.get('MOCK_SETCFG_NOOP'):
    sys.exit(0)
lines = read(kw['-f'])
n = find(lines, pos[0], pos[1])
if n is None:
    sys.exit(1)
lines[n] = pos[1] + ' = ' + pos[2]
with open(kw['-f'], 'w') as f:
    f.write('\\n'.join(lines) + '\\n')
if os.environ.get('MOCK_SETCFG_COMMIT_FAIL'):
    sys.exit(1)
''',
    'zfs': INI + '''
state = os.path.join(ROOT, 'zvols.json')
a = sys.argv[1:]
nlist = calls('zfs-calls', 'list ')
if a[0] == 'list':
    swap_after(state, 'zvols-after.json', nlist)
vols = json.load(open(state))
if a[0] == 'list':
    for name in sorted(vols):
        v = vols[name]
        print('%s\\t%d\\t%d\\t%d%%\\t%s' % (name, v['used'], v['volsize'], v['qthresh'], v['lun']))
elif a[0] == 'get':
    prop, ds = a[-2], a[-1]
    v = vols[ds]
    if prop == 'qthresh':
        print('%d%%' % v['qthresh'])
    elif prop == 'overqthresh':
        print('yes' if v['qthresh'] and 100.0 * v['used'] / v['volsize'] >= v['qthresh'] else 'no')
elif a[0] == 'set':
    log('zfs', *a)
    k, val = a[1].split('=', 1)
    if os.environ.get('MOCK_ZFS_SET_FAIL') or val in os.environ.get('MOCK_ZFS_FAIL_ON', '').split(','):
        sys.exit(1)
    if os.environ.get('MOCK_CANARY_AFTER'):
        open(os.path.join(ROOT, 'ps'), 'w').write(os.environ['MOCK_CANARY_AFTER'].replace('|', '\\n') + '\\n')
    if not os.environ.get('MOCK_ZFS_SET_NOOP'):
        remap = dict(x.split(':') for x in os.environ.get('MOCK_ZFS_MAP', '').split(',') if x)
        vols[a[2]][k] = int(remap.get(val, val))
        json.dump(vols, open(state, 'w'))
    if os.environ.get('MOCK_ZFS_SET_COMMIT_FAIL'):
        sys.exit(1)
else:
    sys.exit(2)
''',
    'kubectl': INI + '''
a = sys.argv[1:]
npv = calls('kubectl-calls', '--context admin@ai get pv ')
if os.environ.get('MOCK_KUBECTL_FAIL'):
    sys.stderr.write('Unable to connect to the server: dial tcp 192.168.0.40:6443: i/o timeout\\n'); sys.exit(1)
arg = lambda flag: a[a.index(flag) + 1] if flag in a else None
if arg('--context') != 'admin@ai':
    sys.stderr.write('error: context "%s" does not exist\\n' % arg('--context')); sys.exit(1)
if a[-2:] != ['-o', 'json'] or 'get' not in a:
    sys.exit(2)
state = os.path.join(ROOT, 'k8s.json')
kind = arg('get')
if kind == 'pv':
    swap_after(state, 'k8s-after.json', npv)
k8s = json.load(open(state))
if kind == 'pv':
    items = k8s['pvs']
elif kind == 'pvc':
    items = [c for c in k8s['pvcs'] if c['metadata']['namespace'] == arg('-n')]
    if arg('-l'):
        want = dict(kv.split('=', 1) for kv in arg('-l').split(','))
        items = [c for c in items if all(c['metadata'].get('labels', {}).get(k) == v for k, v in want.items())]
else:
    sys.exit(2)
print(json.dumps({'kind': 'List', 'items': items}))
''',
}

SH_MOCKS = {
    'sudo': '''
        while [ $# -gt 0 ]; do case "$1" in -S) shift ;; -p) shift 2 ;; *) break ;; esac; done
        exec "$@"
    ''',
    'ps': 'cat "$MOCK_ROOT/ps"',
    'netstat': 'cat "$MOCK_ROOT/netstat"',
}

PS = '''  PID USER       VSZ STAT COMMAND
    1 admin      1320 S    init
 5702 admin           SW   [scstd0]
 5703 admin           SW   [scstd1]
 5835 admin           SW<  [scst_initd]
 5875 admin           SW   [iscsird0]
 5901 admin     28576 S    /sbin/iscsi-scstd -e 0
14224 admin      1444 S    /sbin/iscsid --config=/etc/config/iscsi/sbin/iscsid.conf
'''
NETSTAT = '''tcp 0 0 10.55.0.254:3260 10.55.0.1:51000 ESTABLISHED
tcp 0 0 10.55.0.254:3260 10.55.0.2:51001 ESTABLISHED
tcp 0 0 10.55.0.254:22 192.168.0.9:50000 ESTABLISHED
'''


def pvc(name, pv, labels=None, phase='Bound', ns='databases'):
    return {'metadata': {'name': name, 'namespace': ns, 'labels': dict(labels or {})},
            'spec': {'volumeName': pv}, 'status': {'phase': phase}}


def pv(name, lun, claim, ns='databases', driver='csi.trident.qnap.io'):
    return {'metadata': {'name': name},
            'spec': {'csi': {'driver': driver, 'volumeAttributes': {'internalName': lun, 'name': name}},
                     'claimRef': {'namespace': ns, 'name': claim}}}


def cluster():
    return {'pvcs': [pvc('infra-pg-5', PV5, CNPG), pvc('infra-pg-6', PV6, CNPG), pvc('postgres-dumps', PVD)],
            'pvs': [pv(PV5, LUN5, 'infra-pg-5'), pv(PV6, LUN6, 'infra-pg-6'), pv(PVD, LUND, 'postgres-dumps')]}


def zvols(**override):
    vols = {
        'zpool1/zfs293': dict(used=57933301312, volsize=VOLSIZE, qthresh=90, lun=LUN6),             # 89.9%: near
        'zpool1/zfs296': dict(used=25769803776, volsize=VOLSIZE, qthresh=90, lun=LUN5),             # 40.0%
        'zpool1/zfs274': dict(used=33456232000, volsize=51539607552, qthresh=90, lun='trident-pvc-c61d'),  # 64.9%
        'zpool1/zfs292': dict(used=1990000000, volsize=2147483648, qthresh=90, lun=LUND),                  # 92.7%: OVER
        'zpool1/zfs276': dict(used=1750000000, volsize=2147483648, qthresh=90, lun='e31471b69bd6'),        # 81.5%: near
        'zpool1/zfs289': dict(used=35300000000, volsize=VOLSIZE, qthresh=0, lun='trident-pvc-de79'),       # off
    }
    vols.update(override)
    return vols


def qzfs(sections):
    return ''.join(f'[ZFS_{i}]\nzfsId = {i}\nzfsName = zfs{i}\nthreshold = {t}\nqnap:zfs_volume_name = {n}\n\n'
                   for i, t, n in sections)


QZFS = qzfs([(274, 90, 'trident-pvc-c61d'), (293, 90, LUN6), (296, 90, LUN5), (289, 0, 'trident-pvc-de79')])
ULINUX = '[System]\nModel = TS-X74P\n\n[Misc]\nBuzzer Warning Enable = TRUE\nWake On Lan = TRUE\nBuzzer Quiet Enable = FALSE\n'
QZPOOL = '[Global]\nversion = 1\n\n[POOL_1]\npoolId = 1\nthreshold = 80\n\n[VDEV_1]\nthreshold = 99\n'
WRITES_6 = ['zfs set qthresh=0 zpool1/zfs293', 'setcfg ZFS_293 threshold 0 -f qzfs.conf']
WRITES_5 = ['zfs set qthresh=0 zpool1/zfs296', 'setcfg ZFS_296 threshold 0 -f qzfs.conf']
ROLLED_BACK_6 = f'rolled back: {LUN6} reads qthresh 90%, qzfs.conf threshold 90, as before; rerun --apply'


@unittest.skipUnless(os.name == 'posix' and shutil.which('bash') and os.path.exists('/bin/sh')
                     and os.path.exists('/bin/bash'), 'needs bash, /bin/bash and /bin/sh')
class QnapLunThresholdsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(os.path.realpath(tempfile.mkdtemp(prefix='qnap-lun-thr-')))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / 'nas'
        self.cfg = self.root / 'etc' / 'config'
        self.cfg.mkdir(parents=True)
        self.write_state(zvols(), QZFS)
        self.write_cluster(cluster())
        (self.cfg / 'uLinux.conf').write_text(ULINUX)
        (self.cfg / 'qzpool.conf').write_text(QZPOOL)
        (self.root / 'ps').write_text(PS)
        (self.root / 'netstat').write_text(NETSTAT)
        repo = self.tmp / 'repo'
        (repo / 'scripts').mkdir(parents=True)
        for name in ('qnap-lun-thresholds.sh', 'qnap-ssh.py'):
            shutil.copy(REPO / 'scripts' / name, repo / 'scripts' / name)
        (repo / '.env').write_text('QNAP_SSH_USER=u\nQNAP_ADMIN_PASSWORD=pw\n')
        self.script = repo / 'scripts' / 'qnap-lun-thresholds.sh'
        self.work = self.tmp / 'work'   # the operator's current directory
        self.work.mkdir()
        (self.tmp / 'py').mkdir()
        (self.tmp / 'py' / 'paramiko.py').write_text(FAKE_PARAMIKO)
        bin_ = self.tmp / 'bin'
        bin_.mkdir()
        for name, body in PY_MOCKS.items():
            (bin_ / name).write_text(f'#!{sys.executable}\n' + body)
        for name, body in dict(SH_MOCKS, python=f'exec "{sys.executable}" "$@"').items():
            (bin_ / name).write_text('#!/bin/sh\n' + textwrap.dedent(body).lstrip('\n'))
        for p in bin_.iterdir():
            p.chmod(0o755)
        self.env = dict(os.environ, PATH=f'{bin_}{os.pathsep}{os.environ.get("PATH", "")}', MOCK_ROOT=str(self.root),
                        PYTHONPATH=str(self.tmp / 'py'), SETTLE='0')
        for k in list(self.env):
            if k.startswith('MOCK_') and k != 'MOCK_ROOT' or k in ('NEAR', 'KUBE_CONTEXT', 'RECORD_FILE'):
                del self.env[k]
        self.runs = itertools.count()

    def write_state(self, vols, conf):
        (self.root / 'zvols.json').write_text(json.dumps(vols))
        (self.cfg / 'qzfs.conf').write_text(conf)

    def write_cluster(self, state):
        (self.root / 'k8s.json').write_text(json.dumps(state))

    def set_claims(self, *lines):
        text = self.script.read_text()
        text, n = re.subn(r"(?ms)^CLAIMS='\n.*?^'\n", lambda _: "CLAIMS='\n" + '\n'.join(lines) + "\n'\n", text)
        self.assertEqual(n, 1)
        self.script.write_text(text)

    def run_script(self, *args, **env):
        # each run gets its own record file unless the test names one (an empty value means the default name)
        env.setdefault('RECORD_FILE', str(self.tmp / f'run-{next(self.runs)}.record'))
        p = subprocess.run(['bash', str(self.script), *args], env=dict(self.env, **env), capture_output=True,
                           text=True, timeout=60, cwd=self.work)
        return p.returncode, p.stdout + p.stderr

    def assertExit(self, want, *args, pattern=None, **env):
        rc, out = self.run_script(*args, **env)
        self.assertEqual(rc, want, out)
        if pattern:
            self.assertIn(pattern, out)
        return out

    def writes(self):
        p = self.root / 'writes'
        return p.read_text().splitlines() if p.exists() else []

    def qthresh(self, ds='zpool1/zfs293'):
        return json.loads((self.root / 'zvols.json').read_text())[ds]['qthresh']

    def conf_threshold(self, section='ZFS_293'):
        text = (self.cfg / 'qzfs.conf').read_text()
        return re.search(rf'\[{section}\][^\[]*?threshold = (\d+)', text).group(1)

    def records(self):
        return sorted(self.tmp.rglob('*.record'))

    # the committed list
    def test_committed_list_holds_the_infra_pg_cluster_at_0_by_selector(self):
        text = self.script.read_text()
        claims = re.search(r"^CLAIMS='\n(.*?)^'", text, re.S | re.M).group(1)
        entries = [l.split() for l in claims.splitlines() if l.strip() and not l.lstrip().startswith('#')]
        self.assertEqual(entries, [['databases', 'cnpg.io/cluster=infra-pg', '0']])
        self.assertNotIn('trident-pvc-', claims)   # no LUN or PV uid: those change on a re-clone

    # dry run
    def test_dry_run_reports_both_cluster_luns_and_writes_nothing(self):
        out = self.assertExit(0, pattern='DRY RUN: 2 LUN(s) would change')
        self.assertIn(f'LUN {LUN6} (databases/infra-pg-6, zpool1/zfs293, [ZFS_293]): alloc 89.9%, qthresh 90%, '
                      'qzfs.conf threshold 90, desired 0: DIFFERS', out)
        self.assertIn(f'LUN {LUN5} (databases/infra-pg-5, zpool1/zfs296, [ZFS_296]): alloc 40.0%', out)
        self.assertNotIn(f'LUN {LUND}', out)   # postgres-dumps carries no cnpg.io/cluster label
        self.assertNotIn('PLAN', out)          # the machine lines stay internal
        self.assertEqual(self.writes(), [])
        calls = (self.root / 'zfs-calls').read_text().splitlines()
        self.assertEqual([c for c in calls if not c.startswith(('list ', 'get '))], [])
        self.assertEqual(len([c for c in calls if c.startswith('list ')]), 1)   # one read session only
        self.assertNotIn('iSCSI canary', out)
        self.assertEqual(self.records(), [])

    def test_claims_resolve_on_the_ailab_context_only(self):
        self.assertExit(0)
        calls = (self.root / 'kubectl-calls').read_text().splitlines()
        self.assertTrue(calls)
        self.assertTrue(all(c.startswith('--context admin@ai ') for c in calls), calls)
        self.assertTrue(all(' get ' in f' {c} ' for c in calls), calls)   # read-only
        self.assertExit(7, pattern='context "home-lab" does not exist', KUBE_CONTEXT='home-lab')

    def test_dry_run_lists_the_zvols_near_or_over_their_threshold_most_at_risk_first(self):
        out = self.assertExit(0)
        listed = [l.split()[:2] for l in out.splitlines() if re.match(r'^  (OVER|near) ', l)]
        self.assertEqual(listed, [['OVER', LUND], ['near', LUN6], ['near', 'e31471b69bd6']])
        self.assertIn('zvols: 6 read; 1 with no threshold; 1 over their threshold; 2 within 10 points', out)

    def test_near_width_is_adjustable(self):
        out = self.assertExit(0, NEAR='5')
        self.assertNotIn('e31471b69bd6', out)
        self.assertIn('1 within 5 points', out)

    def test_pool_threshold_is_reported_and_never_touched(self):
        self.assertExit(0, '--apply', pattern='pool [POOL_1]: threshold 80% (qzpool.conf; never touched')
        self.assertEqual((self.cfg / 'qzpool.conf').read_text(), QZPOOL)

    # apply
    def test_apply_sets_both_stores_of_each_lun_and_reads_back(self):
        out = self.assertExit(0, '--apply', pattern='applied: every listed LUN reads back as desired')
        self.assertEqual(self.writes(), WRITES_5 + WRITES_6)
        self.assertEqual((self.qthresh(), self.conf_threshold()), (0, '0'))
        self.assertEqual((self.qthresh('zpool1/zfs296'), self.conf_threshold('ZFS_296')), (0, '0'))
        self.assertIn(f'read back {LUN6}: qthresh 0%, qzfs.conf threshold 0, overqthresh no', out)
        self.assertIn('iSCSI canary: iscsi-scstd PID 5901, 5 target PIDs, 2 established :3260 connections', out)
        self.assertIn('identical: yes', out)
        # nothing else moved: the other LUNs, their sections, the buzzer and the pool
        self.assertEqual(self.conf_threshold('ZFS_274'), '90')
        self.assertEqual(self.qthresh('zpool1/zfs274'), 90)
        self.assertEqual(self.qthresh('zpool1/zfs292'), 90)
        self.assertEqual((self.cfg / 'uLinux.conf').read_text(), ULINUX)

    def test_rerun_after_apply_is_in_sync_and_writes_nothing(self):
        self.assertExit(0, '--apply')
        before = self.writes()
        self.assertExit(0, '--apply', pattern='every listed LUN is in sync: nothing to write')
        self.assertExit(0, pattern='DRY RUN: every listed LUN is in sync')
        self.assertEqual(self.writes(), before)

    def test_only_the_store_that_differs_is_written(self):
        self.set_claims('databases infra-pg-6 0')
        vols = zvols()
        vols['zpool1/zfs293']['qthresh'] = 0
        self.write_state(vols, QZFS)
        self.assertExit(0, '--apply')
        self.assertEqual(self.writes(), ['setcfg ZFS_293 threshold 0 -f qzfs.conf'])

    def test_settle_watch_runs_after_a_write(self):
        self.assertExit(0, '--apply', pattern='watching the iSCSI canary for 1 s', SETTLE='1')

    def test_a_prefix_zvol_and_section_are_never_touched(self):
        # zfs29 / [ZFS_29] come before zfs293 / [ZFS_293] everywhere, and its LUN name is a prefix of infra-pg-6's
        self.set_claims('databases infra-pg-6 0')
        prefix = LUN6[:-3]
        self.write_state(zvols(**{'zpool1/zfs29': dict(used=57933301312, volsize=VOLSIZE, qthresh=90, lun=prefix)}),
                         qzfs([(29, 90, prefix)]) + QZFS)
        out = self.assertExit(0, '--apply', pattern=f'LUN {LUN6} (databases/infra-pg-6, zpool1/zfs293, [ZFS_293])')
        self.assertEqual(self.writes(), WRITES_6)
        self.assertEqual((self.qthresh('zpool1/zfs29'), self.conf_threshold('ZFS_29')), (90, '90'))
        self.assertEqual((self.qthresh(), self.conf_threshold()), (0, '0'))
        self.assertNotIn('LUN ' + prefix + ' ', out)

    # the record of the old values
    def test_apply_writes_the_record_before_any_write_in_the_current_directory(self):
        (self.root / 'ps').write_text('\n'.join(l for l in PS.splitlines() if 'iscsi-scstd' not in l) + '\n')
        out = self.assertExit(5, '--apply', RECORD_FILE='')   # refused before any write, after the record
        self.assertEqual(self.writes(), [])
        [record] = self.records()
        self.assertEqual(record.parent, self.work)
        self.assertRegex(record.name, r'^qnap-lun-thresholds-\d{8}T\d{6}Z\.record$')
        self.assertIn(f'record of the old values (keep it until the apply is checked): {record}', out)
        lines = [l for l in record.read_text().splitlines() if not l.startswith('#')]
        self.assertEqual(lines, [
            f'{LUN5} databases/infra-pg-5 zpool1/zfs296 ZFS_296 old_qthresh=90 old_threshold=90 desired=0',
            f'{LUN6} databases/infra-pg-6 zpool1/zfs293 ZFS_293 old_qthresh=90 old_threshold=90 desired=0'])
        self.assertFalse(list(self.root.rglob('*.record')))   # never on the NAS

    def test_record_file_is_never_overwritten(self):
        path = self.tmp / 'old-values.record'
        path.write_text('earlier\n')
        self.assertExit(9, '--apply', pattern=f'cannot create the record file {path}', RECORD_FILE=str(path))
        self.assertEqual(path.read_text(), 'earlier\n')
        self.assertEqual(self.writes(), [])

    # rollback: decided by reading both stores back
    def test_zfs_set_that_fails_writes_nothing_more_and_reads_back_as_before(self):
        self.set_claims('databases infra-pg-6 0')
        self.assertExit(9, '--apply', pattern=ROLLED_BACK_6, MOCK_ZFS_SET_FAIL='1')
        self.assertEqual(self.writes(), ['zfs set qthresh=0 zpool1/zfs293'])

    def test_zfs_set_that_commits_then_fails_is_rolled_back(self):
        self.set_claims('databases infra-pg-6 0')
        out = self.assertExit(9, '--apply', pattern=ROLLED_BACK_6, MOCK_ZFS_SET_COMMIT_FAIL='1')
        self.assertIn('(zfs set returned non-zero)', out)
        self.assertEqual(self.writes(), ['zfs set qthresh=0 zpool1/zfs293', 'zfs set qthresh=90 zpool1/zfs293'])
        self.assertEqual((self.qthresh(), self.conf_threshold()), (90, '90'))

    def test_zfs_set_that_does_nothing_is_rolled_back(self):
        self.set_claims('databases infra-pg-6 0')
        self.assertExit(9, '--apply', pattern=ROLLED_BACK_6, MOCK_ZFS_SET_NOOP='1')
        self.assertEqual(self.writes(), WRITES_6 + ['setcfg ZFS_293 threshold 90 -f qzfs.conf'])
        self.assertEqual((self.qthresh(), self.conf_threshold()), (90, '90'))

    def test_setcfg_that_does_nothing_is_rolled_back(self):
        self.set_claims('databases infra-pg-6 0')
        self.assertExit(9, '--apply', pattern=ROLLED_BACK_6, MOCK_SETCFG_NOOP='1')
        self.assertEqual(self.writes(), WRITES_6 + ['zfs set qthresh=90 zpool1/zfs293'])
        self.assertEqual((self.qthresh(), self.conf_threshold()), (90, '90'))

    def test_setcfg_that_fails_is_rolled_back(self):
        self.set_claims('databases infra-pg-6 0')
        self.assertExit(9, '--apply', pattern=ROLLED_BACK_6, MOCK_SETCFG_FAIL='1')
        self.assertEqual(self.writes(), WRITES_6 + ['zfs set qthresh=90 zpool1/zfs293'])

    def test_setcfg_that_commits_then_fails_is_kept_because_both_read_back(self):
        self.set_claims('databases infra-pg-6 0')
        out = self.assertExit(0, '--apply', pattern='NOTE: setcfg returned non-zero, but both stores read back as 0',
                              MOCK_SETCFG_COMMIT_FAIL='1')
        self.assertIn('applied: every listed LUN reads back as desired', out)
        self.assertEqual(self.writes(), WRITES_6)
        self.assertEqual((self.qthresh(), self.conf_threshold()), (0, '0'))

    def test_a_read_back_mismatch_is_rolled_back(self):
        self.set_claims('databases infra-pg-6 0')
        out = self.assertExit(9, '--apply', pattern=ROLLED_BACK_6, MOCK_ZFS_MAP='0:5')   # zfs stores 5, not 0
        self.assertIn(f'read back {LUN6}: qthresh 5%, qzfs.conf threshold 0', out)
        self.assertIn(f'FAIL: {LUN6} does not read back as 0', out)
        self.assertEqual(self.writes(), WRITES_6 + ['zfs set qthresh=90 zpool1/zfs293',
                                                    'setcfg ZFS_293 threshold 90 -f qzfs.conf'])
        self.assertEqual((self.qthresh(), self.conf_threshold()), (90, '90'))

    def test_a_rollback_that_fails_says_inconsistent_and_points_at_the_record(self):
        self.set_claims('databases infra-pg-6 0')
        record = self.tmp / 'r.record'
        out = self.assertExit(9, '--apply', MOCK_SETCFG_FAIL='1', MOCK_ZFS_FAIL_ON='90', RECORD_FILE=str(record))
        self.assertIn(f'INCONSISTENT: {LUN6} reads qthresh 0%, qzfs.conf threshold 90; its old values were 90 and 90 '
                      '(see the record file); rerun --apply', out)
        self.assertIn(f'record of the old values: {record}', out)
        self.assertIn('old_qthresh=90 old_threshold=90 desired=0', record.read_text())

    def test_a_failure_on_the_second_lun_leaves_the_first_applied(self):
        vols = zvols()
        vols['zpool1/zfs296']['qthresh'] = 0   # infra-pg-5 needs only setcfg; infra-pg-6 needs zfs set, which fails
        self.write_state(vols, QZFS)
        self.assertExit(9, '--apply', pattern=ROLLED_BACK_6, MOCK_ZFS_SET_FAIL='1')
        self.assertEqual((self.qthresh('zpool1/zfs296'), self.conf_threshold('ZFS_296')), (0, '0'))
        self.assertEqual((self.qthresh(), self.conf_threshold()), (90, '90'))

    # stale mapping: anything that changed between the read and the writes stops the run before any write
    def test_claims_that_resolve_differently_before_the_writes_stop_the_run(self):
        state = cluster()
        state['pvcs'][1]['spec']['volumeName'] = PV7
        state['pvs'].append(pv(PV7, LUN7, 'infra-pg-6'))
        (self.root / 'k8s-after.json').write_text(json.dumps(state))
        self.assertExit(8, '--apply', pattern='STALE: the claims resolve differently than at the read; nothing written')
        self.assertEqual(self.writes(), [])

    def test_a_zvol_that_moved_before_the_writes_stops_the_run(self):
        vols = zvols(**{'zpool1/zfs300': dict(used=1, volsize=VOLSIZE, qthresh=90, lun=LUN6)})
        del vols['zpool1/zfs293']
        (self.root / 'zvols-after.json').write_text(json.dumps(vols))
        self.write_state(zvols(), QZFS + qzfs([(300, 90, LUN6)]))
        out = self.assertExit(8, '--apply', pattern='nothing written: the NAS changed since the read; rerun')
        self.assertIn(f'STALE: LUN {LUN6} (databases/infra-pg-6) is now zpool1/zfs300 ZFS_300, not zpool1/zfs293 ZFS_293',
                      out)
        self.assertEqual(self.writes(), [])

    def test_a_value_that_changed_before_the_writes_stops_the_run(self):
        vols = zvols()
        vols['zpool1/zfs293']['qthresh'] = 80
        (self.root / 'zvols-after.json').write_text(json.dumps(vols))
        self.assertExit(8, '--apply', pattern=f'STALE: LUN {LUN6} now reads qthresh 80%, qzfs.conf threshold 90 '
                                              '(the read said 90, 90)')
        self.assertEqual(self.writes(), [])

    # claims: followed to the current PV and LUN at run time
    def test_a_claim_rebound_to_a_new_pv_follows_the_new_lun(self):
        self.set_claims('databases infra-pg-6 0')
        state = cluster()
        state['pvcs'][1]['spec']['volumeName'] = PV7
        state['pvs'].append(pv(PV7, LUN7, 'infra-pg-6'))
        state['pvs'][1]['spec']['claimRef'] = {'namespace': 'databases', 'name': 'old-claim'}
        self.write_cluster(state)
        self.write_state(zvols(**{'zpool1/zfs300': dict(used=1, volsize=VOLSIZE, qthresh=90, lun=LUN7)}),
                         QZFS + qzfs([(300, 90, LUN7)]))
        self.assertExit(0, '--apply', pattern=f'LUN {LUN7} (databases/infra-pg-6, zpool1/zfs300, [ZFS_300])')
        self.assertEqual(self.writes(), ['zfs set qthresh=0 zpool1/zfs300', 'setcfg ZFS_300 threshold 0 -f qzfs.conf'])
        self.assertEqual(self.qthresh('zpool1/zfs293'), 90)   # the old LUN is no longer this claim's

    def test_a_reclone_under_a_new_serial_is_covered_by_the_selector(self):
        state = cluster()
        state['pvcs'][1] = pvc('infra-pg-7', PV7, CNPG)
        state['pvs'][1] = pv(PV7, LUN7, 'infra-pg-7')
        self.write_cluster(state)
        vols = zvols(**{'zpool1/zfs300': dict(used=1, volsize=VOLSIZE, qthresh=90, lun=LUN7)})
        del vols['zpool1/zfs293']
        self.write_state(vols, QZFS + qzfs([(300, 90, LUN7)]))
        out = self.assertExit(0, pattern='DRY RUN: 2 LUN(s) would change')
        self.assertIn(f'LUN {LUN7} (databases/infra-pg-7, zpool1/zfs300, [ZFS_300])', out)
        self.assertNotIn('UNRESOLVED', out)

    def test_a_missing_claim_is_named_and_the_other_claims_are_still_applied(self):
        self.set_claims('databases infra-pg-6 0', 'databases infra-pg-5 0')
        state = cluster()
        del state['pvcs'][1]
        self.write_cluster(state)
        out = self.assertExit(4, '--apply', pattern='UNRESOLVED: databases/infra-pg-6: no such PVC (replaced or renamed?)')
        self.assertIn('every other entry was handled. Update CLAIMS (exit 4)', out)
        self.assertEqual(self.writes(), WRITES_5)
        self.assertEqual(self.qthresh('zpool1/zfs293'), 90)

    def test_a_selector_that_matches_nothing_exits_4_after_the_checks(self):
        state = cluster()
        state['pvcs'] = [c for c in state['pvcs'] if not c['metadata']['labels']]
        self.write_cluster(state)
        out = self.assertExit(4, '--apply', pattern='UNRESOLVED: databases cnpg.io/cluster=infra-pg: no PVC in databases matches')
        self.assertIn('buzzer: ok', out)
        self.assertIn('no LUN to compare: no CLAIMS entry resolved', out)
        self.assertEqual(self.writes(), [])

    def test_unbound_foreign_or_non_trident_volumes_are_unresolved(self):
        cases = {
            'not bound to a PV (phase Pending)': lambda s: s['pvcs'][1].update(status={'phase': 'Pending'}),
            f'PV {PV6} is claimed by databases/other': lambda s: s['pvs'][1]['spec'].update(
                claimRef={'namespace': 'databases', 'name': 'other'}),
            f'PV {PV6} is not a QNAP Trident volume (driver local.csi)': lambda s: s['pvs'][1]['spec']['csi'].update(
                driver='local.csi'),
            f'PV {PV6} has no usable Trident internalName': lambda s: s['pvs'][1]['spec']['csi'].update(
                volumeAttributes={}),
        }
        for why, change in cases.items():
            with self.subTest(why=why):
                state = cluster()
                change(state)
                self.write_cluster(state)
                (self.root / 'writes').unlink(missing_ok=True)
                self.write_state(zvols(), QZFS)
                self.assertExit(4, '--apply', pattern=f'UNRESOLVED: databases/infra-pg-6: {why}')
                self.assertEqual(self.writes(), WRITES_5)

    def test_names_from_kubectl_that_are_not_dns_1123_stop_the_run(self):
        cases = {
            "PVC name that is not DNS-1123: 'infra-pg-6;touch x'": lambda s: s['pvcs'][1]['metadata'].update(
                name='infra-pg-6;touch x'),
            "PV name that is not DNS-1123: 'PVC-Upper'": lambda s: s['pvcs'][1]['spec'].update(volumeName='PVC-Upper'),
            "PV name that is not DNS-1123: 'pv with space'": lambda s: s['pvs'].append(pv('pv with space', LUN7, 'x')),
        }
        for why, change in cases.items():
            with self.subTest(why=why):
                state = cluster()
                change(state)
                self.write_cluster(state)
                self.assertExit(2, '--apply', pattern=f'FAIL: kubectl returned a {why}; nothing done')
                self.assertFalse((self.root / 'zfs-calls').exists())   # the NAS is never contacted
                self.assertEqual(self.writes(), [])

    def test_kubectl_failure_exits_7_before_the_nas_is_contacted(self):
        self.assertExit(7, '--apply', pattern='FAIL: kubectl get pv: Unable to connect', MOCK_KUBECTL_FAIL='1')
        self.assertFalse((self.root / 'zfs-calls').exists())
        self.assertEqual(self.writes(), [])

    def test_one_lun_listed_twice_is_written_once_or_refused_on_conflict(self):
        self.set_claims('databases infra-pg-6 0', 'databases cnpg.io/cluster=infra-pg 0')
        self.assertExit(0, '--apply')
        self.assertEqual(sorted(self.writes()), sorted(WRITES_5 + WRITES_6))
        self.set_claims('databases infra-pg-6 0', 'databases cnpg.io/cluster=infra-pg 50')
        self.assertExit(2, pattern='CLAIMS: databases/infra-pg-6 is listed with 0 and with 50')

    # resolution on the NAS: stop before any write
    def test_a_resolved_lun_missing_on_the_nas_exits_4_and_writes_nothing(self):
        vols = zvols()
        del vols['zpool1/zfs293']
        self.write_state(vols, QZFS)
        self.assertExit(4, '--apply', pattern=f'LUN {LUN6} (databases/infra-pg-6): 0 zvols carry that name')
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.records(), [])

    def test_two_zvols_with_the_name_exit_4(self):
        vols = zvols(**{'zpool1/zfs300': dict(used=1, volsize=VOLSIZE, qthresh=90, lun=LUN6)})
        self.write_state(vols, QZFS)
        self.assertExit(4, '--apply', pattern='2 zvols carry that name')
        self.assertEqual(self.writes(), [])

    def test_qzfs_conf_section_for_another_volume_exits_4(self):
        self.write_state(zvols(), qzfs([(293, 90, 'trident-pvc-someone-else'), (296, 90, LUN5)]))
        self.assertExit(4, '--apply', pattern='qzfs.conf [ZFS_293] says zfsName=zfs293, volume=trident-pvc-someone-else')
        self.assertEqual(self.writes(), [])

    def test_missing_qzfs_conf_section_exits_4(self):
        self.write_state(zvols(), qzfs([(274, 90, 'trident-pvc-c61d'), (296, 90, LUN5)]))
        self.assertExit(4, '--apply', pattern='says zfsName=MISSING')
        self.assertEqual(self.writes(), [])

    # the iSCSI guard
    def test_no_iscsi_target_daemon_refuses_apply_with_5(self):
        (self.root / 'ps').write_text('\n'.join(l for l in PS.splitlines() if 'iscsi-scstd' not in l) + '\n')
        self.assertExit(5, '--apply', pattern='no iSCSI target canary')
        self.assertEqual(self.writes(), [])
        self.assertExit(0)  # a dry run needs no canary

    def test_target_restart_during_apply_exits_3_and_stops_there(self):
        restarted = PS.replace('5901 admin', '7901 admin').replace(' 5702 ', ' 7702 ')
        out = self.assertExit(3, '--apply', pattern='check etcd now', MOCK_CANARY_AFTER=restarted.replace('\n', '|'))
        self.assertIn('identical: NO', out)
        self.assertEqual(self.writes(), WRITES_5)   # infra-pg-6 is not touched after the change

    def test_target_restart_wins_over_a_failed_read_back(self):
        restarted = PS.replace('5901 admin', '7901 admin')
        self.assertExit(3, '--apply', pattern='check etcd now', MOCK_CANARY_AFTER=restarted.replace('\n', '|'),
                        MOCK_ZFS_SET_NOOP='1')

    def test_the_initiator_daemon_is_not_mistaken_for_the_target(self):
        changed = PS.replace('14224 admin', '24224 admin')
        self.assertExit(0, '--apply', MOCK_CANARY_AFTER=changed.replace('\n', '|'))

    # the buzzer: checked, never written
    def test_buzzer_drift_is_reported_with_6_and_never_written(self):
        drifted = ULINUX.replace('Buzzer Warning Enable = TRUE', 'Buzzer Warning Enable = FALSE')
        (self.cfg / 'uLinux.conf').write_text(drifted)
        self.assertExit(6, pattern='buzzer: DRIFT (reported only')
        self.assertExit(6, '--apply', pattern='applied')
        self.assertEqual((self.cfg / 'uLinux.conf').read_text(), drifted)
        self.assertFalse(any('uLinux' in w or 'Buzzer' in w for w in self.writes()), self.writes())

    def test_buzzer_ok_when_both_keys_hold(self):
        self.assertExit(0, pattern='buzzer: Buzzer Warning Enable=TRUE (want TRUE), Buzzer Quiet Enable=FALSE (want FALSE)')

    def test_missing_buzzer_key_is_drift(self):
        (self.cfg / 'uLinux.conf').write_text(ULINUX.replace('Buzzer Quiet Enable = FALSE\n', ''))
        self.assertExit(6, pattern='Buzzer Quiet Enable=MISSING')

    # input
    def test_bad_arguments_exit_2_without_contacting_the_cluster_or_the_nas(self):
        for args in (['--force'], ['--apply', '--apply'], ['apply']):
            self.assertExit(2, *args, pattern='usage:')
        self.assertFalse((self.root / 'zfs-calls').exists())
        self.assertFalse((self.root / 'kubectl-calls').exists())

    def test_bad_settle_near_or_claims_exit_2(self):
        self.assertExit(2, SETTLE='x')
        self.assertExit(2, NEAR='100')
        self.assertExit(2, KUBE_CONTEXT='a b')
        for lines, why in ((['databases infra-pg-6'], 'must be 0-99'), (['Databases infra-pg-6 0'], 'namespace'),
                           (['databases infra_pg 0'], 'PVC name or selector'), (['databases x 0 extra'], 'three fields'),
                           (['databases x 0', 'databases x 0'], 'listed twice'), (['# only a comment'], 'list is empty')):
            with self.subTest(lines=lines):
                self.set_claims(*lines)
                self.assertExit(2, pattern=why)
        self.assertFalse((self.root / 'kubectl-calls').exists())


if __name__ == '__main__':
    unittest.main()
