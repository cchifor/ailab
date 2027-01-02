"""The light runner pool's role (ansible/roles/gitea_light_runner): what its trust boundary rests on, held.

    python3 -m unittest scripts.tests.test_gitea_light_runner_role -v

The templates are rendered with plain jinja2 and the role's defaults, one slot at a time. The boundary
itself is checked on the VM by the acceptance probe that the play runs before any slot starts; this file
keeps the units, the config, the registration and the egress table from drifting away from it.
docs/runbooks/ci-runners.md, "Light pool".
"""
import pathlib
import py_compile
import re
import shutil
import subprocess
import tempfile
import unittest

import jinja2
import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
ROLE = REPO / "ansible/roles/gitea_light_runner"
DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
VARS = {**DEFAULTS, "ansible_managed": "managed", "gitea_light_uplink": "eth0", "gitea_light_probe_peer": "192.0.2.14",
        "gitea_light_registration_token": "unused", "ansible_default_ipv4": {"address": "192.0.2.15", "broadcast": "192.0.2.255"}}
SLOTS = range(1, VARS["gitea_light_slots"] + 1)
ENV = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROLE / "templates")), undefined=jinja2.StrictUndefined,
                         keep_trailing_newline=True)

# Every directive of the sandbox, with its exact value. A slot and its probe must carry all of them.
SANDBOX = {
    "SupplementaryGroups": "", "Slice": "gitea-light.slice", "UMask": "0077", "ProtectSystem": "strict",
    "ProtectHome": "yes", "PrivateDevices": "yes", "PrivateIPC": "yes", "ProtectProc": "invisible", "NoNewPrivileges": "yes",
    "CapabilityBoundingSet": "", "AmbientCapabilities": "", "RestrictSUIDSGID": "yes", "RestrictNamespaces": "yes",
    "LockPersonality": "yes", "RestrictRealtime": "yes", "ProtectKernelTunables": "yes", "ProtectKernelModules": "yes",
    "ProtectKernelLogs": "yes", "ProtectControlGroups": "yes", "ProtectClock": "yes", "ProtectHostname": "yes",
    "SystemCallArchitectures": "native", "RestrictAddressFamilies": "AF_UNIX AF_INET AF_INET6 AF_NETLINK",
}
HIDDEN = ("/run/docker.sock", "/var/run/docker.sock", "/run/containerd", "/var/lib/docker", "/run/dbus",
          "/etc/gitea-light/registration", "/var/lib/gitea-runner-cache")


def render(name, **extra):
    return ENV.get_template(name).render(**VARS, **extra)


def directives(unit):
    """Every KEY=VALUE line of a unit, as a list of pairs (keys repeat: Environment, TemporaryFileSystem...)."""
    return [tuple(line.split("=", 1)) for line in unit.splitlines() if re.match(r"^[A-Z][A-Za-z]+=", line)]


def size_bytes(text):
    number, unit = re.fullmatch(r"(\d+)([MG])", text).groups()
    return int(number) << (20 if unit == "M" else 30)


