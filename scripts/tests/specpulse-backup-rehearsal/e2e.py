"""Wrapper-driven end-to-end rehearsal (phase 2.5): the PRODUCTION wrapper (`scripts/specpulse-backup.sh`) runs a whole backup
cycle and a whole restore drill. Nothing here builds a manifest, drives `capture_stream` or feeds a restore by hand: the
wrapper starts the real tooling containers, the production cli validates, quiesces, watches, captures, encrypts, publishes,
restores and verifies, and the only stand-ins are the cluster and its kubelet (`kubesim.py`, a stateful kubectl that turns
pod specs into Docker containers and `exec` into `docker exec`), the Drive hop (a plain copy of the published set into the
read-back directory), the clipboard (a file) and Cilium (see kubesim.py).

Layout: volume `sp25r-rh` is /rh in the rehearsal container AND in every simulated tooling container; the wrapper runs there
as uid 2000 (not 10001), so the 0700 state directory, the kubeconfig and the SOPS identity are owned by a host-style user.
"""
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import time

RH = pathlib.Path("/rh")
UID = 2000
TOOLS = "sp-backup-tools:local"
APP_PIN = "a" * 64
LOCK_RECOVERY_NAMES = ("sp-dec-rh-old", "sp-dc-rh-old", "sp-tool-rh-old")  # the containers the synthetic stale lock records
KC_PIN ="quay.io/keycloak/keycloak@sha256:" + "b" * 64
import ownership as own  # noqa: E402

RUN_LABEL = own.WRAP_LABEL  # unique per rehearsal run, on wrapper and simulator resources only: cleanup and the "nothing left" checks match only this


def as_user(argv, input=None, env=None, timeout=1500):
    sock_gid = os.stat("/var/run/docker.sock").st_gid
    full = ["setpriv", "--reuid=%d" % UID, "--regid=%d" % UID, "--groups=%d" % sock_gid, *argv]
    return subprocess.run(full, input=input, capture_output=True, timeout=timeout,
                          env=dict(os.environ, HOME="/rh/home", GIT_AUTHOR_NAME="r", GIT_AUTHOR_EMAIL="r@x", GIT_COMMITTER_NAME="r",
                                   GIT_COMMITTER_EMAIL="r@x", **(env or {})))


SHIM = r'''#!/bin/bash
# docker shim for the rehearsal: translate /rh bind sources into volume subpaths (the daemon cannot see this container's
# filesystem) and give the SIMULATED-kubectl tooling containers (those on sp-backup-net) the socket, the simulator and /rh.
real=/usr/local/bin/docker
if [ "${1:-}" != run ]; then exec "$real" "$@"; fi
shift
args=("$@")
out=(run)
# every container the wrapper starts carries this run's label: the rehearsal's cleanup matches the label, never a production name
[ -n "${SP_REHEARSAL_LABEL:-}" ] && out+=(--label "$SP_REHEARSAL_LABEL" --label "$SP_REHEARSAL_OWN_LABEL" --label sp25r.owner=rehearsal)
inject=0
for a in "${args[@]}"; do [ "$a" = sp-backup-net ] && inject=1; done
i=0
while [ $i -lt ${#args[@]} ]; do
  a="${args[$i]}"
  if [ "$a" = -v ]; then
    spec="${args[$((i+1))]}"; src="${spec%%:*}"; rest="${spec#*:}"
    if [[ "$src" == /rh/* ]]; then
      dst="${rest%%:*}"; opts=""; [[ "$rest" == *:* ]] && opts="${rest#*:}"
      m="type=volume,src=sp25r-rh,dst=$dst,volume-subpath=${src#/rh/}"
      [[ "$opts" == *ro* ]] && m="$m,readonly"
      out+=(--mount "$m")
    else
      out+=(-v "$spec")
    fi
    i=$((i+2)); continue
  fi
  if [ "$a" = "sp-backup-tools:local" ] && [ $inject = 1 ]; then
    out+=(--group-add "$SP_SIM_SOCK_GID" -v /var/run/docker.sock:/var/run/docker.sock --mount type=volume,src=sp25r-rh,dst=/rh
          -v sp25r-simbin:/opt/sim:ro -e PATH=/opt/sim/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin)
  fi
  out+=("$a"); i=$((i+1))
done
exec "$real" "${out[@]}"
'''

XCLIP = '#!/bin/sh\ncase "$*" in *-o*) cat /rh/clip;; *) cat > /rh/clip;; esac\n'


