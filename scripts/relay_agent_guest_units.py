#!/usr/bin/env python3
"""relay_agent_guest_units.py: the relay release the agent VM image is built from, pinned by ONE digest.

VM-per-agent provider (relay issue 1051). docs/runbooks/relay-agent-vm-image.md, "The relay release".
CI runs it (.gitea/workflows/relay-agent-site-render.yaml on a pull request, relay-agent-guest-units.yaml on main) and
the build VM does; nobody has to. It needs no credential.

    python3 scripts/relay_agent_guest_units.py check     [--artifact DIR]     nothing is stale
    python3 scripts/relay_agent_guest_units.py fetch     --into DIR           the pinned artifact, checked
    python3 scripts/relay_agent_guest_units.py signature --artifact DIR       it is signed, with one of the two keys
    python3 scripts/relay_agent_guest_units.py images    --artifact DIR       the same release's VM agent and installer, signed
    python3 scripts/relay_agent_guest_units.py running                        the two that RUN at the VM site are signed, whatever is pinned
    python3 scripts/relay_agent_guest_units.py agent     --into DIR           all of the four above for the newer release of the agent
                                                                             that vm-agent-pair.yaml names; nothing while it names none
    python3 scripts/relay_agent_guest_units.py render    --artifact DIR       write what follows from the digest
    python3 scripts/relay_agent_guest_units.py show      --artifact DIR       what is in it, for a review
    python3 scripts/relay_agent_guest_units.py unpack    --from FILE --into DIR   its files, for the image role
    python3 scripts/relay_agent_guest_units.py named     --commit ID --tag TAG    the release tag on that commit may be published

THE RULE IT HOLDS: one value is decided, by a reviewed pull request: `relay_agent_vm_build.relay_artifact` of
ansible/relay-agent-vm-image-inputs.yml, the digest of the release's guest artifact. It is in the release's receipt
(`deployment-images-<run>.json`, `vmGuest.image`). Everything else is a consequence of it, so nobody types or copies
it: `render` writes it between the GENERATED markers of the same file, from the artifact's own manifest: the release,
its commit, the digest and size of the root filesystem, which the Proxmox host downloads, the versions of the
harness programs whose screens the release's turn driver reads, which the image role installs, and the sha256 of the
parity probe, which the Jobs name to the guest and the guest compares before it runs it. The same command writes that
one into the Jobs' settings (kubernetes/apps/relay-agent-jobs/probe-config.yaml, `relay`), empty while nothing is pinned:
the probe Job then waits and the gate of R1 refuses. The block names the
digest it was computed from; a changed digest without a new `render` fails `check`, also where nothing else is at hand
(the offline check). While the digest is null everything is null, and the image role and the build seed refuse a null.

A GUEST IMAGE MAY BE OLDER THAN ITS AGENT, when a person has said yes to that pair (vm-agent-pair.yaml, which only the owner merges) and
the turn driver and the harness versions are the same in both signed artifacts (`one_guest`). Then no new VM image is built for a
release that changes nothing in the guest. A guest image that is newer than its agent is refused.

THE CONTRACT is the relay repository's deploy/vm-guest/README.md, "Guest artifact": one OCI manifest in
registry.chifor.me/relay/vm-guest whose config is the guest manifest, whose first layer is the root filesystem, one
plain tar, and whose second is an unpack program, which nothing here fetches or runs. No tag is read: a tag can be
moved. No hash of a single file is decided anywhere: the digest covers them all. relay holds a release to 25 files and 4
links (its deploy/vm-guest-artifact/allowlist.json; what may be in it was agreed in comments 209412 and 210051 of its
issue 1051, the second one for the probe).

THE TWO PROGRAMS OF THE SITE, relay/vm-agent and relay/vm-agent-install, belong to the same release and are not in the
artifact. `images` finds them for its release and commit, so nobody copies their digests either: a tag of the registry says
where to look, and the signature, which names the repository, the release and the commit, decides. WHETHER a release has them is
in the signing contract (SIGNED_REPOS_BY_LINE of scripts/relay-image-sign.py) and not in the registry: one that has to have them
and is listed without them is refused. It writes them beside the
artifact, where scripts/relay_agent_runtime.py `guest` reads them. Those are the pinned release's. What RUNS may be an older one
(vm-agent-release.yaml), so `running` asks for the signatures of the two images in that file by itself.

WHAT THE RELEASE SAYS OF A VM SITE (versions, the runtime's manifest and digest, the harness, the turn driver) is printed by the
installer's own command `release`, from the manifest in the release's Pi worker image (Relay's docs/runbooks/vm-agent.md, "The
release part"). `part` runs the two signed images for it, by their digests, without a network, a credential or a right, and writes
the answer beside the others.

ONLY `fetch`, `signature`, `images`, `part`, `agent` AND `running` REACH A NETWORK: that registry, without a credential. The relay repository is private, so
nothing here reads it or its forge. NO GUEST REACHES THE REGISTRY: the build VM gets the root filesystem as a disk,
which the Proxmox host downloaded by its digest, and `unpack` takes it only when its bytes are the pinned ones.

WHAT THE ARTIFACT HOLDS IS COMPARED WITH THE IMAGE ROLE (ansible/roles/relay_agent_vm/vars/main.yml): where it may put
a file, what it asks of the image (users, programs and their versions, harness programs, site values), the units the
role adds a drop-in to, and the two lines without which a guest does not come up. And the role has an npm lock for each
harness version the artifact names. An artifact that does not fit is refused, naming what differs.

FAIL CLOSED, and nothing is written then: the registry cannot be read; a digest, a size or an entry is not what the
manifest says; the artifact does not fit the role; it holds a private key; no signature verifies.

Exit status: 0 done, nothing stale; 1 a problem or a stale block; 2 wrong usage.
"""
import argparse
import hashlib
import http.client
import importlib.util
import io
import json
import pathlib
import re
import secrets
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
INPUTS = "ansible/relay-agent-vm-image-inputs.yml"
JOBS = "kubernetes/apps/relay-agent-jobs/probe-config.yaml"
# Where a commit says whether anything in it can build or start a VM (what_can_run).
IDENTITY, SITE, HOST_FACTS = (f"kubernetes/infra/relay-agent-identity/{name}.yaml" for name in ("identity", "site", "host-facts"))
GATE_JOB = "kubernetes/apps/relay-agent-jobs/r1-gate-job.yaml"
APPLIER_UNITS = tuple(f"kubernetes/apps/clusters/ai/relay-agent-iac-{name}.yaml" for name in ("sdn", "vm"))
PLANS = tuple(f"kubernetes/apps/relay-agent-iac/{name}.yaml" for name in ("sdn/terraform-sdn", "vm/terraform-template", "vm/terraform-pool"))
VNETS = "kubernetes/infra/relay-agent-sdn/vnets.yaml"  # `hosts`: the Proxmox hosts
SEED_STATE = "relay_agent_host_build_seed_state"
ROLE_VARS = "ansible/roles/relay_agent_vm/vars/main.yml"
ROLE_DEFAULTS = "ansible/roles/relay_agent_vm/defaults/main.yml"
ROLE_LOCKS = "ansible/roles/relay_agent_vm/files/npm"
# The estate's registry. Anyone may read it (ansible/roles/registry_zot, anonymousPolicy); only the relay
# repository's release job pushes below relay/, and only the operator's signer signs there.
REGISTRY = "https://registry.chifor.me"
REPOSITORY = "relay/vm-guest"
AGENT_IMAGES = ("relay/vm-agent", "relay/vm-agent-install")
RUNNING = "kubernetes/infra/relay-agent-identity/vm-agent-release.yaml"  # what runs at the VM site: scripts/relay_agent_runtime.py
RELEASE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
MANIFEST_TYPE = "application/vnd.oci.image.manifest.v1+json"
LAYOUT_TYPES = ("application/vnd.relay.vm-guest.v1", "application/vnd.relay.vm-guest.manifest.v1+json",
                "application/vnd.oci.image.layer.v1.tar", "application/vnd.relay.vm-guest.unpack.v1+python")
