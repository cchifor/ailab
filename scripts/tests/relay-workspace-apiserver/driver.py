"""The relay-workspace StorageClass's life cycle against a real kube-apiserver (relay#1027 A0).

Runs in compose.yaml's `driver` service. It applies the repo's own manifests (strict field validation), writes the
provisioner's config.json from the ConfigMap's own bytes, then plays the scheduler (the selected-node annotation)
and the kubelet (a helper Pod is "run" by executing the ConfigMap's setup/teardown script against a per-node fake
root, then marked Succeeded). Every identity is the real ServiceAccount name (static tokens, init.sh), so the
repo's RBAC and ValidatingAdmissionPolicies are what allow or deny. Exit 0 only if every check passes.

  0. the policies type-check (no expression warnings) and the class reads back as written;
  1. `local-path` is unchanged under the new config: same path on any node, Delete, wiped on release;
  2. `relay-workspace` provisions on relay-worker-1 only, at /var/relay-workspaces/<pv>_<ns>_<claim>, Retain;
     the provisioner refuses talos-cp1, and the PV guard refuses a `volumeType: local` claim;
  3. the PV guard stops a cluster admin: no static PV, no rebind, no claimRef clear, no class change, no delete
     of a Retain PV; PVs of other classes (or none) are untouched by it;
  4. the reaper's authority: list and patch PVs, get relay-worker-1, nothing else; its patch is denied on a
     Bound PV, another class, any second field, any value but Delete;
  5. release keeps the data and the claim: no teardown, a new claim naming the PV stays Pending;
  6. reap.py (the ConfigMap's bytes): keeps a Bound PV, waits out the grace, refuses while the node is not Ready,
     then hands over; the provisioner's teardown wipes the directory and the PV is deleted.
"""
import glob
import json
import os
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

REPO, STATE = "/repo", "/state"
API = "https://127.0.0.1:6443"
STORAGE = f"{REPO}/kubernetes/apps/infrastructure/storage"
FAKEROOT = "/tmp/nodes"  # FAKEROOT/<node>/<host path>: the "disk" of each node
CTX = ssl.create_default_context(cafile=f"{STATE}/ca.crt")
CLASS, NODE, CP = "relay-workspace", "relay-worker-1", "talos-cp1"
REAPER = "system:serviceaccount:relay-workspace-reaper:relay-workspace-reaper"
FAILED = []


def check(ok, what):
    print(("ok   " if ok else "FAIL ") + what, flush=True)
    if not ok:
        FAILED.append(what)
    return ok


class Client:
    def __init__(self, token_file):
        self.token = open(f"{STATE}/{token_file}").read().strip()

    def req(self, method, path, body=None, ctype="application/json", query=""):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = ctype
        url = API + path + (("&" if "?" in path else "?") + query if query else "")
        r = urllib.request.Request(url, method=method, data=data, headers=headers)
        try:
            with urllib.request.urlopen(r, context=CTX, timeout=30) as resp:
                raw = resp.read()
                try:
                    return resp.status, json.loads(raw or b"null")
                except ValueError:  # /readyz answers plain text
                    return resp.status, {"text": raw.decode(errors="replace")}
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"message": raw.decode(errors="replace")}
        except (urllib.error.URLError, OSError) as e:  # not up yet, or gone
            return None, {"message": f"{type(e).__name__}: {e}"}

    def get(self, path):
        return self.req("GET", path)

    def patch(self, path, body, dry=False):
        return self.req("PATCH", path, body, "application/merge-patch+json", "dryRun=All" if dry else "")


ADMIN = Client("admin.token")
LPP = Client("lpp.token")
REAP = Client("reaper.token")

PLURAL = {  # kind -> (api prefix, plural, namespaced)
    "Namespace": ("/api/v1", "namespaces", False),
    "ServiceAccount": ("/api/v1", "serviceaccounts", True),
    "ConfigMap": ("/api/v1", "configmaps", True),
    "ClusterRole": ("/apis/rbac.authorization.k8s.io/v1", "clusterroles", False),
    "ClusterRoleBinding": ("/apis/rbac.authorization.k8s.io/v1", "clusterrolebindings", False),
    "StorageClass": ("/apis/storage.k8s.io/v1", "storageclasses", False),
    "CronJob": ("/apis/batch/v1", "cronjobs", True),
    "ValidatingAdmissionPolicy": ("/apis/admissionregistration.k8s.io/v1", "validatingadmissionpolicies", False),
    "ValidatingAdmissionPolicyBinding": ("/apis/admissionregistration.k8s.io/v1",
                                         "validatingadmissionpolicybindings", False),
}
SKIP = {"Deployment", "CiliumNetworkPolicy"}  # no kubelet here to run the one; no Cilium CRD for the other


