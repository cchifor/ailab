#!/usr/local/bin/python
"""A stateful `kubectl` SIMULATOR for the wrapper-driven rehearsal (phase 2.5). It stands in for the cluster and its kubelet:
the production tooling (wrapper, cli, kube, watch) calls this in place of kubectl, and every `exec` and pod becomes a
real Docker container started from the pod spec the production templates render. State lives in /rh/sim/state.json,
guarded by a file lock, and is shared by every tooling container of a run.

What it models faithfully: object UIDs and resourceVersions, exclusive create, UID-preconditioned delete, pod and Cluster watch
streams (pods and the CNPG Cluster), annotations, volume attachments appearing and disappearing with the copy pod, emptyDir and
PVC volumes, container users, read-only roots, a shared network namespace per pod, `exec` streams and exit codes.
What it CANNOT model (the operator's first-drill window covers these): Cilium enforcement (the isolation probe answers
canned lines, from the control pod OPEN and from the data pod BLOCKED), RBAC (SelfSubjectAccessReview answers by namespace),
a real Keycloak start (a stand-in serves the readiness endpoint once its gate is released), Trident/QNAP storage.
"""
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import uuid

STATE, LOCK = "/rh/sim/state.json", "/rh/sim/lock"
PFX = "sp25r-sim-"
OWNER = "sp25r.owner=rehearsal"  # the ownership mark every rehearsal resource carries (ownership.py)


class Lock:
    def __enter__(self):
        self.f = open(LOCK, "a+")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        self.st = json.load(open(STATE))
        return self.st

    def __exit__(self, et, ev, tb):
        if et is None:
            tmp = STATE + ".%d" % os.getpid()
            json.dump(self.st, open(tmp, "w"))
            os.replace(tmp, STATE)
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def die(msg, rc=1):
    sys.stderr.write(msg + "\n")
    sys.exit(rc)


def notfound(what):
    die('Error from server (NotFound): %s not found' % what)


def jsonpath(obj, expr):
    cur = obj
    for part in re.findall(r"[^.{}]+", expr):
        m = re.match(r"(\w[\w-]*)\[(\d+)\]$", part)
        if m:
            cur = cur[m.group(1)][int(m.group(2))]
        else:
            cur = cur.get(part) if isinstance(cur, dict) else None
        if cur is None:
            return ""
    return cur if isinstance(cur, str) else json.dumps(cur)


def bump(st):
    st["rv"] += 1
    return str(st["rv"])


def emit(st, kind, typ, obj):
    obj["metadata"]["resourceVersion"] = bump(st)
    st["events"].append({"kind": kind, "rv": st["rv"], "type": typ, "object": json.loads(json.dumps(obj))})


def sh(argv, **kw):
    return subprocess.run(argv, capture_output=True, **kw)


def uid_for(*parts):
    return "sim-" + uuid.uuid4().hex[:12]


# ---------------------------------------------------------------- the kubelet: pod spec -> docker containers

def dname(ns, pod, cont):
    return "%s%s-%s-%s" % (PFX, ns, pod, cont)


