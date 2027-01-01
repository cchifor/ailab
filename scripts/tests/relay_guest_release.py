#!/usr/bin/env python3
"""A made-up relay release for the tests of the agent VM image: its guest artifact, as the relay repository's
scripts/build-vm-guest-artifact.ts makes one, with stand-in files.

    python3 scripts/tests/relay_guest_release.py DIR     writes what `relay_agent_guest_units.py fetch` would

The paths, modes and install targets are the relay repository's, read on 2026-12-26 at its commit 1562aab52
(deploy/vm-guest-artifact/allowlist.json, which holds a release to 25 files and 4 links; deploy/vm-guest/README.md). What an
image must add (NEEDS) is the whole list that a release of commit 4712278c8 publishes as `imageMustAdd`:
VM_GUEST_IMAGE_PROVIDES of scripts/build-vm-guest-template.mjs less what the artifact brings, and the site's content of
scripts/build-vm-guest-artifact.ts. They stand here and are not taken from the image role, so that a test shows whether the ROLE follows them. Nothing here is a program that does
something: a boot of the real chain needs a real release.

`owner` and `policy` are a made-up owner of a VM site and what that one signs. The signature is a real one, by a key that is made for
the run: none stands here.
"""
import functools
import hashlib
import io
import json
import pathlib
import re
import subprocess
import sys
import tarfile
import tempfile

VERSION, COMMIT = "v1.2.3", "a1" * 20
UNITS = "/usr/lib/systemd/system/"
ONESHOT = "[Service]\nType=oneshot\nExecStart=/bin/true\n"
# A stand-in for the parity probe: its command line, its report's shape and its exit codes, and no check of anything. The real
# one is a file of the private relay repository and is not here: what a row does is relay's own test.
PROBE = """#!/usr/bin/env node
import { readFileSync } from "node:fs";
const argv = process.argv.slice(2);
const value = (name) => (argv.includes(name) ? argv[argv.indexOf(name) + 1] : undefined);
const mode = value("--mode");
if (!["baseline", "agent"].includes(mode) || !argv.includes("--json")) {
  console.error("fleet-parity-probe: --mode must be baseline or agent");
  process.exit(3);
}
const config = JSON.parse(readFileSync(value("--config"), "utf8"));
const rows = (value("--only") ?? "toolchain").split(",").map((id) => ({ id, status: "pass", detail: "a stand-in" }));
console.log(JSON.stringify({ schema: "relay.fleet-parity-probe/v1", mode, workspace: config.workspace, rows, exitCode: 0 }));
"""
# What that probe knows, read at the same commit: its rows, and the keys of its configuration. A name that is not here
# would only show inside the VM, as a run that fails.
PROBE_ROWS = [f"{group}.{name}" for group, names in {
    "toolchain": "manifest node python go rust k8s-clients harnesses", "compose": "engine stack",
    "codex-sandbox": "read-only workspace-write", "playwright": "browsers", "build-time": "image",
    "session": "tmux-detach hub-roll", "guest": "address-pool no-inbound zram-swap",
    "workspace": "survives-generation credential-scan",
    "credentials": "forbidden-absent config-present no-host-login no-openbao-client no-gitea-token "
                   "sibling-predecessor-refused revoked-after-removal",
    "network": "internet hard-deny dns-gateway edge-vip edge-other-names openbao-nodeport-refused",
    "forge": "identity push-fork pull-request comment-review approve-refused merge-refused status-refused "
             "workflow-push-refused base-push-refused ci-canary",
    "turn-driver": "codex-status-version claude-screen human-control-owner"}.items() for name in names.split()]
PROBE_CONFIG = {
    "workspace": None, "generation": None, "compose": {"dir", "service"}, "build": {"dir", "maxSeconds"},
    "playwright": {"version"}, "network": {"allow", "deny", "denyLive", "timeoutMs", "openbao"},
    "dns": {"gateway", "name", "others"}, "edge": {"vip", "relay", "git", "router", "otherNames"},
    "guest": {"dhcpClient"}, "scan": {"urlCredentialFixtures"},
    "forge": {"apiBase", "gitBase", "base", "fork", "baseBranch", "botUser"}}