JSON_LIMIT, ROOTFS_LIMIT = 1024 * 1024, 256 * 1024 * 1024
# The files of a directory that `fetch` made.
FETCHED = ("manifest.json", "config.json", "rootfs.tar")
IMAGES = "images.json"  # what `images` adds
PART = "release-part.json"  # what `part` adds
WORKER_IMAGE, WORKER_MANIFEST = "relay/worker-runtime-pi", "/etc/relay/worker-runtime-manifest.json"
TURN_DRIVER = "/opt/relay/runtime/fleet-devvm.mjs"
PART_MEMBERS = {"version", "kind", "hubRelease", "minAgent", "agentImage", "runtimeDigest", "runtime", "turnDriver", "template"}
SEALED = ("docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
          "--user", "65532:65532", "--memory", "1g", "--pids-limit", "256")
LIMIT = 300  # seconds for one container
RELEASE_KEY = "relay_agent_vm_relay_release"
FIELDS = ("version", "commit", "artifact", "rootfs", "rootfs_bytes", "harness", "probe")
NO_RELEASE = dict.fromkeys(FIELDS)
BEGIN = "# BEGIN GENERATED by scripts/relay_agent_guest_units.py: do not edit; CI writes it for the relay_artifact above"
END = "# END GENERATED"
COMMIT = re.compile(r"[0-9a-f]{40}")
# The program that checks an agent VM, a bundle of the release. The image role names the same path.
PROBE = "/opt/relay/guest/fleet-parity-probe.mjs"
# The version of a harness program: npm would take a range or a tag as well, and an image is built from neither.
EXACT = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# An agent in the guest image of an older release: a file of its own, so that a person reads both releases and says yes to them.
PAIR = "kubernetes/infra/relay-agent-identity/vm-agent-pair.yaml"
FILES = re.compile(r"none|/[\w./@+-]+(, /[\w./@+-]+)*")
PAIR_SHAPES = {"guest_release": RELEASE, "guest_artifact": DIGEST, "agent_release": RELEASE, "agent_commit": COMMIT, "agent_artifact": DIGEST,
               "differs": FILES}
PAIR_HEADER = """\
# GENERATED: the pull request relay-agent/relay-release writes it (scripts/relay_agent_relay_release.py), and nobody edits it.
# AGENTS OF A NEWER RELAY RELEASE IN THE VM IMAGE OF AN OLDER ONE (docs/runbooks/relay-agent-runtime.md, "An agent that is newer than
# its image"). `guest_release` with its `guest_artifact` is the older one, whose VM image stays. MERGING THIS IS THE YES TO EXACTLY THESE
# TWO: the turn driver and the harness versions of both signed guest artifacts were compared when this was proposed, and CI does it again
# while the pin is the older one. Afterwards CI compares the values here, both digests too, with those of the release that runs, and reads
# no artifact. The VM agent, its installer and the hub are of one release as always. `differs` names every file of the guest that is not the
# same in both. The connector (relay-connector) is one of them at every release, because it carries its release's version: with this pair,
# the hub is told the older one's.
# Every value null: the image is of the agent's release too, and any other pair is refused.
"""
CONNECTOR = "/opt/relay/bin/relay-connector"
BY_CI = ("CI renders this on the pull request that changes relay_artifact and prints the patch "
         "(.gitea/workflows/relay-agent-site-render.yaml): do not edit it by hand")

# ---- where a release may put something, and what a guest does not come up without ----
UNITS, WANTS = "/usr/lib/systemd/system", "/etc/systemd/system"
PRESET = "/usr/lib/systemd/system-preset/00-relay-guest.preset"
LINES = (
    ("/usr/lib/tmpfiles.d/relay-guest.conf", r"(?m)^d /run/relay/router\s",
     "makes no /run/relay/router: the sandbox of the redemption needs it before the unit starts"),
    (UNITS + "/workspace.mount", r"(?m)^Options=(.*,)?nofail(,|$)",
     "is not `nofail`: its order then goes round in a circle and systemd drops a unit of the boot"),
    (PRESET, r"\A(\s*[#;].*\n|\s*\n)*disable \*\n(\s*[#;].*\n|\s*\n)*\Z",
     "does not say `disable *` and nothing else: a first boot would enable units nobody chose"),
)
# A key with a body. The header alone is also in a program that reads keys.
PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----\s+[A-Za-z0-9+/=]{16}")

# ---- the signature (docs/runbooks/relay-image-signing.md) ----
SIGNER = "scripts/relay-image-sign.py"
PUBLIC_KEYS = ("docs/keys/relay-image-signing.pub", "docs/keys/relay-image-signing-standby.pub")


class Problem(Exception):
    """Something is not as this tool expects it. The message says what; nothing was written."""


class Missing(Problem):
    """The registry does not have it."""


class Unsigned(Problem):
    """It is published, and nobody has signed it yet."""


# ---- the guest artifact of a release ----

def sha256(data):
    return hashlib.sha256(data).hexdigest()


def rootfs(data):
    """([entry], {path: bytes}) of the root filesystem tar: the entries as a guest manifest has them, in the tar's
    order, and the content of the files."""
    entries, files = [], {}
    kinds = {tarfile.REGTYPE: "file", tarfile.SYMTYPE: "link", tarfile.DIRTYPE: "directory"}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
            for member in tar:
                kind = kinds.get(member.type)
                one = {"path": "/" + member.name.rstrip("/"), "type": kind, "mode": f"{member.mode:04o}",
                       "owner": "root:root" if (member.uid, member.gid) == (0, 0) else f"{member.uid}:{member.gid}"}
                if kind == "file":
                    body = tar.extractfile(member).read()
                    files[one["path"]] = body
                    one.update(sha256=sha256(body), bytes=len(body))
                elif kind == "link":
                    one["target"] = member.linkname
                entries.append(one)
    except (tarfile.TarError, EOFError, OSError, ValueError) as error:
        raise Problem(f"the root filesystem of the guest artifact is no plain tar ({type(error).__name__})") from None
    paths = [one["path"] for one in entries]
    if len(set(paths)) != len(paths) or any(part in ("", ".", "..") for path in paths for part in path[1:].split("/")):
        raise Problem("the guest artifact names a path twice, or one that is not plain")
    return entries, files


