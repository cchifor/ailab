"""Checks on kubectl JSON (stdin), each from ONE object/listing so no two observations can describe different pods.
  pod <containers,csv> <inits,csv|->      a pod: Running, not deleting, those containers ready (restarts noted), every
                                          container and init container on the pinned image -> prints uid
  deploy0                                 the app Deployment: desired 0, observed generation current, 0 replicas
  claims <allowed-uid|->                  no pod but <allowed-uid> mounts the control or customers claim -> prints count
  ready-new <old-uid>                     the label's listing: exactly one pod, new uid, as `pod web,provision prepare`,
                                          and web without a restart -> prints "uid startTime"
  local                                   (no stdin) this host: no other process is a kubectl or runs run.sh (its
                                          program, or its script: the first argument that is not an option), and no
                                          zombie leader with live threads; this process's own ancestors are not counted
"""
import json
import sys

# 2026-12-23 refresh: the standalone's build since 15:08Z (ailab #2635), and the hosted's since #2636.
# (2026-12-20: 16e7e3c0.)
WANT = "sha256:80bb608e26fd88e580f7d373acedbc1b11b014752c24f705fdd5caeceb864792"
CLAIMS = {"control", "customers"}


def fail(why):
    print("FAIL " + why, file=sys.stderr)
    sys.exit(1)


def check_pod(p, containers, inits, no_restarts=()):
    """Restarts are reported on stderr; only the containers in no_restarts fail on one."""
    md, spec, st = p["metadata"], p["spec"], p.get("status", {})
    md.get("deletionTimestamp") and fail("pod is terminating")
    st.get("phase") == "Running" or fail("pod not Running")
    names = [c["name"] for c in spec["containers"]]
    sorted(names) == sorted(containers) or fail(f"containers {names}")
    if inits is not None:
        got = [c["name"] for c in spec.get("initContainers", [])]
        sorted(got) == sorted(inits) or fail(f"init containers {got}")
        for c in spec.get("initContainers", []):
            c["image"].endswith("@" + WANT) or fail(f"init {c['name']} image")
        for s in st.get("initContainerStatuses", []):
            s.get("imageID", "").endswith("@" + WANT) or fail(f"init {s['name']} imageID")
    for c in spec["containers"]:
        c["image"].endswith("@" + WANT) or fail(f"{c['name']} image")
    stats = {s["name"]: s for s in st.get("containerStatuses", [])}
    set(stats) == set(containers) or fail("container statuses incomplete")
    for n, s in stats.items():
        s.get("imageID", "").endswith("@" + WANT) or fail(f"{n} imageID")
        s.get("ready") is True or fail(f"{n} not ready")
        k = s.get("restartCount") or 0
        if k:
            n in no_restarts and fail(f"{n} restarts {k}")
            print(f"note: {n} restarts {k}", file=sys.stderr)
    return md["uid"]


mode, args = sys.argv[1], sys.argv[2:]
doc = None if mode == "local" else json.load(sys.stdin)
if mode == "pod":
    inits = None if args[1] == "-" else [x for x in args[1].split(",") if x]
    print(check_pod(doc, args[0].split(","), inits))
elif mode == "deploy0":
    spec, st, md = doc["spec"], doc.get("status", {}), doc["metadata"]
    spec.get("replicas") == 0 or fail(f"desired replicas {spec.get('replicas')}")
    st.get("observedGeneration") == md.get("generation") or fail("deployment status not observed yet")
    (st.get("replicas") or 0) == 0 or fail(f"replicas {st.get('replicas')}")
    print("deployment at 0")
elif mode == "claims":
    allowed = None if args[0] == "-" else args[0]
    # every phase counts, conservatively: a finished pod (Succeeded/Failed) is named so the operator can delete it
    users = [(p["metadata"]["uid"], p["metadata"]["name"], p.get("status", {}).get("phase")) for p in doc["items"]
             if any((v.get("persistentVolumeClaim") or {}).get("claimName") in CLAIMS for v in p["spec"].get("volumes", []))]
    others = [f"{n} ({ph})" for u, n, ph in users if u != allowed]
    others and fail(f"{len(others)} other pod(s) mount the app's claims: {', '.join(others)}")
    print(len(users))
elif mode == "ready-new":
    items = doc["items"]
    len(items) == 1 or fail(f"{len(items)} app pods")
    uid = check_pod(items[0], ["web", "provision"], ["prepare"], no_restarts=("web",))  # web opens the clone
    uid != args[0] or fail("the old pod")
    print(uid, items[0]["status"]["startTime"])
elif mode == "local":
    # 2026-12-23 (round 11), crash recovery on the run host: a killed step can leave a local kubectl whose remote exec
    # has not started, which no pod shows. With no other session on the run host, nothing else names these.
    import os

    def stat(p):
        return open(f"/proc/{p}/stat", "rb").read().rsplit(b")", 1)[-1].split()

    anc, p = set(), os.getpid()
    while p > 0 and p not in anc:  # pid 1 too, when it is an ancestor (a container whose pid 1 runs the step)
        anc.add(p)
        try:
            p = int(stat(p)[1])
        except (OSError, ValueError, IndexError):
            break
    found = []
    for q in sorted((x for x in os.listdir("/proc") if x.isdigit()), key=int):
        if int(q) in anc:
            continue
        try:
            st = stat(q)
            argv = open(f"/proc/{q}/cmdline", "rb").read().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            found.append(f"{q} (unreadable)")
            continue
        if st[:1] == [b"Z"]:  # st[17] is num_threads, as in clone.py busy
            if st[17:18] != [b"1"]:
                found.append(f"{q} (a zombie leader with live threads)")
            continue  # one thread: it has ended
        # round 12: the program, or the script it runs, never any text: a bash -c text that only mentions run.sh (the
        # plan's 00:45Z guard) is not a step, and the step it starts is a process of its own, found here by its name
        prog = [argv[0]] + [a for a in argv[1:] if a and not a.startswith(b"-")][:1]
        hit = [a for a in prog if os.path.basename(a) in (b"run.sh", b"kubectl")]
        hit and found.append(f"{q} {os.path.basename(hit[0]).decode(errors='replace')[:40]}")
    for f in found:
        print("local:", f)
    found and fail(f"{len(found)} run.sh step(s) or kubectl process(es) still run on this host")
    print("local: none")
else:
    fail("mode")