def kubelet_start(st, pod):
    ns, name, spec = pod["metadata"]["namespace"], pod["metadata"]["name"], pod["spec"]
    vols = {}
    for v in spec.get("volumes", []):
        if "persistentVolumeClaim" in v:
            vols[v["name"]] = ("pvc", st["pvc_volumes"][v["persistentVolumeClaim"]["claimName"]])
        else:
            vn = "%s%s-%s-%s" % (PFX, ns, name, v["name"])
            probe = sh(["docker", "volume", "inspect", vn])  # never reuse a volume this kubelet did not just create
            if probe.returncode == 0:
                die("kubelet: volume %s already exists: refusing to reuse it" % vn)
            if not re.search(rb"no such (volume|object)", probe.stderr, re.I):  # only a confirmed absence lets the create run
                die("kubelet: cannot tell whether volume %s exists: %s" % (vn, probe.stderr.decode()[-200:]))
            r = sh(["docker", "volume", "create", "--label", st["run_label"], "--label", st["own_run_label"], "--label", OWNER, vn])
            if r.returncode:
                die("volume create failed: " + r.stderr.decode())
            # fsGroup semantics: group-writable, setgid, so every uid of the pod can write
            sh(["docker", "run", "--rm", "--label", st["run_label"], "--label", OWNER, "--user", "0", "--entrypoint", "chmod", "-v", vn + ":/v",
                st["tools_image"], "2777", "/v"])
            vols[v["name"]] = ("emptydir", vn)
    first = None
    status = []
    for c in spec["containers"]:
        cname = dname(ns, name, c["name"])
        sc = c.get("securityContext", {})
        argv = ["docker", "run", "-d", "--name", cname, "--label", st["run_label"], "--label", st["own_run_label"], "--label", OWNER, "--label", "sp25r.sim=1", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
        argv += ["--network", "none"] if first is None else ["--network", "container:" + first]
        if sc.get("runAsUser") is not None:
            argv += ["--user", "%s:%s" % (sc["runAsUser"], sc.get("runAsGroup", sc["runAsUser"]))]
        if sc.get("readOnlyRootFilesystem"):
            argv += ["--read-only", "--tmpfs", "/run:rw,noexec,nosuid,size=8m"]
        for m in c.get("volumeMounts", []):
            kind, vol = vols[m["name"]]
            argv += ["-v", "%s:%s%s" % (vol, m["mountPath"], ":ro" if m.get("readOnly") else "")]
        for e in c.get("env", []):
            argv += ["-e", "%s=%s" % (e["name"], e.get("value", ""))]
        image, command = c["image"], list(c.get("command", [])) + list(c.get("args", []))
        if c["name"] == "keycloak" and ns == st["drill_ns"]:
            # the readiness endpoint of a Keycloak once its gate is released (a real Keycloak start is the operator's window)
            image = st["tools_image"]
            command = ["bash", "-c", 'until [ -e /gate/keycloak ]; do sleep 1; done; exec python -I -c "$0"', KC_STANDIN]
        if command:
            argv += ["--entrypoint", command[0], image] + command[1:]
        else:
            argv += [image]
        r = sh(argv)
        if r.returncode:
            die("kubelet: %s: %s" % (cname, r.stderr.decode()[-300:]))
        first = first or cname
        status.append({"name": c["name"], "ready": True, "imageID": "docker-pullable://" + c["image"],
                       "state": {"running": {}}})
    time.sleep(1)
    for c in spec["containers"]:
        r = sh(["docker", "inspect", "-f", "{{.State.Running}}", dname(ns, name, c["name"])])
        if r.stdout.decode().strip() != "true":
            die("kubelet: container %s is not running" % c["name"])
    pod["status"] = {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}], "containerStatuses": status}


KC_STANDIN = """import http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')
    def log_message(self, *a): pass
http.server.HTTPServer(('127.0.0.1', 9000), H).serve_forever()
"""


def kubelet_stop(st, pod):
    ns, name = pod["metadata"]["namespace"], pod["metadata"]["name"]
    for c in pod["spec"]["containers"]:
        sh(["docker", "rm", "-f", dname(ns, name, c["name"])])
    for v in pod["spec"].get("volumes", []):
        if "emptyDir" in v:
            sh(["docker", "volume", "rm", "-f", "%s%s-%s-%s" % (PFX, ns, name, v["name"])])


# ---------------------------------------------------------------- verbs

def find_pod(st, ns, name):
    return next((p for p in st["pods"] if p["metadata"]["namespace"] == ns and p["metadata"]["name"] == name), None)


