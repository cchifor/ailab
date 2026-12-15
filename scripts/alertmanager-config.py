#!/usr/bin/env python3
"""alertmanager-config.py HELMRELEASE OUT [RECEIVERS_OUT] - cut spec.values.alertmanager.config out of the
kube-prometheus-stack HelmRelease into a plain alertmanager.yaml for amtool (scripts/alertmanager-routes-lint.sh).
With RECEIVERS_OUT, also write one `name url username password_file` line per receiver (`-` for none).

STDLIB ONLY, like promrule-spec.py: the CI runner has no PyYAML. So this is a cut by indentation. It COPIES the
block, comments and scalars included, and fails closed on anything it cannot cut exactly:
  - one document (at most one `---`, before any content), which is `kind: HelmRelease`;
  - exactly one `spec:` at column 0, one `values:` directly under it, one `alertmanager:` directly under that,
    and one `config:` directly under that, each a bare block key (no inline value);
  - every key at column 0 and directly under spec, spec.values, spec.values.alertmanager and alertmanagerSpec is
    a plain `key:` (unquoted, the colon right after it): the checks match that spelling, so a key YAML reads the
    same way but spelled otherwise (`"configSecret": x`, `configSecret : x`, a merge key) is refused, not missed;
  - the block runs to the first non-blank, non-comment line indented at or left of `config:`. Trailing blank
    and comment lines left of the block's indentation belong to what follows and are not copied. Any other
    line left of the block's indentation is refused (it could be a continuation of a multi-line scalar, and
    dedenting it would change the scalar);
  - every copied line loses exactly the block's indentation, so block and quoted scalars keep their content
    (review, 2026-12-15: dropping `#` lines changed a multi-line quoted matcher);
  - the result must have top-level `route:` and `receivers:`.
The receiver summary is a strict reader too: only the block-style webhook fields in RECEIVER_PATHS, plain or
double-quoted values, refusing anything else (another integration, flow style, anchors, single quotes).
The self-test, scripts/tests/test-alertmanager-config.py, runs these refusals first in every gate run.

WHAT THIS DOES NOT SEE, and refuses instead: the chart renders `alertmanager.config` through toYaml, merged
over its own defaults. Values that make the chart or the operator take the config from somewhere else
(alertmanager.stringConfig or tplConfig; alertmanagerSpec.useExistingSecret, configSecret,
alertmanagerConfiguration) are refused, so the gate cannot pass on a config Alertmanager does not load. So are
the HelmRelease's spec.valuesFrom (Flux merges it over the inline values) and spec.postRenderers (they patch
the rendered objects).
This repo's values set every key of `route` and replace `receivers` and `inhibit_rules` (lists replace), so the
routing amtool sees is the routing the chart renders; the chart adds `global.resolve_timeout` and `templates`.
Checked 2026-12-15 against `helm template` of chart 86.2.3 (the same 40 cases) and the live config after
the merge. AlertmanagerConfig resources would be merged into the live tree too; the repo has none.
"""
import re
import sys

# A plain YAML key as this repo writes them (`kube-state-metrics`, `app.kubernetes.io` included).
KEY_CHARS = r"[A-Za-z_][A-Za-z0-9_.-]*"


def die(msg):
    sys.stderr.write(f"alertmanager-config: {msg}\n")
    sys.exit(1)


def indent(line):
    return len(line) - len(line.lstrip(" "))


def is_skippable(line):
    s = line.strip()
    return not s or s.startswith("#")


def child_keys(lines, start, end, parent_indent, key):
    """Indexes of `key:` lines that are direct children of the block lines[start:end] at parent_indent. Any
    value counts as a hit, so a duplicate key with an inline value (`config: {}`) is a second hit and not
    something the cut overlooks; callers refuse a hit that is not a bare block key."""
    child = None
    hits = []
    for i in range(start, end):
        line = lines[i]
        if is_skippable(line):
            continue
        ind = indent(line)
        if ind <= parent_indent:
            break
        if child is None:
            child = ind
        if ind == child and re.match(rf"^ {{{ind}}}{re.escape(key)}:(\s|$)", line):
            hits.append(i)
    return hits