class SlotUnits(unittest.TestCase):
    def test_each_slot_is_its_own_user_in_the_whole_sandbox(self):
        for n in SLOTS:
            unit = render("gitea-light-slot.service.j2", n=n)
            pairs = directives(unit)
            found = dict(pairs)
            self.assertEqual(found["User"], f"gitea-light-{n}")
            self.assertEqual(found["Group"], f"gitea-light-{n}")
            for key, value in SANDBOX.items():
                self.assertEqual(found.get(key), value, f"slot {n}: {key}")
            uid = VARS["gitea_light_uid_base"] + n
            self.assertIn(("TemporaryFileSystem", f"/var/lib/gitea-light/{n}/run:size={VARS['gitea_light_tmpfs_size']},mode=0700,"
                                                  f"uid={uid},gid={uid}"), pairs)
            self.assertIn(("TemporaryFileSystem", f"/dev/shm:size={VARS['gitea_light_shm_size']},mode=1777"), pairs)
            # /tmp and /var/tmp are sized tmpfs mounts of the slot's own, not PrivateTmp on the VM's root disk.
            self.assertIn(("TemporaryFileSystem", f"/tmp:size={VARS['gitea_light_tmp_size']},mode=1777"), pairs)
            self.assertIn(("TemporaryFileSystem", f"/var/tmp:size={VARS['gitea_light_var_tmp_size']},mode=1777"), pairs)
            self.assertNotIn("PrivateTmp", found)
            hidden = " ".join(value for key, value in pairs if key == "InaccessiblePaths")
            for path in HIDDEN:
                self.assertRegex(hidden, rf"(^| )-?{re.escape(path)}( |$)", f"slot {n} hides {path}")
            self.assertNotIn("ReadWritePaths", found, "nothing on disk is writable to a slot, its .runner least of all")
            self.assertNotIn("BindPaths", found)

    def test_one_job_per_start_and_a_killed_cgroup_between_jobs(self):
        for n in SLOTS:
            found = dict(directives(render("gitea-light-slot.service.j2", n=n)))
            self.assertEqual(found["ExecStartPre"], f"+/usr/local/sbin/gitea-light-prepare {n}")
            self.assertEqual(found["ExecStart"], f"/usr/local/libexec/gitea-light-run {n}")
            self.assertEqual(found["ExecStopPost"], f"+/usr/local/sbin/gitea-light-release {n}")
            self.assertEqual(found["KillMode"], "control-group")
            self.assertEqual(found["Restart"], "always")
            self.assertEqual(found["StartLimitIntervalSec"], "0", "a slot restarts after every job")
            self.assertEqual(found["BindsTo"], "gitea-light-nft.service")
            self.assertIn("gitea-light-nft.service", found["After"])
        run = render("gitea-light-run.sh.j2")
        self.assertRegex(run, r'exec /usr/local/bin/act_runner daemon --once -c "/etc/gitea-light/slot-\$n\.yaml"\n')

    def test_a_failure_backs_off_before_the_next_start(self):
        # RestartSec=1 is for the clean end of a job. After a failure, release waits, inside TimeoutStopSec, so a
        # slot that fails after registering does not mint a runner row every second.
        release = render("gitea-light-release.sh.j2")
        self.assertIn('if [ "${SERVICE_RESULT:-success}" != success ]; then', release)
        self.assertIn(f"sleep {VARS['gitea_light_failure_backoff']}\n", release)
        found = dict(directives(render("gitea-light-slot.service.j2", n=1)))
        self.assertEqual(found["RestartSec"], "1")
        self.assertLess(VARS["gitea_light_failure_backoff"] + 5, int(found["TimeoutStopSec"]))
        self.assertNotIn("sleep", render("gitea-light-prepare.sh.j2"), "one back-off, in release")

    def test_the_probe_runs_in_the_slots_own_sandbox(self):
        for n in SLOTS:
            slot = render("gitea-light-slot.service.j2", n=n)
            probe = render("gitea-light-probe.service.j2", n=n)
            block = render("sandbox.conf.j2", n=n)
            self.assertIn(block, slot)
            self.assertIn(block, probe)
            self.assertEqual(dict(directives(probe))["ExecStart"], f"/usr/local/libexec/gitea-light-probe {n}")

    def test_the_memory_caps_hold_the_tmpfs(self):
        self.assertLess(size_bytes(VARS["gitea_light_tmpfs_size"]) + (1 << 30), size_bytes(VARS["gitea_light_slot_memory_max"]) + 1)
        self.assertGreaterEqual(size_bytes(VARS["gitea_light_slice_memory_max"]), size_bytes(VARS["gitea_light_slot_memory_max"]))
        self.assertLess(size_bytes(VARS["gitea_light_slice_memory_high"]), size_bytes(VARS["gitea_light_slice_memory_max"]))


class SlotConfig(unittest.TestCase):
    def test_a_slot_declares_the_light_label_only_and_has_no_cache(self):
        self.assertNotEqual(VARS["gitea_light_label"], VARS["gitea_light_heavy_label"])
        for n in SLOTS:
            text = render("slot-config.yaml.j2", n=n)
            config = yaml.safe_load(text)
            self.assertEqual(config["runner"]["labels"], [f"{VARS['gitea_light_label']}:host"])
            # act_runner v0.6.1 rewrites .runner (read-only here) when the stored labels differ from the parsed
            # config labels re-rendered ("<name>:<schema>[:<arg>]"). register stores the config string as it
            # is, so it must already be in that form: a name and the host schema, nothing else.
            self.assertRegex(config["runner"]["labels"][0], r"^[a-z0-9][a-z0-9-]*:host$")
            self.assertNotIn(VARS["gitea_light_heavy_label"], text)
            self.assertIs(config["cache"]["enabled"], False)
            self.assertEqual(config["runner"]["capacity"], 1)
            self.assertEqual(config["runner"]["file"], f"/var/lib/gitea-light/{n}/.runner")
            self.assertEqual(config["host"]["workdir_parent"], f"/var/lib/gitea-light/{n}/run/work")