AFTER = "[Unit]\nRequires=relay-bootstrap.service\nAfter=relay-bootstrap.service\n"
FILES = {
    UNITS + "relay-identity-reset.service": "[Unit]\nDefaultDependencies=no\n" + ONESHOT + "[Install]\nWantedBy=sysinit.target\n",
    UNITS + "relay-workspace-init.service": "[Unit]\nBefore=workspace.mount\n" + ONESHOT,
    UNITS + "workspace.mount": "[Unit]\nRequires=relay-workspace-init.service\nAfter=relay-workspace-init.service\n[Mount]\n"
                               "What=/dev/disk/by-label/relay-workspace\nWhere=/workspace\nType=ext4\nOptions=noatime,nofail\n"
                               "[Install]\nWantedBy=multi-user.target\n",
    UNITS + "relay-bootstrap.path": "[Path]\nPathExists=/run/relay/bootstrap/enrolment.json\nUnit=relay-bootstrap.service\n"
                                    "[Install]\nWantedBy=multi-user.target\n",
    UNITS + "relay-bootstrap.service": "[Unit]\nWants=relay-connector.service relay-holder.service relay-turn-driver.service\n"
                                       + ONESHOT + "ReadWritePaths=/run/relay/state /run/relay/router\n",
    UNITS + "relay-connector.service": AFTER + ONESHOT,
    UNITS + "relay-holder.service": AFTER + ONESHOT,
    UNITS + "relay-turn-driver.service": AFTER + ONESHOT,
    "/usr/lib/systemd/system-preset/00-relay-guest.preset": "# stand-in\ndisable *\n",
    "/usr/lib/tmpfiles.d/relay-guest.conf": "# stand-in\nd /run/relay 0755 root root -\nd /run/relay/bootstrap 0700 root root -\n"
                                            "d /run/relay/state 0700 relay relay -\nd /run/relay/router 0700 relay relay -\n",
    "/etc/machine-id": "uninitialized\n",
    "/opt/relay/bin/relay-connector": "#!/bin/sh\n# stand-in\n",
    "/opt/relay/bin/relay-holder": "#!/bin/sh\n# stand-in\n",
    "/opt/relay/etc/profiles.json": "[]\n",
    "/opt/relay/etc/holder-approval.json": "{}\n",
    "/opt/relay/etc/holder.env": "RELAY_HOLDER_APPROVAL_SHA256=0\n",
    "/opt/relay/runtime/manifest.json": "{}\n",
    **{f"/opt/relay/runtime/{name}": f"#!/usr/bin/env node\n// stand-in for {name}\n" for name in (
        "fleet-devvm.mjs", "native-inference-proxy.mjs", "relay-turn.mjs", "relay-web.cjs", "vm-guest-launch.mjs",
        "vm-guest-redeem.mjs", "vm-guest-workspace-init.mjs")},
    "/opt/relay/guest/fleet-parity-probe.mjs": PROBE,
}
MODES = {"/etc/machine-id": "0444", "/opt/relay/bin/relay-connector": "0755", "/opt/relay/bin/relay-holder": "0755",
         "/opt/relay/runtime/relay-turn.mjs": "0755"}
LINKS = {"/opt/relay/bin/relay-turn": "/opt/relay/runtime/relay-turn.mjs"}
WHERE = ["/opt/relay/bin", "/usr/local/bin", "/usr/bin", "/bin"]
NEEDS = [
    {"kind": "user", "name": "relay", "group": "relay"},
    {"kind": "program", "path": "/usr/bin/node", "minimumVersion": "22"},
    {"kind": "program", "path": "/usr/bin/tmux", "minimumVersion": "3.2"},
    {"kind": "package", "name": "qemu-guest-agent", "enabled": True},
    {"kind": "program", "path": "/usr/sbin/blkid"},
    {"kind": "program", "path": "/usr/sbin/wipefs"},
    {"kind": "program", "path": "/usr/sbin/mkfs.ext4", "minimumVersion": "1.43"},
    {"kind": "service", "name": "docker", "dataRoot": {"on": "root disk", "notBelow": "/workspace"}},
    {"kind": "programs", "names": ["claude", "codex", "pi"], "in": WHERE, "screensOf": {"codex": "0.159.1", "pi": "1.1.0"}},
    {"kind": "programs", "names": ["fd"], "in": WHERE, "minimumVersion": "8.7"},
    {"kind": "programs", "names": ["rg"], "in": WHERE},
    {"kind": "site", "name": "hub-ca", "path": "/opt/relay/etc/hub-ca.pem", "mode": "0644", "owner": "root:root", "optional": True},
    {"kind": "site", "name": "hub-url", "optional": True},
    {"kind": "site", "name": "site-id", "optional": True},
]


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def content():
    """The files of the made-up release, {path: bytes}."""
    return {path: text.encode() for path, text in FILES.items()}