class Artifact:
    """The guest artifact of one relay release, from a directory `fetch` made. Everything is checked against the
    digests of its manifest before any of it is used."""

    def __init__(self, directory):
        directory = pathlib.Path(directory)
        try:
            manifest, config, self.rootfs = ((directory / name).read_bytes() for name in FETCHED)
        except OSError as error:
            raise Problem(f"{directory} is not what `fetch` makes: {type(error).__name__}") from None
        self.digest = "sha256:" + sha256(manifest)
        try:
            described, layer, notes = self.describes(manifest)
            for what, blob, data in (("guest manifest", described, config), ("root filesystem", layer, self.rootfs)):
                if (blob["digest"], blob["size"]) != ("sha256:" + sha256(data), len(data)):
                    raise Problem(f"the {what} of the guest artifact is not the one its manifest names")
            guest = json.loads(config)
            self.version, self.commit = guest["release"], guest["sourceCommit"]
            if ((guest["version"], guest["component"], guest["platform"]) != (1, "vm-guest-artifact", "linux/amd64")
                    or not RELEASE.fullmatch(self.version) or not COMMIT.fullmatch(self.commit)
                    or notes != (self.version, self.commit) or guest["holderProfiles"] != 0
                    or guest["rootfs"] != {"digest": layer["digest"], "bytes": layer["size"], "unpackAt": "/"}):
                raise Problem("the guest manifest of the artifact is not of the kind this tool knows")
            entries, self.files = rootfs(self.rootfs)
            if entries != [{k: v for k, v in entry.items() if k != "from"} for entry in guest["entries"]]:
                raise Problem("the root filesystem of the guest artifact does not hold what its guest manifest says")
            self.entries = {entry["path"]: entry for entry in entries}
            self.enabled, self.must_add = guest["enabledUnits"], guest["imageMustAdd"]
            self.harness = {name: version for need in self.must_add for name, version in sorted(need.get("screensOf", {}).items())}
        except (AttributeError, KeyError, TypeError, ValueError, IndexError) as error:
            raise Problem(f"the guest artifact is not of the shape this tool knows ({type(error).__name__})") from None

    @staticmethod
    def describes(manifest):
        """(the descriptor of the guest manifest, the one of the root filesystem, (release, commit) as the artifact's
        annotations say them) of the artifact's manifest."""
        document = json.loads(manifest)
        config, layers = document["config"], document["layers"]
        types = (document["artifactType"], config["mediaType"], *(layer["mediaType"] for layer in layers))
        if (document["schemaVersion"], document["mediaType"]) != (2, MANIFEST_TYPE) or types != LAYOUT_TYPES:
            raise Problem("it is no guest artifact of a relay release")
        notes = document["annotations"]
        return config, layers[0], (notes["org.opencontainers.image.version"], notes["org.opencontainers.image.revision"])

    def release(self):
        """What `render` writes."""
        probe = {"path": PROBE, "sha256": "sha256:" + sha256(self.files[PROBE])}
        return dict(zip(FIELDS, (self.version, self.commit, self.digest, "sha256:" + sha256(self.rootfs), len(self.rootfs),
                                 self.harness, probe)))


# ---- whether it fits the image role ----

def same(what, role, theirs):
    """Refuses, by name, two {name: value} that differ."""
    said = [f"{text} {', '.join(some)}" for text, some in (
        ("the role lists and the release has not:", sorted(set(role) - set(theirs))),
        ("the release has and the role does not list:", sorted(set(theirs) - set(role))),
        ("not the same on both sides:", sorted(f"{n} (role {role[n]}, release {theirs[n]})" for n in set(role) & set(theirs)
                                               if role[n] != theirs[n]))) if some]
    if said:
        raise Problem(f"the release and {ROLE_VARS} do not name the same {what}; {'; '.join(said)}")


def check_places(artifact, role):
    """Every entry is where a release may put something, with a mode it may have."""
    places, left_out = role["relay_agent_vm_release_places"], role["relay_agent_vm_release_not_installed"]
    above = {"/".join(place.split("/")[:depth]) for place in (*places, WANTS, *(path.rsplit("/", 1)[0] for path in left_out))
             for depth in range(2, place.count("/") + 2)}
    for path, entry in artifact.entries.items():
        parent, name = path.rsplit("/", 1)
        wants = re.fullmatch(re.escape(WANTS) + r"/[a-z0-9-]+\.target\.wants", parent)
        if entry["type"] == "directory":
            fine = entry["mode"] == "0755" and (path in above or re.fullmatch(re.escape(WANTS) + r"/[a-z0-9-]+\.target\.wants", path))
        elif entry["type"] == "file":
            fine = path in left_out or (parent in places and entry["mode"] == ("0755" if parent.endswith("/bin") else entry["mode"])
                                        and entry["mode"] in ("0755", "0644"))
        elif wants:
            fine = entry["target"] == f"{UNITS}/{name}" and entry["target"] in artifact.files
        else:
            target = artifact.entries.get(entry.get("target"), {})
            fine = entry["type"] == "link" and parent.endswith("/bin") and parent in places and (
                target.get("type"), target.get("mode")) == ("file", "0755")
        if not fine or entry["owner"] != "root:root":
            raise Problem(f"the release has {entry['type']} {path} ({entry['mode']}, {entry['owner']}"
                          + (f", to {entry['target']}" if entry["type"] == "link" else "") + "), which the image role does not take")
    gone = sorted(path for path in left_out if path not in artifact.entries)
    if gone:
        raise Problem(f"the release has no {', '.join(gone)}")


def check_units(artifact, role):
    """The units enable what they ask for and nothing else; the role's own drop-ins have their units; the lines."""
    asked, linked = {}, {}
    for path, body in artifact.files.items():
        if path.startswith("/usr/lib/") and b"\r" in body:
            raise Problem(f"{path} of the release has a CR: a guest file has LF line endings")
        if path.startswith(UNITS + "/"):
            for target in re.findall(r"(?m)^(?:WantedBy|RequiredBy)=(.*?)\s*$", body.decode("utf-8", "replace")):
                asked[f"{path.rsplit('/', 1)[1]} in {target}"] = "enabled"
    for path in artifact.entries:
        if path.startswith(WANTS + "/") and artifact.entries[path]["type"] == "link":
            target, unit = path[len(WANTS) + 1:].split("/")
            linked[f"{unit} in {target.removesuffix('.wants')}"] = "enabled"
    if asked != linked or sorted(artifact.enabled) != sorted(name.split(" ")[0] for name in linked):
        raise Problem(f"the release enables {', '.join(sorted(linked)) or 'nothing'}, its units ask for "
                      f"{', '.join(sorted(asked)) or 'nothing'}, and its manifest names {', '.join(sorted(map(str, artifact.enabled))) or 'none'}")
    for unit in role["relay_agent_vm_harness_units"]:
        if f"{UNITS}/{unit}" not in artifact.files:
            raise Problem(f"the release has no {unit}, which the image role writes a drop-in for (relay_agent_vm_harness_units)")
    if PROBE not in artifact.files or role["relay_agent_vm_probe_program"] != PROBE:
        raise Problem(f"the release has no {PROBE}, or the image role runs another file as the parity probe")
    for path, pattern, why in LINES:
        if not re.search(pattern, artifact.files.get(path, b"").decode("utf-8", "replace")):
            raise Problem(f"{path} of the release {why}")


def check_needs(artifact, role, defaults):
    """What the release asks of the image is what the role provides. A kind not known here is refused."""
    users, programs, packages, services, harness, versions, site = {}, {}, {}, {}, {}, {}, {}
    for need in artifact.must_add:
        kind = need["kind"]
        if kind == "user":
            users[need["name"]] = need["group"]
        elif kind == "program":
            programs[need["path"]] = need.get("minimumVersion", "any version")
        elif kind == "package":
            packages[need["name"]] = "installed"
        elif kind == "service":
            data = need["dataRoot"]
            services[need["name"]] = f"data on the {data['on']}, not below {data['notBelow']}"
        elif kind == "programs":
            harness.update({name: " ".join(need["in"]) for name in need["names"]})
            versions.update({name: need["minimumVersion"] for name in need["names"] if "minimumVersion" in need})
        elif kind == "site":
            site[need["name"]] = need.get("path", "no place")
        else:
            raise Problem(f"the release asks for a {kind!r}, which this tool does not know")
    dirs = " ".join(role["relay_agent_vm_harness_program_dirs"])
    taken = {name for group in role["relay_agent_vm_tool_groups"].values() for name in group}
    same("users", {defaults["relay_agent_vm_user"]: defaults["relay_agent_vm_group"]}, users)
    same("programs of the image", {p["path"]: p.get("minimum", "any version") for p in role["relay_agent_vm_guest_programs"]}, programs)
    workspace, cache = defaults["relay_agent_vm_workspace_mount"], defaults["relay_agent_vm_cache_mount"]
    if f"{cache}/".startswith(f"{workspace}/"):
        raise Problem(f"Docker's data is below {cache}, which is in the workspace: the release's probe could not read it")
    same("services", {"docker": f"data on the {'cache' if defaults['relay_agent_vm_cache_disk'] else 'root'} disk, not below {workspace}"},
         services)
    search = {p["name"]: p.get("minimum", "any version") for p in role["relay_agent_vm_search_programs"]}
    same("harness programs", dict.fromkeys((*role["relay_agent_vm_harness_programs"], *search), dirs), harness)
    # Where the release names one: fd has a version there since Pi's search asks for it. `screensOf` is not this: it is exact.
    same("least versions of the harness programs", {name: search.get(name, "any version") for name in versions}, versions)
    unnamed = sorted(set(role["relay_agent_vm_harness_from_release"]) - set(artifact.harness))
    strange = sorted(f"{name} {version}" for name, version in artifact.harness.items()
                     if name not in role["relay_agent_vm_harness_tools"] or not EXACT.fullmatch(str(version)))
    if unnamed or strange:
        raise Problem("the image installs the harness versions whose screens the release's turn driver reads (screensOf); "
                      f"not named: {', '.join(unnamed) or 'none'}; no program of the role, or no exact version: {', '.join(strange) or 'none'}")
    same("packages of the image", {name: "installed" for name in packages if name in taken}, packages)
    same("site content", {name: one["path"] for name, one in role["relay_agent_vm_guest_site_content"].items()}, site)