class Registration(unittest.TestCase):
    PREPARE = render("gitea-light-prepare.sh.j2")

    def test_every_start_registers_anew_and_ephemeral(self):
        self.assertIn('rm -f -- "$dir/.runner"', self.PREPARE)
        self.assertRegex(self.PREPARE, r"register --no-interactive --ephemeral \\\n")
        self.assertIn(f'--labels "{VARS["gitea_light_label"]}:host"', self.PREPARE)
        self.assertIn("grep -q '\"ephemeral\": *true' \"$dir/.runner\"", self.PREPARE)
        self.assertIn('chmod 0400 "$dir/.runner"', self.PREPARE)
        self.assertLess(self.PREPARE.index("rm -f -- \"$dir/.runner\""), self.PREPARE.index("register --no-interactive"))

    def test_it_refuses_to_start_a_slot_without_what_the_boundary_rests_on(self):
        checks = ("nft list table inet gitea_light", 'nft get element inet gitea_light light_uids "{ $uid }"',
                  "/proc/sys/kernel/yama/ptrace_scope", "is not root-owned 0644", "ss -Hlntue",
                  "cgroup:/gitea.slice/gitea-light.slice/*")
        register = self.PREPARE.index("register --no-interactive")
        for check in checks:
            self.assertIn(check, self.PREPARE)
            self.assertLess(self.PREPARE.index(check), register, f"{check} is checked before registering")
        self.assertIn(f'allowed=" {" ".join(str(p) for p in VARS["gitea_light_host_ports"])} "', self.PREPARE)

    def test_the_token_is_read_from_the_root_file_and_never_printed(self):
        self.assertIn("token=$(cat /etc/gitea-light/registration)", self.PREPARE)
        self.assertNotRegex(self.PREPARE, r"echo[^\n]*\$token")
        self.assertIn('-c "$cfg" >/dev/null 2>&1', self.PREPARE)

    # `ss -Hlntue` as ci-runner-2 printed it (2027-01-01), with lines a slot must not trip over.
    LISTENERS_OK = "\n".join([
        "udp UNCONN 0 0 172.17.0.1:53 0.0.0.0:* uid:991 ino:23956 sk:1001 cgroup:/system.slice/systemd-resolved.service <->",
        "udp UNCONN 0 0 127.0.0.54:53 0.0.0.0:* uid:991 ino:23954 sk:1002 cgroup:/system.slice/systemd-resolved.service <->",
        "udp UNCONN 0 0 127.0.0.53%lo:53 0.0.0.0:* uid:991 ino:23952 sk:1003 cgroup:/system.slice/systemd-resolved.service <->",
        "tcp LISTEN 0 4096 0.0.0.0:22 0.0.0.0:* ino:6832 sk:2 cgroup:/system.slice/ssh.socket <->",
        "tcp LISTEN 0 4096 [::]:22 [::]:* ino:6833 sk:6 cgroup:/system.slice/ssh.socket v6only:1 <->",
        "tcp LISTEN 0 4096 *:9100 *:* uid:65534 ino:7000 sk:7 cgroup:/system.slice/node-exporter.service <->",
        # Bound to the uplink or to the VM's LAN address: the table refuses every local address but loopback.
        "udp UNCONN 0 0 192.0.2.15%eth0:68 0.0.0.0:* ino:7100 sk:8 cgroup:/system.slice/systemd-networkd.service <->",
        "udp UNCONN 0 0 0.0.0.0%eth0:68 0.0.0.0:* ino:7101 sk:9 cgroup:/system.slice/systemd-networkd.service <->",
        "udp UNCONN 0 0 [fe80::1]%eth0:546 [::]:* ino:7102 sk:a cgroup:/system.slice/systemd-networkd.service <->",
        # A job's own test server, in a slot's cgroup (gitea-light.slice sits under gitea.slice).
        "tcp LISTEN 0 5 127.0.0.1:41234 0.0.0.0:* uid:59101 ino:7200 sk:b "
        "cgroup:/gitea.slice/gitea-light.slice/gitea-light-1.service <->",
    ]) + "\n"

    def listeners(self, text):
        return subprocess.run(["bash", "-c", self.PREPARE, "gitea-light-prepare", "listeners", "-"],
                              input=text.encode("utf-8"), capture_output=True, check=False)

    @unittest.skipUnless(shutil.which("bash"), "bash is not on PATH")
    def test_the_listener_check_on_real_ss_output(self):
        result = self.listeners(self.LISTENERS_OK)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        for line, shown in (
                ("tcp LISTEN 0 4096 0.0.0.0:5020 0.0.0.0:* ino:5 sk:1 cgroup:/system.slice/docker.service <->", "0.0.0.0:5020"),
                ("udp UNCONN 0 0 127.0.0.1:323 0.0.0.0:* ino:6 sk:2 cgroup:/system.slice/chrony.service <->", "127.0.0.1:323"),
                ("tcp LISTEN 0 5 [::1]:631 [::]:* ino:7 sk:3 cgroup:/system.slice/cups.service <->", "[::1]:631"),
                # The slice's place in the tree is part of the match: a listener elsewhere is a host listener.
                ("tcp LISTEN 0 5 127.0.0.1:4000 0.0.0.0:* ino:8 sk:4 cgroup:/gitea-light.slice/gitea-light-1.service <->",
                 "127.0.0.1:4000")):
            result = self.listeners(self.LISTENERS_OK + line + "\n")
            self.assertEqual(result.returncode, 1, line)
            self.assertIn(shown, result.stderr.decode())

    @unittest.skipUnless(shutil.which("bash"), "bash is not on PATH")
    def test_the_scripts_parse(self):
        for name in ("gitea-light-prepare.sh.j2", "gitea-light-release.sh.j2", "gitea-light-run.sh.j2"):
            subprocess.run(["bash", "-n"], input=render(name).encode("utf-8"), check=True)  # bytes: no CRLF on Windows

    def test_the_probe_compiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp, "probe.py")
            path.write_text(render("gitea-light-probe.py.j2"), encoding="utf-8")
            py_compile.compile(str(path), doraise=True)