def create_pod(st, obj):
    ns, name = obj["metadata"]["namespace"], obj["metadata"]["name"]
    if find_pod(st, ns, name):
        die('Error from server (AlreadyExists): pods "%s" already exists' % name)
    obj["metadata"]["uid"] = uid_for()
    obj["spec"]["nodeName"] = "n1"
    kubelet_start(st, obj)
    st["pods"].append(obj)
    emit(st, "pods", "ADDED", obj)
    # claims of a pod attach their volumes to its node
    for v in obj["spec"].get("volumes", []):
        if "persistentVolumeClaim" in v:
            pvc = next(c for c in st["pvcs"] if c["metadata"]["name"] == v["persistentVolumeClaim"]["claimName"])
            st["vas"].append({"metadata": {"name": "va-" + pvc["spec"]["volumeName"]},
                              "spec": {"source": {"persistentVolumeName": pvc["spec"]["volumeName"]}, "nodeName": "n1"},
                              "status": {"attached": True}})
    return obj


def delete_pod(st, ns, name):
    pod = find_pod(st, ns, name)
    kubelet_stop(st, pod)
    st["pods"].remove(pod)
    emit(st, "pods", "DELETED", pod)
    held = {v["persistentVolumeClaim"]["claimName"] for v in pod["spec"].get("volumes", []) if "persistentVolumeClaim" in v}
    gone = {c["spec"]["volumeName"] for c in st["pvcs"] if c["metadata"]["name"] in held}
    st["vas"] = [a for a in st["vas"] if a["spec"]["source"]["persistentVolumeName"] not in gone]


def create_obj(st, obj, ns_flag):
    kind, md = obj["kind"], obj["metadata"]
    if ns_flag and "namespace" not in md and kind != "Namespace":
        md["namespace"] = ns_flag
    if kind == "Namespace":
        if md["name"] in st["ns"]:
            die('Error from server (AlreadyExists): namespaces "%s" already exists' % md["name"])
        md["uid"] = uid_for()
        st["ns"][md["name"]] = md["uid"]
        return obj
    if kind == "Pod":
        return create_pod(st, obj)
    key = "%s/%s/%s" % (kind, md.get("namespace", ""), md["name"])
    if key in st["objects"]:
        die('Error from server (AlreadyExists): %s "%s" already exists' % (kind, md["name"]))
    md["uid"] = uid_for()
    st["objects"][key] = obj
    return obj


def delete_ns(st, name):
    for p in [p for p in st["pods"] if p["metadata"]["namespace"] == name]:
        delete_pod(st, name, p["metadata"]["name"])
    st["ns"].pop(name, None)
    st["objects"] = {k: v for k, v in st["objects"].items() if v.get("metadata", {}).get("namespace") != name}


def main():
    a = sys.argv[1:]
    ctx = ns = None
    while a and a[0] in ("--context", "-n"):
        if a[0] == "--context":
            ctx = a[1]
        else:
            ns = a[1]
        a = a[2:]
    for i, x in enumerate(a):  # `-n` after the verb (auth can-i)
        if x == "-n" and i + 1 < len(a):
            ns = a[i + 1]
    verb = a[0] if a else ""
    if verb == "get" and a[1:2] == ["--raw"]:
        return watch(a[2], ctx)
    if verb == "exec":
        return do_exec(ctx, ns, a[1:])
    with Lock() as st:
        if ctx not in (st["ctx"], "drill"):
            die("error: context %s does not exist" % ctx)
        if ctx == "drill" and verb not in ("get", "auth"):
            die("Error from server (Forbidden): the drill credential cannot %s" % verb)
        return dispatch(st, ctx, ns, verb, a[1:])


def out(obj, a):
    o = a[a.index("-o") + 1] if "-o" in a else ""
    if o == "json":
        print(json.dumps(obj))
    elif o.startswith("jsonpath="):
        sys.stdout.write(jsonpath(obj, o[len("jsonpath="):]))  # as kubectl: no trailing newline
    else:
        print(obj.get("metadata", {}).get("name", ""))


def listing(st, items, a):
    out({"metadata": {"resourceVersion": str(st["rv"])}, "items": items}, a)