def check_locks(root, artifact, role):
    """Each harness version the release names has its npm lock in the image role, or the build would stop at it."""
    missing = [f"{ROLE_LOCKS}/{role['relay_agent_vm_harness_tools'][name]}/{version}" for name, version in sorted(artifact.harness.items())
               if not (root / ROLE_LOCKS / role["relay_agent_vm_harness_tools"][name] / version / "package-lock.json").is_file()]
    if missing:
        raise Problem(f"no npm lock for a harness version of the release: {', '.join(missing)}. "
                      "scripts/relay-agent-vm-npm-lock.sh makes it; it belongs in the pull request that pins the release")


def check_fits(root, artifact):
    role, defaults = load(root, ROLE_VARS), load(root, ROLE_DEFAULTS)
    try:
        check_places(artifact, role)
        check_units(artifact, role)
        check_needs(artifact, role, defaults)
        check_locks(root, artifact, role)
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise Problem(f"a list of the release or of {ROLE_VARS} is not of the shape this tool knows ({type(error).__name__})") from None
    keys = sorted(path for path, body in artifact.files.items() if PRIVATE_KEY.search(body))
    if keys:
        raise Problem(f"the release holds a private key in {', '.join(keys)}: anyone can read it. Do not pin it, and tell the relay maintainers")


# ---- the registry ----

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def get(path, limit, repository=REPOSITORY):
    """The body the registry serves below a repository. No credential, no proxy, no redirect, no more than `limit`."""
    opener = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
    request = urllib.request.Request(f"{REGISTRY}/v2/{repository}/{path}", headers={"Accept": MANIFEST_TYPE + ", */*;q=0.1"})
    try:
        with opener.open(request, timeout=60) as answer:
            data, more = answer.read(limit + 1), any(answer.headers.get_all("Link", []))
    except urllib.error.HTTPError as error:
        kind = Missing if error.code == 404 else Problem
        raise kind(f"the registry {REGISTRY} could not be read: HTTP {error.code} for {repository}/{path}") from None
    except (OSError, http.client.HTTPException) as error:
        raise Problem(f"the registry {REGISTRY} could not be read: {type(getattr(error, 'reason', error)).__name__}") from None
    if len(data) > limit:
        raise Problem(f"{path} of {repository} is larger than it may be")
    if more and path == "tags/list":  # so a registry names the next page, and only when this one is not the whole list
        raise Problem(f"{path} of {repository} is not the whole list: the registry names more")
    return data


def tags(repository):
    """The names of a repository's tags; none when there is no such repository. A name says where to look, never what is there."""
    try:
        found = json.loads(get("tags/list", JSON_LIMIT, repository))["tags"]
        return [tag for tag in found or [] if isinstance(tag, str)]
    except Missing:
        return []
    except (KeyError, TypeError, ValueError):
        raise Problem(f"the registry's list of tags of {repository} is none") from None


def platform_digest(repository, tag):
    """The digest of the linux/amd64 image a tag names, which is what the release signs: a tag may name an index."""
    body = get("manifests/" + tag, JSON_LIMIT, repository)
    try:
        document = json.loads(body)
        if "manifests" not in document.keys():
            return "sha256:" + sha256(body)
        (digest,) = [one["digest"] for one in document["manifests"]
                     if (one["platform"]["os"], one["platform"]["architecture"], one["platform"].get("variant")) == ("linux", "amd64", None)]
    except (AttributeError, KeyError, TypeError, ValueError):
        raise Problem(f"{repository}:{tag} names no single linux/amd64 image") from None
    if not DIGEST.fullmatch(str(digest)):
        raise Problem(f"{repository}:{tag} names no single linux/amd64 image")
    return digest


def checked(path, digest, limit):
    """What the registry serves at `path`, which must have the digest."""
    data = get(path, limit)
    if "sha256:" + sha256(data) != digest:
        raise Problem(f"{digest} of {REPOSITORY} is not what the registry served")
    return data


def blob(described, limit):
    """The blob a descriptor names, checked against it."""
    digest, size = described["digest"], described["size"]
    if not DIGEST.fullmatch(str(digest)) or type(size) is not int or not 0 < size <= limit:
        raise Problem(f"a manifest of {REPOSITORY} has a descriptor that is none")
    data = checked("blobs/" + digest, digest, size)
    if len(data) != size:
        raise Problem(f"{digest} of {REPOSITORY} is not what the registry served")
    return data


# ---- this repository's side ----

def load(root, rel):
    try:
        value = yaml.safe_load((pathlib.Path(root) / rel).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise Problem(f"{rel} cannot be read: {type(error).__name__}") from None
    if not isinstance(value, dict):
        raise Problem(f"{rel} is not a mapping")
    return value


def named(root, commit):
    """relay_artifact as COMMIT of the clone `root` has it: what an image built from that commit is made of. None while it
    is not decided there."""
    done = subprocess.run(["git", "-C", str(root), "show", f"{commit}:{INPUTS}"], capture_output=True, check=False)
    try:
        document = yaml.safe_load(done.stdout.decode("utf-8")) if done.returncode == 0 else None
    except (UnicodeDecodeError, yaml.YAMLError):
        document = None
    if not isinstance(document, dict):
        raise Problem(f"{INPUTS} cannot be read at commit {commit}")
    return digest_of(document)


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False)


def committed(root, commit, path, kind=None):
    """The YAML mapping PATH holds at COMMIT; with KIND, the one object of that kind in it."""
    done = git(root, "show", f"{commit}:{path}")
    try:
        documents = [doc for doc in yaml.safe_load_all(done.stdout.decode("utf-8")) if doc] if done.returncode == 0 else []
    except (UnicodeDecodeError, yaml.YAMLError):
        documents = []
    documents = [doc for doc in documents if isinstance(doc, dict) and kind in (None, doc.get("kind"))]
    if len(documents) != 1:
        raise Problem(f"{path} cannot be read at commit {commit}")
    return documents[0]


def what_can_run(root, commit):
    """What in COMMIT can build or start a VM, or leads to one; [] when nothing does. A value that is missing counts as set."""
    def value(document, *keys):
        for key in keys:
            document = document.get(key) if isinstance(document, dict) else None
        return document

    runs, found = value(committed(root, commit, SITE), "runs"), []
    if value(runs, "gate") != "unset" or not str(value(runs, "gate_image")).startswith("registry.invalid/"):
        found.append("the run of the gate is set")
    if value(committed(root, commit, GATE_JOB, "Job"), "spec", "suspend") is not True:
        found.append("the Job of the gate is not suspended")
    if value(committed(root, commit, HOST_FACTS), "image_release_tag") != "":
        found.append("the release of an image is recorded")
    found += [f"{path} is not suspended" for path in APPLIER_UNITS
              if value(committed(root, commit, path, "Kustomization"), "spec", "suspend") is not True]
    found += [f"{path} holds an approval" for path in PLANS
              if value(committed(root, commit, path, "Terraform"), "spec", "approvePlan") != ""]
    hosts = value(committed(root, commit, VNETS), "hosts")
    if not isinstance(hosts, dict) or not hosts:
        raise Problem(f"{VNETS} names no host at commit {commit}")
    seeds = {name: committed(root, commit, name).get(SEED_STATE) for name in (f"ansible/host_vars/{host}.yml" for host in hosts)}
    return found + [f"{name} writes or removes a build seed" for name, state in sorted(seeds.items()) if state != "off"]


