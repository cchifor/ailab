#!/usr/bin/env python3
"""relay_agent_approval.py: the approval of a plan of the Relay agent VM applier, as three lines of Git.

VM-per-agent provider (relay issue 1051), API tier. docs/runbooks/relay-agent-applier.md, "Approving a plan".
It READS AND WRITES FILES OF THIS CHECKOUT ONLY. It reaches no cluster, no Proxmox and no forge, and needs no
credential. `approve` and `clear` are run by scripts/relay_agent_plan_review.py, which opens the pull request that
shows the plan; judging the plan, and merging, stay a person's acts.

    python scripts/relay_agent_approval.py check                      what CI and the offline check run
    python scripts/relay_agent_approval.py show                       pin, plan id and state of every workspace
    python scripts/relay_agent_approval.py approve <workspace>        write the approval of the plan at the pin
    python scripts/relay_agent_approval.py clear <workspace>          empty it again, after the apply
        --teardown    the destroy stage of kubernetes/apps/relay-agent-iac/teardown/{vm,sdn}, not the workspace

WHY AN APPROVAL IS THREE LINES. The three Terraform objects plan from ONE pinned commit of main (`plan_commit`
of kubernetes/apps/relay-agent-iac/site/site-values.yaml; source/source.yaml says why). tofu-controller names a plan
`plan-main-<first 10 hex of that commit>`: the id is known from Git, and it is THE SAME for every plan made
at that pin, whatever the plan contains. So `approvePlan` alone does not say WHICH plan was read. The second
line does: the annotation relay-agent-iac/approved-spec-sha256 holds the SHA-256 of the pin and of the
object's rendered spec without `approvePlan`: everything the plan was computed from that Git decides.
The third is a number, relay-agent-iac/approval-serial, that goes up with every approval and every clearing and never down:
an approval is used once. The API server refuses a lower number, and another approval under the same one
(approval-admission.yaml). It stands in the workspace's own file; the teardown overlay is built on that.

THE UNITS. The workspaces are in two Flux units, one per namespace (ADR 0052: no reference crosses a namespace):
`sdn` (relay-agent-sdn) and `vm` (relay-agent-template, relay-agent-pool), each with its own copy of the pinned
GitRepository from ONE file and its own teardown overlay.

THE RULES `check` HOLDS, for the units and for their teardown overlays:
  1. `plan_commit` is empty or 40 lower-case hex;
  2. `approvePlan` and the annotation are both empty or both set;
  3. a set `approvePlan` is exactly `plan-main-<first 10 hex of the pin>` (so the pin is set), and the
     annotation is exactly the hash of what is committed.
  4. the serial is a number;
  5. a set `approvePlan` needs `state_may_generate` "false" among the site values: the first apply makes a state that
     counts, and from then on nothing may generate another passphrase for it (ADR 0052).
Rule 3 is what makes an approval commit change nothing else: a site value, `apply_nodes`, a patch of the
overlay or the pin that changes under a standing approval no longer matches the annotation, and the tree is
refused until the approval is cleared: the controller plans what is new, and that plan has to be read. The API server holds
the same: it admits an approval only on a spec and a pin that the cluster already had (approval-admission.yaml).
`approve` needs a tree that breaks none of them. `clear` is the way out of one that does, so it does not: it is refused only for
a problem that it brings itself, or that is still there of the approval it cleared (`set_approval`).

WHAT IT CANNOT SEE: the cluster. That the plan waits, that it was made from this very spec, that the notice of
an SDN plan is over, and that nothing waits before an approval that still fits is cleared, are checked by
relay_agent_plan_review.py against the cluster's report. An approval must be cleared before the next interval plan of the object: until then the id
it names would also approve a drift plan of the same pin.
"""
import argparse
import copy
import hashlib
import json
import pathlib
import re
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
IAC = ROOT / "kubernetes/apps/relay-agent-iac"
UNITS = ("sdn", "vm")  # directories of IAC, in the order they are applied; their overlays are teardown/<unit>
SITE = "relay-agent-iac-site"
SOURCE = "relay-agent-iac"
ANNOTATION = "relay-agent-iac/approved-spec-sha256"
# The same number for the spec that is COMMITTED, approved or not: written by scripts/relay_agent_site.py and
# carried to the cluster by the object. Nothing here reads it; it approves nothing.
SPEC_ANNOTATION = "relay-agent-iac/spec-sha256"
SERIAL = "relay-agent-iac/approval-serial"
# name -> the file that holds the object; the first part is its unit
WORKSPACES = {
    "relay-agent-sdn": "sdn/terraform-sdn.yaml",
    "relay-agent-template": "vm/terraform-template.yaml",
    "relay-agent-pool": "vm/terraform-pool.yaml",
}
COMMIT = re.compile(r"[0-9a-f]{40}")
PLAN_ID = re.compile(r"plan-main-[0-9a-f]{10}")  # api/planid of tofu-controller v0.17.0
APPROVE_LINE = re.compile(r'(?m)^  approvePlan: "([^"\n]*)"$')
ANNOTATION_LINE = re.compile(r'(?m)^    relay-agent-iac/approved-spec-sha256: "([^"\n]*)"$')
SERIAL_LINE = re.compile(r'(?m)^    relay-agent-iac/approval-serial: "([0-9]{1,9})"$')
PATCH_APPROVE = '      - {{ op: replace, path: /spec/approvePlan, value: "{}" }}'
PATCH_ANNOTATION = ('      - {{ op: replace, path: /metadata/annotations/relay-agent-iac~1approved-spec-sha256, '
                    'value: "{}" }}')