def enabled(bodies):
    """{link: unit} of the units' own [Install] sections."""
    return {f"/etc/systemd/system/{target}.wants/{path[len(UNITS):]}": path for path, body in bodies.items() if path.startswith(UNITS)
            for target in re.findall(r"(?m)^WantedBy=(.*)$", body.decode())}


def entries_of(bodies, modes, links):
    """The guest manifest's list, in the order of the tar: every directory above a path, then the path."""
    above = {"/".join(path.split("/")[:depth]) for path in (*bodies, *links) for depth in range(2, path.count("/") + 1)}
    return [{"path": path, "type": "directory", "mode": "0755", "owner": "root:root"} if path in above else
            {"path": path, "type": "link", "mode": "0777", "owner": "root:root", "target": links[path], "from": "guest"} if path in links else
            {"path": path, "type": "file", "mode": modes.get(path, "0644"), "owner": "root:root",
             "sha256": hashlib.sha256(bodies[path]).hexdigest(), "bytes": len(bodies[path]), "from": "guest"}
            for path in sorted({*above, *bodies, *links}, key=lambda path: path + "/" * (path in above))]


def rootfs(entries, bodies):
    """The root filesystem tar of `entries`."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for entry in entries:
            info = tarfile.TarInfo(entry["path"][1:])
            info.mode, info.uname, info.gname = int(entry["mode"], 8), "root", "root"
            info.uid = info.gid = 0 if entry["owner"] == "root:root" else 1000
            info.type = {"file": tarfile.REGTYPE, "link": tarfile.SYMTYPE, "directory": tarfile.DIRTYPE}[entry["type"]]
            info.linkname, body = entry.get("target", ""), bodies.get(entry["path"], b"")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return out.getvalue()


def make(version=VERSION, commit=COMMIT, files=None, needs=None, links=None, modes=None, change=None):
    """[manifest, guest manifest, root filesystem] of a release. `files` = {path: bytes, or None to leave it out}, `modes`
    and `links` change what it holds, `needs` what it asks for; `change` gets the finished guest manifest."""
    bodies = {path: body for path, body in {**content(), **(files or {})}.items() if body is not None}
    entries = entries_of(bodies, {**MODES, **(modes or {})},
                         {path: to for path, to in {**LINKS, **enabled(bodies), **(links or {})}.items() if to is not None})
    guest = {"version": 1, "component": "vm-guest-artifact", "release": version, "sourceCommit": commit, "platform": "linux/amd64",
             "rootfs": {}, "entries": entries, "enabledUnits": sorted({link.rsplit("/", 1)[1] for link in enabled(bodies)}),
             "sources": {}, "holderProfiles": 0, "imageMustAdd": [dict(need) for need in (NEEDS if needs is None else needs)]}
    tar = rootfs(entries, bodies)
    guest["rootfs"] = {"digest": digest(tar), "bytes": len(tar), "unpackAt": "/"}
    if change:
        change(guest)
    config = json.dumps(guest).encode()
    manifest = json.dumps({
        "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json", "artifactType": "application/vnd.relay.vm-guest.v1",
        "config": {"mediaType": "application/vnd.relay.vm-guest.manifest.v1+json", "digest": digest(config), "size": len(config)},
        "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar", "digest": digest(tar), "size": len(tar)},
                   {"mediaType": "application/vnd.relay.vm-guest.unpack.v1+python", "digest": digest(b"x"), "size": 1}],
        "annotations": {"org.opencontainers.image.revision": guest["sourceCommit"], "org.opencontainers.image.version": guest["release"]},
    }).encode()
    return [manifest, config, tar]


def write(directory, parts):
    """The directory `fetch` makes. Returns the digest a pull request would pin."""
    directory = pathlib.Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for name, data in zip(("manifest.json", "config.json", "rootfs.tar"), parts):
        (directory / name).write_bytes(data)
    return digest(parts[0])


def part(version, commit, agent, driver, runtime="9" * 64, managed=1):
    """What the installer of a release prints of a VM site. The manifest has only the members that something here reads."""
    number = version.removeprefix("v")
    return {"version": 1, "kind": "vm", "hubRelease": number, "minAgent": "0.1.0",
            "agentImage": {"ref": agent, "release": {"version": version, "commit": commit}}, "runtimeDigest": runtime,
            "runtime": {"manifest": {"version": number, "sourceCommit": commit, "supervisorConfig": {"terminal": {"harness": "pi", "managedPi": managed}}}},
            "turnDriver": {"contract": "relay.turn-driver/v1", "digest": driver},
            "template": {"instructionsDigest": "5" * 64, "harness": {"adapter": "pi", "adapterDigest": "6" * 64, "executableDigest": "7" * 64}}}


def contract(signer, line, agent):
    """Says in a COPY of the signing contract (scripts/relay-image-sign.py) what a release LINE signs: with the VM agent and its installer, or
    without them. The lines of the made-up releases are in none."""
    repositories = ("relay/worker-runtime-pi", *(("relay/vm-agent", "relay/vm-agent-install") if agent else ()), "relay/vm-guest")
    with open(signer, "a", encoding="utf-8", newline="\n") as file:
        file.write(f"\nSIGNED_REPOS_BY_LINE[{line}] = {repositories}\n")


def openssl(*args, data=None):
    return subprocess.run(["openssl", *args], input=data, capture_output=True, check=True, timeout=60).stdout


@functools.cache
def keys(number):
    private = openssl("genpkey", "-algorithm", "ed25519")
    return private, openssl("pkey", "-pubout", data=private).decode("ascii")


def owner(number=1):
    """(the private key, the public one as policy-public-key.pub has it) of a made-up owner, another one for each NUMBER."""
    return keys(number)  # `cache` takes a call without the number for another one than a call with it


def policy(epoch=4, by=1, **more):
    """policy.json as that owner signs it: Relay's form, and only the members that something here reads."""
    said = {"schema": "relay.standard-fleets/v1", "epoch": epoch, **more}
    with tempfile.TemporaryDirectory() as work:
        key, text = pathlib.Path(work, "key"), pathlib.Path(work, "text")
        key.write_bytes(owner(by)[0])
        text.write_bytes(b"relay.standard-fleets/v1\0" + json.dumps(said, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        signature = openssl("pkeyutl", "-sign", "-inkey", str(key), "-rawin", "-in", str(text))
    return json.dumps({"policy": said, "signature": signature.hex()}, indent=2) + "\n"


def seed(site, tenant, installation, profile):
    """The members that Relay's `vm seed` prints (its scripts/fleet-funding.ts, at its commit c3c8e7bc0) for a site file SITE with a local
    model only. The values are made up, but for those that come from SITE and the number that stands for no token limit."""
    return {"tenantId": tenant, "installationId": installation, "revision": 1, "leaseSeconds": 900, "maxLifetimeSeconds": 86400, "sizeProfile": profile,
            "templateId": "22222222-2222-4222-8222-222222222222", "templateDigest": "a" * 64, "inferenceDigest": "b" * 64,
            "runtimeDigest": site["release"]["runtimeDigest"], "runtimeImage": "registry.example.invalid/relay/worker@sha256:" + "c" * 64,
            "tokenLimit": 1000000000}


def hub_says(command, **_):
    """In the place of `docker run` of the hub's image with that program: it reads the two files that are mounted, and nothing else."""
    work = pathlib.Path(command[command.index("--volume") + 1].removesuffix(":/work:ro"))
    if not isinstance(json.loads((work / "connections.json").read_text(encoding="utf-8")), list):
        raise AssertionError("the Router's connections are not a list")
    said = seed(json.loads((work / "site.json").read_text(encoding="utf-8")), *command[-3:])
    return subprocess.CompletedProcess(command, 0, json.dumps(said, indent=2) + "\n", "")


if __name__ == "__main__":
    print(write(sys.argv[1], make()))