class EgressTable(unittest.TestCase):
    TABLE = render("gitea-light-nft.conf.j2")

    def rules(self, chain):
        body = re.search(r"chain " + chain + r" \{\n(.*?)\n\t\}", self.TABLE, re.S).group(1)
        return [line.strip() for line in body.splitlines() if line.strip() and not line.strip().startswith("#")]

    def test_every_slot_uid_and_only_those_enter_the_light_chain(self):
        uids = re.search(r"set light_uids \{.*?elements = \{ ([^}]*) \}", self.TABLE, re.S).group(1)
        self.assertEqual([int(u) for u in uids.split(", ")], [VARS["gitea_light_uid_base"] + n for n in SLOTS])
        self.assertEqual(self.rules("output"), ["type filter hook output priority filter; policy accept;",
                                                "meta skuid @light_uids jump light"])

    def test_the_light_chain_in_order(self):
        rules = self.rules("light")
        self.assertEqual(rules[0], "ip daddr { 127.0.0.53, 127.0.0.54 } meta l4proto { tcp, udp } th dport 53 accept")
        order = ["fib daddr type { broadcast, multicast, anycast } reject",
                 "ip daddr 127.0.0.0/8 meta l4proto { tcp, udp } th dport @host_ports reject",
                 "ip6 daddr ::1 meta l4proto { tcp, udp } th dport @host_ports reject",
                 "ip daddr 127.0.0.0/8 accept", "ip6 daddr ::1 accept", "fib daddr type local reject",
                 'oifname != "eth0" reject', f"meta l4proto tcp th dport {VARS['gitea_light_cache_port']} reject"]
        self.assertEqual(rules[1:], order)
        ports = re.search(r"set host_ports \{.*?elements = \{ ([^}]*) \}", self.TABLE, re.S).group(1)
        self.assertEqual([int(p) for p in ports.split(", ")], VARS["gitea_light_host_ports"])
        self.assertNotIn("flush ruleset", self.TABLE)
        self.assertRegex(self.TABLE, r"table inet gitea_light \{\}\ndelete table inet gitea_light\ntable inet gitea_light \{")