class Problem(Exception):
    """The tree cannot be read as this tool expects it."""


# libyaml where PyYAML was built with it: the same documents, ten times as fast, and these trees are read very often.
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _docs(path):
    return [doc for doc in yaml.load_all(path.read_text(encoding="utf-8"), Loader=LOADER) if doc]


def _walk(obj, field_path):
    """(container, key) of a kustomize fieldPath such as spec.vars.[name=x].value."""
    parts = re.findall(r"\[[^\]]+\]|[^.]+", field_path)
    node = obj
    for index, part in enumerate(parts):
        if part.startswith("["):
            key, _, want = part[1:-1].partition("=")
            matches = [item for item in node if isinstance(item, dict) and str(item.get(key)) == want]
            if len(matches) != 1:
                raise Problem(f"{field_path}: {len(matches)} items match {part}")
            node = matches[0]
            continue
        key = int(part) if isinstance(node, list) else part
        if index == len(parts) - 1:
            if isinstance(node, dict) and key not in node:
                raise Problem(f"{field_path}: no field {part}")
            return node, key
        node = node[key]
    raise Problem(field_path)


def _pointer(doc, pointer):
    """(container, key) of an RFC 6901 pointer."""
    parts = [part.replace("~1", "/").replace("~0", "~") for part in pointer.lstrip("/").split("/")]
    node = doc
    for part in parts[:-1]:
        node = node[int(part)] if isinstance(node, list) else node[part]
    return node, parts[-1]


def unit_of(name):
    return WORKSPACES[name].split("/")[0]


def overlay_path(root, name):
    return root / "teardown" / unit_of(name) / "kustomization.yaml"


KUSTOMIZATION_KEYS = {"apiVersion", "kind", "namespace", "resources", "components", "replacements", "patches"}