def sops_yaml(name, fields):
    body = "apiVersion: v1\nkind: Secret\nmetadata:\n  name: %s\nstringData:\n" % name
    for k, v in fields.items():
        body += "  %s: |-\n" % k + "".join("    %s\n" % ln for ln in v.splitlines())
    return body


def make_repo(lib, recipient, sops_pub, d):
    """A synthetic ailab checkout: the committed cluster id, recipients, the install Job, the three SOPS Secrets and the two
    stop files, with a base commit and the two stop commits. Returns (base, first, second)."""
    repo = RH / "repo"
    repo.mkdir()
    os.chown(repo, UID, UID)
    layers = repo / "kubernetes/apps/specpulse-hosted"
    files = {
        "backup/cluster-id.txt": "sim-cluster-faf3a521\n", "backup/recipients.txt": recipient + "\n",
        "install/job.yaml": "apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: install-r1\n",
        "app/deployment.yaml": "spec:\n  replicas: 1\n", "identity/keycloak.yaml": "spec:\n  replicas: 1\n",
    }
    secrets = {
        "install/specpulse-hosted-keys.sops.yaml": ("specpulse-hosted-keys", {
            "policy": 'personal_limit = 0\n[domains]', "clients": "c" * 40, "root": "r" * 40, "provision": "p" * 40}),
        "identity/specpulse-hosted-install.sops.yaml": ("specpulse-hosted-install", {"install": "i" * 40}),
        "app/specpulse-hosted-google.sops.yaml": ("specpulse-hosted-google", {"google_id": "gid-" + "g" * 20, "google_secret": "g" * 30}),
    }
    for rel, content in files.items():
        (layers / rel).parent.mkdir(parents=True, exist_ok=True)
        (layers / rel).write_text(content)
    for rel, (name, fields) in secrets.items():
        enc = d("run", "-i", "--rm", "--network", "none", "--entrypoint", "sops", "ghcr.io/getsops/sops@sha256:c004663671f8443f08bcff4ee2f292468c7ce0faff3098aa3955028cc0d66672",
                "encrypt", "--age", sops_pub, "--input-type", "yaml", "--output-type", "yaml", "/dev/stdin",
                input=sops_yaml(name, fields).encode()).stdout
        (layers / rel).write_bytes(enc)
    subprocess.run(["chown", "-R", "%d:%d" % (UID, UID), str(repo)], check=True)

    def git(*a):
        r = as_user(["git", "-C", str(repo), *a])
        if r.returncode:
            raise RuntimeError("git %s: %s" % (a, r.stderr.decode()))
        return r.stdout.decode().strip()
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")
    for n, rel in enumerate(lib.STOP_FILES):
        p = repo / rel
        p.write_text(p.read_text().replace("replicas: 1", "replicas: 0"))
        subprocess.run(["chown", "%d:%d" % (UID, UID), str(p)], check=True)
        git("add", rel)
        git("commit", "-q", "-m", "stop %d" % (n + 1))
        if n == 0:
            first = git("rev-parse", "HEAD")
    return base, first, git("rev-parse", "HEAD")


def pod(name, containers, owner, ns="specpulse-hosted", labels=None, phase="Running", ann=None, claims=()):
    return {"metadata": {"uid": "u-" + name, "name": name, "namespace": ns, "labels": labels or {}, "annotations": ann or {},
                         "ownerReferences": [{"kind": owner[0], "name": owner[1], "uid": owner[2]}]},
            "status": {"phase": phase, "conditions": [{"type": "Ready", "status": "True"}],
                       "containerStatuses": [{"name": c, "imageID": "docker-pullable://" + img} for c, img in containers]},
            "spec": {"nodeName": "n1", "volumes": [{"name": c, "persistentVolumeClaim": {"claimName": c}} for c in claims]}}


