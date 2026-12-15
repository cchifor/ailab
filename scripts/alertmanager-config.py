#!/usr/bin/env python3
"""alertmanager-config.py HELMRELEASE OUT [RECEIVERS_OUT] - cut spec.values.alertmanager.config out of the
kube-prometheus-stack HelmRelease into a plain alertmanager.yaml for amtool (scripts/alertmanager-routes-lint.sh).
With RECEIVERS_OUT, also write one `name url username password_file` line per receiver (`-` for none).

STDLIB ONLY, like promrule-spec.py: the CI runner has no PyYAML. So this is a cut by indentation. It COPIES the
block, comments and scalars included, and fails closed on anything it cannot cut exactly:
  - one document, which is `kind: HelmRelease`;
  - exactly one `spec:` at column 0, one `values:` directly under it, one `alertmanager:` directly under that,
    and one `config:` directly under that, each a bare block key (no inline value);
  - the block runs to the first non-blank, non-comment line indented at or left of `config:`. Trailing blank
    and comment lines left of the block's indentation belong to what follows and are not copied. Any other
    line left of the block's indentation is refused (it could be a continuation of a multi-line scalar, and
    dedenting it would change the scalar);
  - every copied line loses exactly the block's indentation, so block and quoted scalars keep their content
    (review, 2026-12-15: dropping `#` lines changed a multi-line quoted matcher);
  - the result must have top-level `route:` and `receivers:`.

WHAT THIS DOES NOT SEE, and refuses instead: the chart renders `alertmanager.config` through toYaml, merged
over its own defaults. Values that make the chart or the operator take the config from somewhere else
(alertmanager.stringConfig or tplConfig; alertmanagerSpec.useExistingSecret, configSecret,
alertmanagerConfiguration) are refused, so the gate cannot pass on a config Alertmanager does not load.
This repo's values set every key of `route` and replace `receivers` and `inhibit_rules` (lists replace), so the
routing amtool sees is the routing the chart renders; the chart adds `global.resolve_timeout` and `templates`.
Checked 2026-12-15 against `helm template` of chart 86.2.3 (the same 40 cases) and the live config after
the merge. AlertmanagerConfig resources would be merged into the live tree too; the repo has none.
"""
import re
import sys

KEY_CHARS = r"[A-Za-z_][A-Za-z0-9_]*"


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


def refuse_keys(lines, start, end, parent_indent, keys, where):
    for key in keys:
        if child_keys(lines, start, end, parent_indent, key):
            die(f"`{key}` is set {where}: the chart or operator would not load alertmanager.config from the values")


def receivers(out):
    """`name url username password_file` per receiver, from the cut config (block style, as written here)."""
    start = [i for i, line in enumerate(out) if re.match(r"^receivers:\s*(#.*)?$", line)]
    if len(start) != 1:
        die(f"expected exactly one top-level `receivers:`, found {len(start)}")
    rows, cur = [], None
    for line in out[start[0] + 1:]:
        if line and not line.startswith((" ", "#", "-")):
            break
        m = re.match(r"^ *- name: *\"?([^\"#]+?)\"? *(#.*)?$", line)
        if m:
            cur = {"name": m.group(1), "url": [], "username": [], "password_file": []}
            rows.append(cur)
            continue
        for field in ("url", "username", "password_file"):
            m = re.match(rf"^ *(- )?{field}: *\"?([^\"# ]+)\"? *(#.*)?$", line)
            if m:
                if cur is None:
                    die(f"`{field}:` before any receiver name")
                cur[field].append(m.group(2))
    lines = []
    for r in rows:
        for field in ("url", "username", "password_file"):
            if len(r[field]) > 1:
                die(f"receiver {r['name']} has {len(r[field])} `{field}` values; the summary expects at most one")
        lines.append(" ".join([r["name"]] + [(r[f][0] if r[f] else "-") for f in ("url", "username", "password_file")]))
    return lines


def main():
    if len(sys.argv) not in (3, 4):
        die("usage: alertmanager-config.py HELMRELEASE OUT [RECEIVERS_OUT]")
    with open(sys.argv[1], encoding="utf-8") as f:
        lines = f.read().split("\n")
    if any("\t" in line for line in lines):
        die("tab characters: refusing an indentation cut")
    if any(line.rstrip() == "---" for line in lines[1:]) or any(line.startswith("--- ") for line in lines):
        die("more than one YAML document")
    kinds = [line for line in lines if re.match(r"^kind:", line)]
    if [k.split(":", 1)[1].strip() for k in kinds] != ["HelmRelease"]:
        die(f"expected one top-level `kind: HelmRelease`, found {kinds}")
    spec = [i for i, line in enumerate(lines) if re.match(r"^spec:", line)]
    if len(spec) != 1 or not bare_key(lines[spec[0]]):
        die(f"expected exactly one bare `spec:` at column 0, found {len(spec)}")
    s = spec[0]
    v, v_ind, v_end = one_block(lines, s + 1, block_end(lines, s, 0), 0, "values", "under spec")
    a, a_ind, a_end = one_block(lines, v + 1, v_end, v_ind, "alertmanager", "under spec.values")
    refuse_keys(lines, a + 1, a_end, a_ind, ("stringConfig", "tplConfig"), "under alertmanager")
    specs = child_keys(lines, a + 1, a_end, a_ind, "alertmanagerSpec")
    if len(specs) > 1:
        die("more than one `alertmanagerSpec:`")
    if specs:
        p = specs[0]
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
            out.append("")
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