def wait(what, fn, timeout=90, every=0.5):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(every)
    check(False, f"timed out waiting for {what}")
    return None


def denied(code, doc, text):
    return code in (403, 422) and text in (doc or {}).get("message", "")


def apply_manifests():
    docs = []
    for name in ("local-path-provisioner.yaml", "relay-workspace.yaml"):
        docs += [d for d in yaml.safe_load_all(open(f"{STORAGE}/{name}", encoding="utf-8")) if d]
    for d in docs:
        if d["kind"] in SKIP:
            continue
        prefix, plural, namespaced = PLURAL[d["kind"]]
        path = f"{prefix}/namespaces/{d['metadata']['namespace']}/{plural}" if namespaced else f"{prefix}/{plural}"
        code, out = ADMIN.req("POST", path, d, query="fieldValidation=Strict")
        check(code == 201, f"apply {d['kind']}/{d['metadata']['name']} (strict schema) -> {code} {out.get('message', '')[:200] if code != 201 else ''}")
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "local-path-config")
    with open(f"{STATE}/lpp/config.json", "w", encoding="utf-8") as f:
        f.write(cm["data"]["config.json"])
    reaper_cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "relay-workspace-reaper-script")
    return cm["data"], reaper_cm["data"]["reap.py"]


# --- the fake kubelet ------------------------------------------------------------------------------------------
HELPERS = []  # every helper Pod seen: (action, node, VOL_DIR, hostPath parent, command)


def kubelet(scripts, stop):
    seen = set()
    while not stop.is_set():
        code, pods = ADMIN.get("/api/v1/namespaces/local-path-storage/pods")
        for p in (pods or {}).get("items", []) if code == 200 else []:
            name = p["metadata"]["name"]
            if p["metadata"].get("deletionTimestamp"):  # no real kubelet will confirm it: finish the deletion
                ADMIN.req("DELETE", f"/api/v1/namespaces/local-path-storage/pods/{name}", query="gracePeriodSeconds=0")
                continue
            if name in seen or (p.get("status") or {}).get("phase") in ("Succeeded", "Failed"):
                continue
            seen.add(name)
            c = p["spec"]["containers"][0]
            env = {e["name"]: e.get("value", "") for e in c.get("env", [])}
            action = c["args"][c["args"].index("-a") + 1]
            node = p["spec"].get("nodeName", "")
            parent = next(v["hostPath"]["path"] for v in p["spec"]["volumes"] if v.get("hostPath"))
            HELPERS.append((action, node, env.get("VOL_DIR"), parent, c["command"]))
            script = scripts["setup" if action == "create" else "teardown"]
            run_env = dict(os.environ, VOL_DIR=FAKEROOT + "/" + node + env["VOL_DIR"])
            rc = subprocess.run(["sh", "-c", script], env=run_env).returncode
            p.update(apiVersion="v1", kind="Pod", status={"phase": "Succeeded" if rc == 0 else "Failed"})
            ADMIN.req("PUT", f"/api/v1/namespaces/local-path-storage/pods/{name}/status", p)
        time.sleep(0.3)


# --- helpers for the life cycle ---------------------------------------------------------------------------------
def node(name, labels, taints=None):
    body = {"apiVersion": "v1", "kind": "Node", "metadata": {"name": name, "labels": labels},
            "spec": {"taints": taints or []}}
    code, _ = ADMIN.req("POST", "/api/v1/nodes", body)
    check(code == 201, f"node {name} created")
    set_ready(name, True)