def block_end(lines, start, key_indent):
    for i in range(start + 1, len(lines)):
        if not is_skippable(lines[i]) and indent(lines[i]) <= key_indent:
            return i
    return len(lines)


def bare_key(line):
    return re.match(rf"^ *{KEY_CHARS}:\s*(#.*)?$", line) is not None


def one_block(lines, start, end, parent_indent, key, where):
    hits = child_keys(lines, start, end, parent_indent, key)
    if len(hits) != 1:
        die(f"expected exactly one `{key}:` {where}, found {len(hits)}")
    i = hits[0]
    if not bare_key(lines[i]):
        die(f"`{key}:` {where} carries an inline value; expected a block")
    return i, indent(lines[i]), block_end(lines, i, indent(lines[i]))


def require_plain_children(lines, start, end, parent_indent, where):
    """Every direct child of the block must be a plain `key:` line (an unquoted name, the colon right after it).
    The key checks here match that spelling only, so a quoted key (`"configSecret": x`) or a spaced one
    (`configSecret : x`), which YAML reads as the same key, is refused rather than missed (review, 2026-12-15)."""
    child = None
    for i in range(start, end):
        line = lines[i]
        if is_skippable(line):
            continue
        ind = indent(line)
        if ind <= parent_indent:
            break
        if child is None:
            child = ind
        if ind == child and not re.match(rf"^ {{{ind}}}{KEY_CHARS}:(\s|$)", line):
            die(f"{where}: not a plain `key:` line, which this cutter cannot check: {line.strip()[:60]!r}")


ELSEWHERE = "makes the chart or operator take the config from somewhere other than alertmanager.config"


def refuse_keys(lines, start, end, parent_indent, keys, where, effect=ELSEWHERE):
    require_plain_children(lines, start, end, parent_indent, where)
    for key in keys:
        if child_keys(lines, start, end, parent_indent, key):
            die(f"`{key}` is set {where}. Refused whatever its value, an explicit default included: this cut does "
                f"not evaluate it, and any other value {effect}")


# What the receiver summary reads, by path inside one receiver: a "scalar" takes a value, a "map" or a "list" is a
# block container. Anything else under `receivers:` is refused, so a destination cannot be added in a form the
# summary would not show (review, 2026-12-15: a flow-style `webhook_configs: [{url: ...}]` on the `null` receiver
# summarised as `null - - -`). That covers another integration (email_configs, slack_configs...), a flow-style
# `[...]` or `{...}` value, an anchor, alias or merge key, a single-quoted or escaped scalar, and a key spelled
# any other way. A new receiver field means extending this table first.
RECEIVER_PATHS = {
    ("name",): "scalar",
    ("webhook_configs",): "list",
    ("webhook_configs", "url"): "scalar",
    ("webhook_configs", "send_resolved"): "scalar",
    ("webhook_configs", "max_alerts"): "scalar",
    ("webhook_configs", "http_config"): "map",
    ("webhook_configs", "http_config", "basic_auth"): "map",
    ("webhook_configs", "http_config", "basic_auth", "username"): "scalar",
    ("webhook_configs", "http_config", "basic_auth", "password_file"): "scalar",
}
SUMMARY_FIELDS = ("url", "username", "password_file")
RECEIVER_LINE = re.compile(rf"^( *)(- )?({KEY_CHARS}):(?: +(.*?))? *$")
# A double-quoted scalar with no escapes, or a plain scalar with no whitespace and no YAML indicator up front.
SCALAR = re.compile(r'^(?:"([^"\\]*)"|([^\s"\'#&*!|>%@`{}\[\],?:-]\S*))(?: +#.*)?$')


