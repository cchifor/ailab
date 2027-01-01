#!/usr/bin/env python3
"""Check a Relay agent VM image against the guest contract. Installed as /usr/local/sbin/relay-agent-vm-image-check.

  relay-agent-vm-image-check [--root DIR] [--config FILE] [--sealed]

Reads files only; runs no command, opens no connection, changes nothing. One line per check (`ok` or `FAIL`,
the check's name, and for a failure what was found), then

  relay-agent-vm-image-check: N checks, M failed

Exit 0 when every check is ok, 1 when any fails, 2 when the settings cannot be read.

What it checks (relay repository, docs/plans/2026-12-25-vm-provider/plan.md, section A4, and
deploy/vm-guest/README.md):

  excluded   none of the excluded packages is installed or left half-removed (read from dpkg's status file),
             none of the excluded units, commands or users exists, and no user key or credential file is in
             /root or in a home directory, nor an SSH host key in /etc/ssh. A found path is named; its content
             is never read, except an .npmrc, which is searched for an auth setting and never printed. The
             lists hold the SSH server, ttyd, Caddy, cloudflared, cloud-init and its default user, and every
             OpenBao client and the `cred` helper (plan A4, D13). And no package at all is on hold, one of the base
             image included: every upgrade in an agent VM would pass over it.
  absent     each path that must not exist: what cloud-init generated, its default user's home, a swap file,
             an OpenBao client's configuration directory.
  contract   the relay user and group with their fixed numbers; Docker's data-root below the cache path, its
             address pool, no TCP listener and docker.service enabled; qemu-guest-agent, not masked, and the udev
             rule that starts it; the kernel-panic setting; the bwrap AppArmor profile, and the one of Playwright's
             Chromium with each directory it is for; no leftover build guard; and each unit of Ubuntu's own upgrades
             off: the first file of its name that systemd finds is a link to /dev/null.
  release    the relay release, against its own list, which the image role left in the image: each directory, file
             and link with its owner and mode, a file's sha256, a link's target; nothing else in the release's
             directories below /opt but the hub's CA; each unit enabled where the release enables it and nowhere
             else; no file that goes before one of the release (a unit, a preset or a tmpfiles rule of the same name
             in /etc, /run or /usr/local/lib) and no drop-in for its units but the role's own; and the hub's CA,
             certificates and no key.
  programs   what the guest units run: each operating-system program they start, executable at the one path they
             use, from an installed package that is new enough; and each harness program, and each search program of
             Pi, in a directory the guest launcher looks in, the search programs from a package that is new enough.
  cache      the cache path is a directory and no fstab line mounts there. Then one of two forms and never
             half of one. With `cache_disk` (the template has a cache disk): the mount unit, by label,
             enabled, and a docker.service that waits for that mount. Without it (the first version): no
             mount unit, no link to one and no docker.service drop-in that waits for the cache path, so
             Docker starts on the root disk and nothing at boot waits for a disk that is not there.
  first boot each path a guest unit's sandbox names is there before the unit's first command (systemd sets the
             sandbox up before it, and the unit fails without the path): below /run, a tmpfiles rule or the
             unit's own RuntimeDirectory makes it; anywhere else it is in the image. A path the unit marks
             optional (`-`) may be absent. And the release's preset, which keeps the first boot from enabling units
             nobody chose, is the first one, with its one rule.
  probe      the guest side of the parity probe: the runner, the tmpfiles rule whose request and result
             directories are root's alone, the path unit on request.json (enabled) and the service it
             starts (not enabled; the probe step as the relay user, the two file steps before and after
             it as root with two capabilities), and no socket unit and no Listen setting: a path watch,
             never a listener.
  delta      plan D13: zram
             swap at half of memory and no disk swap (no fstab swap line, no swap unit); the zram and
             virtio_balloon modules not blacklisted and, in a real build, present for every installed kernel;
             cloud-init kept off if it ever comes back; the role's own network file, DHCP only, and no other.
  --sealed   /etc/machine-id is absent or holds the single line `uninitialized` (the build job's last step).

The lists come from the settings file the image role writes (image-check.json, next to the tool manifest), so
the role's variables are the one copy. --root checks an image mounted somewhere else than /.
Python 3 standard library only.
"""
import argparse
import hashlib
import json
import os
import sys

DEFAULT_CONFIG = "/usr/local/lib/relay-agent-vm/image-check.json"
UNIT_DIRS = ("etc/systemd/system", "usr/lib/systemd/system", "lib/systemd/system", "usr/local/lib/systemd/system")
MULTI_USER_WANTS = "/etc/systemd/system/multi-user.target.wants/"
COMMAND_DIRS = ("usr/local/sbin", "usr/local/bin", "usr/sbin", "usr/bin", "sbin", "bin")
# dpkg states that leave something of a package on the disk. `not-installed` (purged) is the only clean one.
DPKG_PRESENT = ("installed", "unpacked", "half-installed", "half-configured", "triggers-awaited", "triggers-pending",
                "config-files")
NPMRC_AUTH = ("_auth", "_password", ":username", ":email")
LIST_KEYS = ("excluded_packages", "excluded_units", "units_off", "excluded_commands", "excluded_users", "excluded_home_paths",
             "excluded_system_paths", "absent_paths", "required_packages", "docker_address_pools",
             "release_not_installed", "release_drop_ins", "kernel_modules", "probe_units", "guest_programs",
             "harness_programs", "search_programs", "harness_program_dirs", "browser_dirs")
TEXT_KEYS = ("user", "group", "release_record", "hub_ca_file", "cache_mount", "cache_mount_unit", "cache_label",
             "zram_size", "netplan_file", "probe_dir", "probe_root_prefix")
