#!/usr/bin/env python3
"""The whole image build in a virtual machine that is thrown away, without Proxmox. The entry of the container that
../test-build-vm.sh starts; docs/runbooks/relay-agent-vm-image.md, "The build in a virtual machine".

What is real here: the pinned cloud image, booted by QEMU with its own kernel; cloud-init, with the seed role's own
user-data; the build program and the role of the commit under test; the pinned relay release on the disk where the build
looks for it, with the time of Ubuntu's snapshot archive as its serial when the commit's site.yaml names one, and then the packages
from that archive; the guest agent of Ubuntu's package. And the other side: the image-build Job's own `attend_build`
(kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py) starts the machine, reads the verdict, writes the acknowledgement
and waits for the sealed image and the power-off. It asks `Machine` below, which speaks to the guest agent's socket and to
QEMU, instead of the Proxmox API.

Then the sealed disk is started a second time, as a clone starts: no seed, no release disk, an empty workspace disk.

Nothing is published and nothing is kept. No secret is in the container.

/in/repo.git and /in/rootfs.tar are put there before the start; COMMIT names the commit under test. The container ends
itself when nobody has touched /trial/alive for a minute.
"""
import base64
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import traceback
import types
import urllib.request
from pathlib import Path

IN, HERE = Path("/in"), Path("/trial")
ALIVE, UNWATCHED_SECONDS = HERE / "alive", 60
REPO = HERE / "repo"
# The guest sees the container's loopback at this address (QEMU's user network), and the build's repository is served there. The
# address in the seed is one that never resolves: a build that took another way to the repository would fail and not pass.
GIT_HOST, GIT_PORT, URL = "10.0.2.2", 9418, "https://mirror.example.invalid/ailab.git"
CORES, MEMORY_MIB = 4, 6144
BUILD_SECONDS, CLONE_SECONDS = 2400, 300
MAC, CLONE_MAC = "bc:24:11:00:00:01", "bc:24:11:00:00:02"  # a clone gets a card with an address of its own
LOGS = "/var/log/relay-agent-vm-build/"
CHECK_SETTINGS = "/usr/local/lib/relay-agent-vm/image-check.json"  # the role's lists, as the image has them
# The kernel's list of the AppArmor profiles that are loaded, each with its mode, and those of the role (tasks/sandbox.yml). The browser's
# has `flags=(unconfined)`, and that is the mode the kernel lists it with.
LOADED_PROFILES = "/sys/kernel/security/apparmor/profiles"
PROFILES = ("bwrap-userns (enforce)", "unpriv_bwrap (enforce)", "relay-agent-chromium (unconfined)")
SYSTEMCTL = ("/usr/bin/systemctl", "--no-pager")
BEGAN = time.monotonic()


def say(text):
    print(f"[{time.monotonic() - BEGAN:6.0f} s] {text}", flush=True)


def run(*argv, **more):
    return subprocess.run([str(arg) for arg in argv], check=True, **more)


class NoAnswer(Exception):
    """Nobody answers at the socket: the agent is not up, or the machine is off."""


class GuestError(Exception):
    """The agent answered with an error."""


