#!/usr/bin/env python3
"""Compare this machine's tools with the dev_worker role's tool manifest.

  tools-parity.py --list  [--manifest PATH]
  tools-parity.py --check [--manifest PATH] [--require NAME ...] [--skip NAME ...]

The manifest (default: ansible/roles/dev_worker/files/tool-manifest.json next to this script) lists every
third-party tool the role installs, with its pin or floor and a command that prints its version. The role
reads its versions from it and the fleet guest image is built from it (docs/runbooks/dev-workers.md,
"Tool manifest").

--list prints the manifest's tool names, one per line.

--check prints one line per tool: its name, present or absent, the version found, what the manifest asks
for (== exact, >= floor, X.Y.x minor, X.x major, any), and ok or fail. A required tool that is absent
fails. An optional one (required: false, such as the herdr pilot) may be absent, but fails when present
at the wrong version. --require NAME treats an optional tool as required; --skip NAME leaves a tool out,
for a machine that does not take that part of the role. Exit 0 when every line is ok, 1 when any line
fails, 2 when the manifest cannot be read or is malformed, or --require/--skip names an unknown tool.

Offline and read-only. Each probe runs the tool's own version command with a fixed minimal environment
(PATH with the tool's own directory first, HOME, a C locale, TERM=dumb, and the probe's own fixed `env`
from the manifest, such as rustup's RUSTUP_HOME; nothing else of the caller's environment is passed on),
from the root directory (never the caller's, so a module in a checkout cannot stand in for an installed
one), with no stdin and a timeout. Only the version that the probe's pattern extracts is printed: never a
command's output and never an environment value. Python 3.8+ standard library only, so it runs in a bare
container.
"""
import argparse
import json
import os
import re
import subprocess
import sys

DEFAULT_MANIFEST = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "ansible", "roles",
                                "dev_worker", "files", "tool-manifest.json")
MATCHES = ("exact", "floor", "minor", "major", "any")
DEFAULT_REGEX = r"([0-9]+[.][0-9]+(?:[.][0-9]+)?)"
TIMEOUT_S = 15
SAFE_VERSION = re.compile(r"[0-9A-Za-z.+-]{1,32}")
VERSION = re.compile(r"v?[0-9]+(?:[.][0-9]+)*")
ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")
FIXED_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "NO_COLOR", "DISABLE_AUTOUPDATER")
NEUTRAL_CWD = os.path.abspath(os.sep)


class ManifestError(Exception):
    pass


def _text(v):
    """A string that can reach exec, a path or an environment: non-empty and without a NUL (which the OS
    refuses with a ValueError at run time, after other probes have run)."""
    return isinstance(v, str) and v != "" and "\x00" not in v


def _strings(v, nonempty=True):
    return isinstance(v, list) and (v or not nonempty) and all(_text(a) for a in v)


# probe field -> (check, what it must be)
PROBE_FIELDS = {
    "command": (lambda v: _strings(v), "a non-empty list of non-empty strings without NUL"),
    "exists": (lambda v: _text(v) and "/" not in v, "a command name"),
    "file": (lambda v: _text(v) and v.startswith(("/", "~/")), "an absolute or ~/ path"),
    "names": (lambda v: _strings(v) and all("/" not in n for n in v), "a non-empty list of command names"),
    "search_paths": (lambda v: _strings(v, nonempty=False) and all(d.startswith(("/", "~/")) for d in v),
                     "a list of absolute or ~/ directories"),
    "path_only": (lambda v: isinstance(v, bool), "true or false"),
    "missing_on_error": (lambda v: isinstance(v, bool), "true or false"),
    "regex": (lambda v: isinstance(v, str), "a string"),
    "env": (lambda v: isinstance(v, dict) and all(isinstance(k, str) and ENV_NAME.fullmatch(k) and k not in FIXED_ENV
                                                  and isinstance(x, str) and "\x00" not in x for k, x in v.items()),
            "an object of NAME: string without NUL, not one of " + ", ".join(FIXED_ENV)),
}


def check_tool(name, t):
    """Raise ManifestError unless the entry has the shape --check relies on."""
    if not isinstance(t, dict):
        raise ManifestError("tool %s: not an object" % name)
    if t.get("match") not in MATCHES:
        raise ManifestError("tool %s: match must be one of %s" % (name, ", ".join(MATCHES)))
    if "version" in t and not isinstance(t["version"], str):
        raise ManifestError("tool %s: version must be a string" % name)
    if t["match"] != "any" and not (isinstance(t.get("version"), str) and VERSION.fullmatch(t["version"])):
        raise ManifestError("tool %s: match %s needs a version of numbers and dots" % (name, t["match"]))
    if "required" in t and not isinstance(t["required"], bool):
        raise ManifestError("tool %s: required must be true or false" % name)
    p = t.get("probe")
    if not isinstance(p, dict):
        raise ManifestError("tool %s: probe must be an object" % name)
    unknown = sorted(set(p) - set(PROBE_FIELDS))
    if unknown:
        raise ManifestError("tool %s: unknown probe field(s) %s" % (name, ", ".join(unknown)))
    if len([k for k in ("command", "exists", "file") if k in p]) != 1:
        raise ManifestError("tool %s: probe needs exactly one of command, exists, file" % name)
    for field, value in p.items():
        ok, what = PROBE_FIELDS[field]
        if not ok(value):
            raise ManifestError("tool %s: probe.%s must be %s" % (name, field, what))
    try:
        if re.compile(p.get("regex", DEFAULT_REGEX)).groups != 1:
            raise ManifestError("tool %s: probe.regex needs exactly one group" % name)
    except re.error:
        raise ManifestError("tool %s: probe.regex does not compile" % name)