BOOL_KEYS = ("kernel_checks", "cache_disk")
PROBE_RUNNER = "/usr/local/sbin/relay-agent-vm-probe-run"
PROBE_TMPFILES = "/etc/tmpfiles.d/relay-agent-vm-probe.conf"
BROWSER_PROFILE = "/etc/apparmor.d/relay-agent-chromium"
# Every line of it but the comments, as templates/apparmor-relay-agent-chromium.j2 of the role has them.
BROWSER_PROFILE_LINES = ("abi <abi/4.0>,", "include <tunables/global>", "@{relay_browsers} = %s",
                         "profile relay-agent-chromium @{relay_browsers}/chromium{,_headless_shell}-[0-9]*/chrome*-linux*/"
                         "{chrome,chrome-headless-shell,headless_shell} flags=(unconfined) {",
                         "userns,", "include if exists <local/relay-agent-chromium>", "}")
MODPROBE_DIRS = ("etc/modprobe.d", "usr/lib/modprobe.d", "lib/modprobe.d", "run/modprobe.d")
MODULE_DIRS = ("usr/lib/modules", "lib/modules")
# In the order systemd reads them: a file hides the one of the same name in a later directory.
TMPFILES_DIRS = ("etc/tmpfiles.d", "run/tmpfiles.d", "usr/local/lib/tmpfiles.d", "usr/lib/tmpfiles.d")
PRESET_DIRS = ("etc/systemd/system-preset", "run/systemd/system-preset", "usr/local/lib/systemd/system-preset",
               "usr/lib/systemd/system-preset")
# The same for units, without the last one, where a relay release has its own.
UNIT_OVERRIDES = ("etc/systemd/system.control", "run/systemd/system.control", "run/systemd/transient", "etc/systemd/system",
                  "etc/systemd/system.attached", "run/systemd/system", "run/systemd/system.attached",
                  "usr/local/lib/systemd/system")
# No link enables the guest agent. This rule of its package starts it when the virtio channel appears.
AGENT_UNIT, AGENT_RULE = "qemu-guest-agent.service", "60-qemu-guest-agent.rules"
UDEV_DIRS = ("etc/udev/rules.d", "run/udev/rules.d", "usr/local/lib/udev/rules.d", "usr/lib/udev/rules.d", "lib/udev/rules.d")
RELEASE_UNITS = "/usr/lib/systemd/system/"
RELEASE_ENTRY = {"directory": ("path", "mode"), "file": ("path", "mode", "sha256"), "link": ("path", "target")}
# The settings of a service whose paths systemd resolves before it runs any of the service's commands.
SANDBOX_PATHS = ("ReadWritePaths", "ReadOnlyPaths", "InaccessiblePaths", "ExecPaths", "NoExecPaths", "BindPaths",
                 "BindReadOnlyPaths")
# Keys of a netplan file that would bake one machine's address or identity into every clone.
NETPLAN_FIXED = ("addresses:", "macaddress:", "gateway4:", "gateway6:", "routes:", "nameservers:")


class ConfigError(Exception):
    pass


def load_config(path):
    try:
        with open(path, encoding="utf-8") as f:
            c = json.load(f)
    except (OSError, ValueError) as e:
        raise ConfigError("cannot read %s: %s" % (path, e))
    if not isinstance(c, dict):
        raise ConfigError("%s: not an object" % path)
    for k in LIST_KEYS:
        if not isinstance(c.get(k), list):
            raise ConfigError("%s: %s must be a list" % (path, k))
    for k in TEXT_KEYS:
        if not (isinstance(c.get(k), str) and c[k]):
            raise ConfigError("%s: %s must be a non-empty string" % (path, k))
    for k in ("uid", "gid"):
        try:
            c[k] = int(c[k])
        except (KeyError, TypeError, ValueError):
            raise ConfigError("%s: %s must be a number" % (path, k))
    for k in BOOL_KEYS:
        # Ansible may write a boolean as a string.
        if isinstance(c.get(k), str) and c[k].lower() in ("true", "false"):
            c[k] = c[k].lower() == "true"
        if not isinstance(c.get(k), bool):
            raise ConfigError("%s: %s must be true or false" % (path, k))
    return c


def load_release(root, c):
    """The relay release's own list of what it holds, as the image role left it (`entries`, without the files the
    role does not install)."""
    path = under(root, c["release_record"])
    try:
        with open(path, encoding="utf-8") as f:
            entries = json.load(f)["entries"]
        found = [e for e in entries if e["path"] not in c["release_not_installed"]]
        if not all(isinstance(e[k], str) for e in found for k in RELEASE_ENTRY[e["type"]]):
            raise ValueError("an entry")
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ConfigError("%s is no list of a relay release (%s)" % (c["release_record"], type(e).__name__))
    if not found:
        raise ConfigError("%s names nothing" % c["release_record"])
    return found