class Agent:
    """QEMU's guest agent protocol over the socket of its channel: one JSON object per line. Every question has a connection of its
    own and begins with a number that the agent repeats, so that an answer to an earlier question is not taken for this one's."""

    def __init__(self, path):
        self.path = str(path)

    @staticmethod
    def replies(wire):
        rest = b""
        while True:
            line, found, after = rest.partition(b"\n")
            if not found:
                more = wire.recv(65536)
                if not more:
                    raise NoAnswer("closed")
                rest += more
                continue
            rest = after
            try:
                yield json.loads(line.rpartition(b"\xff")[2])
            except ValueError:
                continue  # half an answer of before

    def ask(self, command, arguments=None, seconds=15):
        question = {"execute": command, **({"arguments": arguments} if arguments else {})}
        number = secrets.randbelow(2 ** 31)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as wire:
                wire.settimeout(seconds)
                wire.connect(self.path)
                sync = {"execute": "guest-sync-delimited", "arguments": {"id": number}}
                wire.sendall(b"\xff" + json.dumps(sync).encode("ascii") + b"\n")
                replies = self.replies(wire)
                while next(replies) != {"return": number}:
                    pass
                wire.sendall(json.dumps(question).encode("ascii") + b"\n")
                answer = next(replies)
        except OSError as error:
            raise NoAnswer(type(error).__name__) from None
        if not isinstance(answer, dict) or "return" not in answer:
            raise GuestError(str((answer.get("error") or {}).get("desc")) if isinstance(answer, dict) else "no answer")
        return answer["return"]

    def read(self, path, most=4 * 1024 * 1024):
        """(the content, whether that is not all)."""
        handle, content, whole = self.ask("guest-file-open", {"path": path, "mode": "r"}), b"", False
        try:
            while len(content) < most and not whole:
                part = self.ask("guest-file-read", {"handle": handle, "count": 1024 * 1024})
                content, whole = content + base64.b64decode(part["buf-b64"]), part["eof"]
        finally:
            self.ask("guest-file-close", {"handle": handle})
        return content.decode("utf-8", errors="replace"), not whole

    def write(self, path, content):
        handle = self.ask("guest-file-open", {"path": path, "mode": "w"})
        try:
            self.ask("guest-file-write", {"handle": handle, "buf-b64": base64.b64encode(content).decode("ascii")})
        finally:
            self.ask("guest-file-close", {"handle": handle})

    def output(self, *argv, seconds=60):
        """(exit code, what the command said)."""
        pid = self.ask("guest-exec", {"path": argv[0], "arg": list(argv[1:]), "capture-output": True})["pid"]
        end = time.monotonic() + seconds
        while True:
            state = self.ask("guest-exec-status", {"pid": pid})
            if state["exited"]:
                said = base64.b64decode(state.get("out-data", "")) + base64.b64decode(state.get("err-data", ""))
                return state.get("exitcode", -1), said.decode("utf-8", errors="replace").strip()
            if time.monotonic() > end:
                return -1, f"no end after {seconds} s"
            time.sleep(1)


class Machine:
    """One virtual machine, with what the Job asks the Proxmox API for."""

    def __init__(self, job, name, command, agent, seen=None):
        self.job, self.name, self.command, self.agent = job, name, command, agent
        self.process, self.calls = None, 0
        self.config = {"description": "a machine of this check"}
        self.seen = seen or (lambda path, content: None)

    def runs(self):
        return self.process is not None and self.process.poll() is None

    def start(self):
        with open(HERE / f"{self.name}.qemu.log", "wb") as log:
            self.process = subprocess.Popen([str(arg) for arg in self.command], stdin=subprocess.DEVNULL, stdout=log, stderr=log)

    def kill(self):
        if self.runs():
            self.process.kill()
            self.process.wait(60)

    # The three names below are those of the Job's `Pve`.
    def vm(self, vmid, suffix):
        return suffix

    def task(self, upid, clock, what, patient=False):
        return None

    def request(self, method, path, params=None, timeout=None):
        self.calls += 1
        params = params or {}
        try:
            if (method, path) == ("GET", "config"):
                return dict(self.config)
            if (method, path) == ("PUT", "config"):
                self.config.update(params)
                return None
            if (method, path) == ("GET", "status/current"):
                return {"status": "running" if self.runs() else "stopped"}
            if (method, path) == ("POST", "status/start"):
                self.start()
                return None
            if (method, path) == ("POST", "agent/ping"):
                return {"result": self.agent.ask("guest-ping", seconds=3)}
            if (method, path) == ("GET", "agent/file-read"):
                content, truncated = self.agent.read(params["file"])
                self.seen(params["file"], content)
                return {"content": content, **({"truncated": True} if truncated else {})}
            if (method, path) == ("POST", "agent/file-write"):
                self.agent.write(params["file"], base64.b64decode(params["content"]) if params.get("encode") == 0
                                 else params["content"].encode("utf-8"))
                return None
        except (NoAnswer, GuestError):
            raise self.job.ApiStatus(500) from None  # what Proxmox answers for an agent that is not there or refuses
        raise self.job.ApiStatus(501)


class Watch:
    """In the place of the Job's HeatWatch: there is no host to ask. It moves the deadline as that one does."""

    def __init__(self, poll):
        self.poll, self.deadline, self.lease = poll, None, types.SimpleNamespace(renew=lambda: None)

    def may_start(self):
        return None

    def look(self):
        if self.deadline is not None:
            self.deadline.renew()