def set_ready(name, ready):
    code, n = ADMIN.get(f"/api/v1/nodes/{name}")
    n["status"] = {"conditions": [{"type": "Ready", "status": "True" if ready else "False",
                                   "reason": "Test", "lastHeartbeatTime": None, "lastTransitionTime": None}]}
    code, _ = ADMIN.req("PUT", f"/api/v1/nodes/{name}/status", n)
    check(code == 200, f"node {name} Ready={ready}")


def ns(name):
    ADMIN.req("POST", "/api/v1/namespaces", {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name}})


def pvc(namespace, name, cls, selected=None, extra_ann=None, volume_name=None):
    ann = dict(extra_ann or {})
    if selected:
        ann["volume.kubernetes.io/selected-node"] = selected  # what the scheduler writes for WaitForFirstConsumer
    spec = {"accessModes": ["ReadWriteOnce"], "storageClassName": cls, "volumeMode": "Filesystem",
            "resources": {"requests": {"storage": "80Gi"}}}
    if volume_name:
        spec["volumeName"] = volume_name
    body = {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
            "metadata": {"name": name, "namespace": namespace, "annotations": ann}, "spec": spec}
    code, out = ADMIN.req("POST", f"/api/v1/namespaces/{namespace}/persistentvolumeclaims", body)
    check(code == 201, f"claim {namespace}/{name} ({cls}) created")
    return out


def bound_pv(namespace, name):
    def f():
        c, o = ADMIN.get(f"/api/v1/namespaces/{namespace}/persistentvolumeclaims/{name}")
        return o if c == 200 and (o.get("status") or {}).get("phase") == "Bound" else None
    claim = wait(f"{namespace}/{name} to bind", f)
    if not claim:
        return None
    return ADMIN.get(f"/api/v1/persistentvolumes/{claim['spec']['volumeName']}")[1]


def pv_phase(name):
    c, o = ADMIN.get(f"/api/v1/persistentvolumes/{name}")
    return None if c == 404 else (o.get("status") or {}).get("phase")


def delete_claim(namespace, name):
    ADMIN.req("DELETE", f"/api/v1/namespaces/{namespace}/persistentvolumeclaims/{name}")


def events_for(namespace, name):
    c, o = ADMIN.get(f"/api/v1/namespaces/{namespace}/events")
    return " | ".join(e.get("message", "") for e in (o or {}).get("items", [])
                      if e.get("involvedObject", {}).get("name") == name)


def static_pv(name, cls, path, node_name, claim=None, local=False):
    spec = {"capacity": {"storage": "1Gi"}, "accessModes": ["ReadWriteOnce"], "volumeMode": "Filesystem",
            "persistentVolumeReclaimPolicy": "Retain",
            "nodeAffinity": {"required": {"nodeSelectorTerms": [{"matchExpressions": [
                {"key": "kubernetes.io/hostname", "operator": "In", "values": [node_name]}]}]}}}
    spec["local" if local else "hostPath"] = {"path": path} if local else {"path": path, "type": "DirectoryOrCreate"}
    if cls is not None:
        spec["storageClassName"] = cls
    if claim:
        spec["claimRef"] = {"kind": "PersistentVolumeClaim", "namespace": claim[0], "name": claim[1], "uid": claim[2],
                            "apiVersion": "v1"}
    return {"apiVersion": "v1", "kind": "PersistentVolume", "metadata": {"name": name}, "spec": spec}


def run_reaper(script, now=None, extra=None):
    os.makedirs("/tmp/reaper-sa", exist_ok=True)
    with open("/tmp/reaper-sa/token", "w") as f:
        f.write(REAP.token)
    with open("/tmp/reaper-sa/ca.crt", "w") as f:
        f.write(open(f"{STATE}/ca.crt").read())
    env = dict(os.environ, KUBE_API=API, SA_DIR="/tmp/reaper-sa", **(extra or {}))
    if now is not None:
        env["NOW_EPOCH"] = str(now)
    r = subprocess.run([sys.executable, "-I", "/tmp/reap.py"], env=env, capture_output=True, text=True, timeout=60)
    print("  reap.py rc=%d: %s" % (r.returncode, " / ".join(r.stdout.strip().splitlines())), flush=True)
    return r