def under(root, path):
    """`path` (absolute in the image) below the image's root."""
    return os.path.join(root, path.lstrip("/"))


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def dpkg_packages(root):
    """{package: (state, version)} from dpkg's status file, or None when there is none (not a Debian image)."""
    text = read_text(under(root, "/var/lib/dpkg/status"))
    if text is None:
        return None
    packages = {}
    for stanza in text.split("\n\n"):
        name = state = None
        version = ""
        for line in stanza.splitlines():
            if line.startswith("Package:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("Status:"):
                words = line.split(":", 1)[1].split()
                state = words[-1] if words else ""
            elif line.startswith("Version:"):
                version = line.split(":", 1)[1].strip()
        if name and state is not None and packages.get(name, ("", ""))[0] not in DPKG_PRESENT:
            packages[name] = (state, version)
    return packages


def held_packages(root):
    """The packages on hold (`apt-mark hold`, dpkg's selections), whatever else dpkg says of them. The first word of `Status` is what was
    asked for, and the last one, which dpkg_packages takes, is what is there: a held package is `hold ok installed`."""
    held = set()
    for stanza in (read_text(under(root, "/var/lib/dpkg/status")) or "").split("\n\n"):
        fields = dict(line.split(":", 1) for line in stanza.splitlines() if line.startswith(("Package:", "Status:")))
        if fields.get("Status", "").split()[:1] == ["hold"]:
            held.add(fields.get("Package", "?").strip())
    return sorted(held)


def numbers(version):
    """The leading dotted number of a package version: `1:3.2a-4` is (3, 2), without the epoch and the revision."""
    found = []
    for part in version.split(":", 1)[-1].split("."):
        digits = ""
        for ch in part:
            if ch not in "0123456789":
                break
            digits += ch
        if digits:
            found.append(int(digits))
        if digits != part or not digits:
            break
    return tuple(found)


def homes(root):
    found = [under(root, "/root")]
    base = under(root, "/home")
    try:
        found += [os.path.join(base, n) for n in sorted(os.listdir(base))]
    except OSError:
        pass
    return [h for h in found if os.path.isdir(h)]


def matches(directory, pattern):
    """Paths in `directory` that `pattern` names: a relative path, whose last part may end in `*` (a prefix)."""
    head, _, name = pattern.rpartition("/")
    where = os.path.join(directory, head) if head else directory
    if not name.endswith("*"):
        full = os.path.join(where, name)
        return [full] if os.path.lexists(full) else []
    try:
        return [os.path.join(where, n) for n in sorted(os.listdir(where)) if n.startswith(name[:-1])]
    except OSError:
        return []


def names_in(root, directory):
    """What is in a directory of the image, sorted; nothing when there is no such directory."""
    try:
        return sorted(os.listdir(under(root, directory)))
    except OSError:
        return []


def shown(root, path):
    return "/" + os.path.relpath(path, root).replace(os.sep, "/")


def masked(path):
    return os.path.islink(path) and os.readlink(path) == "/dev/null"


def mode_of(path):
    """The permission bits of a file."""
    return os.stat(path).st_mode & 0o7777


def link_target(path):
    """Where a symbolic link leads, or None when `path` is no link."""
    return os.readlink(path) if os.path.islink(path) else None


def program_at(root, path):
    """True when `path` of the image is an executable file, also through links. An absolute link is followed
    below the image's root, never in the file system the check runs on."""
    for _ in range(20):
        full = under(root, path)
        target = link_target(full)
        if target is None:
            return os.path.isfile(full) and mode_of(full) & 0o111 == 0o111
        # An absolute target replaces the path; a relative one starts in the link's directory.
        path = os.path.normpath(os.path.join(os.path.dirname(path), target)).replace(os.sep, "/")
    return False


def check_excluded(root, c):
    out = []
    packages = dpkg_packages(root)
    if packages is None:
        out.append((False, "packages", "no /var/lib/dpkg/status: cannot tell what is installed"))
    else:
        for p in c["excluded_packages"]:
            state = packages.get(p, ("not-installed", ""))[0]
            out.append((state not in DPKG_PRESENT, "no package %s" % p, "dpkg state %s" % state))
        for p in c["required_packages"]:
            state = packages.get(p, ("not-installed", ""))[0]
            out.append((state == "installed", "package %s" % p, "dpkg state %s" % state))
        # Each with its name in the check's own, because the name is all that a failed build reports.
        out += [(False, "package %s not on hold" % p, "every upgrade passes over it") for p in held_packages(root)] \
            or [(True, "no package on hold", "")]
    for u in c["excluded_units"]:
        hits = [d for d in UNIT_DIRS if os.path.lexists(under(root, d + "/" + u)) and not masked(under(root, d + "/" + u))]
        out.append((not hits, "no unit %s" % u, "in /" + ", /".join(hits)))
    for cmd in c["excluded_commands"]:
        hits = [d for d in COMMAND_DIRS if os.path.lexists(under(root, d + "/" + cmd))]
        out.append((not hits, "no command %s" % cmd, "in /" + ", /".join(hits)))
    for name in c["excluded_users"]:
        out.append((passwd_entry(root, "/etc/passwd", name) is None, "no user %s" % name, "in /etc/passwd"))
    found = []
    for h in homes(root):
        for pattern in c["excluded_home_paths"]:
            found += matches(h, pattern)
        text = read_text(os.path.join(h, ".npmrc"))
        if text is not None and any(a in text for a in NPMRC_AUTH):
            found.append(os.path.join(h, ".npmrc") + " (holds an auth setting)")
    for pattern in c["excluded_system_paths"]:
        found += matches(root, pattern.lstrip("/"))
    out.append((not found, "no user key or credential file", ", ".join(shown(root, f) for f in found)))
    for path in c["absent_paths"]:
        out.append((not os.path.lexists(under(root, path)), "no %s" % path, "it exists"))
    return out


def passwd_entry(root, file, name):
    for line in (read_text(under(root, file)) or "").splitlines():
        parts = line.split(":")
        if parts and parts[0] == name:
            return parts
    return None


def check_contract(root, c):
    out = []
    user = passwd_entry(root, "/etc/passwd", c["user"])
    out.append((bool(user) and len(user) > 3 and user[2] == str(c["uid"]) and user[3] == str(c["gid"]),
                "user %s with uid %d and gid %d" % (c["user"], c["uid"], c["gid"]),
                "no such user" if not user else "uid %s gid %s" % (user[2], user[3]) if len(user) > 3 else "bad line"))
    group = passwd_entry(root, "/etc/group", c["group"])
    out.append((bool(group) and len(group) > 2 and group[2] == str(c["gid"]), "group %s with gid %d" % (c["group"], c["gid"]),
                "no such group" if not group else "gid %s" % (group[2] if len(group) > 2 else "?")))

    daemon_text = read_text(under(root, "/etc/docker/daemon.json"))
    try:
        daemon = json.loads(daemon_text) if daemon_text is not None else None
    except ValueError:
        daemon = None
    if not isinstance(daemon, dict):
        out.append((False, "docker daemon.json", "missing or not a JSON object"))
    else:
        want_root = c["cache_mount"].rstrip("/") + "/docker"
        out.append((daemon.get("data-root") == want_root, "docker data-root below the cache path",
                    "data-root is %r, not %s" % (daemon.get("data-root"), want_root)))
        pools = [(str(p.get("base")), int(p.get("size", -1))) for p in daemon.get("default-address-pools") or []
                 if isinstance(p, dict)]
        want_pools = [(str(p.get("base")), int(p.get("size", -1))) for p in c["docker_address_pools"]]
        out.append((bool(want_pools) and pools == want_pools, "docker address pool pinned",
                    "default-address-pools is %s" % (pools or "not set")))
        hosts = daemon.get("hosts") or []
        out.append((not any(str(h).startswith("tcp:") for h in hosts) and "tcp://" not in (daemon_text or ""),
                    "dockerd listens on no TCP address", "daemon.json names a tcp:// address"))
    unit = enabled_file(root, "docker.service")
    out.append((unit is not None and os.path.isfile(under(root, unit)), "docker.service enabled",
                "no link to its unit file at %sdocker.service" % MULTI_USER_WANTS))

    qga = [d for d in UNIT_DIRS if os.path.isfile(under(root, d + "/" + AGENT_UNIT))]
    hidden = [d for d in dict.fromkeys(UNIT_OVERRIDES + UNIT_DIRS) if masked(under(root, d + "/" + AGENT_UNIT))]
    out.append((bool(qga) and not hidden, "qemu-guest-agent unit",
                "masked in /" + ", /".join(hidden) if hidden else "no " + AGENT_UNIT))
    # The first file of that name counts, also when it is empty or a link to /dev/null.
    rule = next((d + "/" + AGENT_RULE for d in UDEV_DIRS if os.path.lexists(under(root, d + "/" + AGENT_RULE))), None)
    starts = [line for line in (read_text(under(root, rule)) or "" if rule else "").splitlines()
              if not line.lstrip().startswith("#") and "SYSTEMD_WANTS" in line and AGENT_UNIT in line]
    out.append((bool(starts), "a udev rule starts qemu-guest-agent",
                "no " + AGENT_RULE if rule is None else "/%s does not name %s" % (rule, AGENT_UNIT)))

    panic = None
    for line in (read_text(under(root, "/etc/sysctl.d/99-kernel-panic.conf")) or "").splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "kernel.panic" and value.strip().isdigit():
            panic = int(value.strip())
    out.append((panic is not None and panic > 0, "kernel.panic reboots a panicked guest",
                "kernel.panic is %s in /etc/sysctl.d/99-kernel-panic.conf" % ("not set" if panic is None else panic)))
    out.append((os.path.isfile(under(root, "/etc/apparmor.d/bwrap-userns")), "bwrap-userns AppArmor profile",
                "no /etc/apparmor.d/bwrap-userns"))
    problem = browser_profile_problem(root, c)
    out.append((not problem, "relay-agent-chromium AppArmor profile", problem))
    out.append((not os.path.lexists(under(root, "/usr/sbin/policy-rc.d")), "no leftover build guard",
                "/usr/sbin/policy-rc.d is still there: no package's service would start"))
    for u in c["units_off"]:
        files = ["/%s/%s" % (d, u) for d in UNIT_OVERRIDES + UNIT_DIRS if os.path.lexists(under(root, d + "/" + u))]
        out.append((bool(files) and link_target(under(root, files[0])) == "/dev/null", "unit %s is off" % u,
                    "%s is no link to /dev/null" % files[0] if files else "nothing masks it"))
    return out


def browser_profile_problem(root, c):
    """Why Playwright's Chromium could not build its sandbox from one of the directories it is put in, or which line the profile
    has that the role does not write, or ''. That the profile parses is the image role's check, and that it works is its other
    one, on the build machine's kernel. What the file below local/ says, if somebody puts one there, is not read."""
    text = read_text(under(root, BROWSER_PROFILE))
    if text is None:
        return "no " + BROWSER_PROFILE
    # `#include` is an include for AppArmor and no comment.
    lines = [" ".join(line.split()) for line in text.splitlines()]
    lines = [line for line in lines if line and (line.startswith("#include") or not line.startswith("#"))]
    if "userns," not in lines:
        return "%s does not allow a user namespace" % BROWSER_PROFILE
    left_out = [d for d in c["browser_dirs"] if not any(d in line.split() for line in lines)]
    if left_out:
        return "%s does not name %s" % (BROWSER_PROFILE, ", ".join(left_out))
    expected = [line.replace("%s", " ".join(c["browser_dirs"])) for line in BROWSER_PROFILE_LINES]
    if lines != expected:
        other = [line for line in lines if line not in expected]
        return "%s is not what the role writes: %s" % (BROWSER_PROFILE, "; ".join(other) or "a line is missing, or not in its place")
    return ""


def owner_of(root):
    """Who owns a file of the release: root. In an image that is mounted or unpacked somewhere, whoever owns that."""
    if os.path.realpath(root) == "/":
        return (0, 0)
    there = os.stat(root)
    return (there.st_uid, there.st_gid)


def entry_problem(root, entry, owner):
    """Why the image does not have an entry of the release as the release has it, or ''."""
    kind, full = entry["type"], under(root, entry["path"])
    if not os.path.lexists(full):
        return "missing"
    there, target = os.lstat(full), link_target(full)
    if kind == "link":
        if target != entry["target"]:
            return "it is no link" if target is None else "it leads to %s" % target
        if entry["path"].startswith("/opt/") and not program_at(root, entry["path"]):
            return "%s is not executable" % target
    elif target is not None or not (os.path.isdir if kind == "directory" else os.path.isfile)(full):
        return "it is no %s" % kind
    elif "%04o" % mode_of(full) != entry["mode"]:
        return "it has mode %04o, not %s" % (mode_of(full), entry["mode"])
    elif kind == "file":
        with open(full, "rb") as f:
            if hashlib.sha256(f.read()).hexdigest() != entry["sha256"]:
                return "its content is not the release's"
    return "" if (there.st_uid, there.st_gid) == owner else "it belongs to %d:%d" % (there.st_uid, there.st_gid)


def drop_in_dirs(unit):
    """The names of the directories whose *.conf files change a unit: its own, those of its name's prefixes
    (`relay-.service.d`), and that of its type."""
    name, _, kind = unit.rpartition(".")
    words = name.split("-")
    return ["%s.%s.d" % (name, kind)] + ["%s-.%s.d" % ("-".join(words[:n]), kind) for n in range(1, len(words))] + [kind + ".d"]


def check_release(root, c):
    """The relay release, against its own list (`load_release`), and what stands beside or before its files."""
    out = []
    entries = {e["path"]: e for e in c["release"]}
    owner = owner_of(root)
    for path, entry in entries.items():
        wrong = entry_problem(root, entry, owner)
        out.append((not wrong, "release %s %s" % (entry["type"], path), wrong))
    ca = c["hub_ca_file"]
    others = [path + "/" + n for path, entry in entries.items() if entry["type"] == "directory" and path.startswith("/opt/")
              for n in names_in(root, path) if path + "/" + n not in entries and path + "/" + n != ca]
    out.append((not others, "nothing beside the release in its directories below /opt", ", ".join(sorted(others))))

    units = sorted(p[len(RELEASE_UNITS):] for p, e in entries.items() if e["type"] == "file" and p.startswith(RELEASE_UNITS))
    for unit in units:
        want = sorted(p.split("/")[-2] for p, e in entries.items() if e["type"] == "link" and e["target"] == RELEASE_UNITS + unit)
        have = linked_from(root, unit)
        out.append((have == want, "%s enabled in: %s" % (unit, ", ".join(want) or "nothing, another unit starts it"),
                    "linked from %s" % (", ".join(have) or "nowhere")))
    before = [d + "/" + u for u in units for d in UNIT_OVERRIDES]
    for directories in (PRESET_DIRS, TMPFILES_DIRS):
        before += [d + "/" + p.rsplit("/", 1)[1] for p in entries if p.startswith("/%s/" % directories[-1])
                   for d in directories[:-1]]
    hits = ["/" + p for p in before if os.path.lexists(under(root, p))]
    out.append((not hits, "no file goes before one of the release", ", ".join(hits)))
    found = sorted({"/%s/%s/%s" % (d, sub, n) for u in units for sub in drop_in_dirs(u)
                    for d in UNIT_OVERRIDES + (RELEASE_UNITS.strip("/"),) for n in names_in(root, d + "/" + sub)
                    if n.endswith(".conf")})
    out.append((found == sorted(c["release_drop_ins"]), "the release's units have the image's drop-ins and no other",
                "they have %s" % (", ".join(found) or "none")))

    text = read_text(under(root, ca)) or ""
    good = "-----BEGIN CERTIFICATE-----" in text and "PRIVATE KEY" not in text
    out.append((good and link_target(under(root, ca)) is None and mode_of(under(root, ca)) == 0o644,
                "the hub's CA %s: certificates, mode 0644" % ca,
                "missing, a link, of another mode, no certificate, or a private key beside it"))
    return out


def files_of(root, directories, suffix):
    """[(name, path below the root)] of the configuration files systemd would read, sorted by name."""
    found = {}
    for d in directories:
        try:
            names = os.listdir(under(root, d))
        except OSError:
            continue
        for n in names:
            if n.endswith(suffix):
                found.setdefault(n, "/%s/%s" % (d, n))
    return sorted(found.items())


def sandbox_paths(text):
    """The paths a service cannot start without, of its sandbox settings."""
    found = settings_of(section_of((text or "").replace("\\\n", " "), "Service"))
    paths = []
    for key in SANDBOX_PATHS:
        for word in " ".join(found.get(key, [])).split():
            word = word.strip("\"'")
            if key.startswith("Bind"):
                word = word.split(":", 1)[0]
            if not word.startswith("-"):
                paths.append(word.lstrip("+").rstrip("/") or "/")
    return paths, ["/run/" + d for d in " ".join(found.get("RuntimeDirectory", [])).split()]


def check_first_boot(root, c):
    out = []
    made = set()
    for _, path in files_of(root, TMPFILES_DIRS, ".conf"):
        for line in (read_text(under(root, path)) or "").splitlines():
            words = line.split()
            if len(words) > 1 and words[0][:1] in ("d", "D", "v", "q", "Q"):
                made.add(words[1].rstrip("/"))
    for dest in [e["path"] for e in c["release"] if e["type"] == "file"]:
        if not (dest.startswith(RELEASE_UNITS) and dest.endswith(".service")):
            continue
        paths, own = sandbox_paths(read_text(under(root, dest)))
        gone = []
        for path in paths:
            if path.startswith(("/run/", "/var/run/")):
                there = path.replace("/var/run/", "/run/", 1) in made | set(own)
            else:
                there = path.startswith(("/dev/", "/proc/", "/sys/")) or os.path.lexists(under(root, path))
            if not there:
                gone.append(path)
        out.append((not gone, "%s: the paths of its sandbox are there before it starts" % os.path.basename(dest),
                    "nothing makes " + ", ".join(gone)))
    presets = files_of(root, PRESET_DIRS, ".preset")
    first = presets[0][1] if presets else "none"
    rules = [line.split() for line in (read_text(under(root, first)) or "").splitlines()
             if line.strip() and line.strip()[0] not in "#;"]
    ours = first in [e["path"] for e in c["release"]]
    out.append((ours and rules == [["disable", "*"]], "first boot enables no unit nobody chose (the release's preset)",
                "%s does not say `disable *` alone" % first if ours else "the first preset file is %s" % first))
    return out


def check_programs(root, c):
    """What the guest units run and the release does not hold: the operating system's programs, the harness's."""
    out = []
    packages = dpkg_packages(root)

    def of_a_package(what, p, why):
        package, minimum = p.get("package", "?"), p.get("minimum", "")
        state, version = (packages or {}).get(package, ("not-installed", ""))
        if packages is None:
            pass  # check_excluded has failed the image for it, once
        elif state != "installed":
            why.append("dpkg state of %s is %s" % (package, state))
        elif numbers(version) < numbers(minimum):
            why.append("%s is version %s" % (package, version or "unknown"))
        out.append((not why, "%s (package %s%s)" % (what, package, " %s or newer" % minimum if minimum else ""), "; ".join(why)))

    for p in c["guest_programs"]:
        path = p.get("path", "?")
        of_a_package("program " + path, p, [] if program_at(root, path) else ["%s is not an executable file" % path])
    for p in c["search_programs"]:
        of_a_package("search program " + p.get("name", "?"), p, [])  # where it is: with the harness programs
    for name in c["harness_programs"]:
        hits = [d for d in c["harness_program_dirs"] if program_at(root, d.rstrip("/") + "/" + name)]
        out.append((bool(hits), "harness program %s on the guest launcher's path" % name,
                    "in none of " + ", ".join(c["harness_program_dirs"])))
    return out


def settings_of(text):
    """{key: value} of the `key = value` lines of a unit, a generator configuration or an env file.
    A key that is given twice keeps every value, so that a second, contradicting line is seen."""
    found = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line[0] in "#;[" or "=" not in line:
            continue
        key, _, value = line.partition("=")
        found.setdefault(key.strip(), []).append(value.strip())
    return found


def section_of(text, name):
    """The lines of one `[name]` section."""
    lines, inside = [], False
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            inside = stripped[1:-1].strip() == name
        elif inside:
            lines.append(line)
    return "\n".join(lines)


def module_file(name):
    """How a module's file is named in modules.dep and modules.builtin, without the compression suffix."""
    return name.replace("-", "_") + ".ko"


def kernel_has(text, name):
    """True when a modules.dep or modules.builtin text names the module's file."""
    for line in (text or "").splitlines():
        first = line.split(":", 1)[0].strip()
        base = first.rsplit("/", 1)[-1].replace("-", "_")
        if base == module_file(name) or base.startswith(module_file(name) + "."):
            return True
    return False


def docker_waits_for(root, mount):
    """True when a drop-in of docker.service names `mount` in a RequiresMountsFor line where systemd reads one: in a
    *.conf file, in its [Unit] section."""
    drop_ins = [read_text(under(root, path)) for _, path in files_of(root, ("etc/systemd/system/docker.service.d",), ".conf")]
    return any(mount in value.split() for text in drop_ins
               for value in settings_of(section_of(text, "Unit")).get("RequiresMountsFor", []))


def enabled_file(root, unit):
    """The unit file that the unit's entry in multi-user.target.wants leads to, or None when that entry is no link to a
    unit file of this name: systemd passes over everything else there."""
    link = MULTI_USER_WANTS + unit
    path = os.path.normpath(os.path.join(os.path.dirname(link), link_target(under(root, link)) or "")).replace(os.sep, "/")
    return path if path in ["/%s/%s" % (d, unit) for d in UNIT_DIRS] else None


def linked_from(root, unit_name):
    """The .wants and .requires directories of /etc/systemd/system that have an entry of the unit's name."""
    wants_root = under(root, "/etc/systemd/system")
    try:
        dirs = [d for d in sorted(os.listdir(wants_root)) if d.endswith(".wants") or d.endswith(".requires")]
    except OSError:
        dirs = []
    return [d for d in dirs if os.path.lexists(os.path.join(wants_root, d, unit_name))]


def check_cache(root, c):
    out = []
    mount, unit, label = c["cache_mount"].rstrip("/"), c["cache_mount_unit"], c["cache_label"]
    out.append((os.path.isdir(under(root, mount)) and not os.path.islink(under(root, mount)),
                "cache path %s" % mount, "not a directory"))
    # By label and by nothing else: an fstab line for the mount point would be a second, competing source.
    fstab = [line.split() for line in (read_text(under(root, "/etc/fstab")) or "").splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    out.append((not [f for f in fstab if len(f) > 1 and f[1].rstrip("/") == mount],
                "no fstab line for %s" % mount, "/etc/fstab mounts something there"))
    waits = docker_waits_for(root, c["cache_mount"])
    if not c["cache_disk"]:
        # The first version. A mount unit left behind would wait at every boot for a labelled device; a
        # docker.service that requires it would then never start.
        hits = ["/%s/%s" % (d, unit) for d in UNIT_DIRS
                if os.path.lexists(under(root, d + "/" + unit)) and not masked(under(root, d + "/" + unit))]
        hits += ["/etc/systemd/system/%s/%s" % (d, unit) for d in linked_from(root, unit)]
        out.append((not hits, "no cache disk: no mount unit %s" % unit, ", ".join(hits)))
        out.append((not waits, "no cache disk: docker.service waits for no cache mount",
                    "RequiresMountsFor=%s in /etc/systemd/system/docker.service.d" % c["cache_mount"]))
        return out
    text = read_text(under(root, "/etc/systemd/system/" + unit))
    found = settings_of(section_of(text, "Mount"))
    want_what = "/dev/disk/by-label/" + label
    out.append((text is not None and found.get("What") == [want_what] and found.get("Where") == [mount],
                "cache mount unit %s: %s on %s" % (unit, want_what, mount),
                "no /etc/systemd/system/%s" % unit if text is None
                else "What=%s Where=%s" % (found.get("What"), found.get("Where"))))
    out.append((enabled_file(root, unit) == "/etc/systemd/system/" + unit, "%s enabled (multi-user.target)" % unit,
                "no link to its unit file at %s%s" % (MULTI_USER_WANTS, unit)))
    out.append((waits, "docker.service waits for the cache mount",
                "no RequiresMountsFor=%s in /etc/systemd/system/docker.service.d" % c["cache_mount"]))
    return out


def check_probe(root, c):
    """The guest side of the parity probe (the role's tasks/probe.yml): a path watch, never a listener."""
    out = []
    base, user, group = c["probe_dir"].rstrip("/"), c["user"], c["group"]
    out.append((program_at(root, PROBE_RUNNER), "probe runner %s" % PROBE_RUNNER, "not an executable file"))
    rules = {}
    for line in (read_text(under(root, PROBE_TMPFILES)) or "").splitlines():
        words = line.split()
        if len(words) >= 5 and not words[0].startswith("#"):
            rules.setdefault(words[1], []).append(tuple([words[0]] + words[2:5]))
    want = {base: ("d", "0755", "root", "root"), base + "/request": ("d", "0700", "root", "root"),
            base + "/result": ("d", "0700", "root", "root"), base + "/work": ("d", "0750", "root", group),
            base + "/out": ("d", "0700", user, group)}
    wrong = sorted(p for p in want if rules.get(p) != [want[p]]) + sorted(p for p in rules if p not in want)
    out.append((not wrong, "probe directories: request and result are root's alone (%s)" % PROBE_TMPFILES,
                "no such file" if not rules else "not as expected: " + ", ".join(wrong)))
    path_units = [u for u in c["probe_units"] if u.endswith(".path")]
    services = [u for u in c["probe_units"] if u.endswith(".service")]
    if len(path_units) != 1 or len(services) != 1 or len(c["probe_units"]) != 2:
        return out + [(False, "probe units", "the settings must name one path unit and one service")]
    path_unit, service = path_units[0], services[0]
    text = read_text(under(root, "/etc/systemd/system/" + path_unit))
    found = settings_of(section_of(text, "Path"))
    want_path = base + "/request/request.json"
    out.append((text is not None and found.get("PathExists") == [want_path] and found.get("Unit") == [service]
                and len(found) == 2,
                "probe path unit %s watches %s" % (path_unit, want_path),
                "no /etc/systemd/system/%s" % path_unit if text is None
                else "[Path] is %s" % sorted((k, v) for k, v in found.items())))
    places = linked_from(root, path_unit)
    out.append((places == ["multi-user.target.wants"] and enabled_file(root, path_unit) == "/etc/systemd/system/" + path_unit,
                "%s enabled (multi-user.target)" % path_unit,
                "its entry is no link to its unit file" if places == ["multi-user.target.wants"]
                else "linked from %s" % (", ".join(places) or "nowhere")))
    service_text = read_text(under(root, "/etc/systemd/system/" + service))
    found = settings_of(section_of(service_text, "Service"))
    steps = [found.get(k) or [] for k in ("ExecStartPre", "ExecStart", "ExecStopPost")]
    as_root = "+%s %s " % (c["probe_root_prefix"], PROBE_RUNNER)
    as_user = (found.get("User") == [user] and found.get("Group") == [group] and found.get("NoNewPrivileges") == ["yes"]
               and all(len(s) == 1 for s in steps)
               and steps[0][0].startswith(as_root + "take ") and steps[2][0].startswith(as_root + "record ")
               and steps[1][0].startswith(PROBE_RUNNER + " probe "))
    out.append((as_user, "probe service %s: the probe as %s, the file steps as root" % (service, user),
                "no /etc/systemd/system/%s" % service if service_text is None
                else "User, Group, NoNewPrivileges or the three steps are not the role's"))
    out.append((not linked_from(root, service), "%s not enabled (the path unit starts it)" % service,
                "linked from " + ", ".join(linked_from(root, service))))
    sockets = ["/%s/%s" % (d, n) for d in UNIT_DIRS for n in (path_unit[:-5] + ".socket",)
               if os.path.lexists(under(root, d + "/" + n))]
    listens = [k for t in (text, service_text) for k in settings_of(t) if k.startswith("Listen")]
    out.append((not sockets and not listens, "the probe has no listener",
                ", ".join(sockets + sorted(set(listens)))))
    return out


def check_memory(root, c):
    out = []
    text = read_text(under(root, "/etc/systemd/zram-generator.conf"))
    sizes = settings_of(section_of(text, "zram0")).get("zram-size")
    out.append((sizes == [c["zram_size"]], "zram swap of `%s` (MiB of memory)" % c["zram_size"],
                "no /etc/systemd/zram-generator.conf" if text is None else "[zram0] zram-size is %s" % sizes))
    fstab = [line.split() for line in (read_text(under(root, "/etc/fstab")) or "").splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    swaps = [f[0] for f in fstab if len(f) > 2 and f[2] == "swap"]
    out.append((not swaps, "no disk swap in /etc/fstab", ", ".join(swaps)))
    units = []
    for d in UNIT_DIRS:
        try:
            units += ["/%s/%s" % (d, n) for n in sorted(os.listdir(under(root, d)))
                      if n.endswith(".swap") and not masked(under(root, d + "/" + n))]
        except OSError:
            pass
    out.append((not units, "no swap unit", ", ".join(units)))
    for name in c["kernel_modules"]:
        hits = []
        for d in MODPROBE_DIRS:
            try:
                files = sorted(n for n in os.listdir(under(root, d)) if n.endswith(".conf"))
            except OSError:
                continue
            for n in files:
                for line in (read_text(under(root, d + "/" + n)) or "").splitlines():
                    words = line.split("#", 1)[0].replace("-", "_").split()
                    if len(words) > 1 and words[0] in ("blacklist", "install") and words[1] == name.replace("-", "_"):
                        hits.append("/%s/%s" % (d, n))
        out.append((not hits, "module %s not blacklisted" % name, ", ".join(sorted(set(hits)))))
    if c["kernel_checks"]:
        kernels = {}
        for d in MODULE_DIRS:
            try:
                for n in sorted(os.listdir(under(root, d))):
                    if os.path.isfile(under(root, "%s/%s/modules.dep" % (d, n))):
                        kernels.setdefault(n, "%s/%s" % (d, n))
            except OSError:
                pass
        out.append((bool(kernels), "a kernel with modules is installed", "no modules.dep below /lib/modules"))
        for version, where in sorted(kernels.items()):
            for name in c["kernel_modules"]:
                has = any(kernel_has(read_text(under(root, where + "/" + f)), name) for f in ("modules.dep", "modules.builtin"))
                out.append((has, "kernel %s has module %s" % (version, name),
                            "not in modules.dep or modules.builtin of /%s" % where))
    return out


def check_cloud_init_off(root):
    """The second line behind the purge (the package, units, commands and leftovers are in the lists)."""
    out = [(os.path.isfile(under(root, "/etc/cloud/cloud-init.disabled")), "cloud-init marker file /etc/cloud/cloud-init.disabled",
            "missing")]
    text = read_text(under(root, "/etc/cloud/cloud.cfg.d/99-relay-agent-vm.cfg"))
    sources = [line.split(":", 1)[1].replace(" ", "") for line in (text or "").splitlines()
               if line.startswith("datasource_list:")]
    out.append((sources == ["[None]"], "cloud-init datasource list is [ None ]",
                "no /etc/cloud/cloud.cfg.d/99-relay-agent-vm.cfg" if text is None else "datasource_list is %s" % sources))
    return out


def check_network(root, c):
    out = []
    text = read_text(under(root, c["netplan_file"]))
    code = "\n".join(line.split("#", 1)[0] for line in (text or "").splitlines())
    fixed = [k for k in NETPLAN_FIXED if k in code]
    out.append((text is not None and "dhcp4: true" in code and not fixed, "network file %s: DHCP, nothing fixed" % c["netplan_file"],
                "missing" if text is None else "no `dhcp4: true`" if "dhcp4: true" not in code else "it sets " + ", ".join(fixed)))
    where = os.path.dirname(c["netplan_file"])
    try:
        others = sorted(n for n in os.listdir(under(root, where))
                        if n.endswith((".yaml", ".yml")) and n != os.path.basename(c["netplan_file"]))
    except OSError:
        others = []
    out.append((not others, "no other network file in %s" % where, ", ".join(others)))
    return out


def check_sealed(root):
    path = under(root, "/etc/machine-id")
    text = read_text(path)
    ok = (text is None and not os.path.lexists(path)) or text == "uninitialized\n"
    return [(ok, "sealed: /etc/machine-id absent or `uninitialized`",
             "it is there and holds something else (an empty file is not a first boot either)")]


def run(root, config, sealed=False, out=None, names=False):
    out = out or sys.stdout
    results = (check_excluded(root, config) + check_contract(root, config) + check_release(root, config)
               + check_programs(root, config) + check_first_boot(root, config)
               + check_cache(root, config) + check_probe(root, config) + check_memory(root, config)
               + check_cloud_init_off(root) + check_network(root, config))
    if sealed:
        results += check_sealed(root)
    if names:
        failed = [name for ok, name, _ in results if not ok]
        print("".join(name + "\n" for name in failed), end="", file=out)
        return 1 if failed else 0
    failed = 0
    for ok, name, detail in results:
        failed += 0 if ok else 1
        print("%-5s %s%s" % ("ok" if ok else "FAIL", name, "" if ok else ": " + detail), file=out)
    print("relay-agent-vm-image-check: %d checks, %d failed" % (len(results), failed), file=out)
    return 1 if failed else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Check a Relay agent VM image against the guest contract.")
    ap.add_argument("--root", default="/", help="the image's root directory (default: /)")
    ap.add_argument("--config", default=None, help="the settings file (default: %s below --root)" % DEFAULT_CONFIG)
    ap.add_argument("--sealed", action="store_true", help="also fail unless /etc/machine-id is sealed")
    ap.add_argument("--names", action="store_true", help="print the names of the failed checks and nothing of what they found")
    a = ap.parse_args(argv)
    try:
        config = load_config(a.config or under(a.root, DEFAULT_CONFIG))
        config["release"] = load_release(a.root, config)
    except ConfigError as e:
        print("relay-agent-vm-image-check: %s" % e, file=sys.stderr)
        return 2
    return run(a.root, config, a.sealed, names=a.names)


if __name__ == "__main__":
    sys.exit(main())
