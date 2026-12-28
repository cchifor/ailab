"""scripts/qnap-lun-thresholds.sh against a fake NAS, through the real scripts/qnap-ssh.py --sudo.

The remote half runs under /bin/bash (what `qnap-ssh.py --sudo` hands it) with fake `sudo`, `zfs`, `getcfg`, `setcfg`,
`ps` and `netstat` on PATH. The zvols live in a JSON file; qzfs.conf, qzpool.conf and uLinux.conf are real ini files
under a temporary root, which the fake getcfg/setcfg read and write. A stub `paramiko` runs the command locally, with
/etc/config/ moved under that root, and returns its real exit status, so every case also checks that qnap-ssh.py hands
the remote exit code back as its own. Every write the fakes receive is logged, so "nothing written" is checked, not
assumed.
"""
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
LUN = 'trident-pvc-ac7d1aba-2345-44e4-83a2-cf9646bf5b7b'
VOLSIZE = 64424509440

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
if os.environ.get('MOCK_SETCFG_NOOP'):
    sys.exit(0)
lines = read(kw['-f'])
n = find(lines, pos[0], pos[1])
if n is None:
    sys.exit(1)
lines[n] = pos[1] + ' = ' + pos[2]
with open(kw['-f'], 'w') as f:
    f.write('\\n'.join(lines) + '\\n')
''',
    'zfs': INI + '''
state = os.path.join(ROOT, 'zvols.json')
vols = json.load(open(state))
a = sys.argv[1:]
with open(os.path.join(ROOT, 'zfs-calls'), 'a') as f:
    f.write(' '.join(a) + '\\n')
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
    if os.environ.get('MOCK_ZFS_SET_FAIL'):
        sys.exit(1)
    if os.environ.get('MOCK_CANARY_AFTER'):
        open(os.path.join(ROOT, 'ps'), 'w').write(os.environ['MOCK_CANARY_AFTER'].replace('|', '\\n') + '\\n')
    if not os.environ.get('MOCK_ZFS_SET_NOOP'):
        k, val = a[1].split('=', 1)
        vols[a[2]][k] = int(val)
        json.dump(vols, open(state, 'w'))
else:
    sys.exit(2)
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


def zvols(**override):
    vols = {
        'zpool1/zfs293': dict(used=57933301312, volsize=VOLSIZE, qthresh=90, lun=LUN),             # 89.9%: near
        'zpool1/zfs274': dict(used=33456232000, volsize=51539607552, qthresh=90, lun='trident-pvc-c61d'),  # 64.9%
        'zpool1/zfs275': dict(used=1990000000, volsize=2147483648, qthresh=90, lun='trident-pvc-9331'),    # 92.7%: OVER
        'zpool1/zfs276': dict(used=1750000000, volsize=2147483648, qthresh=90, lun='e31471b69bd6'),        # 81.5%: near
        'zpool1/zfs289': dict(used=35300000000, volsize=VOLSIZE, qthresh=0, lun='trident-pvc-de79'),       # off
    }
    vols.update(override)
    return vols


def qzfs(sections):
    return ''.join(f'[ZFS_{i}]\nzfsId = {i}\nzfsName = zfs{i}\nthreshold = {t}\nqnap:zfs_volume_name = {n}\n\n'
                   for i, t, n in sections)