def command(name, root, extra):
    """QEMU as Proxmox starts it for this VM, as far as the guest can see it: the disks' names, the agent's channel, a virtio NIC."""
    def disk(number, path, form, serial=None):
        return ("-device", f"virtio-scsi-pci,id=virtioscsi{number}",
                "-drive", f"file={path},if=none,id=drive-scsi{number},format={form},cache=unsafe,discard=on,detect-zeroes=unmap",
                "-device", f"scsi-hd,bus=virtioscsi{number}.0,channel=0,scsi-id=0,lun={number},drive=drive-scsi{number},"
                           f"id=scsi{number},device_id=drive-scsi{number}" + (",bootindex=100" if number == 0 else "")
                           + (f",serial={serial}" if serial else ""))

    argv = ["qemu-system-x86_64", "-name", name, "-machine", "pc,accel=kvm", "-cpu", "host", "-smp", CORES, "-m", MEMORY_MIB,
            "-display", "none", "-monitor", "none", "-serial", f"file:{HERE / name}.console.log", "-no-reboot",
            "-chardev", f"socket,path={HERE / name}.qga,server=on,wait=off,id=qga0", "-device", "virtio-serial,id=qga0",
            "-device", "virtserialport,chardev=qga0,name=org.qemu.guest_agent.0", "-device", "virtio-balloon-pci",
            "-netdev", "user,id=net0,ipv6=off", "-device", f"virtio-net-pci,netdev=net0,mac={extra.get('mac', MAC)},romfile=",
            *disk(0, root, "qcow2")]
    for one in extra.get("disks", ()):
        argv += disk(*one)
    if "seed" in extra:
        argv += ["-drive", f"file={extra['seed']},if=none,id=drive-ide2,media=cdrom,format=raw", "-device", "ide-cd,bus=ide.1,unit=0,drive=drive-ide2"]
    return argv


def ends_when_nobody_watches():
    """A job that is cancelled does not reach its last step. So the container lives only while somebody touches the file."""
    ALIVE.touch()

    def look():
        while time.time() - ALIVE.stat().st_mtime < UNWATCHED_SECONDS:
            time.sleep(5)
        say("nobody watches this any more: it ends")
        os._exit(3)

    threading.Thread(target=look, daemon=True).start()


def fetched_image(site):
    """The pinned cloud image, by its digest."""
    image, target, digest = site["image"], HERE / "cloud.img", hashlib.sha256()
    if not re.fullmatch(r"https://cloud-images\.ubuntu\.com/[A-Za-z0-9/._-]+\.img", image["url"]):
        raise SystemExit("site.yaml: image.url is no .img of cloud-images.ubuntu.com")
    with urllib.request.urlopen(image["url"], timeout=60) as answer, open(target, "wb") as file:
        while part := answer.read(1024 * 1024):
            digest.update(part)
            file.write(part)
    if digest.hexdigest() != image["sha256"]:
        raise SystemExit("the cloud image is not the pinned one")
    return target


def repository(commit):
    """The commit under test as a checkout for this program. The copy in /in belongs to whoever started this on the runner, and git takes no
    repository of somebody else without being told. It is told in root's own settings: what stands on git's command line or in its environment
    is hidden from the programs that a clone starts."""
    for name, value in (("safe.directory", "*"), ("uploadpack.allowAnySHA1InWant", "true")):
        run("git", "config", "--global", name, value)
    run("git", "clone", "-q", "--no-hardlinks", "--no-checkout", IN / "repo.git", REPO)
    run("git", "-C", REPO, "checkout", "-q", "--detach", commit)


def served():
    """The git server that the guest's build asks, on the container's loopback. It says who asked for what."""
    server = subprocess.Popen(["git", "daemon", "--export-all", "--reuseaddr", "--verbose", "--informative-errors", f"--base-path={IN}",
                               "--listen=127.0.0.1", f"--port={GIT_PORT}", str(IN)])
    for _ in range(50):
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", GIT_PORT), 1):
            return server
        time.sleep(0.2)
    server.kill()
    raise SystemExit("the git server of this check does not answer")


def the_way_to_it():
    """The ONE difference between this build's environment and the real one's: git takes the mirror's address for that of the server above,
    because a commit under test may not be on the mirror yet."""
    return ["GIT_CONFIG_COUNT=1", f"GIT_CONFIG_KEY_0=url.git://{GIT_HOST}:{GIT_PORT}/repo.git.insteadOf", f"GIT_CONFIG_VALUE_0={URL}"]