def main():
    wait("the kube-apiserver", lambda: ADMIN.get("/readyz")[0] == 200, timeout=180)
    data, reap_py = apply_manifests()
    with open("/tmp/reap.py", "w") as f:
        f.write(reap_py)
    stop = threading.Event()
    threading.Thread(target=kubelet, args=(data, stop), daemon=True).start()

    # 0. the policies type-check, and the class reads back as written
    for name in ("relay-workspace-reaper-scope", "relay-workspace-pv-guard"):
        def typed(n=name):
            c, o = ADMIN.get(f"/apis/admissionregistration.k8s.io/v1/validatingadmissionpolicies/{n}")
            st = (o or {}).get("status") or {}
            return st if st.get("observedGeneration") == o["metadata"]["generation"] else None
        st = wait(f"{name} type checking", typed)
        check(st is not None and not (st.get("typeChecking") or {}).get("expressionWarnings"),
              f"{name}: no CEL type-check warnings {json.dumps((st or {}).get('typeChecking'))[:400]}")
    c, sc = ADMIN.get("/apis/storage.k8s.io/v1/storageclasses/relay-workspace")
    check(sc["reclaimPolicy"] == "Retain" and sc["volumeBindingMode"] == "WaitForFirstConsumer"
          and sc["metadata"]["annotations"].get("storageclass.kubernetes.io/is-default-class") == "false"
          and sc["allowedTopologies"] == [{"matchLabelExpressions": [{"key": "kubernetes.io/hostname",
                                                                     "values": [NODE]}]}],
          "relay-workspace: Retain, WaitForFirstConsumer, not default, relay-worker-1 only")

    node(NODE, {"kubernetes.io/hostname": NODE, "ailab.io/relay-worker-pool": "true"},
         [{"key": "dedicated", "value": "relay-worker", "effect": "NoSchedule"}])
    node(CP, {"kubernetes.io/hostname": CP, "node-role.kubernetes.io/control-plane": ""})
    for n in ("apps", "vm-slot-a", "vm-slot-b"):
        ns(n)
    # The VAPs are enforced asynchronously after creation: wait until the guard denies an admin's static PV.
    wait("the PV guard to enforce", lambda: denied(*ADMIN.req(
        "POST", "/api/v1/persistentvolumes", static_pv("probe", CLASS, "/var/relay-workspaces/probe_a_b", NODE,
                                                       ("a", "b", "u1")), query="dryRun=All"),
        "created only by the local-path provisioner"), timeout=60)
    wait("the provisioner to be up", lambda: ADMIN.get("/api/v1/namespaces/local-path-storage/configmaps/local-path-config")[0] == 200)

    # 1. local-path is unchanged: /var/local-path-provisioner on any node, Delete, wiped on release
    for claim_name, where in (("lp-cp", CP), ("lp-rw", NODE)):
        pvc("apps", claim_name, "local-path", where)
        pv = bound_pv("apps", claim_name)
        if not pv:
            continue
        path = pv["spec"]["hostPath"]["path"]
        check(path == f"/var/local-path-provisioner/{pv['metadata']['name']}_apps_{claim_name}"
              and pv["spec"]["persistentVolumeReclaimPolicy"] == "Delete"
              and pv["spec"]["nodeAffinity"]["required"]["nodeSelectorTerms"][0]["matchExpressions"][0]["values"] == [where]
              and os.path.isdir(FAKEROOT + "/" + where + path),
              f"local-path on {where}: {path}, Delete, directory created")
        delete_claim("apps", claim_name)
        check(wait(f"local-path PV on {where} to be deleted", lambda: pv_phase(pv["metadata"]["name"]) is None) is True
              and not os.path.exists(FAKEROOT + "/" + where + path),
              f"local-path on {where}: wiped and deleted on release (unchanged behaviour)")

    # 2. relay-workspace: relay-worker-1 only, its own directory, Retain
    pvc("vm-slot-a", "relay-ws-a", CLASS, NODE)
    pva = bound_pv("vm-slot-a", "relay-ws-a")
    if not pva:
        return
    pv_name = pva["metadata"]["name"]
    ws_path = pva["spec"]["hostPath"]["path"]
    ws_dir = FAKEROOT + "/" + NODE + ws_path
    check(ws_path == f"/var/relay-workspaces/{pv_name}_vm-slot-a_relay-ws-a"
          and pva["spec"]["persistentVolumeReclaimPolicy"] == "Retain"
          and pva["spec"]["storageClassName"] == CLASS
          and pva["spec"]["nodeAffinity"]["required"]["nodeSelectorTerms"] == [{"matchExpressions": [
              {"key": "kubernetes.io/hostname", "operator": "In", "values": [NODE]}]}]
          and os.path.isdir(ws_dir),
          f"relay-workspace on {NODE}: {ws_path}, Retain, directory created")
    with open(ws_dir + "/disk.img", "w") as f:
        f.write("workspace bytes")
    pvc("vm-slot-b", "relay-ws-cp", CLASS, CP)
    refused = wait("the provisioner to refuse talos-cp1",
                   lambda: f"config doesn't contain node {CP}" in events_for("vm-slot-b", "relay-ws-cp"), timeout=60)
    c, claim = ADMIN.get("/api/v1/namespaces/vm-slot-b/persistentvolumeclaims/relay-ws-cp")
    check(bool(refused) and claim["status"].get("phase") == "Pending"
          and not glob.glob(FAKEROOT + f"/{CP}/var/relay-workspaces*"),
          f"relay-workspace on {CP}: refused by the provisioner's node map, no directory, claim Pending")
    delete_claim("vm-slot-b", "relay-ws-cp")
    # A claim may ask for a `local` PV (annotation volumeType). The provisioner then builds one, and the PV
    # guard refuses to admit it; after its save retries (about 50 s) v0.0.39 "cleans up" with Delete, which on
    # a Retain class keeps the directory. setup has only just created it, so it is EMPTY: no data is exposed,
    # but R4's claim admission should refuse the annotation.
    pvc("vm-slot-b", "relay-ws-local", CLASS, NODE, {"volumeType": "local"})
    refused = wait("the PV guard to refuse a local PV", lambda: "Retain hostPath under /var/relay-workspaces"
                   in events_for("vm-slot-b", "relay-ws-local"), timeout=150, every=2)
    c, claim = ADMIN.get("/api/v1/namespaces/vm-slot-b/persistentvolumeclaims/relay-ws-local")
    left = glob.glob(FAKEROOT + f"/{NODE}/var/relay-workspaces/*_vm-slot-b_relay-ws-local")
    check(bool(refused) and claim["status"].get("phase") == "Pending"
          and all(not os.listdir(d) for d in left),
          f"relay-workspace with volumeType local: the PV guard refuses the local PV (empty directory left: {bool(left)})")
    delete_claim("vm-slot-b", "relay-ws-local")

    # 3. the PV guard stops a cluster admin (dry runs: nothing changes if it failed open)
    good = static_pv("static-good", CLASS, "/var/relay-workspaces/static-good_ns_claim", NODE, ("ns", "claim", "u2"))
    c, o = ADMIN.req("POST", "/api/v1/persistentvolumes", good, query="dryRun=All")
    check(denied(c, o, "created only by the local-path provisioner"), "guard: an admin's static PV is refused")
    c, o = LPP.req("POST", "/api/v1/persistentvolumes", good, query="dryRun=All")
    check(c == 201, "guard: the provisioner's well-formed PV is admitted (positive control)")
    for desc, pv in (
            ("a path outside /var/relay-workspaces", static_pv("static-out", CLASS, "/var/local-path-provisioner/static-out_ns_claim", NODE, ("ns", "claim", "u3"))),
            ("a path not named for the PV", static_pv("static-name", CLASS, "/var/relay-workspaces/other_ns_claim", NODE, ("ns", "claim", "u3"))),
            ("a nested path", static_pv("static-nest", CLASS, "/var/relay-workspaces/static-nest_ns_claim/../../etc", NODE, ("ns", "claim", "u3"))),
            ("a control-plane node", static_pv("static-cp", CLASS, "/var/relay-workspaces/static-cp_ns_claim", CP, ("ns", "claim", "u3"))),
            ("a local volume", static_pv("static-local", CLASS, "/var/relay-workspaces/static-local_ns_claim", NODE, ("ns", "claim", "u3"), local=True)),
            ("no claim UID", static_pv("static-nouid", CLASS, "/var/relay-workspaces/static-nouid_ns_claim", NODE))):
        c, o = LPP.req("POST", "/api/v1/persistentvolumes", pv, query="dryRun=All")
        check(c in (403, 422), f"guard: the provisioner's PV with {desc} is refused ({c})")
    other = pva["spec"]["claimRef"]
    for desc, body, text in (
            ("rebind to another claim", {"spec": {"claimRef": {"name": "thief", "uid": "u-thief"}}}, "never rebound"),
            ("clear the claimRef", {"spec": {"claimRef": None}}, "never rebound"),
            ("change the class", {"spec": {"storageClassName": "local-path"}}, "never rebound")):
        c, o = ADMIN.patch(f"/api/v1/persistentvolumes/{pv_name}", body, dry=True)
        check(denied(c, o, text), f"guard: an admin cannot {desc} ({c})")
    c, o = ADMIN.patch(f"/api/v1/persistentvolumes/{pv_name}", {"metadata": {"labels": {"x": "y"}}}, dry=True)
    check(c == 200, "guard: an admin may still label the PV (positive control)")
    c, o = ADMIN.req("DELETE", f"/api/v1/persistentvolumes/{pv_name}", query="dryRun=All")
    check(denied(c, o, "deleted only through the provisioner's teardown"), f"guard: an admin cannot delete a Retain PV ({c})")
    for cls in ("manual", None):
        pv = static_pv(f"other-{cls or 'none'}", cls, f"/srv/other-{cls or 'none'}", CP)
        c, _ = ADMIN.req("POST", "/api/v1/persistentvolumes", pv)
        c2, _ = ADMIN.patch(f"/api/v1/persistentvolumes/other-{cls or 'none'}", {"spec": {"storageClassName": "x"}})
        c3, _ = ADMIN.req("DELETE", f"/api/v1/persistentvolumes/other-{cls or 'none'}")
        check((c, c2, c3) == (201, 200, 200), f"guard: a PV of class {cls!r} is outside it ({c}, {c2}, {c3})")
    c, _ = ADMIN.req("POST", "/api/v1/persistentvolumes", static_pv("other-reaper", "manual", "/srv/other-reaper", CP))
    check(c == 201, "a PV of class 'manual' for the reaper tests")

    # 4. the reaper's authority: RBAC, then the scope policy
    for desc, method, path, want in (
            ("list PVs", "GET", "/api/v1/persistentvolumes", 200),
            ("get relay-worker-1", "GET", f"/api/v1/nodes/{NODE}", 200),
            ("get another node", "GET", f"/api/v1/nodes/{CP}", 403),
            ("get one PV", "GET", f"/api/v1/persistentvolumes/{pv_name}", 403),
            ("delete a PV", "DELETE", "/api/v1/persistentvolumes/other-reaper", 403),
            ("list pods", "GET", "/api/v1/pods", 403),
            ("list secrets", "GET", "/api/v1/secrets", 403),
            ("list claims", "GET", "/api/v1/persistentvolumeclaims", 403)):
        c, _ = REAP.req(method, path)
        check(c == want, f"reaper RBAC: {desc} -> {c} (want {want})")
    c, _ = REAP.req("PATCH", f"/api/v1/persistentvolumes/{pv_name}/status", {"status": {"phase": "Released"}},
                    "application/merge-patch+json")
    check(c == 403, f"reaper RBAC: patch a PV's status -> {c}")
    c, _ = REAP.req("POST", "/api/v1/namespaces/vm-slot-a/pods",
                    {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "x"},
                     "spec": {"containers": [{"name": "x", "image": "x"}]}})
    check(c == 403, f"reaper RBAC: create a pod -> {c}")
    flip = {"spec": {"persistentVolumeReclaimPolicy": "Delete"}}
    c, o = REAP.patch(f"/api/v1/persistentvolumes/{pv_name}", flip, dry=True)
    check(denied(c, o, "never a Bound one"), f"reaper scope: Bound PV refused ({c})")
    c, o = REAP.patch("/api/v1/persistentvolumes/other-reaper", flip, dry=True)
    check(denied(c, o, "another class"), f"reaper scope: another class refused ({c})")
    r = run_reaper(reap_py)
    check(r.returncode == 0 and f"{pv_name}: kept (Bound)" in r.stdout, "reap.py keeps a Bound PV")

    # 5. release keeps the data and the claim
    delete_claim("vm-slot-a", "relay-ws-a")
    check(wait("the workspace PV to be Released", lambda: pv_phase(pv_name) == "Released") is True, "PV Released")
    time.sleep(6)
    check(pv_phase(pv_name) == "Released" and os.path.isfile(ws_dir + "/disk.img")
          and not [h for h in HELPERS if h[0] == "delete" and h[2] == ws_path],
          "release: no teardown on a Retain PV, the data is still there")
    pvc("vm-slot-b", "thief", CLASS, volume_name=pv_name)
    time.sleep(8)
    c, claim = ADMIN.get("/api/v1/namespaces/vm-slot-b/persistentvolumeclaims/thief")
    c, now_pv = ADMIN.get(f"/api/v1/persistentvolumes/{pv_name}")
    check(claim["status"].get("phase") == "Pending" and now_pv["spec"]["claimRef"]["uid"] == other["uid"],
          "release: a new claim naming the PV stays Pending; the PV keeps the deleted claim's UID")
    delete_claim("vm-slot-b", "thief")
    for desc, body, text in (
            ("a second field", {"metadata": {"labels": {"x": "y"}}, "spec": {"persistentVolumeReclaimPolicy": "Delete"}},
             "change nothing on a PersistentVolume but its reclaim policy"),
            ("a value other than Delete", {"spec": {"persistentVolumeReclaimPolicy": "Recycle"}}, "from Retain to Delete"),
            ("the claimRef", {"spec": {"claimRef": None, "persistentVolumeReclaimPolicy": "Delete"}}, "")):
        c, o = REAP.patch(f"/api/v1/persistentvolumes/{pv_name}", body, dry=True)
        check(c in (403, 422) and text in (o or {}).get("message", ""), f"reaper scope: {desc} refused ({c})")
    c, o = REAP.patch(f"/api/v1/persistentvolumes/{pv_name}", flip, dry=True)
    check(c == 200, "reaper scope: the Retain -> Delete flip of a Released PV is admitted (positive control)")

    # 6. reap.py: grace, node readiness, hand-over, wipe
    released = ADMIN.get(f"/api/v1/persistentvolumes/{pv_name}")[1]["status"]["lastPhaseTransitionTime"]
    check(bool(released), f"the PV records lastPhaseTransitionTime ({released})")
    r = run_reaper(reap_py)
    check(r.returncode == 0 and "inside the 3600s grace" in r.stdout and
          ADMIN.get(f"/api/v1/persistentvolumes/{pv_name}")[1]["spec"]["persistentVolumeReclaimPolicy"] == "Retain",
          "reap.py waits out the grace")
    later = time.time() + 3700
    set_ready(NODE, False)
    r = run_reaper(reap_py, now=later)
    check(r.returncode == 1 and "is not Ready" in r.stdout and
          ADMIN.get(f"/api/v1/persistentvolumes/{pv_name}")[1]["spec"]["persistentVolumeReclaimPolicy"] == "Retain",
          "reap.py refuses while relay-worker-1 is not Ready")
    set_ready(NODE, True)
    r = run_reaper(reap_py, now=later)
    check(r.returncode == 0 and "handed to the provisioner's teardown" in r.stdout, "reap.py hands the PV over")
    check(wait("the workspace PV to be deleted", lambda: pv_phase(pv_name) is None) is True, "the PV is deleted")
    teardown = [h for h in HELPERS if h[0] == "delete" and h[2] == ws_path]
    check(len(teardown) == 1 and teardown[0][1] == NODE and teardown[0][3] == "/var/relay-workspaces/"
          and teardown[0][4] == ["/bin/sh", "/script/teardown"] and not os.path.exists(ws_dir),
          f"the teardown ran once on {NODE} over /var/relay-workspaces/, and the directory is gone {teardown}")
    r = run_reaper(reap_py, now=later)
    check(r.returncode == 0 and f"0 of class {CLASS}" in r.stdout, "reap.py after the hand-over: nothing left, exit 0")
    stop.set()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001 -- report, then fail
        check(False, f"driver crashed: {type(e).__name__}: {e}")
        raise
    finally:
        print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}", flush=True)
    sys.exit(1 if FAILED else 0)
