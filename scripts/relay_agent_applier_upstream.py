#!/usr/bin/env python3
"""relay_agent_applier_upstream.py: the applier's upstream artifacts are what upstream released (ADR 0052, condition 9).

    python3 scripts/relay_agent_applier_upstream.py verify

VM-per-agent provider (relay issue 1051), docs/runbooks/relay-agent-applier.md, "Conditions". CI runs it
(.gitea/workflows/relay-agent-applier-upstream.yaml) for the pull request that changes a digest of
kubernetes/apps/tofu-controller/helmrelease.yaml, which is the one place where the version and the three digests are, and
again on main. It takes every digest from there and types none. It needs no credential.

  the mirror    registry.chifor.me serves the two images and the chart by those digests, so the cluster can pull them;
  the images    cosign verifies each digest against the identity that releases them: upstream's release workflow at the tag of
                this version, by GitHub's token issuer;
  the chart     HAS NO UPSTREAM SIGNATURE, and upstream's chart workflow signs nothing. What stands in its place: the digest
                is pinned, and every file of the package is compared with the chart directory in upstream's sources at the
                tag of this version. Chart.yaml is compared as data, because `helm package` writes it anew. That trusts the
                tag as it is on the day of the run, which no signature binds: a chart that was changed in upstream's
                repository itself passes. A reviewer who wants more reads the diff to the version before.

THE MIRROR SERVES NONE OF THEM until its registry was restarted with the new allowlist, which is an outage and the
operator's act. While the applier's Flux unit is suspended that is no fault: it says NOT VERIFIED and ends well. The pull
request that sets `suspend: false` is refused until all three are served and verified, so its green run is what shows the
condition. Everything else that cannot be read or does not match fails. Nothing of the chart or of an image is run.
"""
import argparse
import gzip
import hashlib
import http.client
import io
import json
import pathlib
import re
import sys
import tarfile
import urllib.error
import urllib.request

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_guest_units as guest_units  # noqa: E402

RELEASE = "kubernetes/apps/tofu-controller/helmrelease.yaml"
UNIT = "kubernetes/apps/clusters/ai/tofu-controller.yaml"
MIRROR = "https://registry.chifor.me"
UPSTREAM = "ghcr.io"
CHART = "flux-iac/charts/tofu-controller"
IMAGES = ("flux-iac/tf-runner", "flux-iac/tofu-controller")
CHART_DIRECTORY = "charts/tofu-controller"
SOURCES = "https://codeload.github.com/flux-iac/tofu-controller/tar.gz/refs/tags/{version}"
IDENTITY = "https://github.com/flux-iac/tofu-controller/.github/workflows/release.yaml@refs/tags/{version}"
ISSUER = "https://token.actions.githubusercontent.com"
CHART_LAYER = "application/vnd.cncf.helm.chart.content.v1.tar+gzip"
TYPES = "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, */*;q=0.1"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
VERSION = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
MANIFEST_LIMIT, PACKAGE_LIMIT, SOURCES_LIMIT, FILES_LIMIT = 1 << 20, 8 << 20, 64 << 20, 256 << 20
# What Helm renders or installs. A file of these that the package does not have is as wrong as one that differs.
RENDERED = re.compile(r"(Chart\.yaml|values\.yaml|values\.schema\.json|(templates|crds|charts)/.+)")


class Problem(Exception):
    """An artifact that is not proved to be upstream's."""


class Absent(Problem):
    """A server says that it has no such thing, or not for us."""


def pinned(root):
    """{"version", "chart": digest, image repository: digest} as the release file pins them."""
    try:
        text = (pathlib.Path(root) / RELEASE).read_text(encoding="utf-8")
        (source, release) = [doc for doc in yaml.safe_load_all(text) if doc]
        values, found = release["spec"]["values"], {}
        version = "v" + source["spec"]["ref"]["tag"]
        if source["spec"]["url"] != f"oci://{MIRROR.split('//')[1]}/{CHART}":
            raise Problem(f"{RELEASE}: the chart does not come from the mirror")
        for image in (values["image"], values["runner"]["image"]):
            tag, _, digest = image["tag"].partition("@")
            if tag != version:
                raise Problem(f"{RELEASE}: an image is of {tag} and the chart of {version}: they move together")
            found[image["repository"].removeprefix(MIRROR.split("//")[1] + "/")] = digest
        found = {"version": version, "chart": source["spec"]["ref"]["digest"], **found}
    except (OSError, KeyError, TypeError, ValueError, AttributeError, yaml.YAMLError) as error:
        raise Problem(f"{RELEASE} is not of the shape this tool knows ({type(error).__name__})") from None
    if set(found) != {"version", "chart", *IMAGES} or not VERSION.fullmatch(version) \
            or not all(DIGEST.fullmatch(str(value)) for key, value in found.items() if key != "version"):
        raise Problem(f"{RELEASE}: expected {', '.join(IMAGES)} and the chart, each by its digest")
    return found


def get(url, limit):
    """What is served there: no credential, no proxy, no redirect, no more than LIMIT."""
    opener = urllib.request.build_opener(guest_units.NoRedirect, urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, headers={"Accept": TYPES}), timeout=120) as answer:
            data = answer.read(limit + 1)
    except urllib.error.HTTPError as error:
        raise (Absent if error.code in (401, 403, 404) else Problem)(f"{url}: HTTP {error.code}") from None
    except (OSError, http.client.HTTPException) as error:
        raise Problem(f"{url} could not be read: {type(getattr(error, 'reason', error)).__name__}") from None
    if len(data) > limit:
        raise Problem(f"{url} is larger than it may be")
    return data