def images_before(root, commit, tag):
    """The releases before TAG that name a relay release: from the first of them on, a host may hold a seed. The tag of a
    signature counts too: it still names its commit when the release tag beside it was deleted or moved. A new prefix in
    `tag_pattern` is not looked at, because the hosts keep the pattern that the owner bootstrap wrote on them. The answer
    rests on the tags of this clone: a release whose tag and signature tag are both gone is not seen. Only the owner can
    delete a release tag, and the runbook leaves tags alone. Each release is named once, by its own tag where that says it."""
    text = (committed(root, commit, IDENTITY).get("host_pull") or {}).get("tag_pattern")
    try:
        pattern = re.compile(text) if isinstance(text, str) else None
    except re.error:
        pattern = None
    if pattern is None or pattern.groups != 1:
        raise Problem(f"host_pull.tag_pattern of {IDENTITY} at commit {commit} is no regular expression with exactly one group, "
                      "the number of the release")
    releases = [(int(match[1]), name) for name in git(root, "tag", "--list").stdout.decode("utf-8").split()
                for match in [pattern.fullmatch(name.removesuffix(".sig"))] if match]
    own = next((number for number, name in releases if name == tag), None)
    if own is None:
        raise Problem(f"{tag} is no release tag of this clone")
    had = {}
    for number, name in sorted(releases):  # the signature's name sorts behind the release's
        if number < own and number not in had and named(root, f"refs/tags/{name}") is not None:
            had[number] = name
    return list(had.values())


def pinned(root):
    """relay_artifact of the inputs file, or None while it is not decided."""
    return digest_of(load(root, INPUTS))


def digest_of(document):
    build = document.get("relay_agent_vm_build")
    digest = build.get("relay_artifact", "") if isinstance(build, dict) else ""
    if digest is not None and not (isinstance(digest, str) and DIGEST.fullmatch(digest)):
        raise Problem(f"{INPUTS}: relay_agent_vm_build.relay_artifact is neither null nor `sha256:` and 64 hex digits")
    return digest


def pinned_artifact(root, directory, digest=None):
    """The artifact in `directory`, which must be the pinned one, or the one of DIGEST."""
    where, artifact = PAIR if digest else INPUTS, Artifact(directory)
    digest = digest or pinned(root)
    if artifact.digest != digest:
        raise Problem(f"{directory} holds the guest artifact {artifact.digest}, and {where} pins {digest or 'none'}")
    return artifact


def pair(root):
    """vm-agent-pair.yaml, or None while the agent and its guest image are of one release."""
    found = load(root, PAIR)
    if set(found) != set(PAIR_SHAPES):
        raise Problem(f"{PAIR}: expected exactly {', '.join(PAIR_SHAPES)}")
    if set(found.values()) == {None}:
        return None
    wrong = [name for name, shape in PAIR_SHAPES.items() if not (isinstance(found[name], str) and shape.fullmatch(found[name]))]
    if wrong:
        raise Problem(f"{PAIR}: {', '.join(wrong)} is not of its form. The file is one pair or none; nobody edits it")
    guest, agent = (tuple(map(int, RELEASE.fullmatch(found[name]).groups())) for name in ("guest_release", "agent_release"))
    if guest >= agent:
        raise Problem(f"{PAIR}: a guest image of relay {found['guest_release']} with an agent of {found['agent_release']}. A guest image may be of "
                      "an older release than its agent, never of a newer one, and of the same one it needs no pair")
    return found


def pair_of_the_pin(root):
    """The pair, when its guest is the pinned one, by the release and the artifact. An older pair may still run while the pin has gone on, and a
    second artifact of the same release is another pin."""
    found, release = pair(root), load(root, INPUTS).get(RELEASE_KEY)
    return found if found and isinstance(release, dict) and (found["guest_release"], found["guest_artifact"]) == (
        release.get("version"), release.get("artifact")) else None


def pair_text(found=None):
    return PAIR_HEADER + yaml.safe_dump({name: found and found[name] for name in PAIR_SHAPES}, sort_keys=False, width=10**9)


def one_guest(guest, agent):
    """Refuses two artifacts whose guests are not the same for an agent; -> `differs`: the files that differ all the same."""
    if turn_driver(guest) != turn_driver(agent):
        raise Problem(f"the turn driver in the guest artifact of relay {guest.version} is not the one of relay {agent.version}: an agent of "
                      "the newer release needs a VM image of it")
    if guest.harness != agent.harness:
        raise Problem(f"relay {guest.version} has the harness {written(guest.harness)} in the guest, and {agent.version} has "
                      f"{written(agent.harness)}: an agent of the newer release needs a VM image of it")
    return ", ".join(sorted(path for path in {**guest.entries, **agent.entries} if guest.entries.get(path) != agent.entries.get(path))) or "none"


def written(value):
    """A value of the block as YAML."""
    if isinstance(value, dict):
        return "{" + ", ".join(f"{name}: {value[name]}" for name in sorted(value)) + "}"
    return "null" if value is None else str(value)


def block(release):
    """The generated block, markers included."""
    lines = [BEGIN, f"# relay artifact: {release['artifact'] or 'none'}", RELEASE_KEY + ":"]
    lines += [f"  {name}: {written(release[name])}" for name in FIELDS]
    return "\n".join(lines + [END]) + "\n"


def well_formed(release, digest):
    """True when the block is what `render` writes for some artifact with that digest."""
    return (isinstance(release, dict) and list(release) == list(FIELDS) and release["artifact"] == digest
            and bool(RELEASE.fullmatch(str(release["version"]))) and bool(COMMIT.fullmatch(str(release["commit"])))
            and bool(DIGEST.fullmatch(str(release["rootfs"])))
            and type(release["rootfs_bytes"]) is int and 0 < release["rootfs_bytes"] <= ROOTFS_LIMIT
            and isinstance(release["harness"], dict) and bool(release["harness"])
            and all(re.fullmatch(r"[a-z][a-z0-9-]*", str(name)) and EXACT.fullmatch(str(version))
                    for name, version in release["harness"].items())
            and isinstance(release["probe"], dict) and list(release["probe"]) == ["path", "sha256"]
            and release["probe"]["path"] == PROBE and bool(DIGEST.fullmatch(str(release["probe"]["sha256"]))))


def split(root):
    """(text before the block, the block, text after it) of the inputs file."""
    path = pathlib.Path(root) / INPUTS
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Problem(f"{INPUTS} cannot be read: {type(error).__name__}") from None
    # Two END lines one after the other are two, and the words at the end of another line are no marker.
    begin, end = ([found.start() for found in re.finditer(re.escape(mark + "\n"), text)] for mark in (BEGIN, END))
    if len(begin) != 1 or len(end) != 1 or any(at and text[at - 1] != "\n" for at in begin + end):
        raise Problem(f"{INPUTS}: the GENERATED markers are missing or not there exactly once, each on a line of its own")
    if end < begin:
        raise Problem(f"{INPUTS}: the END marker is above the BEGIN marker")
    before, inside, after = text[:begin[0]], text[begin[0] + len(BEGIN) + 1:end[0]], text[end[0] + len(END) + 1:]
    # Read as YAML and not by a pattern: a key in quotes, or with a blank before its colon, is the same key.
    try:
        outside = yaml.safe_load(before + after)
    except yaml.YAMLError:
        outside = None
    if not isinstance(outside, dict) or list(outside) != ["relay_agent_vm_build"]:
        raise Problem(f"{INPUTS}: something besides relay_agent_vm_build is also set outside the GENERATED markers")
    return before, BEGIN + "\n" + inside + END + "\n", after


