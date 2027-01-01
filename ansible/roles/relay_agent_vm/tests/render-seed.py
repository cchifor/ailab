#!/usr/bin/env python3
"""The build VM's user-data, for the checks that let a real cloud-init read it: converge/first-boot.sh and build-vm/trial.py.

    render-seed.py --url <https url> --commit <40 hex> --into <file> [--env NAME=value ...]

The template, the packages and the wrapper are the ones of the role relay_agent_vm_build_seed in this checkout. `--env` adds a
line to the environment of the build; the real seed never has one, and the check that uses it says why it does.
"""
import argparse
import base64
import re
from pathlib import Path

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[4]
SEED = ROOT / "ansible/roles/relay_agent_vm_build_seed"
WRAPPER = ROOT / "scripts/relay-agent-vm-build-guest.sh"
LAST = "      RELAY_AGENT_BUILD_INPUTS="  # the last line of build.env in the template


def render(url, commit, env=()):
    defaults = yaml.safe_load((SEED / "defaults/main.yml").read_text(encoding="utf-8"))
    values = {f"relay_agent_vm_build_seed_{name}": defaults[f"relay_agent_vm_build_seed_{name}"]
              for name in ("packages", "inputs_path", "apt_setting")}
    values.update(relay_agent_vm_build_seed_repo_url_effective=url, relay_agent_vm_build_seed_commit=commit,
                  relay_agent_vm_build_seed_wrapper_b64=base64.b64encode(WRAPPER.read_bytes()).decode())
    # As Ansible's template module reads it.
    e = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True, trim_blocks=True)
    text = e.from_string((SEED / "templates/user-data.yaml.j2").read_text(encoding="utf-8")).render(values)
    if env:
        text, times = re.subn(rf"(?m)^{LAST}.*\n", lambda line: line[0] + "".join(f"      {one}\n" for one in env), text)
        if times != 1:
            raise SystemExit("the template of the user-data has no build.env, or two")
    return text


def main():
    args = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    args.add_argument("--url", required=True)
    args.add_argument("--commit", required=True)
    args.add_argument("--into", type=Path, required=True)
    args.add_argument("--env", action="append", default=[])
    given = args.parse_args()
    given.into.write_text(render(given.url, given.commit, given.env), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