def build(kust_dir, site=None):
    """The objects one directory builds to, as kustomize does it for the features this tree uses: files and directories
    as resources, components, `namespace`, replacements, and patches with `add` and `replace`. Anything else is
    refused. `site` replaces the site values (tests). A local-config object is still in the result, as in kustomize:
    it feeds the replacements of the directories above, and `built` drops it."""
    (kust,) = _docs(kust_dir / "kustomization.yaml")
    unknown = sorted(set(kust) - KUSTOMIZATION_KEYS)
    if unknown:
        raise Problem(f"{kust_dir}: this tool does not render {unknown}")
    docs = []
    for name in kust.get("resources") or []:
        path = kust_dir / name
        docs += build(path, site) if path.is_dir() else _docs(path)
    if kust["kind"] == "Component":
        return docs
    for name in kust.get("components") or []:
        docs += build(kust_dir / name, site)
    if kust.get("namespace"):
        for doc in docs:
            doc["metadata"]["namespace"] = kust["namespace"]
    for rule in kust.get("replacements") or []:
        src = rule["source"]
        (source,) = [d for d in docs if d["kind"] == src["kind"] and d["metadata"]["name"] == src["name"]]
        if site is not None and src["name"] == SITE:
            source = {"data": site}
        holder, key = _walk(source, src["fieldPath"])
        value = holder[key]
        for target in rule["targets"]:
            select = target["select"]
            hits = [d for d in docs if d["kind"] == select["kind"] and d["metadata"]["name"] == select["name"]]
            if not hits:
                raise Problem(f"replacement target {select} selects nothing")
            for doc in hits:
                for field_path in target["fieldPaths"]:
                    holder, key = _walk(doc, field_path)
                    holder[key] = value
    for patch in kust.get("patches") or []:
        target = patch["target"]
        hits = [d for d in docs if d["kind"] == target["kind"] and d["metadata"]["name"] == target["name"]
                and d["metadata"].get("namespace") == target.get("namespace", d["metadata"].get("namespace"))]
        if len(hits) != 1:
            raise Problem(f"patch target {target} selects {len(hits)} objects")
        for op in yaml.load(patch["patch"], LOADER):
            if op["op"] not in ("add", "replace"):
                raise Problem(f"patch operation {op['op']} is not one this tool renders")
            holder, key = _pointer(hits[0], op["path"])
            if op["op"] == "replace" and key not in holder:
                raise Problem(f"patch replaces {op['path']}, which is not there")
            holder[key] = op["value"]
    return docs


def built(kust_dir, site=None):
    """What `kustomize build` of the directory prints."""
    return [d for d in build(kust_dir, site)
            if (d["metadata"].get("annotations") or {}).get("config.kubernetes.io/local-config") != "true"]


def unit_dir(root, unit, teardown=False):
    return root / "teardown" / unit if teardown else root / unit


def render(root=IAC, teardown=False, site=None):
    """The objects of the two workspace units (or of their overlays), as kustomize builds them.
    scripts/tests/test_relay_agent_iac_manifests.py compares this with the real kustomize where it is installed."""
    return [doc for unit in UNITS for doc in built(unit_dir(root, unit, teardown), site)]


