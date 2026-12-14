"""kubectl access for the hosted SpecPulse backup. Every call pins the context, so the workstation's default context
(a different cluster) can never be used. `build_snapshot` is pure and is what the tests feed; `Kube` is the thin runner."""
import json
import subprocess

from . import lib

NS = lib.NAMESPACE


def build_snapshot(raw):
    """raw: parsed kubectl JSON for deployments, pods, flux, pvcs, attachments, cluster, installer job, primary pod, plus
    scalar facts. Returns the dict lib.check_quiesced consumes."""
    pods = []
    for p in raw["pods"]["items"]:
        owners = [o for o in p["metadata"].get("ownerReferences", []) if o.get("kind") == "Job"]
        pods.append({
            "uid": p["metadata"]["uid"], "name": p["metadata"]["name"], "phase": p["status"].get("phase", ""),
            "terminating": bool(p["metadata"].get("deletionTimestamp")), "labels": p["metadata"].get("labels", {}),
            "claims": [v["persistentVolumeClaim"]["claimName"] for v in p["spec"].get("volumes", [])
                       if "persistentVolumeClaim" in v],
            "job": owners[0]["name"] if owners else None, "node": p["spec"].get("nodeName"),
        })
    claims_pv = {c["metadata"]["name"]: c["spec"].get("volumeName") for c in raw["pvcs"]["items"]
                 if c["metadata"]["name"] in ("control", "customers")}
    pvs = set(claims_pv.values())
    cluster = raw["cluster"]["status"]
    job = raw.get("installer_job") or {}
    return {
        "context": raw["context"],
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
    }


class Kube:
    def __init__(self, context=lib.CONTEXT, runner=subprocess.run):
        self.context, self.runner = context, runner

    def argv(self, *args, ns=NS):
        return ["kubectl", "--context", self.context, "-n", ns, *args]

    def exec_argv(self, pod, container, cmd, ns=NS, stdin=True):
        """Binary exec: no TTY, stdin only when asked, stderr stays a separate stream."""
        base = self.argv("exec", *(["-i"] if stdin else []), pod, "-c", container, "--", ns=ns)
        return base + list(cmd)

    def json(self, *args, ns=NS):
        out = self.runner(self.argv(*args, "-o", "json", ns=ns), capture_output=True, check=True)
        return json.loads(out.stdout)

    def text(self, *args, ns=NS, **kw):
        out = self.runner(self.argv(*args, ns=ns), capture_output=True, check=True, **kw)
        return out.stdout.decode().strip()

    def cluster_identity(self):
        """The cluster this context talks to, from the kube-system namespace UID (stable and non-secret)."""
        return self.text("get", "namespace", "kube-system", "-o", "jsonpath={.metadata.uid}", ns="kube-system")

    def collect(self, installer_job):
        primary = self.json("get", "cluster.postgresql.cnpg.io", "sp-identity-pg")
        pname = primary["status"]["currentPrimary"]
        puid = self.json("get", "pod", pname)["metadata"]["uid"]
        psql = lambda q: self.text("exec", pname, "-c", "postgres", "--", "psql", "-U", "postgres", "-d", "postgres",  # noqa: E731
                                   "-Atqc", q)
        raw = {
            "context": self.context,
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