QZFS = qzfs([(274, 90, 'trident-pvc-c61d'), (293, 90, LUN), (289, 0, 'trident-pvc-de79')])
ULINUX = '[System]\nModel = TS-X74P\n\n[Misc]\nBuzzer Warning Enable = TRUE\nWake On Lan = TRUE\nBuzzer Quiet Enable = FALSE\n'
QZPOOL = '[Global]\nversion = 1\n\n[POOL_1]\npoolId = 1\nthreshold = 80\n\n[VDEV_1]\nthreshold = 99\n'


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
        for k in ('NEAR', 'MOCK_CANARY_AFTER', 'MOCK_ZFS_SET_NOOP', 'MOCK_ZFS_SET_FAIL', 'MOCK_SETCFG_NOOP'):
            self.env.pop(k, None)

    def write_state(self, vols, conf):
        (self.root / 'zvols.json').write_text(json.dumps(vols))
        (self.cfg / 'qzfs.conf').write_text(conf)

    def run_script(self, *args, **env):
        p = subprocess.run(['bash', str(self.script), *args], env=dict(self.env, **env), capture_output=True,
                           text=True, timeout=60)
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

    # the committed list
    def test_committed_list_turns_infra_pg_6_threshold_off(self):
        text = self.script.read_text()
        luns = re.search(r"^LUNS='\n(.*?)^'", text, re.S | re.M).group(1)
        entries = [l.split() for l in luns.splitlines() if l.strip() and not l.lstrip().startswith('#')]
        self.assertIn([LUN, '0'], entries)

    # dry run
    def test_dry_run_reports_the_difference_and_writes_nothing(self):
        out = self.assertExit(0, pattern='DRY RUN: 1 LUN(s) would change')
        self.assertIn(f'LUN {LUN} (zpool1/zfs293, [ZFS_293]): alloc 89.9%, qthresh 90%, qzfs.conf threshold 90, '
                      'desired 0: DIFFERS', out)
        self.assertEqual(self.writes(), [])
        calls = (self.root / 'zfs-calls').read_text().splitlines()
        self.assertEqual([c for c in calls if not c.startswith(('list ', 'get '))], [])
        self.assertNotIn('iSCSI canary', out)

    def test_dry_run_lists_the_zvols_near_or_over_their_threshold_most_at_risk_first(self):
        out = self.assertExit(0)
        listed = [l.split()[:2] for l in out.splitlines() if re.match(r'^  (OVER|near) ', l)]
        self.assertEqual(listed, [['OVER', 'trident-pvc-9331'], ['near', LUN], ['near', 'e31471b69bd6']])
        self.assertIn('zvols: 5 read; 1 with no threshold; 1 over their threshold; 2 within 10 points', out)

    def test_near_width_is_adjustable(self):
        out = self.assertExit(0, NEAR='5')
        self.assertNotIn('e31471b69bd6', out)
        self.assertIn('1 within 5 points', out)

    def test_pool_threshold_is_reported_and_never_touched(self):
        self.assertExit(0, '--apply', pattern='pool [POOL_1]: threshold 80% (qzpool.conf; never touched')
        self.assertEqual((self.cfg / 'qzpool.conf').read_text(), QZPOOL)

    # apply
    def test_apply_sets_both_stores_and_reads_back(self):
        out = self.assertExit(0, '--apply', pattern='applied: every listed LUN reads back as desired')
        self.assertEqual(self.writes(), ['zfs set qthresh=0 zpool1/zfs293', 'setcfg ZFS_293 threshold 0 -f qzfs.conf'])
        self.assertEqual((self.qthresh(), self.conf_threshold()), (0, '0'))
        self.assertIn(f'read back {LUN}: qthresh 0%, qzfs.conf threshold 0, overqthresh no', out)
        self.assertIn('iSCSI canary: iscsi-scstd PID 5901, 5 target PIDs, 2 established :3260 connections', out)
        self.assertIn('identical: yes', out)
        # nothing else moved: the other LUNs, their sections, the buzzer and the pool
        self.assertEqual(self.conf_threshold('ZFS_274'), '90')
        self.assertEqual(self.qthresh('zpool1/zfs274'), 90)
        self.assertEqual((self.cfg / 'uLinux.conf').read_text(), ULINUX)

    def test_rerun_after_apply_is_in_sync_and_writes_nothing(self):
        self.assertExit(0, '--apply')
        before = self.writes()
        self.assertExit(0, '--apply', pattern='every listed LUN is in sync: nothing to write')
        self.assertExit(0, pattern='DRY RUN: every listed LUN is in sync')
        self.assertEqual(self.writes(), before)

    def test_only_the_store_that_differs_is_written(self):
        vols = zvols()
        vols['zpool1/zfs293']['qthresh'] = 0
        self.write_state(vols, QZFS)
        self.assertExit(0, '--apply')
        self.assertEqual(self.writes(), ['setcfg ZFS_293 threshold 0 -f qzfs.conf'])

    def test_settle_watch_runs_after_a_write(self):
        self.assertExit(0, '--apply', pattern='watching the iSCSI canary for 1 s', SETTLE='1')

    # resolution: stop before any write
    def test_missing_lun_exits_4_and_writes_nothing(self):
        vols = zvols()
        del vols['zpool1/zfs293']
        self.write_state(vols, QZFS)
        self.assertExit(4, '--apply', pattern=f'LUN {LUN}: 0 zvols carry that name')
        self.assertEqual(self.writes(), [])

    def test_two_zvols_with_the_name_exit_4(self):
        vols = zvols(**{'zpool1/zfs300': dict(used=1, volsize=VOLSIZE, qthresh=90, lun=LUN)})
        self.write_state(vols, QZFS)
        self.assertExit(4, '--apply', pattern='2 zvols carry that name')
        self.assertEqual(self.writes(), [])

    def test_qzfs_conf_section_for_another_volume_exits_4(self):
        self.write_state(zvols(), qzfs([(293, 90, 'trident-pvc-someone-else')]))
        self.assertExit(4, '--apply', pattern='qzfs.conf [ZFS_293] says zfsName=zfs293, volume=trident-pvc-someone-else')
        self.assertEqual(self.writes(), [])

    def test_missing_qzfs_conf_section_exits_4(self):
        self.write_state(zvols(), qzfs([(274, 90, 'trident-pvc-c61d')]))
        self.assertExit(4, '--apply', pattern='says zfsName=MISSING')
        self.assertEqual(self.writes(), [])

    # the iSCSI guard
    def test_no_iscsi_target_daemon_refuses_apply_with_5(self):
        (self.root / 'ps').write_text('\n'.join(l for l in PS.splitlines() if 'iscsi-scstd' not in l) + '\n')
        self.assertExit(5, '--apply', pattern='no iSCSI target canary')
        self.assertEqual(self.writes(), [])
        self.assertExit(0)  # a dry run needs no canary

    def test_target_restart_during_apply_exits_3(self):
        restarted = PS.replace('5901 admin', '7901 admin').replace(' 5702 ', ' 7702 ')
        out = self.assertExit(3, '--apply', pattern='check etcd now', MOCK_CANARY_AFTER=restarted.replace('\n', '|'))
        self.assertIn('identical: NO', out)

    def test_target_restart_wins_over_a_failed_read_back(self):
        restarted = PS.replace('5901 admin', '7901 admin')
        self.assertExit(3, '--apply', pattern='check etcd now', MOCK_CANARY_AFTER=restarted.replace('\n', '|'),
                        MOCK_ZFS_SET_NOOP='1')

    def test_the_initiator_daemon_is_not_mistaken_for_the_target(self):
        changed = PS.replace('14224 admin', '24224 admin')
        self.assertExit(0, '--apply', MOCK_CANARY_AFTER=changed.replace('\n', '|'))

    # writes that fail or do not stick
    def test_zfs_set_that_does_not_stick_exits_9(self):
        self.assertExit(9, '--apply', pattern='did not read back as 0', MOCK_ZFS_SET_NOOP='1')

    def test_setcfg_that_does_not_stick_exits_9(self):
        self.assertExit(9, '--apply', pattern='did not read back as 0', MOCK_SETCFG_NOOP='1')

    def test_failed_zfs_set_exits_9_before_the_conf_write(self):
        self.assertExit(9, '--apply', pattern='FAIL: zfs set qthresh=0 zpool1/zfs293', MOCK_ZFS_SET_FAIL='1')
        self.assertEqual(self.writes(), ['zfs set qthresh=0 zpool1/zfs293'])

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
    def test_bad_arguments_exit_2_without_contacting_the_nas(self):
        for args in (['--force'], ['--apply', '--apply'], ['apply']):
            self.assertExit(2, *args, pattern='usage:')
        self.assertFalse((self.root / 'zfs-calls').exists())

    def test_bad_settle_or_near_exit_2(self):
        self.assertExit(2, SETTLE='x')
        self.assertExit(2, NEAR='100')


if __name__ == '__main__':
    unittest.main()