def mirrored(repository, kind, digest, limit):
    data = get(f"{MIRROR}/v2/{repository}/{kind}/{digest}", limit)
    if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
        raise Problem(f"the mirror served something else for {repository}@{digest}")
    return data


def files(archive, below, nothing_else=False):
    """{path below the directory: bytes} of a .tar.gz. Only plain files count, and a path that leaves the archive is refused.
    nothing_else: a file beside that directory is refused too. Helm drops the first part of every path in a package, whatever
    it is called, and reads a backslash as a slash, so it would render such a file with the chart."""
    found, size = {}, 0
    try:
        with tarfile.open(fileobj=io.BytesIO(gzip.decompress(archive))) as tar:
            for member in tar:
                path = pathlib.PurePosixPath(member.name)
                if path.is_absolute() or ".." in path.parts or "\\" in member.name:
                    raise Problem(f"an archive names the path {member.name!r}")
                if member.isdir():
                    continue
                if not member.name.startswith(below):
                    if nothing_else:
                        raise Problem(f"the package holds {member.name!r}, which is not below {below}")
                    continue
                size += member.size
                if not member.isfile() or size > FILES_LIMIT or member.name in found:
                    raise Problem(f"{member.name} is no plain file, is there twice, or the archive is too large")
                found[member.name] = tar.extractfile(member).read()
    except (OSError, EOFError, tarfile.TarError) as error:
        raise Problem(f"an archive cannot be read ({type(error).__name__})") from None
    return {name[len(below):]: data for name, data in found.items()}


def differences(package, sources):
    """[what is wrong] with the files of the chart package, against the chart directory of upstream's sources."""
    wrong = []
    for name in sorted(package):
        if name not in sources:
            wrong.append(f"{name} is in the package and not in the sources")
        elif name == "Chart.yaml":
            if yaml.safe_load(package[name]) != yaml.safe_load(sources[name]):
                wrong.append("Chart.yaml says something else than in the sources")
        elif package[name] != sources[name]:
            wrong.append(f"{name} differs from the sources")
    wrong += [f"{name} is in the sources and not in the package" for name in sorted(sources)
              if name not in package and RENDERED.fullmatch(name)]
    return wrong


def chart(pins):
    """The package by its digest, through the mirror, against the sources of its version."""
    try:
        manifest = json.loads(mirrored(CHART, "manifests", pins["chart"], MANIFEST_LIMIT))
        (layer,) = [layer["digest"] for layer in manifest["layers"] if layer["mediaType"] == CHART_LAYER]
    except (KeyError, TypeError, ValueError) as error:
        raise Problem(f"the chart's manifest is not of the shape this tool knows ({type(error).__name__})") from None
    if not DIGEST.fullmatch(str(layer)):
        raise Problem("the chart's manifest names a layer without a digest")
    package = files(mirrored(CHART, "blobs", layer, PACKAGE_LIMIT), "tofu-controller/", nothing_else=True)
    top = f"tofu-controller-{pins['version'][1:]}/{CHART_DIRECTORY}/"
    sources = files(get(SOURCES.format(version=pins["version"]), SOURCES_LIMIT), top)
    if "Chart.yaml" not in package or "Chart.yaml" not in sources:
        raise Problem(f"there is no chart in the package or in {top}")
    wrong = differences(package, sources)
    if wrong:
        raise Problem(f"the chart {pins['version']} is not what upstream's sources have: {'; '.join(wrong)}")
    return f"the chart {pins['version']}: {len(package)} files, the same as in upstream's sources at that tag. It has no signature"


def image(root, repository, pins):
    digest = pins[repository]
    reference = f"{UPSTREAM}/{repository}@{digest}"
    done = guest_units.run(["docker", "run", "--rm", guest_units.cosign_image(root), "verify",
                            "--certificate-identity", IDENTITY.format(version=pins["version"]),
                            "--certificate-oidc-issuer", ISSUER, "-o", "json", reference])
    if done.returncode != 0 or guest_units.signed_digest(done.stdout) != digest:
        raise Problem(f"no signature of {reference} verifies for upstream's release workflow at {pins['version']}")
    return f"{reference}: signed by upstream's release workflow at {pins['version']}"


def suspended(root):
    """Whether Flux still leaves the applier alone. A unit that cannot be read counts as running."""
    try:
        return yaml.safe_load((pathlib.Path(root) / UNIT).read_text(encoding="utf-8"))["spec"]["suspend"] is True
    except (OSError, KeyError, TypeError, yaml.YAMLError):
        return False


def verify(root):
    pins = pinned(root)
    try:
        for repository, digest in ((CHART, pins["chart"]), *((name, pins[name]) for name in IMAGES)):
            mirrored(repository, "manifests", digest, MANIFEST_LIMIT)
    except Absent as error:
        if not suspended(root):
            raise
        return [f"NOT VERIFIED: the mirror does not serve the applier yet ({error}). The operator restarts its registry first "
                f"(docs/runbooks/tofu-controller.md, step 1). {UNIT} is suspended; a pull request that changes that is refused until then"]
    return [*(image(root, repository, pins) for repository in IMAGES), chart(pins)]


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("command", choices=["verify"])
    parser.parse_args(argv)
    try:
        for line in verify(root):
            print(f"relay_agent_applier_upstream: {line}")
    except (Problem, guest_units.Problem, yaml.YAMLError) as error:
        print(f"relay_agent_applier_upstream: FAIL {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
