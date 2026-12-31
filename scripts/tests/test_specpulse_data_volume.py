"""Pins the size of the standalone SpecPulse data claim (kubernetes/apps/apps/specpulse): the kustomization's patch asks
for at least 50Gi, and no text beside it or in the runbook still tells a reader to keep the former 35Gi. A claim never
shrinks, so a rollback written from such a sentence would be refused by the API."""
import pathlib
import re
import unittest

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
KUSTOMIZATION = REPO / "kubernetes/apps/apps/specpulse/kustomization.yaml"
RUNBOOK = REPO / "docs/runbooks/specpulse.md"
UNITS = {"Gi": 1, "Ti": 1024}


def gibibytes(quantity):
    number, unit = re.fullmatch(r"(\d+)(Gi|Ti)", quantity).groups()
    return int(number) * UNITS[unit]


class SpecpulseDataVolumeTests(unittest.TestCase):
    def test_the_claim_asks_for_at_least_50gi(self):
        patches = yaml.safe_load(KUSTOMIZATION.read_text())["patches"]
        sizes = [
            op["value"]
            for patch in patches
            if patch.get("target") == {"kind": "PersistentVolumeClaim", "name": "specpulse-data"}
            for op in yaml.safe_load(patch["patch"])
            if op["path"] == "/spec/resources/requests/storage"
        ]
        self.assertEqual(len(sizes), 1)
        self.assertGreaterEqual(gibibytes(sizes[0]), 50)

    def test_no_text_tells_a_reader_to_keep_35gi(self):
        for path in (KUSTOMIZATION, RUNBOOK):
            # Comment marks and line breaks removed, so that a sentence wrapped over two lines is still one.
            text = " ".join(re.sub(r"(?m)^\s*# ?", "", path.read_text()).split())
            found = re.findall(r"(?i)\b(?:keep|retain)\w*\b(?:[^.]|\.(?=\d)){0,80}?\b35Gi\b", text)
            self.assertEqual(found, [], path.name)


if __name__ == "__main__":
    unittest.main()
