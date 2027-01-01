#!/usr/bin/env python3
"""What tasks/apt_snapshot.yml asks before and after it upgrades the packages of the build machine. It changes nothing.

    before <state> [--kernel <release>]   every package list of Ubuntu's is one of that state of the archives, and the state has the
                                          modules of the kernel that runs; prints the packages that hold the kernel back
    after <state>                         of what Ubuntu's lists have, nothing but the kernel was left behind and nothing is newer than that state

Other sources (Docker's, NodeSource's) go by no state of Ubuntu's, so what they list neither counts nor hides anything here.
<state> is a UTC time of snapshot.ubuntu.com, 20261224T000000Z. Exit status: 0 it is so; 1 it is not, and one line on stderr says what.
"""
import argparse
import sys

SITE = "snapshot.ubuntu.com"
MODULES = "linux-modules-extra-"  # tasks/memory.yml installs this one (relay_agent_vm_kernel_extra_packages): zram is in it


def ubuntus(package_file):
    """A list of Ubuntu's archives. What is installed is a list of its own to apt (archive `now`), and Docker's have another origin."""
    return package_file.origin == "Ubuntu" and package_file.archive != "now"


def of_another_state(package_files, state):
    """Where the lists of Ubuntu's archives are from that are not of that state. A list's file has its address for a name, with `_` for `/`."""
    from_where = {one.filename.rpartition("/")[2].partition("_dists_")[0] for one in package_files if ubuntus(one)}
    return sorted(from_where - {f"{SITE}_ubuntu_{state}"})


def kernel_packages(packages):
    """The installed packages whose only content is which kernel is the newest: those of the source linux-meta, and its variants."""
    return sorted(one.name for one in packages if one.installed is not None and one.installed.source_name.startswith("linux-meta"))


def for_everyone(version):
    """Ubuntu hands a phased update out to a share of the machines first, and the record of that version says to how many percent."""
    return int(version.record.get("Phased-Update-Percentage", "100")) >= 100


def in_ubuntus(version):
    return any(ubuntus(origin) for origin in version.origins)


def left_behind(packages, held, compare):
    """What could still be upgraded to a version of Ubuntu's, without the kernel and without what Ubuntu is still handing out in phases. A
    phased version can lie above a security update, so each newer version is looked at and not only the newest: all that apt gives the same
    priority, which leaves noble-backports out.

    It is asked AFTER the upgrade. A package whose candidate was taken, from whatever source, is no longer upgradable. One that still is,
    and is older than Ubuntu's version of this state, was left behind, also when the candidate is another source's of the same priority."""
    return sorted(one.name for one in packages if one.is_upgradable and one.name not in held and any(
        in_ubuntus(version) and for_everyone(version) and version.policy_priority >= one.candidate.policy_priority
        and compare(version.version, one.installed.version) > 0 for version in one.versions))


def newer(packages, compare):
    """The installed packages that are newer than the newest that Ubuntu's lists have, in a version that no list has. A version that another
    source lists is from there (NodeSource's nodejs is newer than Ubuntu's). A package that Ubuntu does not list at all is not among them
    either: it is of another source, or of a kernel that was replaced, whose packages Ubuntu takes away. One that another source has listed
    and lists no longer is among them when Ubuntu lists it older. A build has none: the role adds other sources after this check."""
    found = []
    for one in packages:
        if one.installed is None:
            continue
        listed = [version for version in one.versions if any(origin.archive != "now" for origin in version.origins)]
        if any(compare(one.installed.version, version.version) == 0 for version in listed):
            continue
        of_the_state = [version.version for version in listed if in_ubuntus(version)]
        if of_the_state and all(compare(one.installed.version, version) > 0 for version in of_the_state):
            found.append(one.name)
    return sorted(found)


def some(names):
    return ", ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")


def before(cache, package_files, state, kernel):
    if not any(ubuntus(one) for one in package_files):
        return f"apt has no list of Ubuntu's archives, so {SITE} did not answer for {state}"
    if wrong := of_another_state(package_files, state):
        return f"apt has lists that are not of the state {state} but from {some(wrong)}"
    if kernel and (MODULES + kernel not in cache or cache[MODULES + kernel].candidate is None):
        return (f"the state {state} has no {MODULES}{kernel}, the modules of the kernel of the Ubuntu image: name another time in "
                "`apt_snapshot`, or a newer Ubuntu image")
    for name in kernel_packages(cache):  # not one line for none: `script` hands an empty line on as a name
        print(name)
    return None


def after(cache, package_files, state, compare):
    if wrong := of_another_state(package_files, state):
        return f"apt has lists that are not of the state {state} but from {some(wrong)}"
    if names := left_behind(cache, kernel_packages(cache), compare):
        return f"the upgrade left packages behind that are not the kernel's: {some(names)}"
    if names := newer(cache, compare):
        return f"these packages are newer than the state {state}, so they are from somewhere else: {some(names)}"
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("when", choices=("before", "after"))
    parser.add_argument("state")
    parser.add_argument("--kernel")
    args = parser.parse_args()
    import apt  # python3-apt, which ansible's own apt module has put there
    import apt_pkg
    cache = apt.Cache()
    files = list(apt_pkg.Cache(None).file_list)
    problem = before(cache, files, args.state, args.kernel) if args.when == "before" \
        else after(cache, files, args.state, apt_pkg.version_compare)
    if problem:
        sys.exit(f"relay-agent-vm-apt-snapshot: {problem}")


if __name__ == "__main__":
    main()