def dispatch(st, ctx, ns, verb, a):
    if verb == "config":
        if "jsonpath=" in " ".join(a):
            print("c2lt" if "certificate-authority-data" in " ".join(a) else "https://sim.invalid:6443")
        else:
            print(json.dumps({"clusters": [{"cluster": {"server": "https://sim.invalid:6443"}}]}))
        return 0
    if verb == "auth":
        resource_ok = a[:4] == ["can-i", "create", "pods", "--subresource=exec"]
        want = ns if "-n" in a else None
        print("yes" if resource_ok and want == st["drill_ns"] else "no")
        return 0 if resource_ok and want == st["drill_ns"] else 1
    if verb == "create" and a[:1] == ["token"]:
        print("sim-token-" + uuid.uuid4().hex)
        return 0
    if verb == "create":
        body = sys.stdin.read()
        import yaml
        docs = [d for d in yaml.safe_load_all(body) if d]
        made = [create_obj(st, d, ns) for d in docs]
        if "json" in a:
            print(json.dumps(made[0]))
        return 0
    if verb == "apply":
        import yaml
        for d in [d for d in yaml.safe_load_all(sys.stdin.read()) if d]:
            md = d.setdefault("metadata", {})
            if ns and "namespace" not in md and d["kind"] != "Namespace":
                md["namespace"] = ns
            md.setdefault("uid", uid_for())
            st["objects"]["%s/%s/%s" % (d["kind"], md.get("namespace", ""), md["name"])] = d
        return 0
    if verb == "delete" and a[0] == "--raw":
        path = a[1]
        opts = json.load(open(a[a.index("-f") + 1]))
        want = opts.get("preconditions", {}).get("uid")
        m = re.match(r"/api/v1/namespaces/([^/]+)/pods/([^/]+)$", path)
        if m:
            pod = find_pod(st, m.group(1), m.group(2))
            if not pod:
                notfound('pods "%s"' % m.group(2))
            if want and pod["metadata"]["uid"] != want:
                die("Error from server (Conflict): Precondition failed: UID in precondition: %s, UID in object meta: %s"
                    % (want, pod["metadata"]["uid"]), 1)
            delete_pod(st, m.group(1), m.group(2))
            return 0
        m = re.match(r"/api/v1/namespaces/([^/]+)$", path)
        if m:
            if m.group(1) not in st["ns"]:
                notfound('namespaces "%s"' % m.group(1))
            if want and st["ns"][m.group(1)] != want:
                die("Error from server (Conflict): Precondition failed")
            delete_ns(st, m.group(1))
            return 0
        m = re.match(r"/apis/networking.k8s.io/v1/namespaces/([^/]+)/networkpolicies/([^/]+)$", path)
        if m:
            key = "NetworkPolicy/%s/%s" % m.groups()
            obj = st["objects"].get(key)
            if not obj:
                notfound('networkpolicies "%s"' % m.group(2))
            if want and obj["metadata"]["uid"] != want:
                die("Error from server (Conflict): Precondition failed")
            del st["objects"][key]
            return 0
        die("sim: unhandled delete " + path)
    if verb == "annotate":
        pod = find_pod(st, ns, a[1])
        if not pod:
            notfound('pods "%s"' % a[1])
        k, _, v = a[2].partition("=")
        pod["metadata"].setdefault("annotations", {})[k] = v
        emit(st, "pods", "MODIFIED", pod)
        return 0
    if verb == "wait":
        name = a[1].split("/", 1)[1]
        if not find_pod(st, ns, name):
            notfound('pods "%s"' % name)
        return 0
    if verb == "get":
        return do_get(st, ctx, ns, a)
    die("sim: unhandled verb " + verb)