def load_manifest(path):
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError) as e:
        raise ManifestError("cannot read the manifest %s: %s" % (path, e.__class__.__name__))
    tools = doc.get("tools") if isinstance(doc, dict) else None
    if not isinstance(tools, dict) or not tools:
        raise ManifestError("the manifest has no `tools` object")
    for name, t in tools.items():
        check_tool(name, t)
    return tools


def numbers(version):
    """`v3.22.0` -> (3, 22, 0); None when there are no numbers to compare."""
    parts = re.findall(r"[0-9]+", version.split("-", 1)[0].split("+", 1)[0])
    return tuple(int(x) for x in parts) if parts else None


def wanted(t):
    m, v = t["match"], t.get("version")
    if m == "exact":
        return "== " + v
    if m == "floor":
        return ">= " + v
    if m == "minor":
        return v.lstrip("v") + ".x"
    if m == "major":
        return v.lstrip("v") + ".x"
    return "any"


def satisfies(found, t):
    m = t["match"]
    if m == "any":
        return True
    f, w = numbers(found), numbers(t["version"])
    if f is None or w is None:
        return False
    if m == "exact":
        return f == w
    if m == "floor":
        width = max(len(f), len(w))
        return f + (0,) * (width - len(f)) >= w + (0,) * (width - len(w))
    if m == "minor":
        return f[:2] == w[:2] and len(w) >= 2
    return f[:1] == w[:1]  # major


def search_dirs(probe):
    dirs = [os.path.expanduser(d) for d in probe.get("search_paths", [])]
    if not probe.get("path_only"):
        dirs += [d for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    return dirs


def find(names, probe):
    for d in search_dirs(probe):
        for n in names:
            p = os.path.join(d, n)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return p
    return None


def child_env(exe, probe):
    """The probe's whole environment: the fixed variables, PATH with the tool's own directory first (a tool in
    a private directory that runs a sibling finds it, as it does in use), and the manifest's fixed `env` for
    the probe (rustup's proxies need RUSTUP_HOME). Nothing else of the caller's environment."""
    path = [d for d in os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
            .split(os.pathsep) if d]
    own = os.path.dirname(exe)
    env = {
        "PATH": os.pathsep.join([own] + [d for d in path if d != own]),
        "HOME": os.path.expanduser("~"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "DISABLE_AUTOUPDATER": "1",  # Claude Code: a version probe must never start a self-update
    }
    env.update(probe.get("env", {}))
    return env


def probe_tool(t):
    """(present, version or None, note)."""
    p = t["probe"]
    if "file" in p:
        return os.path.exists(os.path.expanduser(p["file"])), None, ""
    if "exists" in p:
        return find([p["exists"]], p) is not None, None, ""
    cmd = p["command"]
    exe = find(p.get("names") or [cmd[0]], p)
    if exe is None:
        return False, None, ""
    try:
        r = subprocess.run([exe] + cmd[1:], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, env=child_env(exe, p), cwd=NEUTRAL_CWD,
                           timeout=TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return True, None, "version command timed out"
    except (OSError, ValueError) as e:  # ValueError: a value the OS cannot take (load_manifest refuses those)
        return True, None, "version command did not start (%s)" % e.__class__.__name__
    out = r.stdout[:65536].decode("utf-8", "replace")
    m = re.search(p.get("regex", DEFAULT_REGEX), out)
    version = m.group(1) if m and SAFE_VERSION.fullmatch(m.group(1) or "") else None
    if r.returncode != 0 or version is None:
        if p.get("missing_on_error"):
            return False, None, ""
        return True, None, "version command exited %d" % r.returncode if r.returncode else "no version in its output"
    return True, version, ""


def check(tools, require, skip):
    failed = 0
    for name, t in tools.items():
        if name in skip:
            continue
        required = t.get("required", True) or name in require
        present, version, note = probe_tool(t)
        want = wanted(t)
        if not present:
            ok = not required
            note = note or ("optional" if ok else "required")
        elif version is None and "command" in t["probe"]:
            ok = False
        elif version is None:
            ok = True
            if t["match"] != "any":
                note = "version not probed"
        else:
            ok = satisfies(version, t)
        failed += 0 if ok else 1
        line = "%-22s %-7s %-14s %-16s %s" % (name, "present" if present else "absent", version or "-", want,
                                              "ok" if ok else "fail")
        print(line + ("  (%s)" % note if note else ""))
    return failed


def main(argv=None):
    ap = argparse.ArgumentParser(description="Compare this machine's tools with the dev_worker tool manifest.")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="probe every tool; exit 1 if any fails")
    mode.add_argument("--list", action="store_true", help="print the manifest's tool names")
    ap.add_argument("--manifest", default=DEFAULT_MANIFEST, help="the manifest (default: the role's)")
    ap.add_argument("--require", action="append", default=[], metavar="NAME", help="treat an optional tool as required")
    ap.add_argument("--skip", action="append", default=[], metavar="NAME", help="leave a tool out of --check")
    a = ap.parse_args(argv)
    try:
        tools = load_manifest(a.manifest)
    except ManifestError as e:
        print("tools-parity: %s" % e, file=sys.stderr)
        return 2
    unknown = sorted(set(a.require + a.skip) - set(tools))
    if unknown:
        print("tools-parity: not in the manifest: %s" % ", ".join(unknown), file=sys.stderr)
        return 2
    if a.list:
        for name in tools:
            print(name)
        return 0
    failed = check(tools, set(a.require), set(a.skip))
    total = len([n for n in tools if n not in a.skip])
    print("tools-parity: %d tools checked, %d failed" % (total, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