class Wiring(unittest.TestCase):
    TASKS = yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))

    def index(self, name_start):
        (i,) = [i for i, task in enumerate(self.TASKS) if task["name"].startswith(name_start)]
        return i

    def test_conversion_then_table_then_probes_then_slots(self):
        order = ["Read whether this VM is converted", "Leave an unconverted VM alone", "Assert the org runner-registration token",
                 "Assert the heavy pool is off on this host", "Assert the heavy act_runner is drained",
                 "Stop and disable the heavy act_runner", "Delete the heavy act_runner's unit file", "Mask the heavy act_runner",
                 "Stop and mask docker and containerd", "Delete what the heavy instance kept", "Record that this VM is converted",
                 "Pin kernel.yama.ptrace_scope", "Stop and disable the retired slots", "Create a user per slot",
                 "Enable and (re)load the egress table", "Assert every slot uid is in the table's set",
                 "Check that every host listener a slot could reach", "Check from the host that every target",
                 "Run each slot's acceptance probe", "Assert every probe passed", "Restart the slots that were running",
                 "Enable and start the slots"]
        self.assertEqual([self.index(name) for name in order], sorted(self.index(name) for name in order))

    def test_a_vm_is_converted_only_when_asked_and_only_drained(self):
        self.assertIs(DEFAULTS["gitea_light_runner_convert"], False)
        gate = "not gitea_light_marker.stat.exists and not (gitea_light_runner_convert | bool)"
        end = self.TASKS[self.index("Leave an unconverted VM alone")]
        self.assertEqual((end["ansible.builtin.meta"], end["when"]), ("end_host", gate))
        drained = self.TASKS[self.index("Assert the heavy act_runner is drained")]["ansible.builtin.assert"]["that"]
        self.assertEqual(drained, ["gitea_light_heavy_job is skipped or (gitea_light_heavy_job.stdout | trim | length == 0)"])
        # The mask goes over the path the heavy unit file held, so the file is deleted first, and only a regular file.
        delete = self.TASKS[self.index("Delete the heavy act_runner's unit file")]
        self.assertEqual(delete["when"], "gitea_light_heavy_unit.stat.exists and gitea_light_heavy_unit.stat.isreg")
        self.assertIs(self.TASKS[self.index("Mask the heavy act_runner")]["ansible.builtin.systemd"]["masked"], True)
        just = (REPO / "justfile").read_text(encoding="utf-8")
        recipe = just[just.index("\ngitea-light-runners *args:"):]
        recipe = recipe[:recipe.index("\n\n")]
        self.assertIn("--limit gitea_light_runners -e gitea_light_runner_convert=true", recipe)
        plain = just[just.index("\ngitea-runners:"):]
        self.assertNotIn("gitea_light_runner_convert", plain[:plain.index("\n\n")])

    def test_handlers_run_before_the_slots_start(self):
        flush = self.TASKS[self.index("Restart the slots that were running")]
        self.assertEqual(flush["ansible.builtin.meta"], "flush_handlers")
        self.assertEqual(self.index("Restart the slots that were running") + 1, self.index("Enable and start the slots"))

    def test_the_probe_tests_refusals_for_what_they_are(self):
        probe = render("gitea-light-probe.py.j2")
        # InaccessiblePaths leaves a path visible: the probe must try to open it, not ask whether it exists.
        self.assertNotRegex(probe, r"is not there.*os\.path\.exists")
        self.assertIn("ok, why = unreachable(path)", probe)
        self.assertIn("NET_REFUSALS = {errno.ECONNREFUSED, errno.EPERM, errno.EACCES}", probe)
        self.assertIn("ok, why = refused_net(tcp(host, port))", probe)
        self.assertIn("ok, why = refused_net(broadcast)", probe)
        self.assertIn('for path in (base, "/tmp", "/var/tmp", "/dev/shm"):', probe)

    def test_the_slot_users_have_no_other_group(self):
        task = self.TASKS[self.index("Create a user per slot")]["ansible.builtin.user"]
        self.assertEqual((task["groups"], task["append"], task["shell"]), ([], False, "/usr/sbin/nologin"))

    def test_the_heavy_role_refuses_a_light_vm_and_the_light_vms_are_off_for_it(self):
        heavy = (REPO / "ansible/roles/gitea_runner/tasks/main.yml").read_text(encoding="utf-8")
        self.assertIn("not (gitea_light_runner_enabled | default(false) | bool)", heavy)
        inventory = yaml.safe_load((REPO / "inventory/hosts.yml").read_text(encoding="utf-8"))
        light = inventory["all"]["children"]["gitea_light_runners"]["hosts"]
        self.assertTrue(light)
        for host in light:
            host_vars = yaml.safe_load((REPO / f"ansible/host_vars/{host}.yml").read_text(encoding="utf-8"))
            self.assertIs(host_vars.get("gitea_runner_enabled"), False, host)
            self.assertIs(host_vars.get("gitea_light_runner_enabled"), True, host)
        playbook = yaml.safe_load((REPO / "ansible/gitea-runners.yml").read_text(encoding="utf-8"))
        (play,) = [p for p in playbook if p["hosts"] == "gitea_light_runners"]
        self.assertEqual([r["role"] for r in play["roles"]], ["gitea_light_runner"])

    def test_the_canary_is_manual_light_and_uses_no_secret(self):
        path = REPO / ".gitea/workflows/light-pool-canary.yaml"
        text = path.read_text(encoding="utf-8")
        doc = yaml.safe_load(text)
        self.assertEqual(list(doc.get("on", doc.get(True))), ["workflow_dispatch"])
        self.assertEqual([job["runs-on"] for job in doc["jobs"].values()], [VARS["gitea_light_label"]])
        self.assertNotIn("secrets.", text)



