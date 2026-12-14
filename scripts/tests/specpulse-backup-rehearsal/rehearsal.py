"""Local Docker rehearsal of the SpecPulse hosted backup and restore drill (phase 2.5, Verification 3).

Runs inside the rehearsal image (tooling image + docker CLI, the Docker socket mounted) and drives sibling containers on an
internal 10.251.78.0/24 network: synthetic control/customers volumes (setgid roots, a root-owned lost+found, a SQLite
database whose WAL was left by a killed writer, symlinks, a sparse file, dotfiles), a real PostgreSQL from the pinned CNPG
image, the pinned SpecPulse image as the copy pod, real age with a throwaway key. It runs the real capture path
(`docker exec` standing in for `kubectl exec`), restores into fresh volumes and a fresh PostgreSQL, and checks. No cluster,
no Gitea, no Drive, no real key. Prints PASS/FAIL lines only.
"""
import hashlib
import inspect
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import traceback

REPO = pathlib.Path("/w")
# The PRODUCTION package, installed in the image's site-packages and imported under `python -I`: no path injection, so the
# rehearsal fails when the image cannot import its own tools. (Only the test fixtures come from the checkout.)
from specpulse_backup import capture, cli, inventory, lib, stream, verify  # noqa: E402
sys.path.insert(0, str(REPO / "scripts" / "tests"))
import test_specpulse_hosted_backup as fx  # noqa: E402

SP_IMAGE = "registry.chifor.me/specpulse/specpulse@sha256:1a3ff73e93835d299431b24d44b477b6fb86c03f1c5d3b5831a4651bbe94b542"
PG_IMAGE = "ghcr.io/cloudnative-pg/postgresql@sha256:70664ebcfa1100361b5bdc28bbf06fdbe08db2dc4ad7bd14de33c5e05fe8ea8e"
TOOLS_IMAGE = "sp-backup-tools:local"
NET = "sp25r-net"
P = "sp25r-"
SENTINEL = "SYNTHETIC-SENTINEL-7f3c9a"
results = []
made = {"containers": set(), "volumes": set()}


def check(name, ok):
    results.append((name, bool(ok)))
    print("%s %s" % ("PASS" if ok else "FAIL", name), flush=True)


def d(*args, input=None, check_rc=True, timeout=300):
    proc = subprocess.run(["docker", *args], input=input, capture_output=True, timeout=timeout)
    if check_rc and proc.returncode:
        raise RuntimeError("docker %s failed: %s" % (args[0], proc.stderr.decode()[-400:]))
    return proc


def run(name, image, *args, entrypoint=None, user=None, mounts=(), tmpfs=(), net=NET, detach=True, extra=()):
    cmd = ["run", "--name", P + name, "--network", net]
    cmd += ["-d"] if detach else []
    cmd += ["--user", user] if user else []
    cmd += ["--entrypoint", entrypoint] if entrypoint else []
    for m in mounts:
        cmd += ["-v", m]
    for t in tmpfs:
        cmd += ["--tmpfs", t]
    cmd += list(extra) + [image, *args]
    made["containers"].add(P + name)
    return d(*cmd)


def volume(name):
    d("volume", "create", P + name)
    made["volumes"].add(P + name)
    return P + name


def cleanup():
    for c in sorted(made["containers"]):
        d("rm", "-f", c, check_rc=False)
    for v in sorted(made["volumes"]):
        d("volume", "rm", "-f", v, check_rc=False)
    d("network", "rm", NET, check_rc=False)


def seed_script():
    src = ["import sqlite3, os, sys, time, pathlib", "IDENTITY_SQL = %r" % fx.IDENTITY_SQL, "WS1 = %r" % fx.WS1,
           inspect.getsource(fx.make_identity), inspect.getsource(fx.make_workspace)]
    src.append('''
make_identity("/control/identity.db")
ws = pathlib.Path("/data/workspaces") / WS1
ws.mkdir(parents=True)
make_workspace(str(ws / "app.db"))
os.makedirs("/data/home", mode=0o700)
os.chmod("/data/home", 0o700)
open("/data/home/.gitconfig", "w").write("[user]\\n")
open("/control/seats.toml", "w").write("seats = []\\n")
os.chmod("/control/seats.toml", 0o600)
open("/control/api-key", "w").write("k" * 40)
os.chmod("/control/api-key", 0o600)
open("/control/identity.db.lock", "w").close()
os.symlink("../workspaces", "/data/home/ws-link")
with open("/data/home/sparse.bin", "wb") as f:
    f.seek(8 * 1024 * 1024); f.write(b"end")
os.makedirs("/data/home/repos/r1/.git", exist_ok=True)
open("/data/home/repos/r1/.git/HEAD", "w").write("ref: refs/heads/main\\n")
# a live-style WAL: a writer commits without a checkpoint and is then killed
c = sqlite3.connect("/control/identity.db", isolation_level=None)
c.execute("PRAGMA journal_mode=WAL"); c.execute("PRAGMA wal_autocheckpoint=0")
c.execute("INSERT INTO tickets VALUES (x'ff', 'k', 9, x'aa')")
print("ready", flush=True)
time.sleep(600)
''')
    return "\n".join(src)


def exec_in(name, *cmd, user=None, input=None, check_rc=True):
    argv = ["exec", "-i"] + (["--user", user] if user else []) + [P + name, *cmd]
    return d(*argv, input=input, check_rc=check_rc)


def inv_of(copy):
    out = exec_in(copy, "python", "-I", "/scratch/tools/podjob.py", "inventory", "/control", "/data").stdout
    return json.loads(out)


def ship(name, dest):
    exec_in(name, "mkdir", "-p", dest, user="10001")
    exec_in(name, "tar", "-x", "-C", dest, input=cli.tools_tar(), user="10001")


def wait_pg(name, sock):
    for _ in range(60):
        if d("exec", P + name, "pg_isready", "-h", sock, check_rc=False).returncode == 0:
            return
        time.sleep(1)
    raise RuntimeError("postgres not ready")


def pg_cmd(extra_logging):
    return ("set -eu; initdb -D /pgdata/data -U postgres --auth-local=trust --auth-host=trust >/dev/null; "
            "exec postgres -D /pgdata/data -c listen_addresses=127.0.0.1 -c unix_socket_directories=/sock %s" % extra_logging)


QUIET = ("-c log_statement=none -c log_min_error_statement=panic -c log_min_messages=panic -c log_error_verbosity=terse "
         "-c log_connections=off -c log_disconnections=off")
