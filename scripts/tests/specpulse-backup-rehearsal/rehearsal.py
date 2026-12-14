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
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "scripts" / "tests"))
from specpulse_backup import capture, cli, inventory, lib, verify  # noqa: E402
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


def hygiene_flags():
    """The exact HYGIENE array of scripts/specpulse-backup.sh, so the log test uses the shipped flags."""
    text = (REPO / "scripts/specpulse-backup.sh").read_text()
    body = re.search(r"^HYGIENE=\((.*?)\)\n", text, re.M | re.S).group(1)
    return [t for t in re.sub(r"#.*", "", body).split() if t]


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
insert into client values ('c1','r1','sp-web'),('c2','r1','sp-provision-ui'),('c3','r2','admin-cli');
create table redirect_uris (client_id text, value text); insert into redirect_uris values ('c1','https://specpulse.ai/auth/callback');
create table identity_provider (internal_id text primary key, provider_alias text, realm_id text, enabled boolean);
insert into identity_provider values ('i1','google','r1',true);
create table broker_config (k text primary key, secret text); insert into broker_config values ('s','%s');
""" % SENTINEL


def main():
    outcome = 1
    try:
        d("network", "create", "--internal", "--subnet", "10.251.78.0/24", NET, check_rc=False)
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
            "cnpg_image": PG_IMAGE})
        manifest_bytes = lib.json_compact(manifest)
        subprocess.run(["age", "-r", recipient, "-o", str(stage / "manifest.age")], input=manifest_bytes, check=True)
        final = capture.publish(stage, pathlib.Path("/tmp/state/sets/20261214T101500Z"))
        check("publish: completion marker present, generation atomic", (final / "COMPLETE").exists() and not stage.exists())

        # ---- restore into FRESH, writable volumes (stand-ins for the drill's emptyDirs), as uid 10001, umask 077
        rc_, rd_ = volume("rcontrol"), volume("rcustomers")
        for v, mount in ((rc_, "/control"), (rd_, "/data")):
            d("run", "--rm", "--user", "0", "--entrypoint", "sh", "-v", "%s:%s" % (v, mount), TOOLS_IMAGE, "-c",
              "chown 10001:10001 %s && chmod 0770 %s" % (mount, mount))
        run("verify", SP_IMAGE, "-I", "-c", "import time; time.sleep(3600)", entrypoint="python", user="10001", net="none",
            mounts=["%s:/control" % rc_, "%s:/data" % rd_], tmpfs=["/tmp:size=64m,uid=10001,gid=10001",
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
            "control": ["docker", "exec", "-i", P + "verify", "sh", "-c",
                        "umask 077; exec tar -x --numeric-owner --same-permissions --acls --xattrs -C /control"],
            "customers": ["docker", "exec", "-i", P + "verify", "sh", "-c",
                          "umask 077; exec tar -x --numeric-owner --same-permissions --acls --xattrs -C /data"],
        }
        # pass 1: the tar listing is validated before any extraction; every stream is authenticated to its end
        for name in ("pg", "control", "customers"):
            rec = manifest["artifacts"][name + ".age"]
            codes = capture.relay_authenticated(dec, ["cat"], rec["plain_sha256"], rec["plain_bytes"], str(final / (name + ".age")))
            check("drill pass 1 authenticated read: " + name, codes == [])
        import tarfile
        for name in ("control", "customers"):
            p1 = subprocess.Popen(dec + [str(final / (name + ".age"))], stdout=subprocess.PIPE)
            members = cli.tar_members(p1.stdout)
            p1.stdout.read()
            p1.wait()
            check("drill pass 1 tar listing valid: " + name, lib.check_tar_members(members) == [])
        # pass 2: feed
        for name in ("pg", "control", "customers"):
            rec = manifest["artifacts"][name + ".age"]
            codes = capture.relay_authenticated(dec, consumers[name], rec["plain_sha256"], rec["plain_bytes"],
                                                str(final / (name + ".age")))
            check("drill pass 2 restore: " + name, codes == [])

        # ---- checks on the restored set, as uid 10001, before any app start
        rinv = json.loads(exec_in("verify", "python", "-I", "/tmp/tools/podjob.py", "inventory", "/control", "/data").stdout)
        for vol in ("control", "customers"):
            bad = lib.compare_inventory(manifest["inventory"][vol], rinv["inventory"][vol])
            check("restored inventory equals captured (owners, modes, links, sparse contents): " + vol, bad == [])
        proc = exec_in("verify", "python", "-I", "/tmp/tools/verify.py", "/control", "/data",
                       input=json.dumps({"dbs": manifest["dbs"]}).encode(), check_rc=False)
        lines = [ln for ln in proc.stdout.decode().splitlines() if cli.SAFE_LINE.match(ln)]
        check("owner's SQLite checks all PASS on the restored volumes (WAL recovered)",
              proc.returncode == 0 and lines and all(ln.startswith("PASS") for ln in lines))
        rq = lambda sql: [ln for ln in exec_in("rpg", "psql", "-h", "/sock", "-U", "identity", "-d", "identity", "-AtF", "|",  # noqa: E731
                                               "-c", sql).stdout.decode().splitlines() if ln]
        check("restored PostgreSQL facts equal the capture (as the non-superuser owner)",
              all(rq(q) == manifest["pg"][n] for n, q in cli.PG_FACTS.items())
              and sorted(rq(cli.PG_COUNTS_SQL)) == manifest["pg"]["counts"])
        check("restored role is not a superuser and owns the database",
              rq("select rolsuper from pg_roles where rolname='identity'") == ["f"]
              and rq("select pg_get_userbyid(datdba) from pg_database where datname='identity'") == ["identity"])

        # ---- the START gate: hosted_app(..., scheduled=False) on the verified volumes with throwaway secrets
        secrets = {"policy": 'personal_limit = 0\n[domains]\n', "clients": "c" * 40, "root": "r" * 40}
        for n, v in secrets.items():
            exec_in("verify", "sh", "-c", "umask 077; cat > /run/secrets/%s" % n, input=v.encode())
        exec_in("verify", "sh", "-c", "cat > /tmp/app_health.py", input=(REPO / "scripts/specpulse_backup/app_health.py").read_bytes())
        app = d("exec", "-e", "SP_ORIGIN=https://specpulse.ai", "-e", "SP_AUTHORITY=https://auth.specpulse.ai",
                "-e", "HOME=/tmp", P + "verify", "python", "-I", "/tmp/app_health.py", check_rc=False)
        check("start gate: app health via hosted_app(scheduled=False)", b"PASS app-health" in app.stdout)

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
        codes = capture.relay_authenticated(["age", "-d", "-i", str(wid)], ["cat"], rec["plain_sha256"], rec["plain_bytes"],
                                            str(final / "pg.age"))
        check("fault: wrong key fails", "decrypt-failed" in codes)
        raw = bytearray((final / "customers.age").read_bytes())
        raw[-1] ^= 1
        bad = pathlib.Path("/tmp/bad.age")
        bad.write_bytes(bytes(raw))
        crec = manifest["artifacts"]["customers.age"]
        codes = capture.relay_authenticated(dec, ["sh", "-c", "head -c 10 >/dev/null"], crec["plain_sha256"], crec["plain_bytes"], str(bad))
        check("fault: corrupt last chunk with an early-stopping consumer fails", "decrypt-failed" in codes)
        check("fault: a downloaded object from another generation is refused",
              lib.check_downloaded(manifest, {"pg.age": (rec["bytes"], "0" * 64), "control.age": (1, "0" * 64),
                                              "customers.age": (1, "0" * 64)}) == ["artifact-mismatch"])
        check("fault: failed producer is refused with nothing staged",
              _refused(["docker", "exec", P + "copy", "sh", "-c", "exit 3"], recipient))

        # ---- container hygiene, with the shipped flags and a synthetic secret on the failure path
        flags = hygiene_flags()
        secret = "SYNTHETIC-KEY-9d41"
        pr = d("run", "--name", P + "hyg", *[f for f in flags if f != "--rm"], "--network", "none", TOOLS_IMAGE, "sh", "-c",
               "echo %s; echo %s >&2; echo %s > /tmp/leak; exit 7" % (secret, secret, secret), check_rc=False)
        made["containers"].add(P + "hyg")
        logs = d("logs", P + "hyg", check_rc=False)
        diff = d("diff", P + "hyg").stdout.decode()
        check("hygiene: no log driver keeps the failure-path secret", secret.encode() not in logs.stdout + logs.stderr)
        check("hygiene: nothing written to the container filesystem (read-only root, tmpfs scratch)", diff.strip() == "")
        core = d("run", "--rm", *flags, "--network", "none", TOOLS_IMAGE, "sh", "-c", "ulimit -c").stdout.decode().strip()
        check("hygiene: core dumps disabled", core == "0")
        outcome = 0 if all(ok for _, ok in results) else 1
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        print("FAIL rehearsal-aborted")
    finally:
        cleanup()
    print("rehearsal: %d passed, %d failed" % (sum(ok for _, ok in results), sum(not ok for _, ok in results)))
    return outcome


def _refused(argv, recipient):
    stage = pathlib.Path("/tmp/state/sets/.staging-fault")
    try:
        capture.capture_stream(argv, recipient, stage, "x", time.time() + 30)
    except capture.CaptureError:
        return not list(stage.glob("*"))
    return False


if __name__ == "__main__":
    sys.exit(main())