def receivers(out):
    """`name url username password_file` per receiver (`-` for none), from the cut config. A strict reader of the
    block form in RECEIVER_PATHS: it refuses what it cannot read rather than treating it as absent."""
    start = [i for i, line in enumerate(out) if re.match(r"^receivers:\s*(#.*)?$", line)]
    if len(start) != 1:
        die(f"expected exactly one top-level `receivers:` (a block list), found {len(start)}")
    rows, frames, item_col = [], [], None
    for n in range(start[0] + 1, len(out)):
        line = out[n]
        if is_skippable(line):
            continue
        if not line.startswith((" ", "-")):
            break
        where = f"receivers, line {n + 1} of the cut config"
        m = RECEIVER_LINE.match(line)
        if not m:
            die(f"{where}: not a block `key: value` or `- key: value` line: {line.strip()[:60]!r}")
        ind, dash, key, raw = len(m.group(1)), m.group(2) is not None, m.group(3), m.group(4)
        if raw is not None and raw.startswith("#"):
            raw = None
        if item_col is None:
            if not dash:
                die(f"{where}: expected the first `- name:` item")
            item_col = ind
        if dash and ind == item_col:
            rows.append({"name": [], "url": [], "username": [], "password_file": []})
            frames = [{"kind": "map", "col": ind + 2, "path": (), "keys": set()}]
        else:
            if not rows or ind <= item_col:
                die(f"{where}: not inside a receiver item")
            # Close the containers this line is not inside; an empty container's first child sets its column.
            while frames:
                f = frames[-1]
                if f["col"] is None:
                    if ind > f["parent_col"]:
                        f["col"] = ind
                        break
                    frames.pop()
                elif ind < f["col"] or (ind == f["col"] and f["kind"] == "list" and not dash):
                    frames.pop()
                else:
                    break
            if not frames or ind != frames[-1]["col"]:
                die(f"{where}: indented off its siblings")
            f = frames[-1]
            if f["kind"] == "list":
                if not dash:
                    die(f"{where}: a mapping key where a `- ` list item is expected")
                frames.append({"kind": "map", "col": ind + 2, "path": f["path"], "keys": set()})
            elif dash:
                die(f"{where}: a `- ` list item where a mapping key is expected")
        f = frames[-1]
        path = f["path"] + (key,)
        kind = RECEIVER_PATHS.get(path)
        if kind is None:
            die(f"{where}: `{'.'.join(path)}` is not a receiver field this summary reads (extend RECEIVER_PATHS)")
        if key in f["keys"]:
            die(f"{where}: `{key}` given twice")
        f["keys"].add(key)
        if kind == "scalar":
            s = SCALAR.match(raw) if raw is not None else None
            if not s:
                die(f"{where}: `{'.'.join(path)}` needs a plain or double-quoted (unescaped) value, got {raw!r}")
            if key in rows[-1]:
                rows[-1][key].append(s.group(1) if s.group(1) is not None else s.group(2))
        else:
            if raw is not None:
                die(f"{where}: `{'.'.join(path)}` carries an inline value; expected a block")
            frames.append({"kind": kind, "col": None, "parent_col": ind + 2 if dash else ind, "path": path,
                           "keys": set()})
    if not rows:
        die("`receivers:` lists no receivers")
    lines = []
    for r in rows:
        if len(r["name"]) != 1:
            die(f"a receiver without a `name:` (fields {[r[f] for f in SUMMARY_FIELDS]})")
        for field in SUMMARY_FIELDS:
            if len(r[field]) > 1:
                die(f"receiver {r['name'][0]} has {len(r[field])} `{field}` values; the summary expects at most one")
        lines.append(" ".join(r["name"] + [(r[f][0] if r[f] else "-") for f in SUMMARY_FIELDS]))
    return lines