SEED_SQL = """
create role identity login nosuperuser; create database identity owner identity;
\\c identity identity
create table realm (id text primary key, name text); insert into realm values ('r1','sp-login'),('r2','master');
create table client (id text primary key, realm_id text, client_id text);
insert into client values ('c1','r1','sp-login'),('c2','r2','sp-provision'),('c3','r2','admin-cli');
create table redirect_uris (client_id text, value text); insert into redirect_uris values ('c1','https://specpulse.ai/auth/callback');
create table identity_provider (internal_id text primary key, provider_alias text, realm_id text, enabled boolean);
insert into identity_provider values ('i1','google','r1',true);
create table broker_config (k text primary key, secret text); insert into broker_config values ('s','%s');
""" % SENTINEL


def main():
    outcome = 1
    try:
        d("network", "create", "--internal", "--subnet", "10.251.78.0/24", NET, check_rc=False)
        entry_smoke()
        key_id, key_pub = pathlib.Path("/tmp/id.txt"), None
        kg = subprocess.run(["age-keygen", "-o", str(key_id)], capture_output=True, text=True)
        key_pub = [w for w in kg.stderr.split() if w.startswith("age1")][-1]
        lib.check_recipients(key_pub + "\n", key_pub)

        # ---- source volumes: setgid root 0:10001 mode 2775 with a root-owned lost+found, as on qnap-iscsi
        vc, vd = volume("control"), volume("customers")
        for v, mount in ((vc, "/control"), (vd, "/data")):
            d("run", "--rm", "--user", "0", "--entrypoint", "sh", "-v", "%s:%s" % (v, mount), TOOLS_IMAGE, "-c",
              "chown 0:10001 %s && chmod 2775 %s && mkdir %s/lost+found && echo r > %s/lost+found/x" % ((mount,) * 4))
        run("seeder", TOOLS_IMAGE, "python", "-I", "-c", seed_script(), user="10001",
            mounts=["%s:/control" % vc, "%s:/data" % vd], extra=["-i"])
        for _ in range(60):
            if "ready" in d("logs", P + "seeder").stdout.decode():
                break
            time.sleep(1)
        d("kill", "-s", "KILL", P + "seeder")  # the writer dies with its WAL on the volume
        check("seed: killed writer left a non-empty -wal",
              d("run", "--rm", "--entrypoint", "sh", "-v", "%s:/control:ro" % vc, TOOLS_IMAGE, "-c",
                "test -s /control/identity.db-wal").returncode == 0)

        # ---- copy pod stand-in: the pinned SpecPulse image, uid 10001, both volumes read-only, memory scratch
        run("copy", SP_IMAGE, "-I", "-c", "import time; time.sleep(3600)", entrypoint="python", user="10001", net="none",
            mounts=["%s:/control:ro" % vc, "%s:/data:ro" % vd], tmpfs=["/scratch:size=512m,uid=10001,gid=10001"],
            extra=["--read-only"])
        ship("copy", "/scratch/tools")
        before = inv_of("copy")
        check("copy pod: roots 0:10001 setgid, other not writable",
              all(r["u"] == 0 and r["g"] == 10001 and r["setgid"] and not r["mode"] & 2 for r in before["roots"].values()))
        check("copy pod: no aliasing, no special files, owners 10001:10001",
              not before["alias"] and all(e["t"] != "x" and (e["u"], e["g"]) == (10001, 10001)
                                          for v in before["inventory"].values() for e in v))
        check("copy pod: lost+found excluded from the inventory",
              not any(e["p"].startswith("lost+found") for v in before["inventory"].values() for e in v))
        check("copy pod: GNU tar with the used options",
              exec_in("copy", "tar", "--help").returncode == 0 and b"--acls" in exec_in("copy", "tar", "--help").stdout)
        described = json.loads(exec_in("copy", "python", "-I", "/scratch/tools/podjob.py", "describe", "/control", "/data").stdout)
        check("baseline: databases described from a disposable copy (WAL row seen)",
              described["dbs"]["control/identity.db"]["counts"]["tickets"] == 4)

        # ---- source PostgreSQL
        d("run", "-d", "--name", P + "pg", "--user", "26", "--network", "none", "--entrypoint", "bash",
          "--tmpfs", "/pgdata:uid=26,gid=26", "--tmpfs", "/sock:uid=26,gid=26", PG_IMAGE, "-c", pg_cmd(""))
        made["containers"].add(P + "pg")
        wait_pg("pg", "/sock")
        exec_in("pg", "psql", "-h", "/sock", "-U", "postgres", "-d", "postgres", "-v", "ON_ERROR_STOP=1", input=SEED_SQL.encode())

        # ---- capture: the real pipeline, docker exec standing in for kubectl exec
        recipient = key_pub
        stage = pathlib.Path("/tmp/state/sets/.staging-20261214T101500Z")
        deadline = time.time() + 600
        arts = {}

        class K:  # exec_argv shape of kube.Kube, for docker
            @staticmethod
            def exec_argv(pod, container, cmd, ns=None, stdin=True):
                return ["docker", "exec"] + (["-i"] if stdin else []) + [P + pod] + list(cmd)

        prods = [("pg", ["docker", "exec", P + "pg", "bash", "-c",
                         cli.producer_script("pg_dump -Fc --no-acl -h /sock -U postgres identity")]),
                 ("control", ["docker", "exec", P + "copy", "python", "-I", "/scratch/tools/podjob.py", "tar", "/control"]),
                 ("customers", ["docker", "exec", P + "copy", "python", "-I", "/scratch/tools/podjob.py", "tar", "/data"])]
        for name, argv in prods:
            rec = capture.capture_stream(argv, recipient, stage, name, deadline)
            arts[rec.pop("name")] = rec
        check("capture: three artifacts, ciphertext only on disk", set(arts) == {"pg.age", "control.age", "customers.age"}
              and all(b"SYNTHETIC" not in (stage / n).read_bytes() for n in arts))
        check("capture: public-key-only verification passes", capture.verify_public(stage, arts) == [])
        after = inv_of("copy")
        check("capture: source inventory byte-identical before and after (including WAL, sidecars, locks)",
              before["inventory"] == after["inventory"])

        # source facts for the manifest
        def pq(sql, user="postgres"):
            return [ln for ln in exec_in("pg", "psql", "-h", "/sock", "-U", user, "-d", "identity", "-AtF", "|", "-c", sql)
                    .stdout.decode().splitlines() if ln]
        facts = {n: pq(q) for n, q in cli.PG_FACTS.items()}
        facts["counts"] = sorted(pq(cli.PG_COUNTS_SQL))
        facts["sp_install_absent"] = not any(c.endswith("/sp-install") for c in facts["clients"])
        manifest = lib.build_manifest("20261214T101500Z", recipient, arts, {
            "inventory": before["inventory"], "dbs": described["dbs"], "pg": facts, "roots": before["roots"],
            "expected_workspaces": described["expected_workspaces"],
            "cnpg_image": PG_IMAGE})
        manifest_bytes = lib.json_compact(manifest)
        subprocess.run(["age", "-r", recipient, "-o", str(stage / "manifest.age")], input=manifest_bytes, check=True)
        final = capture.publish(stage, pathlib.Path("/tmp/state/sets/20261214T101500Z"))
        check("publish: completion marker present, generation atomic", (final / "COMPLETE").exists() and not stage.exists())

        # ---- restore into FRESH, writable volumes (stand-ins for the drill's emptyDirs), as uid 10001, umask 077
        rc_, rd_ = volume("rcontrol"), volume("rcustomers")
        for v, mount in ((rc_, "/control"), (rd_, "/data")):
            d("run", "--rm", "--user", "0", "--entrypoint", "sh", "-v", "%s:%s" % (v, mount), TOOLS_IMAGE, "-c",
              "chown 0:10001 %s && chmod 2775 %s" % (mount, mount))
        run("verify", SP_IMAGE, "-I", "-c", "import time; time.sleep(3600)", entrypoint="python", user="10001", net="none",
            mounts=["%s:/control" % rc_, "%s:/data" % rd_], tmpfs=["/tmp:size=64m,uid=10001,gid=10001", "/gate:size=1m,uid=10001,gid=10001",
                                                                   "/run/secrets:size=1m,uid=10001,gid=10001"], extra=["--read-only"])
        ship("verify", "/tmp/tools")
        d("run", "-d", "--name", P + "rpg", "--user", "26", "--network", "none", "--entrypoint", "bash",
          "--tmpfs", "/pgdata:uid=26,gid=26", "--tmpfs", "/sock:uid=26,gid=26", PG_IMAGE, "-c", pg_cmd(QUIET))
        made["containers"].add(P + "rpg")
        wait_pg("rpg", "/sock")
        exec_in("rpg", "psql", "-h", "/sock", "-U", "postgres", "-d", "postgres", "-c",
                "create role identity login nosuperuser", "-c", "create database identity owner identity")

        idf = str(key_id)
        dec = ["age", "-d", "-i", idf]
        consumers = {
            "pg": ["docker", "exec", "-i", P + "rpg", "pg_restore", "--role=identity", "-O", "-x", "-e", "-h", "/sock",
                   "-U", "identity", "-d", "identity"],
            "control": ["docker", "exec", "-i", P + "verify", "sh", "-c", cli.UNTAR % "/control"],
            "customers": ["docker", "exec", "-i", P + "verify", "sh", "-c", cli.UNTAR % "/data"],
        }
        # pass 1 (the PRODUCTION stream functions): every stream is authenticated to its end and bound to the manifest, and
        # the tar listing is validated before any extraction
        for name in ("pg", "control", "customers"):
            rec = manifest["artifacts"][name + ".age"]
            codes = relay(dec, final / (name + ".age"), lambda src, r=rec, n=name: stream.hash_stream(src, r, n != "pg"))
            check("drill pass 1 authenticated read and listing: " + name, codes == [])
        # pass 2: feed, bound to the same digest
        for name in ("pg", "control", "customers"):
            rec = manifest["artifacts"][name + ".age"]
            codes = relay(dec, final / (name + ".age"), lambda src, r=rec, n=name: stream.feed_stream(src, consumers[n], r))
            check("drill pass 2 restore: " + name, codes == [])

        # ---- checks on the restored set, as uid 10001, before any app start
        rinv = json.loads(exec_in("verify", "python", "-I", "/tmp/tools/podjob.py", "inventory", "/control", "/data").stdout)
        for vol in ("control", "customers"):
            bad = lib.compare_inventory(manifest["inventory"][vol], rinv["inventory"][vol])
            if bad:
                print(bad, [e for e in rinv["inventory"][vol] if e not in manifest["inventory"][vol]][:3],
                      [e for e in manifest["inventory"][vol] if e not in rinv["inventory"][vol]][:3])
            check("restored inventory equals captured (owners, modes, links, sparse contents): " + vol, bad == [])
        proc = exec_in("verify", "python", "-I", "/tmp/tools/verify.py", "/control", "/data",
                       input=json.dumps({"dbs": manifest["dbs"], "expected_workspaces": manifest["expected_workspaces"]}).encode(), check_rc=False)
        lines = [ln for ln in proc.stdout.decode().splitlines() if cli.SAFE_LINE.match(ln)]
        check("owner's SQLite checks all PASS on the restored volumes (WAL recovered)",
              proc.returncode == 0 and lines and all(ln.startswith("PASS") for ln in lines))
        rq = lambda sql: [ln for ln in exec_in("rpg", "psql", "-h", "/sock", "-U", "identity", "-d", "identity", "-AtF", "|",  # noqa: E731
                                               "-c", sql).stdout.decode().splitlines() if ln]
        check("restored PostgreSQL facts equal the capture (as the non-superuser owner)",
              all(rq(q) == manifest["pg"][n] for n, q in cli.PG_FACTS.items())
              and sorted(rq(cli.PG_COUNTS_SQL)) == manifest["pg"]["counts"])
        check("restored Keycloak facts satisfy the required-facts rules on their own", lib.check_pg_facts(
            {n: rq(q) for n, q in cli.PG_FACTS.items()}) == [])
        check("restored role is not a superuser and owns the database",
              rq("select rolsuper from pg_roles where rolname='identity'") == ["f"]
              and rq("select pg_get_userbyid(datdba) from pg_database where datname='identity'") == ["identity"])

        # ---- the START gate: hosted_app(..., scheduled=False) on the verified volumes with throwaway secrets
        secrets = {"policy": 'personal_limit = 0\n[domains]\n', "clients": "c" * 40, "root": "r" * 40}
        for n, v in secrets.items():
            exec_in("verify", "sh", "-c", "umask 077; cat > /run/secrets/%s" % n, input=v.encode())
        exec_in("verify", "sh", "-c", "cat > /gate/app_health.py", input=(REPO / "scripts/specpulse_backup/app_health.py").read_bytes())
        d("exec", "-e", "SP_ORIGIN=https://specpulse.ai", "-e", "SP_AUTHORITY=https://auth.specpulse.ai",
          "-e", "HOME=/tmp", P + "verify", "python", "-I", "/gate/app_health.py", check_rc=False)
        verdict = exec_in("verify", "cat", "/gate/app-health").stdout  # the verdict file, as the drill reads it (no pods/log)
        check("start gate: app health via hosted_app(scheduled=False), verdict read by exec", verdict == b"PASS")

        # ---- log suppression at the source: a failed import must not leak the sentinel (and the control proves the test bites)
        fail_sql = "insert into broker_config values ('s','%s');" % SENTINEL
        exec_in("rpg", "psql", "-h", "/sock", "-U", "identity", "-d", "identity", "-c", fail_sql, check_rc=False)
        quiet_logs = d("logs", P + "rpg").stdout + d("logs", P + "rpg").stderr
        d("run", "-d", "--name", P + "loud", "--user", "26", "--network", "none", "--entrypoint", "bash",
          "--tmpfs", "/pgdata:uid=26,gid=26", "--tmpfs", "/sock:uid=26,gid=26", PG_IMAGE, "-c", pg_cmd(""))
        made["containers"].add(P + "loud")
        wait_pg("loud", "/sock")
        exec_in("loud", "psql", "-h", "/sock", "-U", "postgres", "-d", "postgres", "-v", "ON_ERROR_STOP=1", input=SEED_SQL.encode())
        exec_in("loud", "psql", "-h", "/sock", "-U", "identity", "-d", "identity", "-c", fail_sql, check_rc=False)
        loud_logs = d("logs", P + "loud").stdout + d("logs", P + "loud").stderr
        check("log control: default postgres logging DOES leak the sentinel (the test can bite)", SENTINEL.encode() in loud_logs)
        check("log suppression: the drill postgres settings leak nothing", SENTINEL.encode() not in quiet_logs)

        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
        try:  # the off-site leg's checks ship with the leg
            import rclone_leg
        except ImportError:
            rclone_leg = None
        if rclone_leg:
            rclone_leg.rclone_leg_checks(check, volume, d, REPO)

        # ---- fault injection on the artifact set
        wrong = subprocess.run(["age-keygen"], capture_output=True, text=True).stdout
        wid = pathlib.Path("/tmp/wrong.txt")
        wid.write_text(wrong)
        rec = manifest["artifacts"]["pg.age"]
        codes = relay(["age", "-d", "-i", str(wid)], final / "pg.age", lambda src: stream.feed_stream(src, ["cat"], rec))
        check("fault: wrong key fails", "decrypt-failed" in codes)
        raw = bytearray((final / "customers.age").read_bytes())
        raw[-1] ^= 1
        bad = pathlib.Path("/tmp/bad.age")
        bad.write_bytes(bytes(raw))
        crec = manifest["artifacts"]["customers.age"]
        codes = relay(dec, bad, lambda src: stream.feed_stream(src, ["sh", "-c", "head -c 10 >/dev/null"], crec))
        check("fault: corrupt last chunk with an early-stopping consumer fails", "decrypt-failed" in codes)
        # a Drive object that differs from the manifest while the workstation original is perfect: the drill reads ONLY the read-back
        drive = pathlib.Path("/tmp/readback")
        drive.mkdir()
        for f in final.iterdir():
            (drive / f.name).write_bytes(f.read_bytes())
        (drive / "pg.age").write_bytes((drive / "pg.age").read_bytes()[:-1] + b"\x00")
        files = {n: (len((drive / n).read_bytes()), hashlib.sha256((drive / n).read_bytes()).hexdigest()) for n in manifest["artifacts"]}
        check("fault: a corrupt Drive object fails against the manifest though the workstation original is perfect",
              lib.check_downloaded(manifest, files) == ["artifact-mismatch"] and lib.check_readback_listing([f.name for f in drive.iterdir()]) == [])
        full = pathlib.Path("/tmp/fullage")
        full.write_text("#!/bin/sh\ncat > /dev/full\n")
        full.chmod(0o755)
        check("fault: ENOSPC while encrypting is refused with nothing staged",
              _refused(["sh", "-c", "yes | head -c 3000000"], recipient, age=str(full)))
        check("fault: a stalled producer is cut at the deadline and nothing is staged",
              _refused(["sh", "-c", "exec sleep 30"], recipient, ttl=3))
        check("fault: a downloaded object from another generation is refused",
              lib.check_downloaded(manifest, {"pg.age": (rec["bytes"], "0" * 64), "control.age": (1, "0" * 64),
                                              "customers.age": (1, "0" * 64)}) == ["artifact-mismatch"])
        check("fault: failed producer is refused with nothing staged",
              _refused(["docker", "exec", P + "copy", "sh", "-c", "exit 3"], recipient))

        # ---- container hygiene through the PRODUCTION roles: the wrapper's own start_decryptor / decrypt / run_keygen, with a
        # synthetic identity carrying a sentinel, delivered through stdin (the clipboard stand-in) and nowhere else
        secret = "SYNTHETIC-KEY-9d41"
        ident = pathlib.Path("/tmp/hyg-id.txt")
        gen = subprocess.run(["age-keygen"], capture_output=True, text=True)
        ident.write_text("# %s\n%s" % (secret, gen.stdout))
        pub = [w for w in gen.stderr.split() if w.startswith("age1")][-1]
        clip = pathlib.Path("/tmp/clip")
        clip.write_text(ident.read_text())
        def wrapper_run(user, extra=""):
            script = r"""
set -euo pipefail
export SP_BACKUP_SOURCE_ONLY=1 SP_REPO=/w
. /w/scripts/specpulse-backup.sh
echo "RUNUSER=$RUN_USER DEC=$DEC"
clipboard_guard() { :; }
clip_get() { cat /tmp/clip; }
clip_set() { cat > /tmp/clip; }
start_decryptor
clip_is_empty && echo CLIP-EMPTY
age -r %s <<< "payload" > /tmp/p.age
spool_ingest /tmp/p.age p.age "$(sha256sum /tmp/p.age | cut -d' ' -f1)" "$(wc -c < /tmp/p.age | tr -d ' ')"
decrypt_spool p.age
echo CHANGED-SPOOL > /tmp/p2.age
if spool_ingest /tmp/p2.age p.age "$(sha256sum /tmp/p.age | cut -d' ' -f1)" 2>/dev/null; then echo SPOOL-ACCEPTED-WRONG-BYTES; else echo SPOOL-REFUSED-WRONG-BYTES; fi
%s
""" % (pub, extra)
            env = dict(os.environ, SP_BACKUP_IMAGE=TOOLS_IMAGE)
            if user:
                env["SP_RUN_USER"] = user
            clip.write_text(ident.read_text())
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
            name = [w[4:] for w in r.stdout.split() if w.startswith("DEC=")][0]
            made["containers"].add(name)
            return r, name

        out, dec_name = wrapper_run(None)
        print(out.stderr[-600:])
        check("hygiene: the production decryptor role decrypts after a single clipboard ingestion",
              "CLIP-EMPTY" in out.stdout and "payload" in out.stdout)
        check("hygiene: the production decryptor runs under a unique per-run name and the root caller falls back to 10001",
              dec_name.startswith("sp-dec-") and "RUNUSER=10001:10001" in out.stdout)
        check("blocker: an ingested artifact is compared INSIDE the decryptor and different bytes are refused",
              "SPOOL-REFUSED-WRONG-BYTES" in out.stdout and "SPOOL-ACCEPTED" not in out.stdout)
        meta = d("inspect", dec_name).stdout.decode()
        cmdlines = d("exec", dec_name, "sh", "-c", "cat /proc/[0-9]*/cmdline | tr '\\0' ' '").stdout.decode()
        logs = d("logs", dec_name, check_rc=False)
        check("hygiene: the sentinel is in no argv, no container metadata and no log",
              secret not in meta and secret not in cmdlines and secret.encode() not in logs.stdout + logs.stderr)
        hc = json.loads(meta)[0]["HostConfig"]
        check("hygiene: container metadata shows no log driver, no network, read-only root, core dumps off",
              hc["LogConfig"]["Type"] == "none" and hc["NetworkMode"] == "none" and hc["ReadonlyRootfs"] is True
              and {"Name": "core", "Hard": 0, "Soft": 0} in hc["Ulimits"] and hc["CapDrop"] == ["ALL"])
        changed = [ln for ln in d("diff", dec_name).stdout.decode().splitlines() if ln.strip() not in ("A /key", "A /spool")]
        check("hygiene: nothing written to the container filesystem (read-only root, tmpfs key and spool)", changed == [])
        check("hygiene: the clipboard stand-in was cleared", clip.read_text() == "")
        d("rm", "-f", dec_name, check_rc=False)

        # ---- a NON-10001 host UID against 0700 host directories: the roles run as the invoking user, and the real access
        # preflight code (the same os.access checks) passes for that user and fails for the old fixed 10001 (negative control)
        out2, dec2 = wrapper_run("2000:2000")
        check("uid: the decryptor role works as host uid 2000 (key, spool and age under a non-10001 user)",
              "RUNUSER=2000:2000" in out2.stdout and "payload" in out2.stdout and json.loads(d("inspect", dec2).stdout.decode())[0]["Config"]["User"] == "2000:2000")
        d("rm", "-f", dec2, check_rc=False)
        vstate = volume("hoststate")
        d("run", "--rm", "--user", "0", "-v", vstate + ":/s", "--entrypoint", "sh", TOOLS_IMAGE, "-c",
          "mkdir -p /s/sets /s/run /s/readback && chown -R 2000:2000 /s && chmod -R 700 /s")
        probe = ("import os,sys; sys.exit(0 if all(os.access('/s/'+n, os.W_OK|os.X_OK) for n in ('sets','run','readback')) else 1)")

        def as_uid(uid):
            return d("run", "--rm", "--user", uid, "-v", vstate + ":/s", "--entrypoint", "python", TOOLS_IMAGE, "-I", "-c", probe,
                     check_rc=False).returncode
        check("uid: the 0700 host directories are writable for their owner uid 2000", as_uid("2000:2000") == 0)
        check("uid: ... and NOT for the former fixed uid 10001 (negative control: the failure this preflight prevents)", as_uid("10001:10001") != 0)
        kg = subprocess.run(["age-keygen", "-o", str(key_id)], capture_output=True, text=True)
        key_pub = [w for w in kg.stderr.split() if w.startswith("age1")][-1]
        lib.check_recipients(key_pub + "\n", key_pub)

        # ---- source volumes: setgid root 0:10001 mode 2775 with a root-owned lost+found, as on qnap-iscsi
        vc, vd = volume("control"), volume("customers")
        for v, mount in ((vc, "/control"), (vd, "/data")):
            d("run", "--rm", "--user", "0", "--entrypoint", "sh", "-v", "%s:%s" % (v, mount), TOOLS_IMAGE, "-c",
              "chown 0:10001 %s && chmod 2775 %s && mkdir %s/lost+found && echo r > %s/lost+found/x" % ((mount,) * 4))
        run("seeder", TOOLS_IMAGE, "python", "-I", "-c", seed_script(), user="10001",
            mounts=["%s:/control" % vc, "%s:/data" % vd], extra=["-i"])
        for _ in range(60):
            if "ready" in d("logs", P + "seeder").stdout.decode():
                break
            time.sleep(1)
        d("kill", "-s", "KILL", P + "seeder")  # the writer dies with its WAL on the volume
        check("seed: killed writer left a non-empty -wal",
              d("run", "--rm", "--entrypoint", "sh", "-v", "%s:/control:ro" % vc, TOOLS_IMAGE, "-c",
                "test -s /control/identity.db-wal").returncode == 0)

        # ---- copy pod stand-in: the pinned SpecPulse image, uid 10001, both volumes read-only, memory scratch
        run("copy", SP_IMAGE, "-I", "-c", "import time; time.sleep(3600)", entrypoint="python", user="10001", net="none",
            mounts=["%s:/control:ro" % vc, "%s:/data:ro" % vd], tmpfs=["/scratch:size=512m,uid=10001,gid=10001"],
            extra=["--read-only"])
        ship("copy", "/scratch/tools")
        before = inv_of("copy")
        check("copy pod: roots 0:10001 setgid, other not writable",
              all(r["u"] == 0 and r["g"] == 10001 and r["setgid"] and not r["mode"] & 2 for r in before["roots"].values()))
        check("copy pod: no aliasing, no special files, owners 10001:10001",
              not before["alias"] and all(e["t"] != "x" and (e["u"], e["g"]) == (10001, 10001)
                                          for v in before["inventory"].values() for e in v))
        check("copy pod: lost+found excluded from the inventory",
              not any(e["p"].startswith("lost+found") for v in before["inventory"].values() for e in v))
        check("copy pod: GNU tar with the used options",
              exec_in("copy", "tar", "--help").returncode == 0 and b"--acls" in exec_in("copy", "tar", "--help").stdout)
        described = json.loads(exec_in("copy", "python", "-I", "/scratch/tools/podjob.py", "describe", "/control", "/data").stdout)
        check("baseline: databases described from a disposable copy (WAL row seen)",
              described["dbs"]["control/identity.db"]["counts"]["tickets"] == 4)

        # ---- source PostgreSQL
        d("run", "-d", "--name", P + "pg", "--user", "26", "--network", "none", "--entrypoint", "bash",
          "--tmpfs", "/pgdata:uid=26,gid=26", "--tmpfs", "/sock:uid=26,gid=26", PG_IMAGE, "-c", pg_cmd(""))
        made["containers"].add(P + "pg")
        wait_pg("pg", "/sock")
        exec_in("pg", "psql", "-h", "/sock", "-U", "postgres", "-d", "postgres", "-v", "ON_ERROR_STOP=1", input=SEED_SQL.encode())

        # ---- capture: the real pipeline, docker exec standing in for kubectl exec
        recipient = key_pub
        stage = pathlib.Path("/tmp/state/sets/.staging-20261214T101500Z")
        deadline = time.time() + 600
        arts = {}

        class K:  # exec_argv shape of kube.Kube, for docker
            @staticmethod
            def exec_argv(pod, container, cmd, ns=None, stdin=True):
                return ["docker", "exec"] + (["-i"] if stdin else []) + [P + pod] + list(cmd)

        prods = [("pg", ["docker", "exec", P + "pg", "bash", "-c",
                         cli.producer_script("pg_dump -Fc --no-acl -h /sock -U postgres identity")]),
                 ("control", ["docker", "exec", P + "copy", "python", "-I", "/scratch/tools/podjob.py", "tar", "/control"]),
                 ("customers", ["docker", "exec", P + "copy", "python", "-I", "/scratch/tools/podjob.py", "tar", "/data"])]
        for name, argv in prods:
            rec = capture.capture_stream(argv, recipient, stage, name, deadline)
            arts[rec.pop("name")] = rec
        check("capture: three artifacts, ciphertext only on disk", set(arts) == {"pg.age", "control.age", "customers.age"}
              and all(b"SYNTHETIC" not in (stage / n).read_bytes() for n in arts))
        check("capture: public-key-only verification passes", capture.verify_public(stage, arts) == [])
        after = inv_of("copy")
        check("capture: source inventory byte-identical before and after (including WAL, sidecars, locks)",
              before["inventory"] == after["inventory"])

        # source facts for the manifest
        def pq(sql, user="postgres"):
            return [ln for ln in exec_in("pg", "psql", "-h", "/sock", "-U", user, "-d", "identity", "-AtF", "|", "-c", sql)
                    .stdout.decode().splitlines() if ln]
        facts = {n: pq(q) for n, q in cli.PG_FACTS.items()}
        facts["counts"] = sorted(pq(cli.PG_COUNTS_SQL))
        facts["sp_install_absent"] = not any(c.endswith("/sp-install") for c in facts["clients"])
        manifest = lib.build_manifest("20261214T101500Z", recipient, arts, {
            "inventory": before["inventory"], "dbs": described["dbs"], "pg": facts, "roots": before["roots"],
            "expected_workspaces": described["expected_workspaces"],
            "cnpg_image": PG_IMAGE})
        manifest_bytes = lib.json_compact(manifest)
        subprocess.run(["age", "-r", recipient, "-o", str(stage / "manifest.age")], input=manifest_bytes, check=True)
        final = capture.publish(stage, pathlib.Path("/tmp/state/sets/20261214T101500Z"))
        check("publish: completion marker present, generation atomic", (final / "COMPLETE").exists() and not stage.exists())

        # ---- restore into FRESH, writable volumes (stand-ins for the drill's emptyDirs), as uid 10001, umask 077
        rc_, rd_ = volume("rcontrol"), volume("rcustomers")
        for v, mount in ((rc_, "/control"), (rd_, "/data")):
            d("run", "--rm", "--user", "0", "--entrypoint", "sh", "-v", "%s:%s" % (v, mount), TOOLS_IMAGE, "-c",
              "chown 0:10001 %s && chmod 2775 %s" % (mount, mount))
        run("verify", SP_IMAGE, "-I", "-c", "import time; time.sleep(3600)", entrypoint="python", user="10001", net="none",
            mounts=["%s:/control" % rc_, "%s:/data" % rd_], tmpfs=["/tmp:size=64m,uid=10001,gid=10001", "/gate:size=1m,uid=10001,gid=10001",
                                                                   "/run/secrets:size=1m,uid=10001,gid=10001"], extra=["--read-only"])
        ship("verify", "/tmp/tools")
        d("run", "-d", "--name", P + "rpg", "--user", "26", "--network", "none", "--entrypoint", "bash",
          "--tmpfs", "/pgdata:uid=26,gid=26", "--tmpfs", "/sock:uid=26,gid=26", PG_IMAGE, "-c", pg_cmd(QUIET))
        made["containers"].add(P + "rpg")
        wait_pg("rpg", "/sock")
        exec_in("rpg", "psql", "-h", "/sock", "-U", "postgres", "-d", "postgres", "-c",
                "create role identity login nosuperuser", "-c", "create database identity owner identity")

        idf = str(key_id)
        dec = ["age", "-d", "-i", idf]
        consumers = {
            "pg": ["docker", "exec", "-i", P + "rpg", "pg_restore", "--role=identity", "-O", "-x", "-e", "-h", "/sock",
                   "-U", "identity", "-d", "identity"],
            "control": ["docker", "exec", "-i", P + "verify", "sh", "-c", cli.UNTAR % "/control"],
            "customers": ["docker", "exec", "-i", P + "verify", "sh", "-c", cli.UNTAR % "/data"],
        }
        # pass 1 (the PRODUCTION stream functions): every stream is authenticated to its end and bound to the manifest, and
        # the tar listing is validated before any extraction
        for name in ("pg", "control", "customers"):
            rec = manifest["artifacts"][name + ".age"]
            codes = relay(dec, final / (name + ".age"), lambda src, r=rec, n=name: stream.hash_stream(src, r, n != "pg"))
            check("drill pass 1 authenticated read and listing: " + name, codes == [])
        # pass 2: feed, bound to the same digest
        for name in ("pg", "control", "customers"):
            rec = manifest["artifacts"][name + ".age"]
            codes = relay(dec, final / (name + ".age"), lambda src, r=rec, n=name: stream.feed_stream(src, consumers[n], r))
            check("drill pass 2 restore: " + name, codes == [])

        # ---- checks on the restored set, as uid 10001, before any app start
        rinv = json.loads(exec_in("verify", "python", "-I", "/tmp/tools/podjob.py", "inventory", "/control", "/data").stdout)
        for vol in ("control", "customers"):
            bad = lib.compare_inventory(manifest["inventory"][vol], rinv["inventory"][vol])
            if bad:
                print(bad, [e for e in rinv["inventory"][vol] if e not in manifest["inventory"][vol]][:3],
                      [e for e in manifest["inventory"][vol] if e not in rinv["inventory"][vol]][:3])
            check("restored inventory equals captured (owners, modes, links, sparse contents): " + vol, bad == [])
        proc = exec_in("verify", "python", "-I", "/tmp/tools/verify.py", "/control", "/data",
                       input=json.dumps({"dbs": manifest["dbs"], "expected_workspaces": manifest["expected_workspaces"]}).encode(), check_rc=False)
        lines = [ln for ln in proc.stdout.decode().splitlines() if cli.SAFE_LINE.match(ln)]
        check("owner's SQLite checks all PASS on the restored volumes (WAL recovered)",
              proc.returncode == 0 and lines and all(ln.startswith("PASS") for ln in lines))
        rq = lambda sql: [ln for ln in exec_in("rpg", "psql", "-h", "/sock", "-U", "identity", "-d", "identity", "-AtF", "|",  # noqa: E731
                                               "-c", sql).stdout.decode().splitlines() if ln]
        check("restored PostgreSQL facts equal the capture (as the non-superuser owner)",
              all(rq(q) == manifest["pg"][n] for n, q in cli.PG_FACTS.items())
              and sorted(rq(cli.PG_COUNTS_SQL)) == manifest["pg"]["counts"])
        check("restored Keycloak facts satisfy the required-facts rules on their own", lib.check_pg_facts(
            {n: rq(q) for n, q in cli.PG_FACTS.items()}) == [])
        check("restored role is not a superuser and owns the database",
              rq("select rolsuper from pg_roles where rolname='identity'") == ["f"]
              and rq("select pg_get_userbyid(datdba) from pg_database where datname='identity'") == ["identity"])

        # ---- the START gate: hosted_app(..., scheduled=False) on the verified volumes with throwaway secrets
        secrets = {"policy": 'personal_limit = 0\n[domains]\n', "clients": "c" * 40, "root": "r" * 40}
        for n, v in secrets.items():
            exec_in("verify", "sh", "-c", "umask 077; cat > /run/secrets/%s" % n, input=v.encode())
        exec_in("verify", "sh", "-c", "cat > /gate/app_health.py", input=(REPO / "scripts/specpulse_backup/app_health.py").read_bytes())
        d("exec", "-e", "SP_ORIGIN=https://specpulse.ai", "-e", "SP_AUTHORITY=https://auth.specpulse.ai",
          "-e", "HOME=/tmp", P + "verify", "python", "-I", "/gate/app_health.py", check_rc=False)
        verdict = exec_in("verify", "cat", "/gate/app-health").stdout  # the verdict file, as the drill reads it (no pods/log)
        check("start gate: app health via hosted_app(scheduled=False), verdict read by exec", verdict == b"PASS")

        # ---- log suppression at the source: a failed import must not leak the sentinel (and the control proves the test bites)
        fail_sql = "insert into broker_config values ('s','%s');" % SENTINEL
        exec_in("rpg", "psql", "-h", "/sock", "-U", "identity", "-d", "identity", "-c", fail_sql, check_rc=False)
        quiet_logs = d("logs", P + "rpg").stdout + d("logs", P + "rpg").stderr
        d("run", "-d", "--name", P + "loud", "--user", "26", "--network", "none", "--entrypoint", "bash",
          "--tmpfs", "/pgdata:uid=26,gid=26", "--tmpfs", "/sock:uid=26,gid=26", PG_IMAGE, "-c", pg_cmd(""))
        made["containers"].add(P + "loud")
        wait_pg("loud", "/sock")
        exec_in("loud", "psql", "-h", "/sock", "-U", "postgres", "-d", "postgres", "-v", "ON_ERROR_STOP=1", input=SEED_SQL.encode())
        exec_in("loud", "psql", "-h", "/sock", "-U", "identity", "-d", "identity", "-c", fail_sql, check_rc=False)
        loud_logs = d("logs", P + "loud").stdout + d("logs", P + "loud").stderr
        check("log control: default postgres logging DOES leak the sentinel (the test can bite)", SENTINEL.encode() in loud_logs)
        check("log suppression: the drill postgres settings leak nothing", SENTINEL.encode() not in quiet_logs)

        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
        try:  # the off-site leg's checks ship with the leg
            import rclone_leg
        except ImportError:
            rclone_leg = None
        if rclone_leg:
            rclone_leg.rclone_leg_checks(check, volume, d, REPO)

        # ---- fault injection on the artifact set
        wrong = subprocess.run(["age-keygen"], capture_output=True, text=True).stdout
        wid = pathlib.Path("/tmp/wrong.txt")
        wid.write_text(wrong)
        rec = manifest["artifacts"]["pg.age"]
        codes = relay(["age", "-d", "-i", str(wid)], final / "pg.age", lambda src: stream.feed_stream(src, ["cat"], rec))
        check("fault: wrong key fails", "decrypt-failed" in codes)
        raw = bytearray((final / "customers.age").read_bytes())
        raw[-1] ^= 1
        bad = pathlib.Path("/tmp/bad.age")
        bad.write_bytes(bytes(raw))
        crec = manifest["artifacts"]["customers.age"]
        codes = relay(dec, bad, lambda src: stream.feed_stream(src, ["sh", "-c", "head -c 10 >/dev/null"], crec))
        check("fault: corrupt last chunk with an early-stopping consumer fails", "decrypt-failed" in codes)
        # a Drive object that differs from the manifest while the workstation original is perfect: the drill reads ONLY the read-back
        drive = pathlib.Path("/tmp/readback")
        drive.mkdir()
        for f in final.iterdir():
            (drive / f.name).write_bytes(f.read_bytes())
        (drive / "pg.age").write_bytes((drive / "pg.age").read_bytes()[:-1] + b"\x00")
        files = {n: (len((drive / n).read_bytes()), hashlib.sha256((drive / n).read_bytes()).hexdigest()) for n in manifest["artifacts"]}
        check("fault: a corrupt Drive object fails against the manifest though the workstation original is perfect",
              lib.check_downloaded(manifest, files) == ["artifact-mismatch"] and lib.check_readback_listing([f.name for f in drive.iterdir()]) == [])
        full = pathlib.Path("/tmp/fullage")
        full.write_text("#!/bin/sh\ncat > /dev/full\n")
        full.chmod(0o755)
        check("fault: ENOSPC while encrypting is refused with nothing staged",
              _refused(["sh", "-c", "yes | head -c 3000000"], recipient, age=str(full)))
        check("fault: a stalled producer is cut at the deadline and nothing is staged",
              _refused(["sh", "-c", "exec sleep 30"], recipient, ttl=3))
        check("fault: a downloaded object from another generation is refused",
              lib.check_downloaded(manifest, {"pg.age": (rec["bytes"], "0" * 64), "control.age": (1, "0" * 64),
                                              "customers.age": (1, "0" * 64)}) == ["artifact-mismatch"])
        check("fault: failed producer is refused with nothing staged",
              _refused(["docker", "exec", P + "copy", "sh", "-c", "exit 3"], recipient))

        # ---- container hygiene through the PRODUCTION roles: the wrapper's own start_decryptor / decrypt / run_keygen, with a
        # synthetic identity carrying a sentinel, delivered through stdin (the clipboard stand-in) and nowhere else
        secret = "SYNTHETIC-KEY-9d41"
        ident = pathlib.Path("/tmp/hyg-id.txt")
        gen = subprocess.run(["age-keygen"], capture_output=True, text=True)
        ident.write_text("# %s\n%s" % (secret, gen.stdout))
        pub = [w for w in gen.stderr.split() if w.startswith("age1")][-1]
        clip = pathlib.Path("/tmp/clip")
        clip.write_text(ident.read_text())
        script = r'''
set -euo pipefail
export SP_BACKUP_SOURCE_ONLY=1 SP_REPO=/w
. /w/scripts/specpulse-backup.sh
clipboard_guard() { :; }
clip_get() { cat /tmp/clip; }
clip_set() { cat > /tmp/clip; }
start_decryptor
clip_is_empty && echo CLIP-EMPTY
age -r %s <<< "payload" | decrypt
''' % pub
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                             env=dict(os.environ, SP_BACKUP_IMAGE=TOOLS_IMAGE))
        made["containers"].add("sp-decryptor")
        print(out.stderr[-600:])
        check("hygiene: the production decryptor role decrypts after a single clipboard ingestion",
              "CLIP-EMPTY" in out.stdout and "payload" in out.stdout)
        meta = d("inspect", "sp-decryptor").stdout.decode()
        cmdlines = d("exec", "sp-decryptor", "sh", "-c", "cat /proc/[0-9]*/cmdline | tr '\\0' ' '").stdout.decode()
        logs = d("logs", "sp-decryptor", check_rc=False)
        check("hygiene: the sentinel is in no argv, no container metadata and no log",
              secret not in meta and secret not in cmdlines and secret.encode() not in logs.stdout + logs.stderr)
        hc = json.loads(meta)[0]["HostConfig"]
        check("hygiene: container metadata shows no log driver, no network, read-only root, core dumps off",
              hc["LogConfig"]["Type"] == "none" and hc["NetworkMode"] == "none" and hc["ReadonlyRootfs"] is True
              and {"Name": "core", "Hard": 0, "Soft": 0} in hc["Ulimits"] and hc["CapDrop"] == ["ALL"])
        changed = [ln for ln in d("diff", "sp-decryptor").stdout.decode().splitlines() if ln.strip() != "A /key"]
        check("hygiene: nothing written to the container filesystem (read-only root, tmpfs key)", changed == [])
        check("hygiene: the clipboard stand-in was cleared", clip.read_text() == "")
        d("rm", "-f", "sp-decryptor", check_rc=False)
        kg = subprocess.run(["bash", "-c", ". /w/scripts/specpulse-backup.sh; run_keygen"], capture_output=True, text=True,
                            env=dict(os.environ, SP_BACKUP_IMAGE=TOOLS_IMAGE, SP_BACKUP_SOURCE_ONLY="1", SP_REPO="/w"))
        check("hygiene: the production keygen role prints the identity on stdout and the public key on stderr only",
              "AGE-SECRET-KEY-" in kg.stdout and "AGE-SECRET-KEY-" not in kg.stderr and "age1" in kg.stderr)
        outcome = 0 if all(ok for _, ok in results) else 1
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        print("FAIL rehearsal-aborted")
    finally:
        cleanup()
    print("rehearsal: %d passed, %d failed" % (sum(ok for _, ok in results), sum(not ok for _, ok in results)))
    return outcome


