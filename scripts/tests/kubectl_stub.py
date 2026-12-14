#!/usr/bin/env python3
"""A stateful fake `kubectl` for the cli end-to-end tests: answers from the JSON state file named by SP_STUB_STATE,
records every invocation in `calls`, and applies the few writes the cli performs. It is STRICT about the authorization
check (resource, subresource and verb must be exactly right) and about exclusive creation. Nothing talks to a network."""
import json
import os
import sys

path = os.environ["SP_STUB_STATE"]
state = json.load(open(path))
raw_args = sys.argv[1:]
state.setdefault("calls", []).append(raw_args)
args = raw_args


def done(out="", rc=0, err=""):
    json.dump(state, open(path, "w"))
    sys.stderr.write(err)
    sys.stdout.write(out)
    sys.exit(rc)


if args[:2] != ["--context", state["context"]]:
    done(rc=1, err="wrong context\n")
args = args[2:]
ns = None
if args[:1] == ["-n"]:
    ns, args = args[1], args[2:]
joined = " ".join(args)

if args[:3] == ["config", "view", "--minify"] and "--raw" in args:
    # the drill-token view: jsonpath of the (flattened) cluster; a file-backed CA is only inlined by --flatten
    field = joined.rsplit(".", 1)[-1].rstrip("}")
    view = state.get("raw_view", {})
    if field == "certificate-authority-data" and "--flatten" not in args:
        done("")
    done(view.get(field, ""))
if args[:3] == ["config", "view", "--minify"]:
    done(json.dumps(state.get("kubeconfig", {"clusters": [{"cluster": {"server": "https://10.0.0.1:6443"}}]})))
if args[:3] == ["get", "namespace", "kube-system"]:
    done(state["cluster_id"])
if args[:2] == ["get", "namespace"]:
    uid = state.get("namespaces", {}).get(args[2])
    if uid == "ERROR":
        done(rc=1, err="Unable to connect to the server\n")
    if uid is None:
        done(rc=1, err='Error from server (NotFound): namespaces "%s" not found\n' % args[2])
    done(uid)
if args[:1] == ["delete"]:
    state["deleted"] = state.get("deleted", []) + [joined]
    done()
if args[:2] == ["auth", "can-i"]:
    if args[2:6] != ["create", "pods", "--subresource=exec", "-n"] or len(args) != 7:
        done("no", 3, "stub: wrong resource, subresource or verb: %s\n" % joined)
    done(state.get("can_i", {}).get(args[6], ""))
if args[:2] == ["create", "token"]:
    done("stub-token")
if args[:2] == ["create", "-f"] or args[:1] == ["create"] and "-f" in args:
    body = sys.stdin.read()
    import yaml
    obj = yaml.safe_load(body) if not body.lstrip().startswith("{") else json.loads(body)
    name = obj["metadata"]["name"]
    key = "%s/%s/%s" % (obj["kind"], ns or "", name)
    if key in state.setdefault("existing", {}):
        done(rc=1, err='Error from server (AlreadyExists): %s "%s" already exists\n' % (obj["kind"], name))
    uid = "uid-" + key.replace("/", "-")
    state["existing"][key] = uid
    state["created"] = state.get("created", []) + [key]
    if obj["kind"] == "Namespace":
        state.setdefault("namespaces", {})[name] = uid
    obj["metadata"]["uid"] = uid
    done(json.dumps(obj))
if args[:1] == ["apply"]:
    sys.stdin.read()
    state["applied"] = state.get("applied", []) + [ns or ""]
    done()
if args[:1] in (["wait"], ["annotate"]):
    done()
if args[:1] == ["exec"]:
    for needle, seq in state.get("exec_seq", {}).items():
        if needle in joined:  # successive answers for one command: the last one repeats
            out = seq.pop(0) if len(seq) > 1 else seq[0]
            done(out, 0)
    for needle, rc in state.get("exec_rc", {}).items():
        if needle in joined:
            done(state.get("exec_out", {}).get(needle, ""), rc)
    if "psql" in args:
        done("f" if "pg_is_in_recovery" in joined else "0")
    done(next((v for k, v in state.get("exec_out", {}).items() if k in joined), ""))
if args[:2] == ["get", "svc"]:
    done("10.96.0.10")
if args[:1] == ["get"]:
    kind = args[1]
    res = state["resources"]
    if kind == "pod" and "jsonpath" in joined:
        done(state.get("drill_pod_uid", "") if ns == "sp-restore-drill" else "")
    if kind == "networkpolicy":
        item = next((i for i in res.get("networkpolicies", {"items": []})["items"] if i["metadata"]["name"] == args[2]), None)
        if item is None:
            done(rc=1, err='Error from server (NotFound): networkpolicies "%s" not found\n' % args[2])
        done(json.dumps(item))
    if kind in ("pod", "job", "deployment", "cronjob") or kind.startswith("cluster."):
        coll = {"pod": "pods", "job": "jobs", "deployment": "deployments", "cronjob": "cronjobs"}.get(kind, "cluster")
        if coll == "cluster":
            done(json.dumps(res["cnpg"]))
        item = next((i for i in res[coll]["items"] if i["metadata"]["name"] == args[2]), None)
        if item is None:
            done(rc=1, err='Error from server (NotFound): not found\n')
        done(json.dumps(item))
    if kind.startswith("kustomizations"):
        done(json.dumps(res["flux"]))
    if kind in res:
        done(json.dumps(res[kind]))
    if kind.startswith("volumeattachments"):
        done(json.dumps(res["volumeattachments"]))
done(rc=2, err="stub: unhandled %s\n" % joined)