def do_get(st, ctx, ns, a):
    kind = a[0]
    name = a[1] if len(a) > 1 and not a[1].startswith("-") else None
    if kind == "namespace":
        uid = st["cluster_id"] if name == "kube-system" else st["ns"].get(name)
        if uid is None:
            notfound('namespaces "%s"' % name)
        out({"metadata": {"name": name, "uid": uid}}, a)
        return 0
    if kind in ("pod", "pods"):
        if ctx == "drill" and ns != st["drill_ns"]:
            die("Error from server (Forbidden)")
        pods = [p for p in st["pods"] if p["metadata"]["namespace"] == ns]
        if name:
            pod = next((p for p in pods if p["metadata"]["name"] == name), None)
            if not pod:
                notfound('pods "%s"' % name)
            out(pod, a)
        else:
            listing(st, pods, a)
        return 0
    if kind == "svc":
        print("10.96.%d.%d" % (len(name) % 200, sum(map(ord, name)) % 250))
        return 0
    if kind == "nodes":
        listing(st, st["nodes"], a)
        return 0
    table = {"deployments": "deployments", "deployment": "deployments", "pvc": "pvcs", "pv": "pvs",
             "volumeattachments.storage.k8s.io": "vas", "kustomizations.kustomize.toolkit.fluxcd.io": "flux",
             "jobs": "jobs", "job": "jobs", "cronjob": "cronjobs", "cronjobs": "cronjobs"}
    if kind == "cluster.postgresql.cnpg.io":
        out(st["cnpg"], a)
        return 0
    if kind == "networkpolicy":
        obj = st["objects"].get("NetworkPolicy/%s/%s" % (ns, name))
        if not obj:
            notfound('networkpolicies "%s"' % name)
        out(obj, a)
        return 0
    if kind in table:
        items = st[table[kind]]
        if name:
            item = next((i for i in items if i["metadata"]["name"] == name), None)
            if not item:
                notfound('%s "%s"' % (kind, name))
            out(item, a)
        else:
            listing(st, items, a)
        return 0
    die("sim: unhandled get " + kind)


def do_exec(ctx, ns, a):
    stdin = "-i" in a[: a.index("--")]
    head, cmd = a[: a.index("--")], a[a.index("--") + 1:]
    pod = [x for x in head if not x.startswith("-")][0]
    cont = head[head.index("-c") + 1]
    with Lock() as st:
        if ctx not in (st["ctx"], "drill"):
            die("error: context %s does not exist" % ctx)
        if ctx == "drill" and ns != st["drill_ns"]:
            die("Error from server (Forbidden): pods/exec is forbidden")
        if pod == st["pg_pod"] and cont == "postgres" and ns == st["ns_main"]:
            target = st["pg_container"]
            cmd = [x.replace("/controller/run", st["pg_socket"]) for x in cmd]
        else:
            if not find_pod(st, ns, pod):
                notfound('pods "%s"' % pod)
            target = dname(ns, pod, cont)
    if any("control-loopback" in x for x in cmd):  # the isolation probe: Cilium is not modelled (see the module docstring)
        data = pod == "drill"
        sys.stdout.write("control-loopback PASS\n" + "".join(
            "%s %s\n" % (t, "BLOCKED" if data else "OPEN") for t in ("live-identity", "apiserver", "dns-tcp", "public", "dns-udp")))
        return 0
    os.execvp("docker", ["docker", "exec"] + (["-i"] if stdin else []) + [target] + cmd)


def watch(path, ctx):
    q = dict(p.split("=", 1) for p in path.partition("?")[2].split("&") if "=" in p)
    kind = "cluster" if "/clusters" in path else "pods"
    end = time.time() + int(q.get("timeoutSeconds", "600"))
    last = int(q["resourceVersion"]) if q.get("resourceVersion") else None
    with Lock() as st:
        if ctx not in (st["ctx"],):
            die("error: context %s does not exist" % ctx)
        if kind == "cluster" and last is None:
            print(json.dumps({"type": "ADDED", "object": st["cnpg"]}), flush=True)
            last = st["rv"]
        elif last is None:
            last = st["rv"]
    while time.time() < end:
        with Lock() as st:
            new = [e for e in st["events"] if e["kind"] == kind and e["rv"] > last]
            if new:
                last = max(e["rv"] for e in new)
        for e in new:
            print(json.dumps({"type": e["type"], "object": e["object"]}), flush=True)
        time.sleep(0.2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
