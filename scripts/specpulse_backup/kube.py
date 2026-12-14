"""kubectl access for the hosted SpecPulse backup. Every call pins the context, so the workstation's default context
(a different cluster) can never be used, and every call is bounded by BOTH its own limit and the remaining outage budget.
`build_snapshot` is pure and is what the tests feed; `Kube` is the thin runner."""
import json
import subprocess

from . import lib

NS = lib.NAMESPACE
CALL_TIMEOUT = 60


def _refs(md):
    return [(o.get("kind"), o.get("name"), o.get("uid")) for o in md.get("ownerReferences", [])]


def build_snapshot(raw):
    """raw: parsed kubectl JSON for deployments, pods, flux, pvcs, pvs, attachments, cluster, installer job, plus scalar
    facts. Returns the dict lib.check_quiesced consumes."""
    pods = []
    for p in raw["pods"]["items"]:
        refs = _refs(p["metadata"])
        jobs = [r for r in refs if r[0] == "Job"]
        pods.append({
            "uid": p["metadata"]["uid"], "name": p["metadata"]["name"], "phase": p["status"].get("phase", ""),
            "terminating": bool(p["metadata"].get("deletionTimestamp")), "labels": p["metadata"].get("labels", {}),
            "claims": [v["persistentVolumeClaim"]["claimName"] for v in p["spec"].get("volumes", [])
                       if "persistentVolumeClaim" in v],
            "job": jobs[0][1] if jobs else None, "node": p["spec"].get("nodeName"),
            "owner_refs": refs,
        })
    pv_by_name = {v["metadata"]["name"]: v for v in raw["pvs"]["items"]}
    claims = {}
    for c in raw["pvcs"]["items"]:
        name = c["metadata"]["name"]
        if name not in lib.CLAIMS:
            continue
        pv = pv_by_name.get(c["spec"].get("volumeName"), {})
        claims[name] = {"pvc_uid": c["metadata"].get("uid"), "pv": c["spec"].get("volumeName"),
                        "phase": c.get("status", {}).get("phase"), "pv_uid": pv.get("metadata", {}).get("uid"),
                        "claim_ref_uid": pv.get("spec", {}).get("claimRef", {}).get("uid")}
    pvs = {c["pv"] for c in claims.values() if c["pv"]}
    cluster = raw["cluster"]
    job = raw.get("installer_job") or {}
    conds = {c.get("type"): c.get("status") for c in job.get("status", {}).get("conditions", [])}
    return {
        "context": raw["context"], "cluster_id": raw["cluster_id"],
        "deployments": {d["metadata"]["name"]: d["spec"].get("replicas") for d in raw["deployments"]["items"]},
        "pods": pods,
        "flux": {k["metadata"]["name"]: k.get("status", {}).get("lastAppliedRevision")
                 for k in raw["flux"]["items"]},
        "claims": claims,
        "attachments": [{"pv": a["spec"]["source"].get("persistentVolumeName"), "node": a["spec"]["nodeName"],
                         "attached": bool(a.get("status", {}).get("attached")),
                         "terminating": bool(a["metadata"].get("deletionTimestamp"))}
                        for a in raw["attachments"]["items"]
                        if a["spec"]["source"].get("persistentVolumeName") in pvs],
        "cluster": {"uid": cluster["metadata"].get("uid"), "current": cluster["status"].get("currentPrimary"),
                    "target": cluster["status"].get("targetPrimary")},
        "primary": {"current": cluster["status"].get("currentPrimary"), "target": cluster["status"].get("targetPrimary"),
                    "uid": raw["primary_uid"], "in_recovery": raw["in_recovery"]},
        "sessions": raw["sessions"],
        "job": {"uid": job.get("metadata", {}).get("uid"), "complete": conds.get("Complete") == "True"},
        "pod_list_rv": raw["pods"].get("metadata", {}).get("resourceVersion"),
        "cluster_rv": cluster["metadata"].get("resourceVersion"),
    }


class Kube:
    def __init__(self, context=lib.CONTEXT, runner=subprocess.run, timeout=CALL_TIMEOUT, remaining=None):
        """remaining: callable returning the seconds left in the outage budget (or None for no budget)."""
        self.context, self.runner, self.timeout, self.remaining = context, runner, timeout, remaining

    def limit(self, want=None):
        t = want or self.timeout
        if self.remaining is not None:
            left = self.remaining()
            if left is not None:
                if left <= 0:
                    raise lib.Refusal("outage-budget-exhausted")
                t = min(t, left)
        return max(1, int(t))

    def argv(self, *args, ns=NS):
        return ["kubectl", "--context", self.context, "-n", ns, *args]

    def exec_argv(self, pod, container, cmd, ns=NS, stdin=True):
        """Binary exec: no TTY, stdin only when asked, stderr stays a separate stream."""
        base = self.argv("exec", *(["-i"] if stdin else []), pod, "-c", container, "--", ns=ns)
        return base + list(cmd)

    def json(self, *args, ns=NS):
        out = self.runner(self.argv(*args, "-o", "json", ns=ns), capture_output=True, check=True, timeout=self.limit())
        return json.loads(out.stdout)

    def text(self, *args, ns=NS, **kw):
        out = self.runner(self.argv(*args, ns=ns), capture_output=True, check=True, timeout=self.limit(), **kw)
        return out.stdout.decode().strip()

    def cluster_identity(self):
        """The cluster this context talks to, from the kube-system namespace UID (stable and non-secret)."""
        return self.text("get", "namespace", "kube-system", "-o", "jsonpath={.metadata.uid}", ns="kube-system")

    def kubeconfig(self):
        out = self.runner(["kubectl", "--context", self.context, "config", "view", "--minify", "-o", "json"],
                          capture_output=True, check=True, timeout=self.limit(30))
        return json.loads(out.stdout)

    def watch_argv(self, path):
        """A raw, bookmarked watch: one JSON event per line."""
        return ["kubectl", "--context", self.context, "get", "--raw", path]

    def collect(self, installer_job):
        cluster = self.json("get", "cluster.postgresql.cnpg.io", lib.CLUSTER_NAME)
        pname = cluster["status"].get("currentPrimary")
        puid = self.json("get", "pod", pname)["metadata"]["uid"] if pname else None

        def psql(q):
            return self.text("exec", pname, "-c", "postgres", "--", "psql", "-h", "/controller/run", "-U", "postgres",
                             "-d", "postgres", "-Atqc", q)

        raw = {
            "context": self.context, "cluster_id": self.cluster_identity(),
            "deployments": self.json("get", "deployments"),
            "pods": self.json("get", "pods"),
            "flux": self.json("get", "kustomizations.kustomize.toolkit.fluxcd.io", ns="flux-system"),
            "pvcs": self.json("get", "pvc"),
            "pvs": self.json("get", "pv", ns=NS),
            "attachments": self.json("get", "volumeattachments.storage.k8s.io", ns=NS),
            "cluster": cluster, "primary_uid": puid,
            "in_recovery": (psql("select pg_is_in_recovery()") == "t") if pname else None,
            "sessions": int(psql("select count(*) from pg_stat_activity where datname='identity' "
                                 "and pid<>pg_backend_pid()")) if pname else 0,
            "installer_job": self.json("get", "job", installer_job),
        }
        return build_snapshot(raw)
