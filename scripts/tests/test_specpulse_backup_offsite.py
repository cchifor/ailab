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
        self.assertEqual(self.script.count("--files-from"), 6)  # only the frozen lists are ever copied or checked (two checks, two copies, two checks of a finished run)

    def test_marker_is_copied_last_and_data_is_checked_before_it(self):
        s = self.script
        freeze, data = s.index("1. FREEZE"), s.index('rclone copy "$SRC" "$DST" $FLAGS --files-from /tmp/data.lst')
        check, relist = s.index("rclone check", data), s.index("the frozen generation changed")
        marker = s.index('rclone copy "$SRC" "$DST" $FLAGS --files-from /tmp/marker.lst')
        self.assertLess(freeze, data)
        self.assertLess(data, check)
        self.assertLess(check, relist)
        self.assertLess(relist, marker)
        self.assertIn("COMPLETE|control", s)  # the exact object set, validated line by line

    def test_one_exact_stamp_and_no_pipe_hides_a_failed_listing(self):
        s = self.script
        self.assertIn('STAMP="${SP_STAMP:?', s)
        self.assertIn("[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T", s)  # the stamp is validated before any use
        self.assertNotIn("for g in", s)  # no other generation is ever eligible
        for ln in s.splitlines():
            if "rclone lsf" in ln or "rclone check" in ln or "rclone copy" in ln:
                self.assertNotIn("|", ln.replace("||", ""), ln)  # a pipe would hide rclone's exit status
        self.assertIn("--format pst --separator ;", s)  # an unambiguous separator, exact parsing
        self.assertIn("--download", s)  # content equality, not sizes
        self.assertNotIn("--size-only", s)
        self.assertIn("cmp -s /tmp/src.list /tmp/src2.list", s)  # names, sizes AND times are frozen
        self.assertEqual(s.count("exact /tmp/"), 4)  # source (5), a finished destination (5, verify only), before the marker (4), after it (5)
        # a destination that already has its marker is verified and left alone, before any copy can write into it
        self.assertLess(s.index("already complete"), s.index('rclone copy "$SRC" "$DST" $FLAGS --files-from /tmp/data.lst'))

    def test_has_a_source_floor_and_a_distinct_destination(self):
        self.assertIn("generation below the floor", self.script)
        self.assertIn("gdrive-crypt:specpulse-backups", self.script)
        self.assertNotIn("garage-velero", self.script)
        self.assertNotIn("velero", self.script.replace("Velero", ""))

    def test_source_is_a_bucket_scoped_read_only_key_from_its_own_secret_as_files_not_environment(self):
        container = self.pod["containers"][0]
        self.assertFalse([e for e in container["env"] if "ACCESS_KEY" in e["name"] or "SECRET" in e["name"]])
        vols = {v["name"]: v for v in self.pod["volumes"]}
        self.assertEqual(vols["reader"]["secret"]["secretName"], "specpulse-backups-reader")
        mounts = {m["name"]: m for m in container["volumeMounts"]}
        self.assertTrue(mounts["config"]["readOnly"])
        self.assertTrue(mounts["reader"]["readOnly"])
        self.assertIn("endpoint = https://", self.script)  # TLS only, verified against the versitygw CA
        self.assertNotIn("http://", self.script)
        self.assertEqual(self.pod["securityContext"]["runAsNonRoot"], True)

    def test_scratch_is_memory_backed_bounded_and_the_root_is_read_only(self):
        vols = {v["name"]: v for v in self.pod["volumes"]}
        self.assertEqual(vols["cache"]["emptyDir"]["medium"], "Memory")
        self.assertIn("sizeLimit", vols["cache"]["emptyDir"])
        self.assertTrue(self.pod["containers"][0]["securityContext"]["readOnlyRootFilesystem"])
        self.assertIn("umask 077", self.script)

    def test_listed_in_the_kustomization(self):
        self.assertIn("rclone-specpulse-cronjob.yaml", doc("kustomization.yaml")["resources"])

    def test_the_reader_secret_is_listed_and_every_value_is_encrypted(self):
        self.assertIn("specpulse-backups-reader.sops.yaml", doc("kustomization.yaml")["resources"])
        s = doc("specpulse-backups-reader.sops.yaml")
        self.assertEqual((s["kind"], s["metadata"]["name"], s["metadata"]["namespace"]),
                         ("Secret", "specpulse-backups-reader", "backup-offsite"))
        # exactly the two keys the CronJob mounts as files, and no plaintext value
        items = {i["key"] for v in self.pod["volumes"] if v["name"] == "reader" for i in v["secret"]["items"]}
        self.assertEqual(set(s["stringData"]), items)
        self.assertTrue(all(str(v).startswith("ENC[AES256_GCM,") for v in s["stringData"].values()))
        self.assertNotIn("data", s)


if __name__ == "__main__":
    unittest.main()