def initial_state(lib, base_sha, vols, images, cluster_id, pg_container):
    app, pg, kc = images
    dep = lambda name, extra=None: {"metadata": {"name": name, "generation": 3},  # noqa: E731
                                    "spec": dict({"replicas": 1}, **(extra or {})),
                                    "status": {"observedGeneration": 3, "replicas": 1, "readyReplicas": 1, "updatedReplicas": 1}}
    return {
        "ctx": "admin@ai", "cluster_id": cluster_id, "rv": 10, "ns": {}, "drill_ns": lib.DRILL_NAMESPACE,
        "ns_main": lib.NAMESPACE, "tools_image": TOOLS, "run_label": RUN_LABEL, "own_run_label": own.RUN_LABEL, "pg_pod": "sp-identity-pg-1", "pg_container": pg_container,
        "pg_socket": "/sock", "pvc_volumes": vols, "events": [], "objects": {}, "vas": [], "cronjobs": [],
        "deployments": [dep("specpulse-hosted", {"template": {"metadata": {"annotations": {"ailab.io/config-revision": "r1"}}}}), dep("identity")],
        "pods": [
            pod("specpulse-hosted-a", [("web", app), ("provision", app)], ("ReplicaSet", "rs", "rs-uid"), ann={"ailab.io/config-revision": "r1"},
                claims=("control", "customers")),
            pod("identity-a", [("keycloak", kc)], ("ReplicaSet", "rs2", "rs2-uid")),
            pod("sp-identity-pg-1", [("postgres", pg)], ("Cluster", "sp-identity-pg", "cl-uid"), labels={"cnpg.io/cluster": "sp-identity-pg"}),
            pod("install-r1-x", [("install", app)], ("Job", "install-r1", "job-uid"), phase="Succeeded"),
        ],
        "pvcs": [{"metadata": {"name": n, "uid": "pvc-" + n, "namespace": lib.NAMESPACE}, "spec": {"volumeName": "pv-" + n},
                 "status": {"phase": "Bound"}} for n in ("control", "customers")],
        "pvs": [{"metadata": {"name": "pv-" + n, "uid": "pvu-" + n}, "spec": {"claimRef": {"uid": "pvc-" + n}}} for n in ("control", "customers")],
        "flux": [{"metadata": {"name": ks}, "status": {"lastAppliedRevision": "main@sha1:" + base_sha}} for ks in lib.FLUX_KUSTOMIZATIONS],
        "cnpg": {"metadata": {"uid": "cl-uid", "resourceVersion": "5"},
                 "status": {"currentPrimary": "sp-identity-pg-1", "targetPrimary": "sp-identity-pg-1"}},
        "jobs": [{"metadata": {"name": "install-r1", "uid": "job-uid"}, "status": {"conditions": [{"type": "Complete", "status": "True"}]}}],
        "nodes": [{"status": {"allocatable": {"memory": "64Gi", "ephemeral-storage": "400Gi"}}, "spec": {}}],
    }


def load_state():
    return json.loads((RH / "sim/state.json").read_text())


def save_state(st):
    (RH / "sim/state.json").write_text(json.dumps(st))
    os.chmod(RH / "sim/state.json", 0o666)


def scale_down(lib, second_sha):
    """What Flux does after the two stop commits: both Deployments at 0, their pods gone, the layers applied at the second commit."""
    st = load_state()
    for dep in st["deployments"]:
        dep["spec"]["replicas"] = 0
        dep["status"].update(replicas=0, readyReplicas=0, updatedReplicas=0)
    st["pods"] = [p for p in st["pods"] if p["metadata"]["name"] in ("sp-identity-pg-1", "install-r1-x")]
    for item in st["flux"]:
        item["status"]["lastAppliedRevision"] = "main@sha1:" + second_sha
    save_state(st)


def put_clip(text):
    (RH / "clip").write_text(text)
    os.chmod(RH / "clip", 0o666)


def sim_containers(d):
    """The containers THIS rehearsal run created: the simulator's own and every wrapper container, which the simulator and the
    docker shim label with RUN_LABEL. No name (sp25r-sim-, sp-dec-, sp-dc-, sp-tool-) is ever matched, so a real backup or drill
    or an unrelated resource on the same daemon is neither counted nor removed."""
    return d("ps", "-a", "--filter", "label=" + RUN_LABEL, "--format", "{{.Names}}", check_rc=False).stdout.decode().split()


def sim_pod_containers(d):
    """This run's simulated pod containers (the kubelet stamps them sp25r.sim=1 next to the run label); the rest of sim_containers
    are the wrapper's tooling containers."""
    return d("ps", "-a", "--filter", "label=" + RUN_LABEL, "--filter", "label=sp25r.sim=1", "--format", "{{.Names}}",
             check_rc=False).stdout.decode().split()


def sim_volumes(d):
    """The volumes THIS run's simulator created (labelled at creation), never selected by name."""
    return d("volume", "ls", "-q", "--filter", "label=" + RUN_LABEL, check_rc=False).stdout.decode().split()


