"""kubectl access for the hosted SpecPulse backup. Every call pins the context, so the workstation's default context
(a different cluster) can never be used, and every call is bounded. `build_snapshot` is pure and is what the tests feed;
`Kube` is the thin runner."""
import json
import subprocess

from . import lib

NS = lib.NAMESPACE
CALL_TIMEOUT = 60


def build_snapshot(raw):
    """raw: parsed kubectl JSON for deployments, pods, flux, pvcs, attachments, cluster, installer job, primary pod, plus
    scalar facts. Returns the dict lib.check_quiesced consumes."""
    pods = []
    for p in raw["pods"]["items"]:
        owners = p["metadata"].get("ownerReferences", [])
        jobs = [o for o in owners if o.get("kind") == "Job"]
        pods.append({
            "uid": p["metadata"]["uid"], "name": p["metadata"]["name"], "phase": p["status"].get("phase", ""),
            "terminating": bool(p["metadata"].get("deletionTimestamp")), "labels": p["metadata"].get("labels", {}),
            "claims": [v["persistentVolumeClaim"]["claimName"] for v in p["spec"].get("volumes", [])
                       if "persistentVolumeClaim" in v],
            "job": jobs[0]["name"] if jobs else None, "node": p["spec"].get("nodeName"),
            "owners": ["%s/%s" % (o.get("kind"), o.get("name")) for o in owners],
        })
    claims_pv = {c["metadata"]["name"]: c["spec"].get("volumeName") for c in raw["pvcs"]["items"]
                 if c["metadata"]["name"] in lib.CLAIMS}
    pvs = set(claims_pv.values())
    cluster = raw["cluster"]["status"]
    job = raw.get("installer_job") or {}
    return {
        "context": raw["context"], "cluster_id": raw["cluster_id"],
        "deployments": {d["metadata"]["name"]: d["spec"].get("replicas") for d in raw["deployments"]["items"]},
        "pods": pods,
        "flux": {k["metadata"]["name"]: k.get("status", {}).get("lastAppliedRevision")
                 for k in raw["flux"]["items"]},
        "claims_pv": claims_pv,
        "attachments": [{"pv": a["spec"]["source"].get("persistentVolumeName"), "node": a["spec"]["nodeName"]}
                        for a in raw["attachments"]["items"]
                        if a["spec"]["source"].get("persistentVolumeName") in pvs],
        "primary": {"current": cluster.get("currentPrimary"), "target": cluster.get("targetPrimary"),
                    "uid": raw["primary_uid"], "in_recovery": raw["in_recovery"]},
        "sessions": raw["sessions"],
        "installer_complete": (job.get("status", {}).get("succeeded", 0) or 0) >= 1,
        "pod_list_rv": raw["pods"].get("metadata", {}).get("resourceVersion"),
        "cluster_rv": raw["cluster"].get("metadata", {}).get("resourceVersion"),
    }


class Kube:
    def __init__(self, context=lib.CONTEXT, runner=subprocess.run, timeout=CALL_TIMEOUT):
        self.context, self.runner, self.timeout = context, runner, timeout

    def argv(self, *args, ns=NS):
        return ["kubectl", "--context", self.context, "-n", ns, *args]

    def exec_argv(self, pod, container, cmd, ns=NS, stdin=True):
        """Binary exec: no TTY, stdin only when asked, stderr stays a separate stream."""
        base = self.argv("exec", *(["-i"] if stdin else []), pod, "-c", container, "--", ns=ns)
        return base + list(cmd)

    def json(self, *args, ns=NS):
        out = self.runner(self.argv(*args, "-o", "json", ns=ns), capture_output=True, check=True, timeout=self.timeout)
        return json.loads(out.stdout)

    def text(self, *args, ns=NS, **kw):
        out = self.runner(self.argv(*args, ns=ns), capture_output=True, check=True, timeout=self.timeout, **kw)
        return out.stdout.decode().strip()

    def cluster_identity(self):
        """The cluster this context talks to, from the kube-system namespace UID (stable and non-secret)."""
        return self.text("get", "namespace", "kube-system", "-o", "jsonpath={.metadata.uid}", ns="kube-system")

    def watch_argv(self, path):
        """A raw, bookmarked watch from a list resourceVersion: one JSON event per line."""
        return ["kubectl", "--context", self.context, "get", "--raw", path]

    def collect(self, installer_job):
        primary = self.json("get", "cluster.postgresql.cnpg.io", lib.CLUSTER_NAME)
        pname = primary["status"]["currentPrimary"]
        puid = self.json("get", "pod", pname)["metadata"]["uid"]

        def psql(q):
            return self.text("exec", pname, "-c", "postgres", "--", "psql", "-h", "/controller/run", "-U", "postgres", "-d", "postgres", "-Atqc", q)

        raw = {
            "context": self.context, "cluster_id": self.cluster_identity(),
            "deployments": self.json("get", "deployments"),
            "pods": self.json("get", "pods"),
            "flux": self.json("get", "kustomizations.kustomize.toolkit.fluxcd.io", ns="flux-system"),
            "pvcs": self.json("get", "pvc"),
            "attachments": self.json("get", "volumeattachments.storage.k8s.io", ns=NS),
            "cluster": primary, "primary_uid": puid,
            "in_recovery": psql("select pg_is_in_recovery()") == "t",
            "sessions": int(psql("select count(*) from pg_stat_activity where datname='identity' "
                                 "and pid<>pg_backend_pid()")),
            "installer_job": self.json("get", "job", installer_job),
        }
        return build_snapshot(raw)
