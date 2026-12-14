"""Pins the hosted SpecPulse off-site leg (kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml, phase 2.5 D6):
it is its own CronJob, unscheduled, never deletes, and leaves the nightly job and the Velero bucket alone. The script's
behaviour against real rclone is exercised by scripts/tests/specpulse-backup-rehearsal.sh."""
import pathlib
import unittest

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
DIR = REPO / "kubernetes/apps/backup/backup-offsite"


def doc(name):
    return yaml.safe_load((DIR / name).read_text())


class SpecpulseOffsiteLegTests(unittest.TestCase):
    def setUp(self):
        self.leg = doc("rclone-specpulse-cronjob.yaml")
        self.pod = self.leg["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        self.script = self.pod["containers"][0]["args"][0]

    def test_is_unscheduled_and_cannot_be_started_by_the_nightly_job(self):
        self.assertTrue(self.leg["spec"]["suspend"])
        self.assertEqual(self.leg["spec"]["schedule"].split()[2:4], ["31", "2"])  # 31 February never comes
        nightly = (DIR / "rclone-cronjob.yaml").read_text()
        self.assertNotIn("specpulse", nightly)  # the 04:00 job and its two legs are untouched
        self.assertEqual(self.leg["metadata"]["name"], "rclone-specpulse")

    def test_copies_never_syncs_and_never_deletes(self):
        for banned in ("rclone sync", "--delete", "rclone delete", "rclone purge", "moveto", "rclone move", "--max-delete"):
            self.assertNotIn(banned, self.script)
        self.assertIn("--immutable", self.script)
        self.assertEqual(self.script.count("rclone copy"), 2)

    def test_marker_is_copied_last_and_data_is_checked_before_it(self):
        s = self.script
        first, check, last = s.index('--exclude "/*/COMPLETE"'), s.index("rclone check"), s.index('--include "/*/COMPLETE"')
        self.assertLess(first, check)
        self.assertLess(check, last)

    def test_has_a_source_floor_and_a_distinct_destination(self):
        self.assertIn("source below floor", self.script)
        self.assertIn("gdrive-crypt:specpulse-backups", self.script)
        self.assertNotIn("garage-velero", self.script)
        self.assertNotIn("velero", self.script.replace("Velero", ""))

    def test_source_is_a_bucket_scoped_read_only_key_from_its_own_secret(self):
        env = {e["name"]: e for e in self.pod["containers"][0]["env"]}
        for key in ("RCLONE_CONFIG_SPSRC_ACCESS_KEY_ID", "RCLONE_CONFIG_SPSRC_SECRET_ACCESS_KEY"):
            ref = env[key]["valueFrom"]["secretKeyRef"]
            self.assertEqual(ref["name"], "specpulse-backups-reader")
        mounts = {m["name"]: m for m in self.pod["containers"][0]["volumeMounts"]}
        self.assertTrue(mounts["config"]["readOnly"])
        self.assertEqual(self.pod["securityContext"]["runAsNonRoot"], True)

    def test_listed_in_the_kustomization(self):
        self.assertIn("rclone-specpulse-cronjob.yaml", doc("kustomization.yaml")["resources"])


if __name__ == "__main__":
    unittest.main()
