#!/usr/bin/env python3
"""Check a Relay agent VM image against the guest contract. Installed as /usr/local/sbin/relay-agent-vm-image-check.

  relay-agent-vm-image-check [--root DIR] [--config FILE] [--require-release-content] [--sealed]

Reads files only; runs no command, opens no connection, changes nothing. One line per check (`ok` or `FAIL`,
the check's name, and for a failure what was found), then

  relay-agent-vm-image-check: N checks, M failed

Exit 0 when every check is ok, 1 when any fails, 2 when the settings cannot be read.

What it checks (relay repository, docs/plans/2026-12-25-vm-provider/plan.md, section A4, and
deploy/vm-guest/README.md):

  excluded   none of the excluded packages is installed or left half-removed (read from dpkg's status file),
             none of the excluded units or commands exists, and no user key or credential file is in /root or
             in a home directory, nor an SSH host key in /etc/ssh. A found path is named; its content is never
             read, except an .npmrc, which is searched for an auth setting and never printed.
  contract   the relay user and group with their fixed numbers; every guest unit installed, the three the
             contract names enabled and the other four not; Docker's data-root on the workspace, its address
             pool, no TCP listener and a docker.service that waits for the workspace mount; qemu-guest-agent;
             the kernel-panic setting; the bwrap AppArmor profile; no leftover build guard.
  --require-release-content   the files below /opt/relay that the units start are there. Off by default: the
             image role installs them only when the build job hands them over.
  --sealed   /etc/machine-id is absent or holds the single line `uninitialized` (the build job's last step).

The lists come from the settings file the image role writes (image-check.json, next to the tool manifest), so
the role's variables are the one copy. --root checks an image mounted somewhere else than /.
Python 3 standard library only.
"""
import argparse
import json
import os
import sys

DEFAULT_CONFIG = "/usr/local/lib/relay-agent-vm/image-check.json"
UNIT_DIRS = ("etc/systemd/system", "usr/lib/systemd/system", "lib/systemd/system", "usr/local/lib/systemd/system")
COMMAND_DIRS = ("usr/local/sbin", "usr/local/bin", "usr/sbin", "usr/bin", "sbin", "bin")
# dpkg states that leave something of a package on the disk. `not-installed` (purged) is the only clean one.
DPKG_PRESENT = ("installed", "unpacked", "half-installed", "half-configured", "triggers-awaited", "triggers-pending",
                "config-files")
NPMRC_AUTH = ("_auth", "_password", ":username", ":email")
LIST_KEYS = ("excluded_packages", "excluded_units", "excluded_commands", "excluded_home_paths",
             "excluded_system_paths", "required_packages", "docker_address_pools", "unit_files", "release_files",
             "release_required")
TEXT_KEYS = ("user", "group", "workspace_mount", "release_root")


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
    return c


