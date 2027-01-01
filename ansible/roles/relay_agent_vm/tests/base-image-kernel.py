#!/usr/bin/env python3
"""Does the role bring the kernel modules that the pinned cloud image leaves out?

The build stops when the kernel it runs on has no zram. The container check cannot see that: a container has no kernel of its
own. Ubuntu publishes the list of the packages of each cloud image beside it, so the question is answered here before a build:
linux-modules-extra-<the image's kernel> is in the image or is what relay_agent_vm_kernel_extra_packages (defaults/main.yml)
names. That list is about the kernel that runs, so an image with two of them is refused.

    base-image-kernel.py                 reads the list of the image that site.yaml pins (public, no credential)
    base-image-kernel.py --list <file>   reads it from a file

scripts/tests/test_relay_agent_vm_image.py holds the cases, offline.
"""
import argparse
import re
import sys
import urllib.request
from pathlib import Path

import yaml

ROLE = Path(__file__).resolve().parents[1]
SITE = ROLE.parents[2] / "kubernetes/infra/relay-agent-identity/site.yaml"


def address():
    """Where the package list of the pinned image is: beside it, `.manifest` in place of `.img`."""
    url = yaml.safe_load(SITE.read_text(encoding="utf-8"))["image"]["url"]
    if not re.fullmatch(r"https://cloud-images\.ubuntu\.com/[a-z0-9/._-]+\.img", url):
        raise SystemExit("%s: image.url is no .img of cloud-images.ubuntu.com: %s" % (SITE.name, url))
    return url[:-len(".img")] + ".manifest"


def lacking(listed, packages):
    """The packages that neither the image (its list, one `name<TAB>version` a line) nor the role's list has."""
    have = {line.split("\t")[0] for line in listed.splitlines() if "\t" in line}
    kernels = sorted(name[len("linux-image-"):] for name in have if re.match(r"linux-image-[0-9]", name))
    if not kernels:
        raise SystemExit("the image's package list names no kernel: is it the right file?")
    if len(kernels) > 1:
        raise SystemExit("the image has more than one kernel (%s): the role brings the modules of the one that runs on the build "
                         "machine and of no other, and the image check asks every one" % ", ".join(kernels))
    ours = {re.sub(r"\{\{ *ansible_facts\['kernel'\] *\}\}", kernels[0], name) for name in packages}
    return sorted({"linux-modules-extra-" + kernels[0]} - have - ours)


def main():
    args = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    args.add_argument("--list", type=Path, help="the package list as a file, instead of the published one")
    given = args.parse_args().list
    if given:
        listed = given.read_text(encoding="utf-8")
    else:
        with urllib.request.urlopen(address(), timeout=60) as answer:  # https://cloud-images.ubuntu.com, by address()
            listed = answer.read().decode("utf-8")
    packages = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))["relay_agent_vm_kernel_extra_packages"]
    missing = lacking(listed, packages)
    for name in missing:
        print("the pinned cloud image has no %s, and relay_agent_vm_kernel_extra_packages does not name it: the build would stop" % name)
    print("%s: %d missing" % (given or address(), len(missing)))
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