def main():
    if len(sys.argv) not in (3, 4):
        die("usage: alertmanager-config.py HELMRELEASE OUT [RECEIVERS_OUT]")
    with open(sys.argv[1], encoding="utf-8") as f:
        lines = f.read().split("\n")
    if any("\t" in line for line in lines):
        die("tab characters: refusing an indentation cut")
    # One document: a `---` is allowed only as the first non-comment line (a `# yaml-language-server` header may
    # precede it); any other column-0 marker opens or closes a document.
    first = next((i for i, line in enumerate(lines) if not is_skippable(line)), None)
    lead = first if first is not None and re.match(r"^---\s*(#.*)?$", lines[first]) else None
    for i, line in enumerate(lines):
        if i == lead:
            continue
        if re.match(r"^(---|\.\.\.)(\s|$)", line):
            die(f"a YAML document marker on line {i + 1}: one document only, opened by at most one leading `---`")
        if line and not line.startswith((" ", "#")) and not re.match(rf"^{KEY_CHARS}:(\s|$)", line):
            die(f"line {i + 1} at column 0 is not a plain `key:` line, which this cutter cannot check: "
                f"{line.strip()[:60]!r}")
    kinds = [line for line in lines if re.match(r"^kind:", line)]
    if [k.split(":", 1)[1].strip() for k in kinds] != ["HelmRelease"]:
        die(f"expected one top-level `kind: HelmRelease`, found {kinds}")
    spec = [i for i, line in enumerate(lines) if re.match(r"^spec:", line)]
    if len(spec) != 1 or not bare_key(lines[spec[0]]):
        die(f"expected exactly one bare `spec:` at column 0, found {len(spec)}")
    s = spec[0]
    # Flux applies valuesFrom over the inline values (a `targetPath: alertmanager.alertmanagerSpec.configSecret`
    # wins over anything here), and postRenderers patch what the chart rendered: either can make the live config
    # differ from the cut one without a key below changing (review, 2026-12-15).
    refuse_keys(lines, s + 1, block_end(lines, s, 0), 0, ("valuesFrom", "postRenderers"), "under spec",
                "lets Flux override or patch the values this gate checks")
    v, v_ind, v_end = one_block(lines, s + 1, block_end(lines, s, 0), 0, "values", "under spec")
    require_plain_children(lines, v + 1, v_end, v_ind, "under spec.values")
    a, a_ind, a_end = one_block(lines, v + 1, v_end, v_ind, "alertmanager", "under spec.values")
    refuse_keys(lines, a + 1, a_end, a_ind, ("stringConfig", "tplConfig"), "under alertmanager")
    specs = child_keys(lines, a + 1, a_end, a_ind, "alertmanagerSpec")
    if len(specs) > 1:
        die("more than one `alertmanagerSpec:`")
    if specs:
        p = specs[0]
        # A block, so its keys are lines this can check: `alertmanagerSpec: {useExistingSecret: true}` is refused
        # (review, 2026-12-15).
        if not bare_key(lines[p]):
            die("`alertmanagerSpec:` carries an inline value; expected a block")
        refuse_keys(lines, p + 1, block_end(lines, p, indent(lines[p])), indent(lines[p]),
                    ("useExistingSecret", "configSecret", "alertmanagerConfiguration"), "under alertmanagerSpec")
    c, c_ind, end = one_block(lines, a + 1, a_end, a_ind, "config", "under spec.values.alertmanager")

    body = lines[c + 1:end]
    first = next((line for line in body if not is_skippable(line)), None)
    if first is None:
        die("the config block is empty")
    base = indent(first)
    if base <= c_ind:
        die("the config block is not indented under `config:`")
    # Trailing blank lines and comments left of the block belong to the next key.
    while body and (not body[-1].strip() or (body[-1].lstrip().startswith("#") and indent(body[-1]) < base)):
        body.pop()
    out = []
    for line in body:
        if not line.strip():
            # Verbatim too: inside a literal block scalar, spaces beyond the block's indentation are content.
            out.append(line[base:] if indent(line) >= base else "")
            continue
        if indent(line) < base:
            die(f"a line inside the block is indented left of it: {line.strip()[:60]!r}")
        out.append(line[base:])
    for key in ("route", "receivers"):
        if not any(re.match(rf"^{key}:", line) for line in out):
            die(f"no top-level `{key}:` in the cut config")
    with open(sys.argv[2], "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(out) + "\n")
    print(f"alertmanager-config: {len(out)} lines from {sys.argv[1]} (lines {c + 2}-{c + 1 + len(body)})")
    if len(sys.argv) == 4:
        rows = receivers(out)
        with open(sys.argv[3], "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(rows) + "\n")
        print(f"alertmanager-config: {len(rows)} receivers")


if __name__ == "__main__":
    main()