def jobs_text(root, release):
    """(the Jobs' settings as they are, the same with the probe pin of `release`). Without the file there are no Jobs."""
    try:
        text = (pathlib.Path(root) / JOBS).read_bytes().decode("utf-8")
    except FileNotFoundError:
        return "", ""
    except (OSError, UnicodeDecodeError) as error:
        raise Problem(f"{JOBS} cannot be read: {type(error).__name__}") from None
    probe, want = release["probe"] or {}, text
    for key, value in (("probe_commit", release["commit"]), ("probe_path", probe.get("path")),
                       ("probe_sha256", (probe.get("sha256") or "").removeprefix("sha256:"))):
        line = re.compile(rf'(?m)^( *"{key}": ")[^"\n]*(",?)$')
        if len(line.findall(want)) != 1:
            raise Problem(f"{JOBS}: expected exactly one line that sets \"{key}\"")
        want = line.sub(lambda m: m.group(1) + (value or "") + m.group(2), want)
    return text, want


# ---- the commands ----

def said_as_a_whole(root, release):
    """Refuses a file that does not say `release`, which its block says: every other reader takes the whole file."""
    if load(root, INPUTS).get(RELEASE_KEY) != release:
        raise Problem(f"{INPUTS}: {RELEASE_KEY} of the whole file is not what the block says")


def check(root, directory):
    """(the lines that say what is stale, the line that says what was compared)."""
    digest, (_, have, _) = pinned(root), split(root)
    if digest is None:
        jobs, want = jobs_text(root, NO_RELEASE)
        stale = [f"{INPUTS}: relay_artifact is null, so the whole block must be"] if have != block(NO_RELEASE) else []
        if not stale:
            said_as_a_whole(root, NO_RELEASE)
        if jobs != want:
            stale.append(f"{JOBS}: relay_artifact is null, so the probe's pin must be empty")
        return stale, "no relay release is pinned"
    if directory is not None:
        artifact = pinned_artifact(root, directory)
        check_fits(root, artifact)
        if have != block(artifact.release()):
            return [f"{INPUTS}: the block is not what the guest artifact {digest} says"], ""
    try:
        release = yaml.safe_load(have)[RELEASE_KEY]
    except (yaml.YAMLError, KeyError, TypeError):
        release = None
    if not well_formed(release, digest) or have != block(release):
        return [f"{INPUTS}: the block was not computed for the guest artifact {digest}"], ""
    said_as_a_whole(root, release)
    jobs, want = jobs_text(root, release)
    if jobs != want:
        return [f"{JOBS}: the probe's pin is not the one of the block in {INPUTS}"], ""
    return [], f"relay {release['version']}, commit {release['commit'][:10]}, is pinned by {digest}" + (
        "" if directory is not None else "; NOT compared with the artifact (no --artifact)")


def render(root, directory):
    """Writes the block, and the probe's pin for the Jobs. Returns True when a file changed."""
    digest, (before, have, after) = pinned(root), split(root)
    if digest is not None and directory is None:
        raise Problem("render needs --artifact, the pinned guest artifact as `fetch` made it")
    release = NO_RELEASE
    if digest is not None:
        artifact = pinned_artifact(root, directory)
        check_fits(root, artifact)
        release = artifact.release()
    want, (jobs, jobs_want) = block(release), jobs_text(root, release)
    if (want, jobs_want) == (have, jobs):
        return False
    (pathlib.Path(root) / INPUTS).write_bytes((before + want + after).encode("utf-8"))
    if jobs_want != jobs:
        (pathlib.Path(root) / JOBS).write_bytes(jobs_want.encode("utf-8"))
    return True


def fetch(root, into, digest=None):
    """Puts the pinned guest artifact, or the one of DIGEST, into `into`. Returns what was done."""
    digest, into = digest or pinned(root), pathlib.Path(into)
    if digest is None:
        return "no relay release is pinned: nothing was fetched"
    if into.exists():
        raise Problem(f"{into} exists: name a directory that does not")
    try:
        manifest = checked("manifests/" + digest, digest, JSON_LIMIT)
        described, layer, _ = Artifact.describes(manifest)
        parts = (manifest, blob(described, JSON_LIMIT), blob(layer, ROOTFS_LIMIT))
    except (AttributeError, KeyError, TypeError, ValueError, IndexError) as error:
        raise Problem(f"an answer of {REGISTRY} is not of the shape this tool knows ({type(error).__name__})") from None
    into.mkdir(parents=True)
    for name, data in zip(FETCHED, parts):
        (into / name).write_bytes(data)
    artifact = Artifact(into)
    return f"{digest} is the guest artifact of relay {artifact.version}, commit {artifact.commit}"


def of_the_signer(root, name):
    """A value of scripts/relay-image-sign.py, which says what the estate signs with, and what each release line signs."""
    spec = importlib.util.spec_from_file_location("relay_image_sign", pathlib.Path(root) / SIGNER)
    old, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # no cache file beside it: reading a checkout changes nothing in it
    try:
        signer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(signer)
        return getattr(signer, name)
    except (OSError, SyntaxError, AttributeError, ImportError) as error:
        raise Problem(f"{SIGNER} does not say {name} ({type(error).__name__})") from None
    finally:
        sys.dont_write_bytecode = old


def cosign_image(root):
    """The one cosign the estate signs with, by its digest."""
    return of_the_signer(root, "COSIGN_IMAGE")


def has_agent(root, version):
    """Whether this release has the two programs of a VM site. The signing contract says so, and the registry is not asked: one that lists
    neither of them would otherwise be a release without them."""
    signed = of_the_signer(root, "SIGNED_REPOS_BY_LINE").get(tuple(map(int, RELEASE.fullmatch(version).group(1, 2))), ())
    have = [name for name in AGENT_IMAGES if name in signed]
    if not signed or len(have) == 1:
        raise Problem(f"{SIGNER} does not say what relay {version} has to have: its release line signs {', '.join(have) or 'nothing'}")
    return bool(have)


# What the pinned cosign exits with when there is no signature, and when none of them is this key's with these claims. A registry
# that fails, a key file that is not there and everything else is 1, and Docker's own faults are 125 to 127 (measured with v2.6.5).
NOT_SIGNED = (10, 12)


def signing_key(root, repository, digest, version, commit):
    """The public key that verifies the signature of this image of this release, or None when neither does. A check that did not
    run says nothing about the image: it is a Problem, and nobody waits for a signature because of it."""
    host, reference = REGISTRY.split("//", 1)[1], f"{repository}@{digest}"
    for key in PUBLIC_KEYS:
        path = (pathlib.Path(root) / key).resolve()
        if not path.is_file():
            raise Problem(f"{key} is missing")
        # Anonymous, from a container that holds nothing but the public key. The annotations are the signer's: a
        # signature of another repository, release or commit is none of this one.
        done = run(["docker", "run", "--rm", "--mount", f"type=bind,source={path},target=/key.pub,readonly", cosign_image(root),
                    "verify", "--key", "/key.pub", "--insecure-ignore-tlog=true", "--offline=true", "--check-claims=true",
                    "-a", f"repo={repository}", "-a", f"version={version}", "-a", f"commit={commit}",
                    "-o", "json", f"{host}/{reference}"])
        if done.returncode == 0 and signed_digest(done.stdout) == digest:
            return key
        if done.returncode not in (0, *NOT_SIGNED):
            raise Problem(f"whether {reference} is signed could not be found out: cosign's container ended with exit {done.returncode}: "
                          f"{' '.join((done.stderr or '').split())[-300:]}")
    return None