def seed(commit):
    """The cloud-init drive as Proxmox writes it, and on it the build VM's own user-data."""
    target = HERE / "seed"
    target.mkdir()
    run(sys.executable, "-B", REPO / "ansible/roles/relay_agent_vm/tests/render-seed.py", "--url", URL, "--commit", commit,
        "--into", target / "user-data", *(part for line in the_way_to_it() for part in ("--env", line)))
    (target / "meta-data").write_text(f"instance-id: {commit}\n", encoding="ascii")
    (target / "network-config").write_text("version: 1\nconfig:\n    - type: physical\n      name: eth0\n"
                                           f"      mac_address: '{MAC}'\n      subnets:\n      - type: dhcp4\n", encoding="ascii")
    drive = HERE / "seed.iso"
    run("genisoimage", "-quiet", "-iso-level", "3", "-R", "-V", "cidata", "-o", drive, target)
    return drive


def shown(title, text, most=400):
    """A text in the job's log. Of a long one the middle is left out, and that is said."""
    lines = text.splitlines()
    if len(lines) > most:
        lines[most // 2:-(most // 2)] = [f"[... {len(lines) - most} lines are left out ...]"]
    print(f"---- {title} ----", *lines, sep="\n", flush=True)


def file_text(path):
    return Path(path).read_text(encoding="utf-8", errors="replace") if Path(path).exists() else "(it is not there)"


def tell_why(machine, sealing=False):
    """All that this start can say of a failure, while the machine is still up: a start costs ten minutes, and the machine is gone in a
    moment. Nothing in it is secret."""
    agent, code = machine.agent, machine.process and machine.process.poll()
    shown(f"QEMU, which {'still runs' if machine.runs() else f'ended with {code}'}", file_text(HERE / f"{machine.name}.qemu.log"))
    shown("the container's memory: oom_kill has to be 0", file_text("/sys/fs/cgroup/memory.events"))
    try:
        agent.ask("guest-ping")
        for log in ("apt-snapshot", "pins", "relay", "role", "image-check", "tools-parity"):
            try:
                text = agent.read(f"{LOGS}{log}.log")[0]
            except GuestError:
                continue
            for line in text.splitlines():
                if re.match(r'^\W*FAIL\b', line):
                    print(f"{log}: {line.strip()}")
            # Of the role only its last task: that is the one that failed, or the one it hangs in.
            shown(f"{log}.log" if log != "role" else "the last task in role.log", re.split(r"(?m)^(?=TASK \[)", text)[-1])
        for argv in ((*SYSTEMCTL, "list-jobs"), (*SYSTEMCTL, "list-units", "--failed"), ("/usr/bin/df", "-h"), ("/usr/bin/free", "-m"),
                     ("/usr/bin/ps", "--ppid", "2", "-p", "2", "--deselect", "-o", "pid,etimes,args"),
                     ("/usr/bin/journalctl", "-b", "--no-pager", "-n", "100", "-u", "relay-agent-vm-build"),
                     ("/usr/bin/journalctl", "-b", "--no-pager", "-n", "200", "-p", "warning"),
                     # After the seal the logs above are gone, and the check that failed is asked again.
                     *([("/usr/local/sbin/relay-agent-vm-image-check", "--sealed")] if sealing else [])):
            try:
                shown(" ".join(argv), agent.output(*argv)[1])
            except GuestError as error:
                shown(" ".join(argv), f"(the guest agent: {error})")
    except (NoAnswer, GuestError):
        print("(the guest agent does not answer, so there is only the console)")
    shown("the console", file_text(HERE / f"{machine.name}.console.log"), most=2500)


def told(job, problem):
    if isinstance(problem, job.Failure):
        return f"{problem.code} {json.dumps(problem.detail, sort_keys=True)}"
    return "".join(traceback.format_exception(problem)).rstrip()


def build(job, settings, commit, snapshot, disks, drive, root):
    """The build, as the Job attends it: it takes no image whose packages are of another state of Ubuntu's archives than SNAPSHOT.
    -> (whether it is sealed and off, the build machine's own id)."""
    facts = {"step": None, "machine-id": None, "console": None}
    agent, console = Agent(HERE / "build.qga"), HERE / "build.console.log"

    def seen(path, content):
        try:
            step = json.loads(content)["step"]
        except (ValueError, KeyError, TypeError):
            return
        if step != facts["step"]:
            facts["step"] = step
            if step == job.SEALED:
                facts["console"] = len(file_text(console))  # what comes after this is the machine's end
            say(f"the build is at: {step}")
        if facts["machine-id"] is None:
            facts["machine-id"] = agent.read("/etc/machine-id")[0].strip()

    machine = Machine(job, "build", command("build", root, {"disks": disks, "seed": drive}), agent, seen)
    section = {**settings["build"], "deadline_seconds": BUILD_SECONDS, "poll_seconds": 5}
    vm_config = machine.request("GET", "config")
    try:
        result = job.attend_build({}, section, machine, 1, vm_config, Watch(5), commit, snapshot, "", "", False, lambda: None)
        word, rest = job.build_state(machine.request("GET", "config"))
        # QEMU ends with 0 when the guest switched itself off, and with `-no-reboot` also when it started again or its kernel panicked. So the
        # kernel's own line is asked for too, `reboot: Power down`. The kernel writes it at its highest level, which no log level holds back,
        # and Ubuntu's cloud images have the serial port as a console. The build changes neither. Without that console this is red.
        code = machine.process.poll()
        ends = [] if facts["console"] is None else re.findall(r"(?m)\] reboot: (.+?)\s*$", file_text(console)[facts["console"]:])
        if code != 0 or ends != ["Power down"] or word != job.SEALED or rest != f"{result['manifest_sha256']}:{result['relay_commit']}":
            say(f"FAIL: the machine is not sealed and off by itself: QEMU {'still runs' if code is None else f'ended with {code}'}, and the "
                f"kernel's last word on the console is: {', '.join(ends) or 'none'}")
            tell_why(machine)
            return False, facts["machine-id"]
        say(f"PASS: sealed and off; {result['image_check_summary']}; {result['tools_parity_summary']}")
        return True, facts["machine-id"]
    except Exception as problem:  # also a fault of this check itself
        say(f"FAIL: {told(job, problem)}")
        tell_why(machine, sealing=facts["step"] in ("seal", "sealed-check"))
        return False, facts["machine-id"]
    finally:
        machine.kill()


def clone(job, root, built_as):
    """The sealed disk as a clone starts: a boot without cloud-init and with another network card, which nothing but this has shown."""
    workspace = HERE / "workspace.qcow2"
    run("qemu-img", "create", "-q", "-f", "qcow2", workspace, "2G")
    agent, failed = Agent(HERE / "clone.qga"), []
    machine = Machine(job, "clone", command("clone", root, {"disks": [(1, workspace, "qcow2")], "mac": CLONE_MAC}), agent)

    def holds(what, right, found):
        say(f"{'PASS' if right else 'FAIL'}: {what}: {found or 'nothing'}")
        if not right:
            failed.append(what)

    machine.start()
    try:
        job.wait_agent(machine, 1, job.Clock(CLONE_SECONDS, 2))
        say("the guest agent answers")
        _, state = agent.output(*SYSTEMCTL, "is-system-running", "--wait", seconds=CLONE_SECONDS)
        _, units = agent.output(*SYSTEMCTL, "list-units", "--failed", "--plain", "--no-legend", "--full")
        holds("no unit failed", not units and state == "running", units or state)
        # The guest agent answers long before the boot has ended. Where the time went, longest first: to read, and no limit.
        for what in ("blame", "critical-chain"):
            shown(f"systemd-analyze {what}", "\n".join(agent.output("/usr/bin/systemd-analyze", "--no-pager", what)[1].splitlines()[:25]))
        _, docker = agent.output(*SYSTEMCTL, "is-active", "docker.service")
        holds("docker.service is active", docker == "active", docker)
        for _ in range(30):  # the boot does not wait for it: the network file says `optional`
            _, address = agent.output("/usr/sbin/ip", "-4", "-o", "address", "show", "scope", "global", "dynamic")
            if leased := bool(re.search(r" en\S+ +inet 10\.0\.2\.", address)):
                break
            time.sleep(2)
        holds("an address from DHCP", leased, address)
        _, swap = agent.output("/usr/sbin/swapon", "--show=NAME,SIZE", "--noheadings", "--bytes")
        _, memory = agent.output("/usr/bin/awk", "/^MemTotal:/ {print $2 * 1024}", "/proc/meminfo")
        size = re.fullmatch(r"/dev/zram0 +([0-9]+)", swap)
        half = float(memory or 0) / 2
        holds("swap is zram, half of the memory", bool(size) and 0.9 < int(size[1]) / half < 1.1, f"{swap}, half is {half:.0f}")
        accounts = agent.read("/etc/passwd")[0]
        holds("no user ubuntu", not re.search(r"(?m)^ubuntu:", accounts), "ubuntu" if "ubuntu:" in accounts else "not there")
        _, keys = agent.output("/usr/bin/find", "/etc", "-path", "/etc/ssh/ssh_host_*")  # /etc/ssh itself may be gone
        holds("no SSH host key", not keys, keys)
        own = agent.read("/etc/machine-id")[0].strip()
        new = bool(re.fullmatch(r"[0-9a-f]{32}", own)) and own != built_as
        holds("a machine id of its own", new, "a new one" if new else "the build machine's" if own == built_as else own[:40])
        off = json.loads(agent.read(CHECK_SETTINGS)[0])["units_off"]
        said = agent.output(*SYSTEMCTL, "show", "--property=LoadState,ActiveState", *off)[1].split()
        quiet = bool(off) and sorted(said) == ["ActiveState=inactive"] * len(off) + ["LoadState=masked"] * len(off)
        holds("Ubuntu's own upgrades are off", quiet, f"{len(off)} units, masked and inactive" if quiet else " ".join(said))
        # The build machine loaded them by a command. Here only the boot can have done it.
        names = [one.split()[0] for one in PROFILES]
        loaded = [line for line in agent.read(LOADED_PROFILES)[0].splitlines() if line.split(" (")[0] in names]
        holds("the role's AppArmor profiles are loaded", sorted(loaded) == sorted(PROFILES), ", ".join(loaded))
        # What a clone still does by itself, and when: to read, and no limit.
        shown("systemctl list-timers", agent.output(*SYSTEMCTL, "list-timers")[1])
        if failed:
            for unit in [line.split()[0] for line in units.splitlines() if line.split()][:10]:
                shown(unit, agent.output("/usr/bin/journalctl", "-b", "--no-pager", "-n", "40", "-u", unit)[1])
            tell_why(machine)
    except Exception as problem:  # also a fault of this check itself
        say(f"FAIL: the clone: {told(job, problem)}")
        failed.append("the machine")
        tell_why(machine)
    finally:
        machine.kill()
    return not failed


def main():
    try:
        os.close(os.open("/dev/kvm", os.O_RDWR))
    except OSError as error:
        raise SystemExit(f"/dev/kvm cannot be used here ({error.strerror}): this check needs a runner that has it") from None
    HERE.mkdir(exist_ok=True)
    ends_when_nobody_watches()
    commit = os.environ["COMMIT"]
    repository(commit)

    import yaml  # of the container's own packages
    jobs = REPO / "kubernetes/apps/relay-agent-jobs"
    sys.path[:0] = [str(jobs), str(REPO / "scripts")]
    spec = importlib.util.spec_from_file_location("relay_agent_vm_job", jobs / "relay_agent_vm_job.py")
    job = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(job)
    job.emit = lambda event, **fields: say(f"the Job: {event} {json.dumps(fields, sort_keys=True) if fields else ''}".rstrip())
    settings = next(json.loads(one["data"]["jobs.json"]) for one in yaml.safe_load_all((jobs / "probe-config.yaml").read_text(encoding="utf-8"))
                    if one and "jobs.json" in (one.get("data") or {}))
    site = yaml.safe_load((REPO / "kubernetes/infra/relay-agent-identity/site.yaml").read_text(encoding="utf-8"))
    pin = yaml.safe_load((REPO / "ansible/relay-agent-vm-image-inputs.yml").read_text(encoding="utf-8"))["relay_agent_vm_relay_release"]

    # As the template workspace gives it to the build VM: as the serial of the disk with the release, and without one while it is `none`.
    snapshot = site["image"].get("apt_snapshot", job.NO_SNAPSHOT)
    say(f"commit {commit}, relay {pin['version']}, Ubuntu's archives as of {snapshot}")
    image = fetched_image(site)
    say("the pinned cloud image is here")
    root, release = HERE / "root.qcow2", HERE / "release.raw"
    run("qemu-img", "create", "-q", "-f", "qcow2", "-b", image, "-F", "qcow2", root, "40G")
    release.write_bytes((IN / "rootfs.tar").read_bytes())
    os.truncate(release, 1024 ** 3)  # as the template workspace makes it: whole GiB, zeros after the tar
    server = served()
    try:
        disk = (3, release, "raw", None if snapshot == job.NO_SNAPSHOT else snapshot)
        good, built_as = build(job, settings, commit, snapshot, [disk], seed(commit), root)
        if good:
            say("the sealed disk is started once more, as a clone")
            good = clone(job, root, built_as)
    finally:
        server.terminate()
    say("all of it passed" if good else "it did not pass")
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
