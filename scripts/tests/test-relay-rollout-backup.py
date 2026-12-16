#!/usr/bin/env python3
"""Restore a real rollout backup using the deployment's pinned, restricted images.

All data and PostgreSQL roles are disposable fixtures; no cluster access or
production credentials are used. Docker and PyYAML are required.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import uuid
import yaml

import gzip

ROOT = Path(__file__).resolve().parents[2]
MANIFESTS = ROOT / "kubernetes/apps/apps/relay"
backup = list(yaml.safe_load_all((MANIFESTS / "backup.yaml").read_text()))
scripts = next(d for d in backup if d["kind"] == "ConfigMap")["data"]
deployment = next(d for d in yaml.safe_load_all((MANIFESTS / "relay.yaml").read_text()) if d["kind"] == "Deployment")
init_containers = deployment["spec"]["template"]["spec"]["initContainers"]
# From Relay v0.25.0 the session-release-floor gate is mandatory, after the backups and before migrate.
release = deployment["spec"]["template"]["metadata"]["annotations"]["chifor.me/release"]
version = re.fullmatch(r"relay-(\d+)\.(\d+)\.(\d+)-release-\d+", release)
assert version, release
# The image is pinned by digest: tie it to the annotation through the observer's release receipts, so a stale
# annotation cannot make the gate optional for a newer image.
receipts = json.loads((ROOT / "scripts/relay-phase-a/observer-config.json").read_text())["hub"]["receipts"]
image_releases = [r["release"] for r in receipts if r["imageDigest"] == init_containers[-1]["image"].split("@", 1)[1]]
assert image_releases == ["v" + ".".join(version.groups())], (image_releases, release)
floor_required = (int(version[1]), int(version[2])) >= (0, 25)
assert [c["name"] for c in init_containers] == [
    "backup-database", "backup-artifacts", *(["session-release-floor"] if floor_required else []), "migrate"], \
    [c["name"] for c in init_containers]
database, artifacts, migrate = init_containers[0], init_containers[1], init_containers[-1]
cron_pod = next(d for d in backup if d["kind"] == "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
archive_rows = next(c for c in cron_pod["initContainers"] if c["name"] == "archive-rows")
archive_set = next(c for c in cron_pod["containers"] if c["name"] == "archives")
name = "relay-rollout-backup-test-" + uuid.uuid4().hex[:10]
fixture_user = f"{os.getuid()}:{os.getgid()}"
assert os.getuid() != 0, "Run the restricted backup fixture as an unprivileged user"


def docker(*args, data=None, check=True, timeout=90):
    result = subprocess.run(["docker", *args], input=data, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError("Docker fixture failed: " + result.stderr.decode(errors="replace")[-2500:])
    return result


def sql(statement, database_name="relay", role="postgres", check=True):
    return docker("exec", "-i", name, "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", role,
                  "-d", database_name, data=statement.encode(), check=check)


# Separate network fetch time from the bounded fixture commands on cold runners.
for image in [database["image"], artifacts["image"]]:
    docker("pull", image, timeout=300)

with tempfile.TemporaryDirectory(prefix="relay-rollout-backup-") as temporary:
    temporary = Path(temporary)
    temporary.chmod(0o755)
    for child in ["scripts", "dumps", "artifacts", "tmp"]:
        (temporary / child).mkdir()
    for filename, content in scripts.items():
        (temporary / "scripts" / filename).write_text(content)
    manifest = {"id": "rollout-test", "version": "1.0.0", "description": "Unicode λ and escaped\nline"}
    source = "export default () => {};\n"
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    sha = hashlib.sha256((canonical + "\n" + source).encode()).hexdigest()
    plugin = temporary / "artifacts" / "plugins" / sha
    plugin.mkdir(parents=True)
    (plugin / "index.mjs").write_text(source)
    restricted = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
    mounts = ["-v", f"{temporary / 'dumps'}:/dumps", "-v", f"{temporary / 'scripts'}:/scripts:ro", "-v", f"{temporary / 'tmp'}:/tmp"]
    # No Docker network: the server has only loopback, and the dump container joins its network namespace.
    try:
        docker("run", "-d", "--name", name, "--network", "none", "--user", "70:70", *restricted,
               "--tmpfs", "/var/lib/postgresql/data:uid=70,gid=70,mode=0770", "--tmpfs", "/var/run/postgresql:uid=70,gid=70,mode=0770",
               "--tmpfs", "/tmp", "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "-e", "POSTGRES_DB=relay", database["image"])
        for _ in range(60):
            if docker("exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres", "-d", "relay", check=False).returncode == 0:
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("Disposable PostgreSQL did not become ready")
        # The archive fixture: one ready archive with its file, and one deleted row without one.
        stream = os.urandom(4096) + bytes(4096)
        body = gzip.compress(stream, mtime=0)
        ready_storage, deleted_storage = str(uuid.uuid4()), str(uuid.uuid4())
        store = temporary / "agent-archives" / "store"
        for area in ["ready", "trash"]:
            (store / area).mkdir(parents=True, mode=0o700)
        (store / "ready" / (ready_storage + ".tar.gz")).write_bytes(body)
        (store / "ready" / (ready_storage + ".tar.gz")).chmod(0o600)
        (temporary / "set").mkdir()
        sql("CREATE ROLE relay_backup LOGIN BYPASSRLS; CREATE ROLE relay_migrator LOGIN; "
            "CREATE TABLE plugin_states(sha256 text,manifest jsonb,previous jsonb); "
            "CREATE TABLE preserved(id integer PRIMARY KEY,body text); "
            "CREATE TABLE agent_archives(tenant_id uuid,id uuid,storage_id uuid UNIQUE,state text,stored_bytes bigint,"
            "stream_bytes bigint,stream_sha256 text,summary jsonb,captured_at timestamptz); "
            "INSERT INTO preserved VALUES(1,'before migration'),(2,'Unicode λ'); "
            "INSERT INTO plugin_states VALUES('" + sha + "',$manifest$" + canonical + "$manifest$,NULL); "
            f"INSERT INTO agent_archives VALUES(gen_random_uuid(),gen_random_uuid(),'{ready_storage}','ready',{len(body)},"
            f"{len(stream)},'{hashlib.sha256(stream).hexdigest()}',$j${{\"note\":\"tab\\there λ\"}}$j$,now()),"
            f"(gen_random_uuid(),gen_random_uuid(),'{deleted_storage}','deleted',0,NULL,NULL,'{{}}',now()); "
            "GRANT USAGE ON SCHEMA public TO relay_backup; "
            "GRANT SELECT ON ALL TABLES IN SCHEMA public TO relay_backup;")
        assert sql("DELETE FROM preserved;", role="relay_backup", check=False).returncode != 0
        # Execute the exact deployment init command with unprivileged fixture ownership.
        docker("run", "--rm", "--network", "container:" + name, "--user", fixture_user, *restricted, *mounts,
               "-e", "PGHOST=127.0.0.1", "-e", "PGUSER=relay_backup", "-e", "PGDATABASE=relay", "-e", "PGCONNECT_TIMEOUT=15",
               "-e", "POD_UID=rollout-test", database["image"], *database["command"])
        docker("run", "--rm", "--network", "none", "--user", fixture_user, *restricted, *mounts,
               "-v", f"{temporary / 'artifacts'}:/artifacts:ro", "-e", "POD_UID=rollout-test", artifacts["image"], *artifacts["command"])
        proof = json.loads((temporary / "tmp" / "relay-pre-migration-backup.json").read_text())
        generation = temporary / "dumps" / proof["generation"]
        archive = (generation / "relay.dump").read_bytes()
        assert hashlib.sha256(archive).hexdigest() == proof["dumpSha256"]
        sql("CREATE DATABASE relay_restore OWNER relay_migrator;")
        docker("exec", "-i", name, "pg_restore", "-U", "relay_migrator", "-d", "relay_restore",
               "--no-owner", "--no-acl", "--exit-on-error", data=archive)
        assert sql("SELECT * FROM preserved ORDER BY id", "relay_restore").stdout == sql("SELECT * FROM preserved ORDER BY id").stdout
        assert sql("SELECT DISTINCT tableowner FROM pg_tables WHERE schemaname='public'", "relay_restore").stdout.strip() == b"relay_migrator"
        assert (generation / "plugins" / sha / "index.mjs").read_text() == source
        # Re-enter the completed publisher with no staging tree: init retry is idempotent.
        docker("run", "--rm", "--network", "none", "--user", fixture_user, *restricted, *mounts,
               "-v", f"{temporary / 'artifacts'}:/artifacts:ro", "-e", "POD_UID=rollout-test", artifacts["image"], *artifacts["command"])
        assert json.loads((temporary / "tmp" / "relay-pre-migration-backup.json").read_text()) == proof
        # The CronJob's matched archive set on this real dump: archive-rows reads agent_archives from the pod's own
        # generation with real pg_restore, then archive-set copies and checks the file, both under their own images.
        docker("run", "--rm", "--network", "none", "--user", fixture_user, *restricted, "-v", f"{temporary / 'dumps'}:/dumps:ro",
               "-v", f"{temporary / 'scripts'}:/scripts:ro", "-v", f"{temporary / 'tmp'}:/tmp", "-e", "POD_UID=rollout-test",
               archive_rows["image"], *archive_rows["command"])
        extracted = (temporary / "tmp" / "archive-rows" / "agent-archives.sql").read_text()
        assert extracted.count("COPY public.agent_archives (") == 1 and ready_storage in extracted
        docker("run", "--rm", "--network", "none", "--user", fixture_user, *restricted, "-v", f"{temporary / 'dumps'}:/dumps:ro",
               "-v", f"{temporary / 'agent-archives'}:/agent-archives:ro", "-v", f"{temporary / 'set'}:/set",
               "-v", f"{temporary / 'scripts'}:/scripts:ro", "-v", f"{temporary / 'tmp'}:/tmp", "-e", "POD_UID=rollout-test",
               archive_set["image"], *archive_set["command"])
        matched = temporary / "set" / proof["generation"]
        listing = json.loads((matched / "archives.json").read_text())
        assert [a["storage_id"] for a in listing["archives"]] == [ready_storage] and listing["rows"] == 2
        assert (matched / "archives" / (ready_storage + ".tar.gz")).read_bytes() == body
        assert (matched / "db" / "relay.dump").read_bytes() == archive
        for line in (matched / "SHA256SUMS").read_text().splitlines():
            digest, member = line.split("  ")
            assert hashlib.sha256((matched / member).read_bytes()).hexdigest() == digest, member
        # One publisher at a time, under the pinned image's flock: a second run waits while another container holds
        # the set root's lock, then finds this pod's set already published and changes nothing.
        published = sorted(p.name for p in (temporary / "set").iterdir())
        assert ".publish.lock" in published, published
        docker("run", "-d", "--name", name + "-lock", "--network", "none", "--user", fixture_user, *restricted,
               "-v", f"{temporary / 'set'}:/set", "-v", f"{temporary / 'tmp'}:/tmp", archive_set["image"],
               "flock", "/set/.publish.lock", "sh", "-c", "touch /tmp/lock-held && sleep 5")
        for _ in range(100):
            if (temporary / "tmp" / "lock-held").exists():
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("The lock holder did not take the lock")
        started = time.monotonic()
        second = docker("run", "--rm", "--network", "none", "--user", fixture_user, *restricted, "-v", f"{temporary / 'dumps'}:/dumps:ro",
                        "-v", f"{temporary / 'agent-archives'}:/agent-archives:ro", "-v", f"{temporary / 'set'}:/set",
                        "-v", f"{temporary / 'scripts'}:/scripts:ro", "-v", f"{temporary / 'tmp'}:/tmp", "-e", "POD_UID=rollout-test",
                        archive_set["image"], *archive_set["command"])
        waited, output = time.monotonic() - started, (second.stdout + second.stderr).decode()
        assert waited >= 3, f"the second publisher did not wait for the lock ({waited:.1f} s)"
        assert "getting lock took" in output and "is already published; nothing to do" in output, output
        assert sorted(p.name for p in (temporary / "set").iterdir()) == published
        docker("rm", "-f", name + "-lock", check=False)
        # Run the script-level corruption/retention/retry suite under the exact Node image too.
        gate_tests = ROOT / "scripts/tests/test-relay-backup.py"
        with tempfile.TemporaryDirectory(prefix="relay-node-wrapper-") as wrapper_dir:
            wrapper = Path(wrapper_dir) / "node"
            wrapper.write_text("#!/bin/sh\ncase_root=${DUMP_ROOT%/dumps}\nexec docker run --rm --network none --user " + fixture_user +
                               " --read-only --cap-drop ALL --security-opt no-new-privileges -v \"$case_root:$case_root\" -e DUMP_ROOT -e ARTIFACT_ROOT -e POD_UID -e BACKUP_PUBLISHER -e BACKUP_RECEIPT"
                               " -e ARCHIVE_ROOT -e SET_ROOT -e ROWS_DIR -e SET_MARGIN_BYTES " + artifacts["image"] + " node \"$@\"\n")
            wrapper.chmod(0o700)
            subprocess.run(["python3", str(gate_tests)], env={**os.environ, "RELAY_NODE_BIN": str(wrapper)}, check=True, timeout=600)
    finally:
        docker("rm", "-f", name, name + "-lock", check=False)

# The restore drill's own container sequence on its local fixture (tmpfs keepers, the credential handoff, Kopia's
# restore, the set checks, PostgreSQL with the bootstrap roles from Git, pg_restore, the store/ready copy), under
# the CronJob's pinned images. No cluster access and no network.
drill = ROOT / "scripts/relay-archive-restore-drill.sh"
kopia = next(line.split("=", 1)[1] for line in drill.read_text().splitlines() if line.startswith("KOPIA_IMAGE="))
docker("pull", kopia, timeout=300)
result = subprocess.run(["bash", str(drill), "--self-test"], capture_output=True, text=True, timeout=600,
                        env={**os.environ, "DRILL_NODE_IMAGE": archive_set["image"], "DRILL_PG_IMAGE": archive_rows["image"]})
assert result.returncode == 0 and "SELF-TEST PASSED" in result.stdout, (result.stdout + result.stderr)[-4000:]
print("PASS: restricted pre-migration dump, artifact gate, checksum validation, real restore, matched archive set,"
      " its lock and retry invariants, and the restore drill's self-test")