def relay(decryptor_argv, path, consume):
    """Decrypt `path` with a real age and hand the plaintext stream to a PRODUCTION stream function."""
    dec = subprocess.Popen(decryptor_argv + [str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        codes = consume(dec.stdout)
    finally:
        dec.stdout.close()
    if dec.wait() != 0:
        codes = codes + ["decrypt-failed"]
    return sorted(set(codes))


def entry_smoke():
    """The real entrypoints of the BUILT image, with no checkout mounted, no network and no PYTHONPATH."""
    base = ["run", "--rm", "--network", "none", "--user", "10001:10001", "--entrypoint", "python", TOOLS_IMAGE, "-I"]
    check("image: python -I imports the cli, keygen, podjob and verify (no PYTHONPATH)",
          all(d(*base, "-c", "import specpulse_backup.%s" % m, check_rc=False).returncode == 0
              for m in ("cli", "keygen", "podjob", "verify", "stream", "watch", "capture", "lib", "kube", "app_health")))
    check("image: the cli entrypoint runs", d(*base, "-m", "specpulse_backup.cli", "--help", check_rc=False).returncode == 0)
    kg = d(*base, "-m", "specpulse_backup.keygen", check_rc=False)
    check("image: the keygen entrypoint prints a public recipient and an identity",
          kg.returncode == 0 and b"AGE-SECRET-KEY-" in kg.stdout and b"age1" in kg.stderr)
    env = d("run", "--rm", "--entrypoint", "env", TOOLS_IMAGE).stdout.decode()
    check("image: no PYTHONPATH", "PYTHONPATH" not in env)


def _refused(argv, recipient, age="age", ttl=30):
    stage = pathlib.Path("/tmp/state/sets/.staging-fault")
    try:
        capture.capture_stream(argv, recipient, stage, "x", time.time() + ttl, age=age)
    except capture.CaptureError:
        return not list(stage.glob("*"))
    return False


if __name__ == "__main__":
    sys.exit(main())