class RoundTwo(unittest.TestCase):
    """Review of 8c2a6908a: a vanishing pid, the cache peer, and the docker tasks of the other runner roles."""

    def test_a_pid_that_ends_during_the_listing_is_skipped_and_a_foreign_one_still_fails(self):
        import ast
        import types
        tree = ast.parse(render("gitea-light-probe.py.j2"))
        (fn,) = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "foreign_processes"]
        owners = {"1": 59101, "2": None, "3": 0, "self": 59101}  # None: it ended between listdir and stat

        def stat(path):
            owner = owners[path.rsplit("/", 1)[1]]
            if owner is None:
                raise FileNotFoundError(path)
            return types.SimpleNamespace(st_uid=owner)

        def run(entries, st):
            space = {"os": types.SimpleNamespace(listdir=lambda _: entries, stat=st)}
            exec(compile(ast.Module(body=[fn], type_ignores=[]), "probe", "exec"), space)
            return space["foreign_processes"](59101)

        self.assertEqual(run(["1", "2", "self"], stat), [])
        self.assertEqual(run(["1", "2", "3"], stat), ["3"])

        def denied(path):
            raise PermissionError(path)
        with self.assertRaises(PermissionError):  # any other error is not a vanished pid
            run(["1"], denied)

    def test_the_cache_peer_is_one_that_answers_and_is_chosen_before_the_conversion(self):
        tasks = (ROLE / "tasks/main.yml").read_text(encoding="utf-8")
        chosen = tasks.index("- name: Assert a heavy runner's cache server answers")
        self.assertLess(chosen, tasks.index("- name: Stop and disable the heavy act_runner"))
        self.assertLess(tasks.index("- name: Leave an unconverted VM alone unless the conversion was asked for"), chosen)
        self.assertIn("selectattr('rc', 'equalto', 0)", tasks)
        self.assertNotIn('"{{ gitea_light_probe_cache_peer }}", "{{ gitea_light_cache_port }}"', tasks)
        self.assertIn('["{{ gitea_light_probe_peer }}", "{{ gitea_light_cache_port }}"]', tasks)
        self.assertIn('"{{ gitea_light_probe_peer }}"', (ROLE / "templates/gitea-light-probe.py.j2").read_text(encoding="utf-8"))
        peers = DEFAULTS["gitea_light_probe_cache_peers"]
        self.assertIn("map(attribute='ansible_host', default='')", peers)
        self.assertEqual(DEFAULTS["gitea_light_probe_cache_peer"], "")

    def test_the_other_runner_roles_leave_docker_masked_on_a_light_vm(self):
        # ci-runner-2 stays in github_runners: `just runners` still converges the toolchain the light jobs run on.
        gate = "not (gitea_light_runner_enabled | default(false) | bool)"
        runner = REPO / "ansible/roles/github_runner"
        tasks = yaml.safe_load((runner / "tasks/main.yml").read_text(encoding="utf-8"))
        handlers = yaml.safe_load((runner / "handlers/main.yml").read_text(encoding="utf-8"))
        for entry in tasks + handlers:
            for module in ("ansible.builtin.systemd", "ansible.builtin.systemd_service", "ansible.builtin.service"):
                if module in entry and str(entry[module].get("name", "")).startswith(("docker", "containerd")):
                    with self.subTest(task=entry["name"]):
                        self.assertEqual(entry.get("when"), gate)
        plays = yaml.safe_load((REPO / "ansible/gitea-runners.yml").read_text(encoding="utf-8"))
        heavy = [r for r in plays[0]["roles"] if r["role"] == "gitea_runner"]
        self.assertEqual(heavy[0]["when"], "gitea_runner_enabled | default(false)")


