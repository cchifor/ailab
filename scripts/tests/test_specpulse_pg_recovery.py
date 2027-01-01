"""The recovery point of specpulse-pg around the move to PostgreSQL: kubernetes/apps/specpulse-move/recovery.

Its script runs the nightly dump once and, to rehearse, restores it into a scratch database and compares. What is kept
here: the script holds the nightly dump's own script word for word, it refuses every name but a scratch one before it
asks the server, nothing in it removes a database, and the Jobs and the scratch database that a step of the runbook
lists are of one fixed form. The script against a real server needs the server's image and is not run here.
"""

import os
import pathlib
import re
import subprocess
import tempfile
import time
import unittest

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
SITE = REPO / "kubernetes/apps/apps/specpulse"
RECOVERY = REPO / "kubernetes/apps/specpulse-move/recovery"
SCRIPT = RECOVERY / "pg-recovery.sh"
FLUX = REPO / "kubernetes/apps/clusters/ai/specpulse-move.yaml"
JOB = re.compile(r"specpulse-pg-(rehearsal|dump-once)-r([1-9][0-9]*)")
MODES = {"rehearsal": "rehearse", "dump-once": "dump"}
BEGIN = "# ---- the nightly dump, word for word: begin"
END = "# ---- the nightly dump, word for word: end"


def load(path):
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]


def nightly():
    """The pod of the nightly dump, as pg-dump-cronjob.yaml has it."""
    [cron] = [doc for doc in load(SITE / "pg-dump-cronjob.yaml") if doc["kind"] == "CronJob"]
    return cron["spec"]["jobTemplate"]["spec"]["template"]


def listed():
    """The objects of the step that the repository is at; none while no step lists the directory."""
    if not (RECOVERY / "kustomization.yaml").exists():
        return []
    [found] = load(RECOVERY / "kustomization.yaml")
    return [doc for name in found["resources"] for doc in load(RECOVERY / name)]


