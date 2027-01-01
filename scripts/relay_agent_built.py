"""What Flux applies from this repository: every object as kustomize builds it, and not as its file says it.

A patch, a replacement or a generator changes an object after its file was read. So a closed list of who is an administrator, who
runs with which account or who reads a Secret is asked of the BUILT objects too (scripts/tests/test_relay_agent_guards.py,
BuiltElsewhere).

Where the build comes from: BUILT names the directory that scripts/manifest-lint.sh has just written (`out`), as a step of
.gitea/workflows/manifests.yaml does. Flux's own directory is not in it, so that one is built here, with the image that
manifest-lint pins. Without BUILT a `kustomize` on the PATH builds all of it, and without one the class skips: the runner of
script-tests has none. With BUILT set nothing is skipped: a build that is not whole is an error.

What it does not see: what a chart renders, and the trees that Flux takes from other repositories.
"""
import functools
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
CLUSTER = "kubernetes/apps/clusters/ai/"
FLUX_SYSTEM = CLUSTER + "flux-system"
BUILT = "FLUX_PATHS_BUILT"
FLUX = "kustomize.toolkit.fluxcd.io/"
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
#: Flux writes these into the kustomization before it builds (or, `postBuild`, after it), so the build here would be another one.
REWRITES = ("patches", "patchesStrategicMerge", "patchesJson6902", "components", "images", "namePrefix", "nameSuffix",
            "targetNamespace", "commonMetadata", "postBuild")


#: What an object written as a text has: a line end, each one that YAML knows, or a bracket of the flow style.
STRUCTURE = r"[\r\n\x85\u2028\u2029{\[]"
#: A character of a key as JSON or a double-quoted text of YAML may write it.
ESCAPED = re.compile(r"\\(?:x([0-9a-fA-F]{2})|(?:u|U0000)([0-9a-fA-F]{4}))")


class Problem(Exception):
    """There is no whole build to ask."""


def documents(text):
    return [doc for doc in yaml.load_all(text, LOADER) if doc]


def is_unit(doc):
    return doc["kind"] == "Kustomization" and str(doc["apiVersion"]).startswith(FLUX)


def folder(path):
    return str(path).removeprefix("./").rstrip("/")