def spec_sha256(pin, spec):
    """What an approval covers: the pin and the rendered spec without `approvePlan`."""
    body = {key: value for key, value in spec.items() if key != "approvePlan"}
    canonical = json.dumps({"plan_commit": pin, "spec": body}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def state(root=IAC, teardown=False, site=None):
    """{workspace: {pin, plan_id, approve, annotation, serial, sha256, source, destroy}} of one render."""
    found, pins = {}, set()
    for unit in UNITS:
        docs = built(unit_dir(root, unit, teardown), site)
        sources = [d for d in docs if d["kind"] == "GitRepository"]
        if [d["metadata"]["name"] for d in sources] != [SOURCE]:
            raise Problem(f"unit {unit}: expected one GitRepository, {SOURCE}, found {len(sources)}")
        pin = sources[0]["spec"]["ref"].get("commit")
        pin = "" if pin is None else str(pin)
        pins.add(pin)
        found.update(_workspaces(docs, pin, sources[0]["metadata"].get("namespace")))
    if len(pins) != 1:
        raise Problem(f"the units plan from different commits: {sorted(pins)}")
    return found


def _workspaces(docs, pin, namespace):
    found = {}
    for doc in docs:
        if doc["kind"] != "Terraform":
            continue
        name = doc["metadata"]["name"]
        if doc["metadata"].get("namespace") != namespace:
            raise Problem(f"{name} is not in the namespace of its source, {namespace}")
        annotation = (doc["metadata"].get("annotations") or {}).get(ANNOTATION)
        found[name] = {
            "pin": pin,
            "plan_id": f"plan-main-{pin[:10]}" if COMMIT.fullmatch(pin) else None,
            "approve": doc["spec"].get("approvePlan"),
            "annotation": annotation,
            "serial": (doc["metadata"].get("annotations") or {}).get(SERIAL),
            "sha256": spec_sha256(pin, doc["spec"]),
            "source": doc["spec"].get("sourceRef"),
            "destroy": doc["spec"].get("destroy") is True,
        }
    return found


def generation_closed(root=IAC, site=None):
    """Whether the provision Job can no longer generate a state passphrase."""
    if site is None:
        (doc,) = _docs(root / "site" / "site-values.yaml")
        site = doc["data"]
    return site.get("state_may_generate") == "false"


GENERATION_OPEN = ("the state passphrases may still be generated (state_encryption.may_generate of site.yaml): the owner "
                   "sets it to false once they are recoverable, before the first apply")


def outdated(root=IAC):
    """[(workspace, whether in its teardown overlay)] of each approval that is not the one for what the tree has now. `problems`
    refuses the tree while one stands, and only a clearing ends that, whatever plan waits."""
    closed, found = generation_closed(root), []
    for teardown in (False, True):
        rows = state(root, teardown)
        for name in WORKSPACES:
            row, have = rows[name], (rows[name]["approve"] or "", rows[name]["annotation"] or "")
            if teardown and not row["destroy"]:
                continue  # it has no stage there yet: that is the unit's own approval once more
            if have != ("", "") and (not closed or have != (row["plan_id"], row["sha256"])):
                found.append((name, teardown))
    return found


WHERE = ("units", "teardown overlay")  # what `problems` calls the two trees; the index is `teardown`


def problems(root=IAC, site=None):
    """Every way the tree breaks the rules of the module text. Empty = none."""
    out = []
    try:
        closed = generation_closed(root, site)
    except (KeyError, TypeError, ValueError, OSError, yaml.YAMLError) as error:
        return [f"the site values cannot be read: {error}"]
    for teardown in (False, True):
        where = WHERE[teardown]
        try:
            found = state(root, teardown, site)
        except (Problem, KeyError, TypeError, ValueError, OSError, yaml.YAMLError) as error:
            out.append(f"{where}: cannot be rendered: {error}")
            continue
        if sorted(found) != sorted(WORKSPACES):
            out.append(f"{where}: the Terraform objects are {sorted(found)}, not {sorted(WORKSPACES)}")
        for name, row in sorted(found.items()):
            label = f"{where}: {name}"
            pin, approve, annotation = row["pin"], row["approve"], row["annotation"]
            if row["source"] != {"kind": "GitRepository", "name": SOURCE}:
                out.append(f"{label}: sourceRef is not the pinned GitRepository {SOURCE} of its own namespace")
            if pin != "" and not COMMIT.fullmatch(pin):
                out.append(f"{label}: plan_commit {pin!r} is neither empty nor 40 lower-case hex")
            if not isinstance(approve, str) or not isinstance(annotation, str):
                out.append(f"{label}: approvePlan and the annotation {ANNOTATION} must both be present, as strings")
                continue
            if not re.fullmatch(r"[0-9]{1,9}", str(row["serial"])):
                out.append(f"{label}: the annotation {SERIAL} is {row['serial']!r}, not a number")
            if (approve == "") != (annotation == ""):
                out.append(f"{label}: approvePlan and the annotation {ANNOTATION} must be both empty or both set")
                continue
            if approve == "":
                continue
            if not closed:
                out.append(f"{label}: approvePlan is set while {GENERATION_OPEN}")
            if row["plan_id"] is None:
                out.append(f"{label}: approvePlan is set while plan_commit is not: no plan was made at a pin")
            elif approve != row["plan_id"]:
                out.append(f"{label}: approvePlan {approve!r} is not {row['plan_id']!r}, the id of a plan at the pin "
                           f"{pin[:10]}. The pin moved under the approval, or the id was typed: clear it and read "
                           "the new plan")
            if annotation != row["sha256"]:
                out.append(f"{label}: the spec or the pin changed under a standing approval (annotation "
                           f"{annotation[:12]}, committed {row['sha256'][:12]}). An approval commit changes "
                           "approvePlan, its annotation and its serial and nothing else: clear the approval, let the "
                           "controller plan, read the plan, approve again")
    return out


def _rewrite(path, pattern, value, what):
    text = path.read_text(encoding="utf-8")
    hits = pattern.findall(text)
    if len(hits) != 1:
        raise Problem(f"{path}: expected exactly one {what} line, found {len(hits)}")
    line = pattern.search(text).group(0)
    path.write_bytes(text.replace(line, line[: line.index('"')] + f'"{value}"').encode("utf-8"))


def _rewrite_overlay(root, name, approve, annotation):
    """The two value lines of the live (uncommented) patch of `name` in the overlay."""
    path = overlay_path(root, name)
    lines = path.read_text(encoding="utf-8").split("\n")
    start = [i for i, line in enumerate(lines) if line == f"      name: {name}"]
    if len(start) != 1:
        raise Problem(f"{path}: the overlay has no live destroy stage for {name} (uncomment its stage first)")
    end = next((i for i in range(start[0] + 1, len(lines)) if lines[i].startswith("  - target:")), len(lines))
    done = set()
    for index in range(start[0], end):
        for kind, template, value in (("approve", PATCH_APPROVE, approve), ("annotation", PATCH_ANNOTATION, annotation)):
            if lines[index].startswith(template.format("").split('value: "')[0] + 'value: "'):
                lines[index] = template.format(value)
                done.add(kind)
    if done != {"approve", "annotation"}:
        raise Problem(f"{path}: the stage of {name} does not hold both value lines")
    path.write_bytes("\n".join(lines).encode("utf-8"))


def set_approval(name, approved, root=IAC, teardown=False):
    """Write (or empty) the approval of one workspace, then prove the tree by `problems`. An approval stands in a tree without a
    problem. A clearing leaves aside what was wrong before and is about something else: of two approvals under a pin that moved,
    one has to go first. A refusal, and a file that cannot be written, leave every file as it was: an approval without its new serial
    would pass `check`. So the serial is written first."""
    before = [] if approved else problems(root)
    if name not in WORKSPACES:
        raise Problem(f"{name} is not a workspace: {', '.join(sorted(WORKSPACES))}")
    row = state(root, teardown)[name]
    if approved and row["plan_id"] is None:
        raise Problem("plan_commit is not set in site-values.yaml: no plan was made at a pin, nothing to approve")
    if approved and not generation_closed(root):
        raise Problem(GENERATION_OPEN)
    if not re.fullmatch(r"[0-9]{1,9}", str(row["serial"])):
        raise Problem(f"{name}: the annotation {SERIAL} is {row['serial']!r}, not a number")
    approve, annotation = (row["plan_id"], row["sha256"]) if approved else ("", "")
    path = root / WORKSPACES[name]
    was = {file: file.read_bytes() for file in ((path, overlay_path(root, name)) if teardown else (path,))}
    try:
        _rewrite(path, SERIAL_LINE, str(int(row["serial"]) + 1), SERIAL)
        if teardown:
            _rewrite_overlay(root, name, approve, annotation)
        else:
            _rewrite(path, APPROVE_LINE, approve, "approvePlan")
            _rewrite(path, ANNOTATION_LINE, annotation, ANNOTATION)
        own = f"{WHERE[teardown]}: {name}: "
        left = [line for line in problems(root) if approved or line not in before or line.startswith(own)]
        if left:
            raise Problem("the tree is refused after the edit:\n  " + "\n  ".join(left))
    except Exception:
        for file, data in was.items():
            if file.read_bytes() != data:  # the file that cannot be written is not in the way of the other one
                file.write_bytes(data)
        raise
    return approve, annotation


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    sub.add_parser("show")
    for verb in ("approve", "clear"):
        one = sub.add_parser(verb)
        one.add_argument("workspace", choices=sorted(WORKSPACES))
        one.add_argument("--teardown", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            found = problems()
            for line in found:
                print(f"relay_agent_approval: {line}", file=sys.stderr)
            if not found:
                print("relay_agent_approval: OK (pin, approvePlan and annotation agree for the units and their overlays)")
            return 1 if found else 0
        if args.command == "show":
            for teardown in (False, True):
                print("teardown overlays:" if teardown else "units:")
                for name, row in sorted(state(teardown=teardown).items()):
                    print(f"  {name}: pin {row['pin'] or '(unset)'}; plan id {row['plan_id'] or '(none)'}; "
                          f"approvePlan {row['approve'] or '(empty)'}; spec {row['sha256'][:12]}")
            return 0
        approve, annotation = set_approval(args.workspace, args.command == "approve", teardown=args.teardown)
        print(f"relay_agent_approval: {args.workspace}: approvePlan {approve or '(empty)'}, "
              f"annotation {annotation[:12] or '(empty)'}. Commit these lines and its new serial, and nothing else.")
        return 0
    except (Problem, OSError) as problem:
        print(f"relay_agent_approval: {problem}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
