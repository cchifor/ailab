#!/usr/bin/env python3
"""alertmanager-config.py HELMRELEASE OUT - cut spec.values.alertmanager.config out of the kube-prometheus-stack
HelmRelease into a plain alertmanager.yaml, for amtool (scripts/alertmanager-routes-lint.sh).

STDLIB ONLY, like promrule-spec.py: the CI runner has no PyYAML. So this is a cut by indentation, and it fails
closed on anything it cannot cut exactly:
  - exactly one `alertmanager:` key directly under `values:`, and exactly one `config:` key directly under it;
  - the block ends at the first non-blank, non-comment line indented at or left of `config:`;
  - comment-only lines are dropped (they carry nothing, and a comment indented left of the block would break
    the dedent); a block scalar (`|` or `>`) is refused, because dropping a `#` line inside one would change it;
  - every kept line must be indented past `config:`, and the result must have top-level `route:` and
    `receivers:`.

The chart passes `alertmanager.config` through toYaml unchanged, merged over its own defaults. This repo's values
set every key of `route` and replace `receivers` and `inhibit_rules` (lists replace), so the routing amtool sees
here is the routing the chart renders; the chart adds only `global.resolve_timeout` and `templates`. Checked
2026-12-15 against `helm template` of chart 86.2.3: the same 40 route cases gave the same receivers on both.
"""
import re
import sys


def die(msg):
    sys.stderr.write(f"alertmanager-config: {msg}\n")
    sys.exit(1)


def indent(line):
    return len(line) - len(line.lstrip(" "))


def is_skippable(line):
    s = line.strip()
    return not s or s.startswith("#")


def child_key(lines, start, end, parent_indent, key):
    """Indexes of `key:` lines that are direct children of the block lines[start:end] at parent_indent."""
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
        # Any value counts as a hit, so a duplicate key with an inline value (`config: {}`) is a second hit and
        # not something the cut overlooks; the caller then refuses a hit that is not a bare block key.
        if ind == child and re.match(rf"^ {{{ind}}}{re.escape(key)}:(\s|$)", line):
            hits.append(i)
    return hits


def bare_key(line):
    return re.match(r"^ *[A-Za-z_]+:\s*(#.*)?$", line) is not None


def block_end(lines, start, key_indent):
    for i in range(start + 1, len(lines)):
        if not is_skippable(lines[i]) and indent(lines[i]) <= key_indent:
            return i
    return len(lines)


def main():
    if len(sys.argv) != 3:
        die("usage: alertmanager-config.py HELMRELEASE OUT")
    with open(sys.argv[1], encoding="utf-8") as f:
        lines = f.read().split("\n")
    if any("\t" in line for line in lines):
        die("tab characters: refusing an indentation cut")
    values = [i for i, line in enumerate(lines) if re.match(r"^  values:\s*(#.*)?$", line)]
    if len(values) != 1:
        die(f"expected exactly one `  values:` line, found {len(values)}")
    v = values[0]
    am = child_key(lines, v + 1, block_end(lines, v, 2), 2, "alertmanager")
    if len(am) != 1:
        die(f"expected exactly one `alertmanager:` under values, found {len(am)}")
    a = am[0]
    if not bare_key(lines[a]):
        die("`alertmanager:` carries an inline value; expected a block")
    a_ind = indent(lines[a])
    cfg = child_key(lines, a + 1, block_end(lines, a, a_ind), a_ind, "config")
    if len(cfg) != 1:
        die(f"expected exactly one `config:` under alertmanager, found {len(cfg)}")
    c = cfg[0]
    if not bare_key(lines[c]):
        die("`config:` carries an inline value; expected a block")
    c_ind = indent(lines[c])
    end = block_end(lines, c, c_ind)
    body = [line for line in lines[c + 1:end] if not is_skippable(line)]
    if not body:
        die("the config block is empty")
    base = indent(body[0])
    if base <= c_ind:
        die("the config block is not indented under `config:`")
    out = []
    for line in body:
        if indent(line) < base:
            die(f"a line is indented left of the block: {line.strip()[:60]!r}")
        if re.search(r":\s*[|>][-+0-9]*\s*(#.*)?$", line):
            die(f"a block scalar (refusing to drop comment lines inside one): {line.strip()[:60]!r}")
        out.append(line[base:])
    for key in ("route", "receivers"):
        if not any(re.match(rf"^{key}:", line) for line in out):
            die(f"no top-level `{key}:` in the cut config")
    with open(sys.argv[2], "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(out) + "\n")
    print(f"alertmanager-config: {len(out)} lines from {sys.argv[1]} (lines {c + 2}-{end})")


if __name__ == "__main__":
    main()
