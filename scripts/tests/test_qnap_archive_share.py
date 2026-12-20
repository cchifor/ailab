"""scripts/qnap-archive-share.sh against a fake NAS, through the real scripts/qnap-ssh.py.

The script's remote half runs under the system /bin/sh (dash on the runners, like the NAS's POSIX sh contract) with
fake `ps`, `qcli`, `qcli_sharedfolder`, `df` and `zfs` on PATH and a fake /share and /etc/config/smb.conf under a
temporary root. A stub `paramiko` module stands in for the SSH connection: it runs the command locally, with the two
absolute NAS paths moved under that root, and returns the command's real exit status. So every case also checks that
qnap-ssh.py hands the remote exit code back as its own (the exit-3 "check etcd now" contract) and that the
credentials survive its shell quoting.
"""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

REPO = pathlib.Path(__file__).resolve().parents[2]
SIZE = '536870912000'
GOOD_PROPS = f'refquota\t{SIZE}\nquota\t0\ncompression\tlz4\ndedup\toff\n'
GOOD_SMB = '[global]\nworkgroup = X\n\n[ailab-archive]\ncomment = ailab-archive\npublic = yes\ninvalid users = "guest"\n\n[Public]\nguest ok = yes\n'
PASSWORD = "p w'x\"y"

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
        cmd = cmd.replace('/share/', root + '/share/').replace('/etc/config/', root + '/etc/config/')
        p = subprocess.run(['/bin/sh', '-c', cmd], capture_output=True)
        return _Stream(), _Stream(p.stdout, p.returncode), _Stream(p.stderr, p.returncode)

    def close(self):
        pass