def wrapper_e2e(check, d, lib, vols, pg_container, images, repo_root, made):
    """vols: {claim: docker volume} of the seeded source volumes; pg_container: the seeded source PostgreSQL;
    images: (app, pg) digest references."""
    sock_gid = os.stat("/var/run/docker.sock").st_gid
    for left in RH.iterdir():  # a volume that outlived an earlier run starts clean (compose keeps named volumes)
        shutil.rmtree(left) if left.is_dir() and not left.is_symlink() else left.unlink()
    # ---- tooling volume with the simulator and the docker CLI
    own.claim(d, "volume", "sp25r-simbin")  # a foreign volume or container of these names is refused, never reused or removed
    own.claim(d, "container", "sp25r-binhelper")
    d("volume", "create", *own.labels(), "sp25r-simbin")
    own.require_ours(d, "volume", "sp25r-simbin")
    made["volumes"].add("sp25r-simbin")
    d("create", "--name", "sp25r-binhelper", *own.labels(), "-v", "sp25r-simbin:/o", TOOLS, "sleep", "1")
    made["containers"].add("sp25r-binhelper")
    d("cp", str(repo_root / "scripts/tests/specpulse-backup-rehearsal/kubesim.py"), "sp25r-binhelper:/o/kubectl")
    d("cp", "/usr/local/bin/docker", "sp25r-binhelper:/o/docker")
    d("run", "--rm", "--user", "0", "--entrypoint", "sh", "-v", "sp25r-simbin:/o", TOOLS, "-c",
      "mkdir -p /o/bin && mv /o/kubectl /o/docker /o/bin/ && chmod -R 755 /o && sed -i 's/\\r$//' /o/bin/kubectl")
    for sub in ("home", "bin", "sim", "kc", "key"):
        (RH / sub).mkdir(parents=True, exist_ok=True)
    (RH / "bin/docker").write_text(SHIM)
    (RH / "bin/xclip").write_text(XCLIP)
    os.chmod(RH / "bin/docker", 0o755)
    os.chmod(RH / "bin/xclip", 0o755)
    (RH / "clip").write_text("")
    os.chmod(RH / "clip", 0o666)
    # ---- keys: the backup key (age), the estate SOPS identity
    ident, sops_ident = RH / "key/backup.id", RH / "key/sops.id"
    kg = subprocess.run(["age-keygen", "-o", str(ident)], capture_output=True, text=True)
    recipient = [w for w in kg.stderr.split() if w.startswith("age1")][-1]
    kg2 = subprocess.run(["age-keygen", "-o", str(sops_ident)], capture_output=True, text=True)
    sops_pub = [w for w in kg2.stderr.split() if w.startswith("age1")][-1]
    base, first, second = make_repo(lib, recipient, sops_pub, d)
    state = RH / "state"
    state.mkdir()
    for p in (state, RH / "home", RH / "kc", RH / "key", RH / "key/sops.id"):
        os.chown(p, UID, UID)
    os.chmod(state, 0o700)
    (RH / "kc/config").write_text("apiVersion: v1\nkind: Config\n")
    os.chown(RH / "kc/config", UID, UID)
    os.chmod(RH / "kc/config", 0o600)
    os.chmod(RH / "key/sops.id", 0o600)
    os.chmod(RH / "sim", 0o777)
    app_pin, pg_pin = images
    save_state(initial_state(lib, base, vols, (app_pin, pg_pin, KC_PIN), "sim-cluster-faf3a521", pg_container))
    env = {"PATH": "/rh/bin:" + os.environ["PATH"], "SP_BACKUP_IMAGE": TOOLS, "SP_REPO": str(RH / "repo"),
           "SP_BACKUP_STATE": str(state), "SP_KUBECONFIG": str(RH / "kc/config"), "SP_CLIPBOARD_OK": "1",
           "SP_SOPS_AGE_KEY": str(sops_ident), "SP_SIM_SOCK_GID": str(sock_gid), "SP_POLL_SECONDS": "1",
           "SP_REHEARSAL_LABEL": RUN_LABEL, "SP_REHEARSAL_OWN_LABEL": own.RUN_LABEL}
    net_before = d("network", "inspect", "sp-backup-net", check_rc=False).returncode == 0  # a network we did not create is not ours to remove

    def wrapper(*args, stdin=None, extra_env=None):
        r = as_user(["bash", str(repo_root / "scripts/specpulse-backup.sh"), *args], input=stdin, env=dict(env, **(extra_env or {})))
        return r.returncode, r.stdout.decode(), r.stderr.decode()

    try:
        _cycle(check, d, lib, wrapper, ident, base, first, second, recipient, state)
    finally:
        for c in sim_containers(d):
            d("rm", "-f", c, check_rc=False)
        for v in sim_volumes(d):
            d("volume", "rm", "-f", v, check_rc=False)
        if not net_before:  # docker refuses to remove a network a production run still has containers on
            d("network", "rm", "sp-backup-net", check_rc=False)


