#!/usr/bin/env python3
"""A stateful fake `kubectl` for the cli end-to-end tests: answers from the JSON state file named by SP_STUB_STATE, records
every invocation in its `calls` list, and applies the few writes the cli performs. Nothing here talks to a network."""
import json
import os
import sys

path = os.environ["SP_STUB_STATE"]
state = json.load(open(path))
args = sys.argv[1:]
state.setdefault("calls", []).append(args)
if args[:2] == ["--context", state["context"]]:
    args = args[2:]
else:
    sys.stderr.write("wrong context\n")
    json.dump(state, open(path, "w"))
    sys.exit(1)
ns = None
if args[:1] == ["-n"]:
    ns, args = args[1], args[2:]
out, rc = "", 0
joined = " ".join(args)
if args[:3] == ["get", "namespace", "kube-system"]:
    out = state["cluster_id"]
elif args[:3] == ["get", "namespace", "sp-restore-drill"]:
    if state.get("drill_ns") is None:
        sys.stderr.write('Error from server (NotFound): namespaces "sp-restore-drill" not found\n')
        rc = 1
    elif state["drill_ns"] == "ERROR":
        sys.stderr.write("Unable to connect to the server\n")
        rc = 1
    else:
        out = state["drill_ns"]
elif args[:1] == ["delete"]:
    state["deleted"] = state.get("deleted", []) + [joined]
elif args[:1] == ["get"] and args[1] in ("deployments", "pods", "pvc", "volumeattachments.storage.k8s.io"):
    out = json.dumps(state[args[1]])
elif args[:1] == ["get"] and args[1].startswith("kustomizations"):
    out = json.dumps(state["flux"])
elif args[:2] == ["get", "pv"]:
    out = json.dumps({"items": state.get("pvs", [])})
elif args[:2] == ["get", "deployment"]:
    out = json.dumps(next(d for d in state["deployments"]["items"] if d["metadata"]["name"] == args[2]))
elif args[:3] == ["get", "cluster.postgresql.cnpg.io", "sp-identity-pg"]:
    out = json.dumps(state["cnpg"])
elif args[:2] == ["get", "pod"]:
    out = json.dumps(next(p for p in state["pods"]["items"] if p["metadata"]["name"] == args[2]))
elif args[:2] == ["get", "job"]:
    out = json.dumps(state["job"])
elif args[:1] == ["exec"] and "psql" in args:
    out = "f" if "pg_is_in_recovery" in joined else "0"
elif args[:2] == ["auth", "can-i"]:
    out = state["can_i"].get(args[-1], "")
else:
    sys.stderr.write("stub: unhandled %s\n" % joined)
    rc = 2
json.dump(state, open(path, "w"))
sys.stdout.write(out)
sys.exit(rc)