def signature(root, directory, digest=None):
    """Verifies the signature of the pinned artifact, by the active key or by the standby one."""
    artifact = pinned_artifact(root, directory, digest)
    reference = f"{REPOSITORY}@{artifact.digest}"
    key = signing_key(root, REPOSITORY, artifact.digest, artifact.version, artifact.commit)
    if key is None:
        raise Unsigned(f"no signature of {reference} verifies with {' or '.join(PUBLIC_KEYS)} for relay {artifact.version}, commit "
                       f"{artifact.commit}: the operator signs a release after it is published (docs/runbooks/relay-image-signing.md)")
    return f"{reference} is signed: relay {artifact.version}, commit {artifact.commit[:10]}, {key}"


def signed_image(root, artifact, repository, prefix):
    """The digest of the one image of this repository that is signed for the artifact's release, among the tags that start with
    PREFIX. The release has one, so a list without such a tag is no answer. A build that nobody signed is not it."""
    built = {platform_digest(repository, tag) for tag in tags(repository) if tag.startswith(prefix)}
    if not built:
        raise Problem(f"the registry lists no image of {repository} from commit {artifact.commit}, and relay {artifact.version} has one")
    signed = [digest for digest in sorted(built) if signing_key(root, repository, digest, artifact.version, artifact.commit)]
    if len(signed) != 1:
        raise Unsigned(f"{len(signed)} of the {len(built)} images of {repository} from commit {artifact.commit} are signed for "
                       f"relay {artifact.version}, expected 1 (docs/runbooks/relay-image-signing.md)")
    return signed[0]


def images(root, directory, digest=None):
    """Writes images.json beside the pinned artifact: {repository: the digest of its image of the same release}, or null for
    both when that release has no VM agent."""
    artifact = pinned_artifact(root, directory, digest)
    has = has_agent(root, artifact.version)
    found = {name: signed_image(root, artifact, name, f"source-{artifact.commit}-") if has else None for name in AGENT_IMAGES}
    (pathlib.Path(directory) / IMAGES).write_bytes((json.dumps(found, indent=2) + "\n").encode())
    return f"relay {artifact.version}: " + ", ".join(f"{name} {digest or 'is not in it'}" for name, digest in found.items())


def agent_image(directory):
    """The digest of the VM agent's image that `images` wrote, or None for a release without one."""
    return json.loads((pathlib.Path(directory) / IMAGES).read_bytes())[AGENT_IMAGES[0]]


def running(root):
    """Verifies the signatures of the two images that run at the VM site, for the release and the commit that their file names."""
    try:
        release = yaml.safe_load((pathlib.Path(root) / RUNNING).read_text(encoding="utf-8"))
        images = [release["agent_image"], release["installer_image"]]
        version, commit = release["relay"]["version"], release["relay"]["commit"]
        if images == [None, None]:
            return "no release runs at the VM site"
        digests = [image.rpartition("@")[2] for image in images]
        if not (RELEASE.fullmatch(version) and COMMIT.fullmatch(commit) and all(DIGEST.fullmatch(digest) for digest in digests)
                and images == [reference(*one) for one in zip(AGENT_IMAGES, digests)]):
            raise ValueError
    except (OSError, yaml.YAMLError, AttributeError, KeyError, TypeError, ValueError) as error:
        raise Problem(f"{RUNNING} is not one release of the VM agent ({type(error).__name__})") from None
    for repository, digest in zip(AGENT_IMAGES, digests):
        if signing_key(root, repository, digest, version, commit) is None:
            raise Unsigned(f"{RUNNING}: {repository}@{digest} runs at the VM site, and no signature of it verifies for relay {version}, commit "
                           f"{commit}: the file is what the pull request relay-agent/vm-image writes, and nobody edits it")
    return f"the two images that run at the VM site are signed: relay {version}, commit {commit[:10]}"


def reference(repository, digest):
    return f"{REGISTRY.partition('//')[2]}/{repository}@{digest}"


def turn_driver(artifact):
    if TURN_DRIVER not in artifact.files:
        raise Problem(f"the guest artifact has no {TURN_DRIVER}")
    return sha256(artifact.files[TURN_DRIVER])


def not_of_the_release(part, version, commit, agent_image, driver):
    """Why PART is not what this release says of a VM site, or None."""
    if not isinstance(part, dict) or set(part) != PART_MEMBERS:
        return "it has not the members of Relay's release part"
    try:
        same = {"the VM agent's image": part["agentImage"] == {"ref": agent_image, "release": {"version": version, "commit": commit}},
                "the turn driver": part["turnDriver"]["digest"] == driver, "the hub's release": part["hubRelease"] == version.removeprefix("v"),
                "the kind": (part["version"], part["kind"]) == (1, "vm"),
                "the runtime": part["runtime"]["manifest"]["sourceCommit"] == commit and bool(re.fullmatch(r"[0-9a-f]{64}", part["runtimeDigest"])),
                "the harness": set(part["template"]) == {"instructionsDigest", "harness"} and "modelPolicy" not in part["template"]["harness"]}
    except (KeyError, TypeError, AttributeError):
        return "a member of it is not of its form"
    wrong = [name for name, fine in same.items() if not fine]
    return f"another release's or of no known form: {', '.join(wrong)}" if wrong else None


def part(root, directory, digest=None):
    """Writes release-part.json beside images.json: what the release says of a VM site, printed by its own installer; null for a
    release without a VM agent."""
    artifact, where = pinned_artifact(root, directory, digest), pathlib.Path(directory)
    has = has_agent(root, artifact.version)
    try:
        found = json.loads((where / IMAGES).read_bytes())
        agent, installer = (found[name] for name in AGENT_IMAGES)
        if set(found) != set(AGENT_IMAGES) or not all(DIGEST.fullmatch(one) if has else one is None for one in found.values()):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise Problem(f"{IMAGES} is not there or not what `images` writes: run it first") from None
    made, said = None, f"relay {artifact.version} has no VM agent"
    if has:
        # The installer is run here, and it prints the agent's digest as it gets it. The file beside the artifact is no proof of who made them.
        for name in AGENT_IMAGES:
            if signing_key(root, name, found[name], artifact.version, artifact.commit) is None:
                raise Unsigned(f"{IMAGES} names {name}@{found[name]}, and no signature of it verifies for relay {artifact.version}")
        # The Job of the VM site starts the same image with its shell, and that calls kubectl, before the installer itself.
        tried = run([*SEALED, "--entrypoint", "sh", reference(AGENT_IMAGES[1], installer), "-euc", "exec kubectl version --client"])
        if tried.returncode:
            what = "could not be pulled or run" if tried.returncode == 125 else "does not start kubectl from sh"  # 125 is Docker's own
            raise Problem(f"{AGENT_IMAGES[1]} of relay {artifact.version} {what} (exit {tried.returncode}): "
                          f"{' '.join((tried.stderr or '').split())[-200:]}")
        worker = signed_image(root, artifact, WORKER_IMAGE, f"{artifact.version}-terminal-")
        read = run([*SEALED, "--entrypoint", "/opt/relay/node", reference(WORKER_IMAGE, worker), "-e",
                    f'process.stdout.write(require("fs").readFileSync("{WORKER_MANIFEST}"))'])
        if read.returncode or not read.stdout:
            raise Problem(f"{WORKER_IMAGE} of relay {artifact.version} did not print {WORKER_MANIFEST} (exit {read.returncode})")
        image, driver = reference(AGENT_IMAGES[0], agent), turn_driver(artifact)
        done = run([*SEALED, "-i", reference(AGENT_IMAGES[1], installer), "release", image, driver], stdin=read.stdout)
        try:
            made = json.loads(done.stdout) if done.returncode == 0 else None
        except ValueError:
            made = None
        wrong = not_of_the_release(made, artifact.version, artifact.commit, image, driver)
        if wrong:
            raise Problem(f"the installer of relay {artifact.version} printed no release part (exit {done.returncode}): {wrong}; "
                          f"{' '.join((done.stdout or '').split())[:200]}")
        said = f"relay {artifact.version}: runtime {made['runtimeDigest']}, agent {made['minAgent']} or newer"
    (where / PART).write_bytes((json.dumps(made, indent=2) + "\n").encode())
    return said