def _cycle(check, d, lib, wrapper, ident, base, first, second, recipient, state):
    def lines(out):
        return [ln for ln in out.splitlines() if ln.strip()]

    rc, out, err = wrapper("baseline")
    check("e2e wrapper: baseline from a ready, settled stack", rc == 0 and "PASS baseline-recorded" in out)
    if rc or err.strip():
        print(err[-600:])
    rc, out, err = wrapper("clock-start")
    check("e2e wrapper: the outage clock starts once", rc == 0 and "PASS clock-started" in out)
    scale_down(lib, second)
    rc, out, err = wrapper("stopped", base, first, second)
    check("e2e wrapper: both stop commits are verified from the whole-tree raw diff and the revisions derived",
          rc == 0 and "PASS stop-commits-derived" in out)
    if rc:
        print(out[-300:], err[-600:])
    rc, out, err = wrapper("check")
    check("e2e wrapper: the two-sample quiesce check passes", rc == 0 and "PASS quiesced" in out)
    rc, out, err = wrapper("backup", recipient)
    cap = re.search(r"PASS captured (\d{8}T\d{6}Z)", out)
    digest = re.search(r"MANIFEST-SHA256 ([0-9a-f]{64})", out)
    check("e2e wrapper: the production capture (copy pod, both watches and barriers, producers, manifest validation, publish) passes",
          rc == 0 and cap and digest)
    if not (cap and digest):
        print(out[-600:], err[-1200:])
        return
    stamp, digest = cap.group(1), digest.group(1)
    published = hashlib.sha256((state / "sets" / stamp / "manifest.age").read_bytes()).hexdigest()
    check("e2e wrapper: the printed manifest digest (read from the staged file under the deadline) is the published file's", digest == published)
    sim = load_state()
    check("e2e wrapper: the capture removed its copy pod and deny policy, and both volumes are detached again",
          not [p for p in sim["pods"] if p["metadata"]["name"] == "sp-backup-copy"] and not sim["vas"]
          and not [k for k in sim["objects"] if k.startswith("NetworkPolicy/specpulse-hosted/")])
    check("e2e wrapper: no copy pod container is left", not [c for c in sim_containers(d) if "sp-backup-copy" in c])
    rc, out, err = wrapper("finalize")
    check("e2e wrapper: the cycle is finalized (and archived) after the capture", rc == 0 and "PASS cycle-finalized" in out)
    # ---- the Drive hop: the published set, as a fresh read-back directory
    set_dir = state / "sets" / stamp
    check("e2e wrapper: the published set is exactly the four ciphertexts and the marker",
          sorted(p.name for p in set_dir.iterdir()) == ["COMPLETE", "control.age", "customers.age", "manifest.age", "pg.age"])
    readback = state / "readback"
    shutil.copytree(set_dir, readback / stamp)
    subprocess.run(["chown", "-R", "%d:%d" % (UID, UID), str(state)], check=True)
    bad = readback / stamp / "pg.age"
    flipped = bytearray(bad.read_bytes())
    flipped[-1] ^= 1  # one bit of the Drive copy, never a no-op
    bad.write_bytes(bytes(flipped))
    put_clip(ident.read_text())
    # a corrupted Drive object: the drill refuses it before a single byte reaches a pod, and tears down cleanly
    rc, out, err = wrapper("drill", stamp, digest)
    check("e2e wrapper: a corrupted read-back object stops the drill with the digest refusal",
          rc != 0 and "FAIL artifact-mismatch" in out + err)
    check("e2e wrapper: ... before any drill pod existed or any gate was released",
          not sim_containers(d) and not [p for p in load_state()["pods"] if p["metadata"]["name"] == "drill"]
          and not load_state()["ns"])
    check("e2e wrapper: ... and the clipboard was cleared and no lock is left", (RH / "clip").read_text() == "" and not (state / "run.lock").exists())
    shutil.rmtree(readback / stamp)
    shutil.copytree(set_dir, readback / stamp)
    subprocess.run(["chown", "-R", "%d:%d" % (UID, UID), str(state)], check=True)
    # the memory ceiling set on the workstation must reach the tooling container: a drill that cannot fit is refused, not run
    put_clip(ident.read_text())
    rc, out, err = wrapper("drill", stamp, digest, extra_env={"SP_DRILL_MEM_CEILING_MIB": "64"})
    check("e2e wrapper: a lowered SP_DRILL_MEM_CEILING_MIB reaches drill-up and refuses the drill before anything is created",
          rc != 0 and "FAIL drill-exceeds-memory-ceiling" in out + err and not load_state()["ns"] and not sim_containers(d))
    put_clip(ident.read_text())
    rc, out, err = wrapper("drill", stamp, digest, extra_env={"SP_DRILL_MEM_CEILING_MIB": "lots"})
    check("e2e wrapper: a malformed ceiling is refused by the wrapper itself", rc != 0 and "FAIL drill-mem-ceiling-invalid" in err)
    put_clip(ident.read_text())
    rc, out, err = wrapper("drill", stamp, digest)
    got = lines(out)
    check("e2e wrapper: the production drill (spool ingestion, isolation, scoped credential, SOPS, restore, stages, gates) passes",
          rc == 0)
    if rc:
        print("\n".join(got[-25:]), err[-1500:])
    for needle in ("PASS inventory-control", "PASS inventory-customers", "PASS sqlite-checks", "PASS pg-brokers",
                   "PASS pg-required-facts", "PASS keycloak-released", "PASS keycloak-ready", "PASS app-health", "PASS isolation"):
        check("e2e wrapper: drill output has %r" % needle, needle in out)
    order = [out.index(n) for n in ("PASS inventory-control", "PASS pg-brokers", "PASS keycloak-released", "PASS keycloak-ready", "PASS app-released")
             if n in out]
    check("e2e wrapper: the stages ran in order (inventory, pg, Keycloak gate, readiness, app gate)", order == sorted(order) and len(order) == 5)
    check("e2e wrapper: the wrapper holds no lock, no key or tooling container is left", not (state / "run.lock").exists()
          and not [c for c in sim_containers(d) if c not in sim_pod_containers(d)])
    check("e2e wrapper: the clipboard stand-in is empty", (RH / "clip").read_text() == "")
    check("e2e wrapper: the drill said which cluster the set came from", "PASS source-cluster-current" in out)
    drill_pod = next(p for p in load_state()["pods"] if p["metadata"]["name"] == "drill")
    check("e2e wrapper: EVERY volume of the drill pod is memory-backed (decrypted data never reaches node-local disk)",
          all(v.get("emptyDir", {}).get("medium") == "Memory" for v in drill_pod["spec"]["volumes"]))
    rc, out, err = wrapper("drill-down")
    check("e2e wrapper: drill-down removes the drill; zero PVs, no pod container, no volume left",
          rc == 0 and "PASS no-pv-left" in out and not sim_containers(d)
          and not sim_volumes(d))
    _lock_recovery(check, d, wrapper, state)


