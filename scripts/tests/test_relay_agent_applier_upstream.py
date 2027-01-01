"""scripts/relay_agent_applier_upstream.py: the applier's images and chart are what upstream released (ADR 0052, condition 9;
relay issue 1051). A registry, upstream's sources and cosign are made here: nothing is reached and no container runs.
"""
import gzip
import hashlib
import io
import json
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_applier_upstream as tool  # noqa: E402

# The files of the package of version 0.17.0, as upstream made it; the content is made up.
PACKAGE = {"Chart.yaml": b"apiVersion: v2\nappVersion: v0.99.0\nname: tofu-controller\nversion: 0.99.0\n", "values.yaml": b"a: 1\n",
           "templates/_helpers.tpl": b"{{/* x */}}\n", "templates/deployment.yaml": b"kind: Deployment\n", ".helmignore": b"*.swp\n",
           "ci/test-values.yaml": b"b: 2\n", "crds/crds.yaml": b"kind: CustomResourceDefinition\n"}
SOURCES = {**PACKAGE, "Chart.yaml": b"name: tofu-controller\nversion: 0.99.0\napiVersion: v2\nappVersion: v0.99.0\n", "README.md": b"read me\n"}
TOP = "tofu-controller-0.99.0/charts/tofu-controller/"


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def archive(files, below, extra=()):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(below + name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for info in extra:
            tar.addfile(info)
    return gzip.compress(out.getvalue(), mtime=0)


class Upstream(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.signed, self.calls = {}, []
        self.served = {}
        self.images = {name: json.dumps({"schemaVersion": 2, "of": name}).encode() for name in tool.IMAGES}
        self.serve()

    def serve(self, package=None, sources=None, extra=()):
        self.package = archive(PACKAGE if package is None else package, "tofu-controller/", extra)
        self.manifest = json.dumps({"layers": [{"mediaType": tool.CHART_LAYER, "digest": sha(self.package)}]}).encode()
        self.served = {f"{tool.MIRROR}/v2/{tool.CHART}/manifests/{sha(self.manifest)}": self.manifest,
                       f"{tool.MIRROR}/v2/{tool.CHART}/blobs/{sha(self.package)}": self.package,
                       tool.SOURCES.format(version="v0.99.0"): archive(SOURCES if sources is None else sources, TOP)}
        for name, data in self.images.items():
            self.served[f"{tool.MIRROR}/v2/{name}/manifests/{sha(data)}"] = data
            self.signed[f"ghcr.io/{name}@{sha(data)}"] = sha(data)
        self.pin()

    def pin(self, runner="v0.99.0", controller="v0.99.0"):
        image = {name: {"repository": f"registry.chifor.me/{name}", "tag": f"{tag}@{sha(self.images[name])}"}
                 for name, tag in (("flux-iac/tf-runner", runner), ("flux-iac/tofu-controller", controller))}
        path = self.root / tool.RELEASE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump_all([
            {"kind": "OCIRepository", "spec": {"url": f"oci://registry.chifor.me/{tool.CHART}", "ref": {"tag": "0.99.0", "digest": sha(self.manifest)}}},
            {"kind": "HelmRelease", "spec": {"values": {"image": image["flux-iac/tofu-controller"], "runner": {"image": image["flux-iac/tf-runner"]}}}},
        ]), encoding="utf-8")
        self.unit(suspend=False)

    def unit(self, suspend):
        path = self.root / tool.UNIT
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump({"kind": "Kustomization", "spec": {"suspend": suspend}}), encoding="utf-8")

    def verify(self):
        def get(url, limit):
            if url not in self.served:
                raise tool.Absent(f"{url}: HTTP 404")
            return self.served[url]

        def run(argv):
            self.calls.append(argv)
            digest = self.signed.get(argv[-1])
            said = json.dumps([{"critical": {"image": {"docker-manifest-digest": digest}}}]) if digest else ""
            return subprocess.CompletedProcess(argv, 0 if digest else 1, said, "")

        out = io.StringIO()
        with mock.patch.object(tool, "get", get), mock.patch.object(tool.guest_units, "run", run), \
                mock.patch.object(tool.guest_units, "cosign_image", lambda root: "cosign@sha256:0"), redirect_stdout(out), redirect_stderr(out):
            return tool.main(["verify"], self.root), out.getvalue()

    def refused(self, words):
        code, out = self.verify()
        self.assertEqual(code, 1, out)
        self.assertIn(words, out)

    def test_what_upstream_released_passes_and_says_what_was_proved(self):
        code, out = self.verify()
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("signed by upstream's release workflow at v0.99.0"), 2)
        self.assertIn("7 files, the same as in upstream's sources at that tag. It has no signature", out)
        for argv in self.calls:
            self.assertEqual(argv[:4], ["docker", "run", "--rm", "cosign@sha256:0"])
            given = dict(zip(argv[5::2], argv[6::2]))
            self.assertEqual(given["--certificate-identity"],
                             "https://github.com/flux-iac/tofu-controller/.github/workflows/release.yaml@refs/tags/v0.99.0")
            self.assertEqual(given["--certificate-oidc-issuer"], "https://token.actions.githubusercontent.com")

    def test_an_image_that_upstream_did_not_sign_is_refused(self):
        self.signed.popitem()
        self.refused("no signature of ghcr.io/flux-iac/tofu-controller@")
        self.signed = {reference: "sha256:" + "0" * 64 for reference in self.signed}
        self.refused("no signature of ghcr.io/flux-iac/tf-runner@")

    def test_a_digest_the_mirror_does_not_serve_is_refused(self):
        url = next(url for url in self.served if "/flux-iac/tf-runner/" in url)
        data = self.served.pop(url)
        self.refused("HTTP 404")
        self.served[url] = data + b" "
        self.refused("the mirror served something else for flux-iac/tf-runner@")

    def test_a_chart_that_is_not_its_sources_is_refused(self):
        less = {name: data for name, data in PACKAGE.items() if name != "crds/crds.yaml"}
        for package, words in (({**PACKAGE, "templates/deployment.yaml": b"kind: DaemonSet\n"}, "templates/deployment.yaml differs"),
                               ({**PACKAGE, "templates/extra.yaml": b"kind: Pod\n"}, "templates/extra.yaml is in the package and not in the sources"),
                               ({**PACKAGE, "Chart.yaml": b"name: tofu-controller\nversion: 0.99.0\ndependencies: [{name: x}]\n"}, "Chart.yaml says something else"),
                               (less, "crds/crds.yaml is in the sources and not in the package"), ({}, "there is no chart in the package")):
            with self.subTest(words=words):
                self.serve(package=package)
                self.refused(words)
        self.serve(sources={})
        self.refused("there is no chart in the package or in " + TOP)

    def test_an_archive_with_a_link_or_a_path_that_leaves_it_is_refused(self):
        link = tarfile.TarInfo("tofu-controller/templates/x.yaml")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        for info, words in ((link, "is no plain file"), (tarfile.TarInfo("tofu-controller/../x"), "an archive names the path"),
                            # Helm drops the first part of a path, whatever it is, and takes a backslash for a slash
                            (tarfile.TarInfo("x/templates/extra.yaml"), "the package holds 'x/templates/extra.yaml'"),
                            (tarfile.TarInfo("extra.yaml"), "the package holds 'extra.yaml'"),
                            (tarfile.TarInfo("tofu-controller\\templates\\extra.yaml"), "an archive names the path")):
            with self.subTest(info.name):
                self.serve(extra=(info,))
                self.refused(words)

    def test_the_two_images_and_the_chart_move_together(self):
        self.pin(runner="v0.98.0")
        self.refused("they move together")

    def test_before_the_registry_was_restarted_nothing_is_claimed_and_the_applier_stays_off(self):
        for url in [url for url in self.served if url.startswith(tool.MIRROR)]:
            del self.served[url]
        self.unit(suspend=True)
        code, out = self.verify()
        self.assertEqual((code, self.calls), (0, []))
        self.assertIn("NOT VERIFIED", out)
        self.assertNotIn("signed by", out)
        self.unit(suspend=False)  # the pull request that switches it on
        self.refused("HTTP 404")
        (self.root / tool.UNIT).unlink()
        self.refused("HTTP 404")

    def test_a_suspended_unit_excuses_no_other_fault(self):
        self.unit(suspend=True)
        self.signed.popitem()
        self.refused("no signature of")
        self.serve(package={**PACKAGE, "values.yaml": b"a: 2\n"})
        self.unit(suspend=True)
        self.refused("values.yaml differs")
        del self.served[tool.SOURCES.format(version="v0.99.0")]
        self.refused("HTTP 404")
        (self.root / tool.RELEASE).unlink()
        self.refused("is not of the shape")

    def test_the_release_of_this_tree_is_read(self):
        self.assertEqual(set(tool.pinned(ROOT)), {"version", "chart", *tool.IMAGES})
        unit = yaml.safe_load((ROOT / tool.UNIT).read_text(encoding="utf-8"))
        self.assertEqual(tool.suspended(ROOT), unit["spec"].get("suspend", False))


if __name__ == "__main__":
    unittest.main()