def agent(root, into):
    """What `fetch`, `signature`, `images` and `part` do, for the release of the agent that the pair names."""
    found = pair_of_the_pin(root)
    if found is None:
        return "no pair is named for the pinned release: the agent is of the same one, and nothing was fetched"
    digest = found["agent_artifact"]
    said = [fetch(root, into, digest)]
    artifact = pinned_artifact(root, into, digest)
    if (artifact.version, artifact.commit) != (found["agent_release"], found["agent_commit"]):
        raise Problem(f"{digest} is the guest artifact of relay {artifact.version}, commit {artifact.commit}, and {PAIR} says it is of "
                      f"{found['agent_release']}, commit {found['agent_commit']}")
    return "; ".join(said + [step(root, into, digest) for step in (signature, images, part)])


def published():
    """[(release, tag)] of every run in the registry that made a guest artifact, the newest first: by the release, then by the run."""
    runs = [(tuple(map(int, match.group(1, 2, 3))), int(match.group(4)), tag) for tag in tags(REPOSITORY)
            for match in [re.fullmatch(RELEASE.pattern + r"-([1-9][0-9]{0,18})", tag)] if match]
    return [(tag.rpartition("-")[0], tag) for *_, tag in sorted(runs, reverse=True)]


def tagged(tag):
    """The digest of the manifest that a tag of the guest artifact names now."""
    return "sha256:" + sha256(get("manifests/" + tag, JSON_LIMIT))


def pin(root, digest):
    """Decides relay_artifact, as the pull request that asks for this release does: the one line, and nothing else."""
    path = pathlib.Path(root) / INPUTS
    text, count = re.subn(r"(?m)^  relay_artifact: \S+$", f"  relay_artifact: {digest}", path.read_bytes().decode("utf-8"))
    if count != 1 or not DIGEST.fullmatch(digest):
        raise Problem(f"{INPUTS}: expected exactly one line relay_artifact, and a digest for it")
    path.write_bytes(text.encode("utf-8"))


def signed_digest(said):
    """The digest cosign's JSON answer says was signed, or None."""
    try:
        found = {one["critical"]["image"]["docker-manifest-digest"] for one in json.loads(said.strip().splitlines()[-1])}
    except (AttributeError, KeyError, TypeError, ValueError, IndexError):
        return None
    return found.pop() if len(found) == 1 else None


def contained(argv, limit, start=subprocess.run, **more):
    """The `docker run` ARGV, for at most LIMIT seconds. The limit ends docker's client and not the container, which would go on
    with nobody left to stop it: so the container has a name, and is removed."""
    name = f"relay-agent-{secrets.token_hex(8)}"
    try:
        return start([*argv[:2], "--name", name, *argv[2:]], capture_output=True, text=True, encoding="utf-8", timeout=limit, check=False, **more)
    except subprocess.TimeoutExpired:
        start(["docker", "rm", "--force", name], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
        raise


def run(argv, stdin=""):
    try:
        return contained(argv, LIMIT, input=stdin)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Problem(f"{argv[0]} could not be run: {type(error).__name__}") from None


def show(root, directory):
    """What is in an artifact, line by line, for the pull request that pins it."""
    artifact = Artifact(directory)
    check_fits(root, artifact)
    release = artifact.release()
    lines = [f"{name}: {release[name]}" for name in FIELDS]
    for path, entry in artifact.entries.items():
        if entry["type"] != "directory":
            lines.append(f"{entry['type']} {entry['mode']} {path} " + (entry["sha256"] if entry["type"] == "file" else "-> " + entry["target"]))
    return "\n".join(lines)


def unpack(root, given, into):
    """Lays the pinned release out for the image role: release.json, its entries, and files/<path>. `given` is a file
    or a disk that starts with the artifact's root filesystem."""
    digest, (_, have, _), into = pinned(root), split(root), pathlib.Path(into)
    stale, _ = check(root, None)
    if digest is None or stale:
        raise Problem(stale[0] if stale else "no relay release is pinned: there is nothing to unpack")
    release = yaml.safe_load(have)[RELEASE_KEY]
    try:
        with open(given, "rb") as handle:
            data = handle.read(release["rootfs_bytes"])
    except OSError as error:
        raise Problem(f"{given} could not be read: {type(error).__name__}") from None
    if len(data) != release["rootfs_bytes"] or "sha256:" + sha256(data) != release["rootfs"]:
        raise Problem(f"{given} does not start with the root filesystem of relay {release['version']}: another release, or none")
    if into.exists():
        raise Problem(f"{into} exists: name a directory that does not")
    entries, files = rootfs(data)
    for path, body in files.items():
        (into / "files" / path[1:]).parent.mkdir(parents=True, exist_ok=True)
        (into / "files" / path[1:]).write_bytes(body)
    (into / "release.json").write_bytes((json.dumps({"release": release, "entries": entries}, indent=1) + "\n").encode())
    return f"relay {release['version']}, commit {release['commit']}: {len(files)} files"


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for verb in ("check", "render", "signature", "images", "part", "show"):
        sub.add_parser(verb).add_argument("--artifact", required=verb not in ("check", "render"), metavar="DIR", help="what `fetch` made")
    sub.add_parser("running")
    for verb in ("fetch", "agent"):
        sub.add_parser(verb).add_argument("--into", required=True, metavar="DIR", help="where the artifact goes; must not exist")
    one = sub.add_parser("unpack")
    one.add_argument("--from", required=True, dest="given", metavar="FILE", help="a file or disk that starts with the root filesystem")
    one.add_argument("--into", required=True, metavar="DIR", help="where the files go; must not exist")
    p = sub.add_parser("named")
    p.add_argument("--commit", required=True, metavar="ID", help="a commit of this clone")
    p.add_argument("--tag", required=True, help="the release tag on it: a release without an image comes before every one with")
    args = parser.parse_args(argv)
    try:
        if args.command == "named":
            digest = named(root, args.commit)
            on, asked = (git(root, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}").stdout.decode("utf-8").strip()
                         for name in (f"refs/tags/{args.tag}", args.commit))
            if not on:
                raise Problem(f"{args.tag} is no release tag of this clone")
            if on != asked:
                raise Problem(f"{args.tag} is on commit {on}, not on {asked}")
            if digest is None:
                against = what_can_run(root, args.commit)
                against += [f"{name} had an image" for name in images_before(root, args.commit, args.tag)]
                if against:
                    raise Problem(f"commit {args.commit} names no relay release (relay_artifact is null). A release without an "
                                  "image is for the hosts alone, before the first image: " + "; ".join(against))
                print(f"relay_agent_guest_units: no image in this release: commit {args.commit} names no relay release, and "
                      "nothing in it can build or start a VM")
                return 0
            print(f"relay_agent_guest_units: commit {args.commit} names the guest artifact {digest}")
            return 0
        if args.command == "check":
            stale, said = check(root, args.artifact)
            for line in stale:
                print(f"relay_agent_guest_units: {line}; {BY_CI}", file=sys.stderr)
            if not stale:
                print(f"relay_agent_guest_units: OK ({said})")
            return 1 if stale else 0
        if args.command == "show":
            print(show(root, args.artifact))
            return 0
        said = {"fetch": lambda: fetch(root, args.into), "agent": lambda: agent(root, args.into), "unpack": lambda: unpack(root, args.given, args.into),
                "signature": lambda: signature(root, args.artifact), "running": lambda: running(root),
                "images": lambda: images(root, args.artifact), "part": lambda: part(root, args.artifact),
                "render": lambda: f"{INPUTS} and {JOBS} " + ("written" if render(root, args.artifact) else "are current")}[args.command]()
        print(f"relay_agent_guest_units: {said}")
        return 0
    except Problem as problem:
        print(f"relay_agent_guest_units: {problem}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