class SlotCountFromTheCommandLine(unittest.TestCase):
    """`just gitea-light-runners -e gitea_light_slots=1` (runbook step 4) hands the role the string "1"."""

    def test_every_use_of_the_slot_count_casts_it(self):
        files = [ROLE / "tasks/main.yml", ROLE / "handlers/main.yml", *sorted((ROLE / "templates").glob("*.j2"))]
        uses = 0
        for path in files:
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.match(r"\s*(#|- name:)", line):  # prose: a comment or a task's name
                    continue
                if re.search(r"gitea_light_slots\b(?!\s*\|\s*(int|string)\b)", line):
                    self.fail(f"{path.relative_to(REPO)}:{number}: gitea_light_slots without | int")
                uses += len(re.findall(r"gitea_light_slots\s*\|\s*int\b", line))
        self.assertGreaterEqual(uses, 15)

    def test_the_templates_render_one_slot_from_a_string(self):
        one = {"gitea_light_slots": "1"}
        nft = ENV.get_template("gitea-light-nft.conf.j2").render(**{**VARS, **one})
        self.assertRegex(nft, r"elements = \{ %d \}" % (VARS["gitea_light_uid_base"] + 1))
        probe = ENV.get_template("gitea-light-probe.py.j2").render(**{**VARS, **one}, n=1)
        self.assertIn("range(1, 1 + 1)", probe)
        py_compile.compile(self.write(probe), doraise=True)

    def test_the_preflight_refuses_a_slot_count_that_is_not_a_whole_number(self):
        tasks = (ROLE / "tasks/main.yml").read_text(encoding="utf-8")
        self.assertIn("(gitea_light_slots | string) is match('^[0-9]+$')", tasks)
        self.assertLess(tasks.index("is match('^[0-9]+$')"), tasks.index("- name: Stop and disable the heavy act_runner"))

    def write(self, text):
        handle = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8")
        self.addCleanup(pathlib.Path(handle.name).unlink)
        with handle:
            handle.write(text)
        return handle.name


class TemplateOnlyVariables(unittest.TestCase):
    """ansible-core 2.19 and later define `ansible_managed` only in the template action. VARS above hands it to the
    plain-jinja2 renders, so a task that names it renders here and fails on the VM (2027-01-01, ansible-core 2.21.7)."""

    def test_no_task_or_handler_names_ansible_managed(self):
        for path in (ROLE / "tasks/main.yml", ROLE / "handlers/main.yml"):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.match(r"\s*#", line) and "{{" not in line:  # prose, not a templated header
                    continue
                self.assertNotRegex(line, r"\bansible_managed\b", f"{path.relative_to(REPO)}:{number}")

    def test_the_sysctl_pin_still_sets_the_scope(self):
        tasks = yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))
        pin = next(t for t in tasks if t.get("name", "").startswith("Pin kernel.yama.ptrace_scope"))
        self.assertIn("kernel.yama.ptrace_scope = 1", pin["ansible.builtin.copy"]["content"].splitlines())