def _lock_recovery(check, d, wrapper, state):
    """The fail-closed container checks against REAL Docker: a dead run whose capture container still runs is removed and proven
    absent before recovery; the lock of a live container that cannot be proven gone is kept (the real answers are matched)."""
    # production recovery force-removes every container the lock file records, so all three names are proven free (or the
    # rehearsal's own stale ones) BEFORE the lock names them: an unrelated container already using one is refused, never removed
    for stale_name in LOCK_RECOVERY_NAMES:
        own.claim(d, "container", stale_name)
    lock = state / "run.lock"
    lock.mkdir()
    (lock / "owner").write_text("999999 1")  # no such process: a dead run
    (lock / "containers").write_text("".join(n + "\n" for n in LOCK_RECOVERY_NAMES))
    subprocess.run(["chown", "-R", "%d:%d" % (UID, UID), str(lock)], check=True)
    d("run", "-d", "--name", "sp-tool-rh-old", *own.labels(), "--label", RUN_LABEL, "--network", "none", "--entrypoint", "sleep", TOOLS, "600")
    rc, out, err = wrapper("drill-down")
    gone = d("inspect", "sp-tool-rh-old", check_rc=False)
    check("e2e wrapper: a dead run's still-running capture container is removed and proven absent (real docker answers) before recovery",
          rc == 0 and "recovered the stale lock" in err and gone.returncode != 0 and b"no such object" in gone.stderr.lower() and not lock.exists())
    check("e2e wrapper: ... and an ordinary run releases its lock after its own containers are proven gone", rc == 0 and not lock.exists())