class Script(unittest.TestCase):
    def setUp(self):
        self.text = SCRIPT.read_text(encoding="utf-8")

    def test_the_nightly_dump_is_in_it_word_for_word(self):
        [script] = nightly()["spec"]["containers"][0]["args"]
        self.assertEqual(self.text.count(BEGIN), 1)
        self.assertEqual(self.text.count(END), 1)
        between = self.text.split(BEGIN, 1)[1].split("\n", 1)[1].split(END, 1)[0]
        self.assertEqual(between, script)

    def run_it(self, mode, **environment):
        with tempfile.TemporaryDirectory() as directory:
            said = subprocess.run(
                ["bash", str(SCRIPT), mode], capture_output=True, text=True, timeout=60, check=False,
                env={"PATH": os.environ["PATH"], "RECOVERY_TERMINATION": f"{directory}/term", **environment})  # fmt: skip
            told = pathlib.Path(directory, "term")
            return said.returncode, said.stdout + said.stderr, told.read_text() if told.exists() else ""

    def test_the_deadline_leaves_the_last_line_and_ends_the_dump(self):
        """The Job's deadline is a SIGTERM to the pod's first process. The run is ended with what it was doing, the
        half-made dump is taken away as at any end, and the last line and the termination message say `exit=143`."""
        with tempfile.TemporaryDirectory() as directory:
            work = pathlib.Path(directory)
            (work / "bin").mkdir()
            (work / "dumps").mkdir()
            for name in ("psql", "pg_dumpall", "pg_dump", "pg_restore", "df"):
                (work / "bin" / name).write_text({
                    "psql": '#!/bin/sh\ncase "$*" in *datname*) echo specpulse ;; *) echo t ;; esac\n',
                    "df": "#!/bin/sh\necho x; echo x 1 1 99999\n",
                    "pg_dump": f'#!/bin/sh\ntouch "{work}/dumping"\nexec sleep 60\n',
                }.get(name, "#!/bin/sh\n"), encoding="utf-8")
                (work / "bin" / name).chmod(0o755)
            text = self.text.replace("/dumps", str(work / "dumps"))
            (work / "pg-recovery.sh").write_text(text, encoding="utf-8")
            for mode, name in (("dump", "DUMP_ONCE"), ("rehearse", "REHEARSAL")):
                (work / "dumping").unlink(missing_ok=True)
                run = subprocess.Popen(
                    ["bash", str(work / "pg-recovery.sh"), mode], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, start_new_session=True,
                    env={"PATH": f"{work}/bin:{os.environ['PATH']}", "RECOVERY_TERMINATION": f"{work}/term",
                         **({"SCRATCH": "specpulse_rehearsal_r1"} if mode == "rehearse" else {})})  # fmt: skip
                for _ in range(600):
                    if (work / "dumping").exists():
                        break
                    time.sleep(0.05)
                self.assertTrue((work / "dumping").exists(), "it never came to the dump")
                run.terminate()  # the first process alone, as the kubelet does
                said, _ = run.communicate(timeout=30)
                self.assertEqual(run.returncode, 143, said)
                self.assertEqual(said.splitlines()[-1], f"{name}_FAILED exit=143", said)
                self.assertEqual((work / "term").read_text(encoding="utf-8"), f"{name}_FAILED exit=143\n")
                self.assertEqual(list((work / "dumps").iterdir()), [], "a half-made dump is left")
                self.assertNotIn("sleep 60", subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout)

    def test_the_rehearsal_waits_five_minutes_for_the_scratch_database_and_no_longer(self):
        """The operator makes the scratch database from its object while this Job starts. The script's own loop, run
        with a server that knows the database from its n-th answer on: it asks every 10 seconds, goes on as soon as the
        database is there, and ends with its FATAL line at the 30th answer that has none."""
        lines = self.text.splitlines()
        first = lines.index("tries=0")
        last = lines.index("done", first)
        self.assertEqual(lines[first + 1], 'until sql -d "$SCRATCH" -c "select 1" > /dev/null 2>&1; do')
        self.assertLess(last, next(n for n, line in enumerate(lines) if line.lstrip().startswith("writing ")))
        loop = "\n".join(lines[first : last + 1])
        for there_at, code, slept in ((1, 0, 0), (2, 0, 1), (30, 0, 29), (31, 1, None), (1000, 1, None)):
            run = subprocess.run(
                ["bash", "-c", f"""SCRATCH=specpulse_rehearsal_r1; asked=0; slept=0
sql() {{ [ "$*" = '-d specpulse_rehearsal_r1 -c select 1' ] || exit 8; asked=$((asked + 1)); [ "$asked" -ge {there_at} ]; }}
sleep() {{ [ "$1" = 10 ] || exit 9; slept=$((slept + 1)); }}
{loop}
echo "went on after $slept waits"
"""], capture_output=True, text=True, timeout=60)  # fmt: skip
            self.assertEqual(run.returncode, code, (there_at, run.stdout, run.stderr))
            if code:
                self.assertEqual(run.stdout, "FATAL: no database specpulse_rehearsal_r1 after 5 minutes\n", there_at)
            else:
                self.assertEqual(run.stdout, f"went on after {slept} waits\n", there_at)

    def test_it_refuses_every_name_but_a_scratch_one_before_it_asks_the_server(self):
        for scratch in ("specpulse", "specpulse_m2", "", "postgres", "specpulse_rehearsal", "specpulse_rehearsal_r",
                        "specpulse_rehearsal_r1 ", "specpulse_rehearsal_r1; x", "x_specpulse_rehearsal_r1",
                        'specpulse_rehearsal_r1"', "SPECPULSE_REHEARSAL_R1"):  # fmt: skip
            code, text, told = self.run_it("rehearse", SCRATCH=scratch)
            self.assertEqual((code, told), (2, "REHEARSAL_FAILED exit=2\n"), scratch)
            self.assertIn("FATAL: SCRATCH must be specpulse_rehearsal_r<n>", text, scratch)
            self.assertEqual(text.splitlines()[-1], "REHEARSAL_FAILED exit=2", scratch)
            self.assertNotIn("=== specpulse-pg dump", text, scratch)  # the dump's first line: nothing had begun

    def test_it_refuses_a_source_that_is_a_scratch_and_a_scratch_for_a_dump(self):
        for mode, environment, word in (
            ("rehearse", {"FROM": "specpulse_rehearsal_r1", "SCRATCH": "specpulse_rehearsal_r2"}, "FROM does not name"),
            ("rehearse", {"FROM": "a name", "SCRATCH": "specpulse_rehearsal_r2"}, "FROM does not name"),
            ("dump", {"SCRATCH": "specpulse_rehearsal_r1"}, "SCRATCH is for rehearse alone"),
            ("drop", {}, "the mode is dump or rehearse"),
            ("", {}, "the mode is dump or rehearse"),
        ):  # fmt: skip
            code, text, _ = self.run_it(mode, **environment)
            self.assertEqual(code, 2, (mode, environment))
            self.assertIn(word, text)
            self.assertNotIn("=== specpulse-pg dump", text)

    def test_nothing_in_it_removes_a_database_and_only_the_scratch_is_written(self):
        code = "\n".join(line for line in self.text.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotRegex(code, r"(?i)\bdrop\s|dropdb|--clean\b|--create\b|\btruncate\b|\bdelete\s+from\b|\bupdate\s|\binsert\s")
        after = code.split("pg_restore --list", 1)[1]  # the nightly dump's own part reads only
        writes = re.findall(r"^.*\bwriting\b.*$", after, re.M)
        self.assertEqual(len(writes), 3, writes)  # the function, and its two uses
        for line in writes[1:]:
            self.assertIn("writing p", line)
        self.assertEqual(len(re.findall(r'-d "\$SCRATCH"', after)), 5)  # the wait, two looks, and the two that write
        self.assertEqual(len(re.findall(r"writing psql[^\n]*-d \"\$SCRATCH\"[^\n]*REVOKE ALL ON DATABASE", after)), 1)
        self.assertEqual(len(re.findall(r"writing pg_restore [^\n]*\\\n +-d \"\$SCRATCH\" \"\$DUMPED\"", after)), 1)
        self.assertNotRegex(after, r"default_transaction_read_only=off(?!\" \"\$@\")")

    def test_the_restore_is_one_transaction_and_shows_no_message_of_the_server(self):
        self.assertIn("pg_restore --no-owner --no-privileges --single-transaction --exit-on-error", self.text)
        self.assertNotRegex(self.text, r'echo[^\n]*\$ERRORS')


# The certificate of the server's CA, and never the Secret's other key, which is the CA's private key.
AUTHORITY = {"name": "ca", "secret": {"secretName": "specpulse-pg-ca", "defaultMode": 0o440,
                                      "items": [{"key": "ca.crt", "path": "ca.crt"}]}}  # fmt: skip


class Nightly(unittest.TestCase):
    """The nightly dump sends the owner's password, and so do the Jobs here, which are its pod: to a server whose
    certificate is checked, by the name that the move's preflight checks it for."""

    def test_it_checks_the_server_before_it_sends_the_password(self):
        pod = nightly()["spec"]
        [box] = pod["containers"]
        env = {entry["name"]: entry.get("value") for entry in box["env"]}
        self.assertEqual((env["PGHOST"], env["PGSSLMODE"], env["PGSSLROOTCERT"]),
                         ("specpulse-pg-rw.specpulse.svc", "verify-full", "/run/specpulse-db/ca/ca.crt"))  # fmt: skip
        self.assertIn({"name": "ca", "mountPath": "/run/specpulse-db/ca", "readOnly": True}, box["volumeMounts"])
        self.assertEqual([volume for volume in pod["volumes"] if "secret" in volume], [AUTHORITY])
        for path in (RECOVERY.parent / "preflight-job.yaml", RECOVERY.parent / "move-job.yaml"):
            if path.exists():  # the same name as theirs: the preflight has asked the certificate for it
                [job] = load(path)
                theirs = {entry["name"]: entry.get("value") for entry in job["spec"]["template"]["spec"]["containers"][0]["env"]}
                self.assertEqual(theirs["PG_HOST"], env["PGHOST"], path.name)


class Objects(unittest.TestCase):
    """The Jobs and the scratch database of the step that the repository is at. Each test passes on none."""

    def jobs(self):
        return [doc for doc in listed() if doc["kind"] == "Job"]

    def test_only_jobs_and_scratch_databases(self):
        self.assertLessEqual({doc["kind"] for doc in listed()}, {"Job", "Database"})
        if listed():
            [found] = load(RECOVERY / "kustomization.yaml")
            self.assertEqual(set(found), {"apiVersion", "kind", "resources", "configMapGenerator"})
            self.assertEqual(found["configMapGenerator"], [
                {"name": "specpulse-pg-recovery-script", "namespace": "specpulse", "files": ["pg-recovery.sh"]}])  # fmt: skip
            self.assertTrue(self.jobs())

    def test_a_job_is_the_nightly_dump_with_the_script(self):
        model = nightly()
        for job in self.jobs():
            name = job["metadata"]["name"]
            found = JOB.fullmatch(name)
            self.assertTrue(found, name)
            kind, number = found.groups()
            self.assertEqual(job["metadata"]["namespace"], "specpulse")
            self.assertEqual(job["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/force": "enabled"})
            spec = job["spec"]
            self.assertEqual(spec["backoffLimit"], 0, name)  # one try; a repeat is a new number
            self.assertNotIn("ttlSecondsAfterFinished", spec)  # Flux would make it again, and it would run again
            self.assertLessEqual(spec["activeDeadlineSeconds"], 7200)
            template, pod, box = spec["template"], spec["template"]["spec"], spec["template"]["spec"]["containers"][0]
            self.assertEqual(template["metadata"], model["metadata"])  # the label that the server admits, and Velero's
            for key in ("restartPolicy", "automountServiceAccountToken", "enableServiceLinks", "affinity", "securityContext"):
                self.assertEqual(pod[key], model["spec"][key], key)
            self.assertEqual(set(pod), {"restartPolicy", "automountServiceAccountToken", "enableServiceLinks", "affinity",
                                        "securityContext", "containers", "volumes"})  # fmt: skip
            self.assertEqual(len(pod["containers"]), 1)
            theirs = model["spec"]["containers"][0]
            self.assertEqual(box["image"], theirs["image"])
            self.assertEqual((box["command"], box["args"]),
                             (["/bin/bash", "/opt/specpulse-pg-recovery/pg-recovery.sh"], [MODES[kind]]))  # fmt: skip
            self.assertEqual(box["resources"], theirs["resources"])
            self.assertEqual(box["securityContext"], {**theirs["securityContext"], "readOnlyRootFilesystem": True})
            own = [entry for entry in box["env"] if entry["name"] in ("FROM", "SCRATCH")]
            # The deadline deletes the pod and its log: the script ends itself one to five minutes below it.
            ends = [entry for entry in box["env"] if entry["name"] == "RECOVERY_ENDS_AFTER"]
            self.assertEqual(len(ends), 1, name)
            self.assertTrue(60 <= spec["activeDeadlineSeconds"] - int(ends[0]["value"]) <= 300, name)
            self.assertEqual([entry for entry in box["env"] if entry not in own + ends], theirs["env"])  # read-only, the owner
            wanted = [{"name": "FROM", "value": "specpulse"}]
            if kind == "rehearsal":
                wanted.append({"name": "SCRATCH", "value": f"specpulse_rehearsal_r{number}"})
            self.assertEqual(own, wanted, name)
            self.assertNotIn("envFrom", box)
            self.assertEqual(box["volumeMounts"], [
                {"name": "dumps", "mountPath": "/dumps"},
                {"name": "ca", "mountPath": "/run/specpulse-db/ca", "readOnly": True},
                {"name": "script", "mountPath": "/opt/specpulse-pg-recovery", "readOnly": True},
                {"name": "tmp", "mountPath": "/tmp"}])  # fmt: skip
            self.assertEqual(pod["volumes"], [
                {"name": "dumps", "persistentVolumeClaim": {"claimName": "specpulse-pg-dumps"}},
                AUTHORITY,
                {"name": "script", "configMap": {"name": "specpulse-pg-recovery-script", "defaultMode": 0o444}},
                {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}}])  # fmt: skip

    def test_a_scratch_database_is_never_the_sites_and_goes_with_its_object(self):
        """`databaseReclaimPolicy: delete` is what takes the scratch away, when its object leaves Git. So the object can
        name a scratch database only, and only beside the rehearsal of the same number."""
        numbers = [JOB.fullmatch(job["metadata"]["name"]).group(2) for job in self.jobs()
                   if JOB.fullmatch(job["metadata"]["name"]).group(1) == "rehearsal"]  # fmt: skip
        databases = [doc for doc in listed() if doc["kind"] == "Database"]
        self.assertEqual(len(databases), len(numbers))
        self.assertLessEqual(len(numbers), 1)
        for doc, number in zip(databases, numbers):
            self.assertEqual(doc["apiVersion"], "postgresql.cnpg.io/v1")
            self.assertEqual((doc["metadata"]["name"], doc["metadata"]["namespace"]),
                             (f"specpulse-rehearsal-r{number}", "specpulse"))  # fmt: skip
            self.assertEqual(doc["spec"], {
                "cluster": {"name": "specpulse-pg"}, "name": f"specpulse_rehearsal_r{number}", "ensure": "present",
                "owner": "specpulse_owner", "template": "template0", "encoding": "UTF8", "localeProvider": "libc",
                "localeCollate": "C", "localeCType": "C", "databaseReclaimPolicy": "delete"})  # fmt: skip
        for path in (*SITE.glob("*.yaml"), *RECOVERY.parent.glob("*.yaml")):  # and nowhere else is one that goes
            for doc in load(path):
                if isinstance(doc, dict) and doc.get("kind") == "Database":
                    self.assertEqual(doc["spec"]["databaseReclaimPolicy"], "retain", path.name)

    def test_flux_applies_them_after_the_site_and_waits_for_none(self):
        units = {doc["metadata"]["name"]: doc["spec"] for doc in load(FLUX)}
        self.assertEqual("specpulse-pg-recovery" in units, bool(listed()))
        if listed():
            spec = units["specpulse-pg-recovery"]
            self.assertEqual(spec["path"], "./kubernetes/apps/specpulse-move/recovery")
            self.assertEqual(spec["dependsOn"], [{"name": "apps"}])
            self.assertIs(spec["wait"], False)  # a failed or a long Job must not keep the next step from being applied
            self.assertIs(spec["prune"], True)  # what leaves Git leaves the cluster: the scratch database with its object
            self.assertNotIn("healthChecks", spec)
            self.assertNotIn("postBuild", spec)  # it would rewrite the script's variables


if __name__ == "__main__":
    unittest.main()