def paths(repo=REPO):
    """The path of every Flux unit that this repository's own source feeds."""
    done = subprocess.run([sys.executable, str(repo / "scripts/manifest-paths.py")], capture_output=True, text=True, encoding="utf-8",
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    if done.returncode or not done.stdout.split():
        raise Problem(f"scripts/manifest-paths.py: {done.stderr[-500:]}")
    return done.stdout.split()


def unit_files(repo=REPO):
    """{file: objects} beside Flux's own directory in clusters/ai. Flux builds that place with a kustomization that it generates:
    of every file there is. So the files are the build as long as nothing there is a kustomization or a directory of its own."""
    base = repo / CLUSTER
    found = {path.relative_to(base).as_posix(): path for path in sorted(base.rglob("*")) if path.is_file()}
    units = {name: path for name, path in found.items() if not name.startswith("flux-system/")}
    odd = [name for name in units if "/" in name or not name.endswith(".yaml") or name.startswith("kustomization")]
    if odd:
        raise Problem(f"{CLUSTER} holds {', '.join(odd)}: only unit files, and Flux's own directory, or the build is not what the files say")
    objects = {CLUSTER + name: documents(path.read_text(encoding="utf-8")) for name, path in units.items()}
    # Flux applies what is in a list, and neither manifest-paths.py nor the reader below looks into one.
    if lists := [name for name, docs in objects.items() if any(str(doc.get("kind")).endswith("List") for doc in docs)]:
        raise Problem(f"{', '.join(lists)}: write each object of the list as a document, or what its units apply is not built")
    return objects


def kustomize(path, repo, image=None):
    """What `kustomize build` makes of a folder. A build that fails is an error, never an empty answer."""
    command = ["docker", "run", "--rm", "--network", "none", "-v", f"{repo}:/work:ro", "-w", "/work", image] if image else ["kustomize"]
    done = subprocess.run([*command, "build", path], cwd=repo, capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise Problem(f"kustomize build {path}: {done.stderr[-500:]}")
    return done.stdout


def pinned_image(repo=REPO):
    image, = re.findall(r'(?m)^KUSTOMIZE_IMAGE="(\S+@sha256:[0-9a-f]{64})"$', (repo / "scripts/manifest-lint.sh").read_text(encoding="utf-8"))
    return image


def built(repo=REPO, given=None):
    """{Flux path: its objects}, Flux's own directory first, or None when nothing here can build. GIVEN is the directory of
    manifest-lint."""
    wanted, here = paths(repo), shutil.which("kustomize")
    if given is not None:
        files = sorted(path.name for path in Path(given).glob("*.yaml"))
        names = [f"{at:02d}-{path.removeprefix('./').replace('/', '__')}.yaml" for at, path in enumerate(wanted, 1)]
        if files != sorted(names):
            raise Problem(f"{given} is not the whole build of this tree: run scripts/manifest-lint.sh first")
        texts = {path: (Path(given) / name).read_text(encoding="utf-8") for path, name in zip(wanted, names)}
    elif here:
        texts = {path: kustomize(path, repo) for path in wanted}
    else:
        return None
    own = kustomize(FLUX_SYSTEM, repo, None if given is None else pinned_image(repo))
    return {folder(path): documents(text) for path, text in {FLUX_SYSTEM: own, **texts}.items()}


def applied(repo=REPO, given=None):
    """((where it comes from, object), ...) for all that Flux applies from this repository, or None. WHERE is the file in
    clusters/ai or the path of the unit."""
    trees = built(repo, given)
    if trees is None:
        return None
    files = unit_files(repo)
    for path, docs in trees.items():
        units = [doc["metadata"]["name"] for doc in filter(is_unit, docs)]
        if units != (["flux-system"] if path == FLUX_SYSTEM else []):
            raise Problem(f"{path} brings the Flux units {', '.join(units)}: only {CLUSTER} may, or nobody builds what they apply")
    for name, docs in {**files, FLUX_SYSTEM: trees[FLUX_SYSTEM]}.items():
        for doc in filter(is_unit, docs):
            if doc["spec"]["sourceRef"]["name"] not in ("flux-system", "relay-agent-verified"):
                continue  # another repository's: test_workbricks_release.py holds the list of those
            where = folder(doc["spec"].get("path", ""))
            if where not in trees and where + "/" != CLUSTER:
                raise Problem(f"{name}: the unit {doc['metadata']['name']} applies {where or 'the whole repository'}, which was not built")
            if more := [field for field in REWRITES if field in doc["spec"]]:
                raise Problem(f"{name}: Flux changes the build of {doc['spec']['path']} by {', '.join(more)}, and nobody reads the result")
    return tuple((where, doc) for part in (files, trees) for where, docs in part.items() for doc in docs)


@functools.cache
def _here():
    return applied(REPO, os.environ.get(BUILT))


def objects():
    """All of it, once for a process. Skips a test where nothing can build, unless the build was promised."""
    found = _here()
    if found is None:
        raise unittest.SkipTest("no kustomize here; .gitea/workflows/manifests.yaml asks the build of scripts/manifest-lint.sh")
    return found


def embedded(value, kinds):
    """Every object of KINDS inside another one: in the values of a chart, a list, or a text that is YAML itself. A text that
    binds somebody and cannot be read, as a chart's template, is an error: nobody could say who. An admission rule holds
    expressions, which may ask about a roleRef, and brings no object."""
    if isinstance(value, dict):
        if value.get("kind") in kinds and isinstance(value.get("metadata"), dict):  # a roleRef has a kind too, and is no object
            yield value
        if (value.get("apiVersion"), value.get("kind")) == ("admissionregistration.k8s.io/v1", "ValidatingAdmissionPolicy"):
            return
        for inner in value.values():
            yield from embedded(inner, kinds)
    elif isinstance(value, list):
        for inner in value:
            yield from embedded(inner, kinds)
    elif isinstance(value, str) and re.search("kind|" + STRUCTURE, value):  # a key can be written with an escape: no search for the word alone
        inside = []
        try:
            for inner in yaml.load_all(value, LOADER):
                if isinstance(inner, (dict, list)):
                    inside.append(inner)
        except (yaml.YAMLError, ValueError) as error:
            if "roleRef" in ESCAPED.sub(lambda hit: chr(int(hit[1] or hit[2], 16)), value):
                first = value.strip().split("\n")[0][:80]
                raise Problem(f"a text with a roleRef cannot be read as YAML ({type(error).__name__}). It begins with {first!r}") from None
        yield from embedded(inside, kinds)