class HomeDirectories(unittest.TestCase):
    """On ci-runner-2's systemd (255.4-1ubuntu8.19) ProtectHome=tmpfs mounted a writable 1777 tmpfs on /home, /root
    and /run/user, and the probe refused the first slot (2027-01-01). ProtectHome=yes (SANDBOX) makes them
    inaccessible; the probe must keep trying to write all three, at every converge."""

    def test_the_probe_tries_to_write_every_home_directory(self):
        probe = render("gitea-light-probe.py.j2", n=1)
        loop = re.search(r"for path in \(([^)]*)\):\n\s+ok, why = refused\(lambda p=path: open\(os\.path\.join\(p, "
                         r"\"\.gitea-light-probe\"\), \"w\"\)", probe)
        self.assertIsNotNone(loop, "the probe's write loop")
        for path in ("/home", "/root", "/run/user"):
            self.assertIn(f'"{path}"', loop.group(1))


class DockerSocketFile(unittest.TestCase):
    """The stopped docker.socket keeps /run/docker.sock, and a slot sees a path that exists even where it cannot open
    it; the canary refused the first pool for that (2027-01-01). The file goes right after the daemon is masked."""

    def test_the_socket_file_is_deleted_after_the_mask(self):
        tasks = yaml.safe_load((ROLE / "tasks/main.yml").read_text(encoding="utf-8"))
        names = [t.get("name", "") for t in tasks]
        mask = names.index("Stop and mask docker and containerd (no daemon, no socket, no bridge, no published port)")
        delete = next(i for i, t in enumerate(tasks) if t.get("loop") == "{{ gitea_light_docker_sockets }}")
        self.assertEqual(delete, mask + 1)
        self.assertEqual(tasks[delete]["ansible.builtin.file"], {"path": "{{ item }}", "state": "absent"})
        self.assertIn("/run/docker.sock", DEFAULTS["gitea_light_docker_sockets"])


class CachePeerOrder(unittest.TestCase):
    """ansible-core 2.21.7's `difference` is `list(set(a) - set(b))`, in an order that follows the string hash, which
    changes with every process. The play uses the first peer that answers, so the probe named another peer from one
    converge to the next and its task reported a change each time (2027-01-02: .19 at 23:28Z, .14 at 00:49Z)."""

    # One play's worth of the default, rendered in a fresh process; the filters are the two ansible-core ones it uses.
    SCRIPT = r"""
import json, sys, yaml
from jinja2 import StrictUndefined
from jinja2.nativetypes import NativeEnvironment

def difference(a, b):  # ansible-core 2.21.7, plugins/filter/mathstuff.py
    try:
        return list(set(a) - set(b))
    except TypeError:
        return [x for x in a if x not in b]

env = NativeEnvironment(undefined=StrictUndefined)
env.filters["difference"] = difference
env.filters["extract"] = lambda item, container: container[item]
defaults = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
hosts = json.loads(sys.argv[2])
peers = env.from_string(defaults["gitea_light_probe_cache_peers"]).render(
    groups={"gitea_runners": list(hosts)}, hostvars={h: {"ansible_host": a} for h, a in hosts.items()},
    inventory_hostname=sys.argv[3])
print(json.dumps(list(peers)))
"""
    HOSTS = {"ci-runner-1": "192.0.2.14", "ci-runner-2": "192.0.2.15", "ci-runner-3": "192.0.2.16",
             "ci-runner-4": "192.0.2.17", "ci-runner-5": "192.0.2.18", "ci-runner-6": "192.0.2.19",
             "ci-runner-9": "192.0.2.31"}

    def peers(self, seed):
        import json
        import os
        import sys
        env = {**os.environ, "PYTHONHASHSEED": str(seed)}
        out = subprocess.run([sys.executable, "-c", self.SCRIPT, str(ROLE / "defaults/main.yml"), json.dumps(self.HOSTS),
                              "ci-runner-2"], env=env, capture_output=True, text=True, check=True).stdout
        return json.loads(out)

    def test_every_converge_tries_the_peers_in_the_same_order_and_renders_the_same_probe(self):
        runs = [self.peers(seed) for seed in range(8)]  # a play per hash seed, as on the VM
        self.assertEqual(runs[0], sorted(set(self.HOSTS.values()) - {"192.0.2.15"}))
        probe = ENV.get_template("gitea-light-probe.py.j2")
        probes = {probe.render(**{**VARS, "gitea_light_probe_peer": peers[0]}, n=1) for peers in runs}
        for seed, peers in enumerate(runs):
            self.assertEqual(peers, runs[0], f"hash seed {seed}")
        self.assertEqual(len(probes), 1)


if __name__ == "__main__":
    unittest.main()
