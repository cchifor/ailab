#!/usr/bin/env python3
"""One page for one block of approvals: what runs now, and whose approval each act needs (relay issue 1051).

    python3 scripts/relay_agent_sitting.py        the blocks, one line each
    python3 scripts/relay_agent_sitting.py C      the page of block C

It writes nothing and reaches nothing. Every word comes from docs/runbooks/relay-agent-automation.md of this checkout: "The
sittings" says which steps belong together, "The acts in order" what a step is, "Human acts" the exact command or commit. So a
page printed from main is what main says, and there is no second text that could be older.
"""
import argparse
import re
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = "docs/runbooks/relay-agent-automation.md"
OWNER = "Owner"   # so begins the third column of an act that needs an approval; the operator runs every act
DELEGABLE = "delegable to the operator by the owner's recorded word"   # and so says that column where the operator may give it


class Problem(Exception):
    """The runbook does not hold what a page needs. Messages are plain text."""


def rows(text, title):
    """The cells of the first table under the heading TITLE, without its head."""
    parts = re.split(rf"(?m)^## {re.escape(title)}$", text)
    if len(parts) != 2:
        raise Problem(f"{RUNBOOK} has not exactly one section {title!r}")
    found = []
    for line in re.split(r"(?m)^## ", parts[1])[0].splitlines():
        if line.startswith("|"):
            found.append([cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip()[1:-1])])
        elif found:
            break
    if len(found) < 3:
        raise Problem(f"the section {title!r} of {RUNBOOK} has no table")
    return found[2:]


def plain(cell):
    """Without Markdown links and emphasis. Code keeps its backticks: it is typed or looked for as it stands."""
    return re.sub(r"\*\*(.+?)\*\*", r"\1", re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1", cell))


def approval(who):
    """Whose approval an act needs, by the third column of its row."""
    if not who.startswith(OWNER):
        return "without an approval"
    return "after the operator's approval, delegated by the owner" if DELEGABLE in who else "not before the owner's yes"


def sittings(text):
    """{number: (title, [step])}, in the order of the runbook."""
    steps, found = {row[0]: row for row in rows(text, "The acts in order")}, {}
    for number, title, listed in rows(text, "The sittings"):
        wanted = listed.split(", ")
        unknown = [step for step in wanted if step not in steps]
        if unknown or number in found:
            raise Problem(f"block {number}: " + (f"no step {', '.join(unknown)}" if unknown else "it is there twice"))
        found[number] = (plain(title), [steps[step] for step in wanted])
    return found


def page(text, number):
    known, acts = sittings(text), {row[0]: row for row in rows(text, "Human acts")}
    if number not in known:
        raise Problem(f"there is no block {number}: {', '.join(known)}")
    title, steps = known[number]
    out = [f"BLOCK {number}: {title}", ""]

    def put(label, value, indent="   "):
        out.extend(textwrap.wrap(f"{label}{plain(value)}", 110, initial_indent=indent, subsequent_indent=indent + "  ",
                                 break_long_words=False, break_on_hyphens=False))

    for step, what, numbers, waits in (row[:4] for row in steps):
        put(f"STEP {step}. ", what, "")
        for act in numbers.split(", "):
            if act not in acts:
                raise Problem(f"step {step} names act {act}, which does not exist")
            _, name, who, how, _, why = acts[act]
            put(f"act {act}, {approval(who)}: ", name)
            put("how: ", how, "      ")
            if who.startswith(OWNER):
                put("why an approval: ", why, "      ")
        put("what waits for it: ", waits)
        out.append("")
    return "\n".join(out)


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("sitting", nargs="?", help="the letter of the block; without it the list")
    args = parser.parse_args(argv)
    try:
        text = (root / RUNBOOK).read_text(encoding="utf-8")
        if args.sitting is None:
            for number, (title, steps) in sittings(text).items():
                print(f"{number}  {title} (steps {', '.join(row[0] for row in steps)})")
        else:
            print(page(text, args.sitting))
    except (OSError, Problem) as error:
        print(f"relay_agent_sitting: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