def under(root, path):
    """`path` (absolute in the image) below the image's root."""
    return os.path.join(root, path.lstrip("/"))


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def dpkg_states(root):
    """{package: state} from dpkg's status file, or None when there is none (not a Debian image)."""
    text = read_text(under(root, "/var/lib/dpkg/status"))
    if text is None:
        return None
    states = {}
    for stanza in text.split("\n\n"):
        name = state = None
        for line in stanza.splitlines():
            if line.startswith("Package:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("Status:"):
                words = line.split(":", 1)[1].split()
                state = words[-1] if words else ""
        if name and state is not None and states.get(name) not in DPKG_PRESENT:
            states[name] = state
    return states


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


def shown(root, path):
    return "/" + os.path.relpath(path, root).replace(os.sep, "/")


def masked(path):
    return os.path.islink(path) and os.readlink(path) == "/dev/null"


def check_excluded(root, c):
    out = []
    states = dpkg_states(root)
    if states is None:
        out.append((False, "packages", "no /var/lib/dpkg/status: cannot tell what is installed"))
    else:
        for p in c["excluded_packages"]:
            state = states.get(p, "not-installed")
            out.append((state not in DPKG_PRESENT, "no package %s" % p, "dpkg state %s" % state))
        for p in c["required_packages"]:
            state = states.get(p, "not-installed")
            out.append((state == "installed", "package %s" % p, "dpkg state %s" % state))
    for u in c["excluded_units"]:
        hits = [d for d in UNIT_DIRS if os.path.lexists(under(root, d + "/" + u)) and not masked(under(root, d + "/" + u))]
        out.append((not hits, "no unit %s" % u, "in /" + ", /".join(hits)))
    for cmd in c["excluded_commands"]:
        hits = [d for d in COMMAND_DIRS if os.path.lexists(under(root, d + "/" + cmd))]
        out.append((not hits, "no command %s" % cmd, "in /" + ", /".join(hits)))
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

    wants_root = under(root, "/etc/systemd/system")
    try:
        wants_dirs = [d for d in sorted(os.listdir(wants_root)) if d.endswith(".wants") or d.endswith(".requires")]
    except OSError:
        wants_dirs = []
    for unit in c["unit_files"]:
        name, dest = unit.get("name", "?"), unit.get("dest", "")
        out.append((os.path.isfile(under(root, dest)), "guest unit %s installed" % name, "%s is not a file" % dest))
        if not dest.endswith((".service", ".mount", ".path", ".timer", ".socket")):
            continue
        unit_name = os.path.basename(dest)
        enabled_in = [d for d in wants_dirs if os.path.lexists(os.path.join(wants_root, d, unit_name))]
        if unit.get("wanted_by"):
            want = unit["wanted_by"] + ".wants"
            out.append((want in enabled_in, "%s enabled (%s)" % (unit_name, unit["wanted_by"]),
                        "no /etc/systemd/system/%s/%s" % (want, unit_name)))
        else:
            out.append((not enabled_in, "%s not enabled (the bootstrap starts it)" % unit_name,
                        "linked from " + ", ".join(enabled_in)))

    daemon_text = read_text(under(root, "/etc/docker/daemon.json"))
    try:
        daemon = json.loads(daemon_text) if daemon_text is not None else None
    except ValueError:
        daemon = None
    if not isinstance(daemon, dict):
        out.append((False, "docker daemon.json", "missing or not a JSON object"))
    else:
        want_root = c["workspace_mount"].rstrip("/") + "/docker"
        out.append((daemon.get("data-root") == want_root, "docker data-root on the workspace",
                    "data-root is %r, not %s" % (daemon.get("data-root"), want_root)))
        pools = [(str(p.get("base")), int(p.get("size", -1))) for p in daemon.get("default-address-pools") or []
                 if isinstance(p, dict)]
        want_pools = [(str(p.get("base")), int(p.get("size", -1))) for p in c["docker_address_pools"]]
        out.append((bool(want_pools) and pools == want_pools, "docker address pool pinned",
                    "default-address-pools is %s" % (pools or "not set")))
        hosts = daemon.get("hosts") or []
        out.append((not any(str(h).startswith("tcp:") for h in hosts) and "tcp://" not in (daemon_text or ""),
                    "dockerd listens on no TCP address", "daemon.json names a tcp:// address"))
    dropins = under(root, "/etc/systemd/system/docker.service.d")
    try:
        dropin_text = "\n".join(read_text(os.path.join(dropins, n)) or "" for n in sorted(os.listdir(dropins)))
    except OSError:
        dropin_text = ""
    waits = any(line.split("=", 1)[0].strip() == "RequiresMountsFor"
                and c["workspace_mount"] in line.split("=", 1)[1].split()
                for line in dropin_text.splitlines() if "=" in line and not line.lstrip().startswith("#"))
    out.append((waits, "docker.service waits for the workspace mount",
                "no RequiresMountsFor=%s in /etc/systemd/system/docker.service.d" % c["workspace_mount"]))

    out.append((os.path.lexists(os.path.join(wants_root, "multi-user.target.wants", "docker.service")),
                "docker.service enabled", "no /etc/systemd/system/multi-user.target.wants/docker.service"))

    qga = [d for d in UNIT_DIRS if os.path.isfile(under(root, d + "/qemu-guest-agent.service"))]
    out.append((bool(qga), "qemu-guest-agent unit", "no qemu-guest-agent.service"))

    panic = None
    for line in (read_text(under(root, "/etc/sysctl.d/99-kernel-panic.conf")) or "").splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "kernel.panic" and value.strip().isdigit():
            panic = int(value.strip())
    out.append((panic is not None and panic > 0, "kernel.panic reboots a panicked guest",
                "kernel.panic is %s in /etc/sysctl.d/99-kernel-panic.conf" % ("not set" if panic is None else panic)))
    out.append((os.path.isfile(under(root, "/etc/apparmor.d/bwrap-userns")), "bwrap-userns AppArmor profile",
                "no /etc/apparmor.d/bwrap-userns"))
    out.append((not os.path.lexists(under(root, "/usr/sbin/policy-rc.d")), "no leftover build guard",
                "/usr/sbin/policy-rc.d is still there: no package's service would start"))
    for dest in c["release_files"]:
        out.append((os.path.isfile(under(root, dest)), "release file %s" % dest, "missing"))
    return out


def check_release_content(root, c):
    missing = [p for p in c["release_required"] if not os.path.isfile(under(root, c["release_root"] + "/" + p))]
    return [(not missing, "release content below %s" % c["release_root"], "missing: " + ", ".join(missing))]


def check_sealed(root):
    path = under(root, "/etc/machine-id")
    text = read_text(path)
    ok = (text is None and not os.path.lexists(path)) or text == "uninitialized\n"
    return [(ok, "sealed: /etc/machine-id absent or `uninitialized`",
             "it is there and holds something else (an empty file is not a first boot either)")]


def run(root, config, require_release_content=False, sealed=False, out=None):
    out = out or sys.stdout
    results = check_excluded(root, config) + check_contract(root, config)
    if require_release_content:
        results += check_release_content(root, config)
    if sealed:
        results += check_sealed(root)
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
    ap.add_argument("--require-release-content", action="store_true",
                    help="also fail when the files the units start are not below the release root")
    ap.add_argument("--sealed", action="store_true", help="also fail unless /etc/machine-id is sealed")
    a = ap.parse_args(argv)
    try:
        config = load_config(a.config or under(a.root, DEFAULT_CONFIG))
    except ConfigError as e:
        print("relay-agent-vm-image-check: %s" % e, file=sys.stderr)
        return 2
    return run(a.root, config, a.require_release_content, a.sealed)


if __name__ == "__main__":
    sys.exit(main())