'''

MOCKS = {
    'ps': '''
        echo "  PID USER TIME COMMAND"
        for p in $(cat "$MOCK_ROOT/nfsd"); do echo "  $p admin 0:00 [nfsd]"; done
        echo "  999 admin 0:00 sshd"
    ''',
    'qcli': '''
        for a in "$@"; do printf '%s\\n' "$a"; done > "$MOCK_ROOT/qcli-args"
        exit 0
    ''',
    'qcli_sharedfolder': '''
        : > "$MOCK_ROOT/provisioned"
        [ -n "${MOCK_NFSD_AFTER:-}" ] && echo "$MOCK_NFSD_AFTER" > "$MOCK_ROOT/nfsd"
        if [ "${MOCK_QRC:-0}" = 0 ] && [ -z "${MOCK_NO_APPEAR:-}" ]; then
          mkdir -p "$MOCK_ROOT/share/ZFS20_DATA/ailab-archive"
          ln -s "$MOCK_ROOT/share/ZFS20_DATA/ailab-archive" "$MOCK_ROOT/share/ailab-archive"
        fi
        echo "${MOCK_QOUT:-Create shared folder ailab-archive ok}"
        exit "${MOCK_QRC:-0}"
    ''',
    'df': '''
        echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
        echo "${MOCK_DS:-zpool1/zfs20} 100 1 99 1% $2"
    ''',
    'zfs': '''
        [ "${MOCK_ZFS_FAIL:-}" = 1 ] && { echo "cannot open dataset"; exit 1; }
        cat "$MOCK_ROOT/props"
    ''',
}


@unittest.skipUnless(os.name == 'posix' and shutil.which('bash') and os.path.exists('/bin/sh'), 'needs bash and /bin/sh')
class QnapArchiveShareTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(os.path.realpath(tempfile.mkdtemp(prefix='qnap-archive-')))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / 'nas'
        (self.root / 'share' / 'ZFS20_DATA').mkdir(parents=True)
        (self.root / 'etc' / 'config').mkdir(parents=True)
        (self.root / 'nfsd').write_text('101 102 103\n')
        (self.root / 'props').write_text(GOOD_PROPS)
        (self.root / 'etc' / 'config' / 'smb.conf').write_text(GOOD_SMB)
        repo = self.tmp / 'repo'
        (repo / 'scripts').mkdir(parents=True)
        for name in ('qnap-archive-share.sh', 'qnap-ssh.py'):
            shutil.copy(REPO / 'scripts' / name, repo / 'scripts' / name)
        (repo / '.env').write_text(f'QNAP_SSH_USER=u\nQNAP_ADMIN_PASSWORD={PASSWORD}\n')
        self.script = repo / 'scripts' / 'qnap-archive-share.sh'
        (self.tmp / 'py').mkdir()
        (self.tmp / 'py' / 'paramiko.py').write_text(FAKE_PARAMIKO)
        bin_ = self.tmp / 'bin'
        bin_.mkdir()
        mocks = dict(MOCKS, python=f'exec "{sys.executable}" "$@"')
        for name, body in mocks.items():
            p = bin_ / name
            p.write_text('#!/bin/sh\n' + textwrap.dedent(body).lstrip('\n'))
            p.chmod(0o755)
        self.env = dict(os.environ, PATH=f'{bin_}{os.pathsep}{os.environ.get("PATH", "")}', MOCK_ROOT=str(self.root),
                        PYTHONPATH=str(self.tmp / 'py'), SETTLE='0', WAIT='1')
        for k in ('POOLID', 'SHARE', 'SIZE'):
            self.env.pop(k, None)

    def run_script(self, **env):
        p = subprocess.run(['bash', str(self.script)], env=dict(self.env, **env), capture_output=True, text=True,
                           timeout=60)
        return p.returncode, p.stdout + p.stderr

    def assertExit(self, want, pattern=None, **env):
        rc, out = self.run_script(**env)
        self.assertEqual(rc, want, out)
        if pattern:
            self.assertIn(pattern, out)
        return out

    def provisioned(self):
        return (self.root / 'provisioned').exists()

    # creation
    def test_fresh_create_settles_and_passes_credentials_as_one_word(self):
        out = self.assertExit(0, 'watching nfsd for 1 s', SETTLE='1')
        self.assertIn('identical: yes', out)
        args = (self.root / 'qcli-args').read_text().splitlines()
        self.assertEqual(args, ['-l', 'user=u', f'pw={PASSWORD}', 'saveauthsid=yes'])

    def test_rerun_verifies_without_provisioning_or_settling(self):
        self.assertExit(0)
        (self.root / 'provisioned').unlink()
        out = self.assertExit(0, 'exists: verifying, not creating')
        self.assertNotIn('watching nfsd', out)
        self.assertFalse(self.provisioned())

    def test_qcli_failure_with_ok_in_its_text_exits_7_after_the_settle(self):
        out = self.assertExit(7, 'qcli_sharedfolder exited 1', MOCK_QRC='1', MOCK_QOUT='partly ok', SETTLE='1')
        self.assertIn('watching nfsd for 1 s', out)

    def test_qcli_exit_0_without_ok_exits_7(self):
        self.assertExit(7, 'did not report ok', MOCK_QOUT='done')

    def test_qcli_not_ok_or_okay_is_not_success(self):
        self.assertExit(7, 'reports a failure', MOCK_QOUT='create not ok')
        self.setUp()
        self.assertExit(7, 'did not report ok', MOCK_QOUT='okay')

    def test_share_that_never_appears_exits_7(self):
        self.assertExit(7, 'did not appear within 1 s', MOCK_NO_APPEAR='1')

    # the nfsd guard
    def test_nfsd_change_exits_3(self):
        self.assertExit(3, 'identical: NO', MOCK_NFSD_AFTER='201 202 203')

    def test_nfsd_change_wins_over_a_qcli_failure(self):
        self.assertExit(3, 'check etcd now', MOCK_NFSD_AFTER='201 202 203', MOCK_QRC='1')

    def test_no_nfsd_baseline_does_nothing(self):
        (self.root / 'nfsd').write_text('\n')
        self.assertExit(5)
        self.assertFalse(self.provisioned())

    # location
    def test_dangling_symlink_is_verified_not_provisioned(self):
        os.symlink(self.root / 'share' / 'ZFS20_DATA' / 'gone', self.root / 'share' / 'ailab-archive')
        self.assertExit(4, 'dangling symlink')
        self.assertFalse(self.provisioned())

    def test_dataset_on_another_pool_exits_4(self):
        self.assertExit(4, 'not a zpool1 dataset', MOCK_DS='zpool2/zfs3')

    # properties
    def props(self, refquota, quota, compression='lz4', dedup='off'):
        (self.root / 'props').write_text(f'refquota\t{refquota}\nquota\t{quota}\ncompression\t{compression}\ndedup\t{dedup}\n')

    def test_either_quota_may_carry_the_size(self):
        for refquota, quota in ((SIZE, '0'), (SIZE, 'none'), ('0', SIZE), (SIZE, SIZE), (SIZE, '600000000000')):
            with self.subTest(refquota=refquota, quota=quota):
                self.setUp()
                self.props(refquota, quota)
                self.assertExit(0)

    def test_a_smaller_competing_quota_exits_9(self):
        for refquota, quota in (('107374182400', SIZE), (SIZE, '107374182400')):
            with self.subTest(refquota=refquota, quota=quota):
                self.setUp()
                self.props(refquota, quota)
                self.assertExit(9, 'caps the share below')

    def test_no_quota_of_the_size_exits_9(self):
        self.props('600000000000', '0')
        self.assertExit(9, 'neither refquota nor quota')

    def test_compression_off_and_dedup_on_exit_9(self):
        self.props(SIZE, '0', compression='off')
        self.assertExit(9, 'compression is off')
        self.setUp()
        self.props(SIZE, '0', dedup='on')
        self.assertExit(9, 'dedup is on')

    def test_unreadable_properties_exit_9(self):
        (self.root / 'props').write_text(f'refquota\t{SIZE}\n')
        self.assertExit(9, 'all four')
        self.setUp()
        self.assertExit(9, 'zfs get on', MOCK_ZFS_FAIL='1')

    # guest policy
    def smb(self, section, global_=''):
        (self.root / 'etc' / 'config' / 'smb.conf').write_text(
            '[global]\nworkgroup = X\n' + global_ + '\n[ailab-archive]\ncomment = c\n' + section + '[Public]\nguest ok = yes\n')

    def test_guest_grants_exit_9(self):
        for line in ('guest ok = Yes', 'guest ok = on', 'only guest = yes', 'guest only = true  ; a comment',
                     'public = yes\ninvalid users = "notguest", "@guests-rw"'):
            with self.subTest(line=line):
                self.setUp()
                self.smb(line + '\n')
                self.assertExit(9, 'guests get in')

    def test_a_global_grant_the_share_inherits_exits_9(self):
        for global_ in ('guest ok = yes\n', 'public = yes\n', 'only guest = on\n'):
            with self.subTest(global_=global_):
                self.setUp()
                self.smb('path = /x\n', global_)
                self.assertExit(9, 'guests get in')

    def test_the_last_assignment_of_a_synonym_pair_wins(self):
        self.smb('guest ok = no\npublic = yes\n')
        self.assertExit(9, 'guests get in')
        self.setUp()
        self.smb('public = yes\nguest ok = no\n')
        self.assertExit(0, 'no effective grant')

    def test_section_names_match_case_insensitively(self):
        (self.root / 'etc' / 'config' / 'smb.conf').write_text('[Global]\nguest ok = yes\n\n[AILAB-ARCHIVE]\npath = /x\n')
        self.assertExit(9, 'guests get in')

    def test_explicit_deny_or_no_grant_passes(self):
        for section, global_, said in (
                ('public = yes\ninvalid users = "admin", "guest"\n', '', 'denied'),
                ('public = no\nwrite list = "@administrators"\n', '', 'no effective grant'),
                ('guest ok = no\n', 'public = yes\n', 'no effective grant'),  # the share's own setting overrides
                ('public = yes\n', 'invalid users = guest\n', 'denied')):  # an inherited deny counts too
            with self.subTest(section=section, global_=global_):
                self.setUp()
                self.smb(section, global_)
                self.assertExit(0, said)

    def test_missing_section_or_file_exits_9(self):
        (self.root / 'etc' / 'config' / 'smb.conf').write_text('[Public]\nguest ok = yes\n')
        self.assertExit(9, 'no readable [ailab-archive] section')
        self.setUp()
        (self.root / 'etc' / 'config' / 'smb.conf').unlink()
        self.assertExit(9, 'no readable [ailab-archive] section')

    # input
    def test_refuses_other_pools_and_shares(self):
        self.assertExit(2, 'POOLID is fixed at 1', POOLID='2')
        self.assertExit(2, 'refusing share name', SHARE='pve-nfs')
        self.assertFalse(self.provisioned())


if __name__ == '__main__':
    unittest.main()
