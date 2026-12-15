"""Ownership of the rehearsal's Docker resources. The rehearsal uses a few FIXED names (sp25r-rh, sp25r-simbin, sp25r-binhelper,
sp25r-net, sp25r-<role>, sp-tool-rh-old). It may create, reuse or remove one only when it can PROVE the resource is the
rehearsal's own: every resource it creates carries OWNER_LABEL plus this run's RUN_LABEL, and `claim` inspects before it acts.

  - a resource that exists WITHOUT the owner label is somebody else's: refuse, remove nothing;
  - one that carries the owner label of ANOTHER run that is still live (its driver container is running): refuse;
  - one that carries the owner label of a run whose driver is gone is stale: it may be removed, and only because it is labelled.
"""
import json
import os
import re
import uuid

_ABSENT = re.compile(r"no such (volume|object|container|network)|network \S+ not found", re.I)  # Docker 29 lowercases these (#2376)

OWNER_KEY, OWNER_VALUE = "sp25r.owner", "rehearsal"
OWNER_LABEL = "%s=%s" % (OWNER_KEY, OWNER_VALUE)
RUN_KEY = "sp25r.run"
ROLE_DRIVER = "sp25r.role=driver"  # the launcher labels the driver container; a running one is a live run
RUN_ID = os.environ.get("SP_REHEARSAL_RUN_ID") or uuid.uuid4().hex[:16]  # the launcher passes the id it stamped on the driver
RUN_LABEL = "%s=%s" % (RUN_KEY, RUN_ID)
# Wrapper containers and the simulator's pods and volumes ALSO carry this one. It is what the wrapper section's cleanup and its
# "nothing left" checks select by, so they never match the rehearsal's own long-lived containers (copy pod, PostgreSQL, ...).
WRAP_LABEL = "sp25r.wrap=%s" % RUN_ID


class Refused(Exception):
    """The rehearsal will not touch a resource it cannot prove is its own (or one that another live run is using)."""


def labels():
    """The `docker run|create|volume create|network create` arguments that mark a resource as this run's own."""
    return ["--label", OWNER_LABEL, "--label", RUN_LABEL]


_INSPECT = {"container": ("container", "inspect", "-f", "{{json .Config.Labels}}"),
            "volume": ("volume", "inspect", "-f", "{{json .Labels}}"),
            "network": ("network", "inspect", "-f", "{{json .Labels}}")}
_REMOVE = {"container": ("rm", "-f"), "volume": ("volume", "rm", "-f"), "network": ("network", "rm")}


def labels_of(d, kind, name):
    """None only when Docker CONFIRMS the resource does not exist ("no such ..." in any case), else its label dict. Any other
    inspect failure (a daemon error, a timeout) raises Refused: an unknown state is never treated as absent."""
    r = d(*_INSPECT[kind], name, check_rc=False)
    if r.returncode:
        err = (getattr(r, "stderr", b"") or b"").decode(errors="replace")
        if _ABSENT.search(err):
            return None
        raise Refused("cannot tell whether %s %s exists (docker said: %s): refusing, nothing was touched" % (kind, name, err.strip()[-200:]))
    return json.loads(r.stdout.decode().strip() or "null") or {}


def require_ours(d, kind, name, run_id=RUN_ID):
    """Call right after creating a fixed-name resource: `create` of an existing name is idempotent and may hand back a foreign
    one without applying the labels, so both the owner label and this run's label must be present before it is used."""
    have = labels_of(d, kind, name)
    if have is None or have.get(OWNER_KEY) != OWNER_VALUE or have.get(RUN_KEY) != run_id:
        raise Refused("%s %s does not carry this run's %s and %s labels after creation (a foreign one holds the name): refusing "
                      "to use it; nothing was removed" % (kind, name, OWNER_LABEL, RUN_LABEL))


def other_live_runs(d, run_id=RUN_ID):
    """Run ids of rehearsal DRIVER containers that are running and are not this run."""
    out = d("ps", "--filter", "label=" + ROLE_DRIVER, "--format", '{{.Label "%s"}}' % RUN_KEY, check_rc=False).stdout.decode().split()
    return sorted({r for r in out if r != run_id})


def guard_single_instance(d, run_id=RUN_ID):
    others = other_live_runs(d, run_id)
    if others:
        raise Refused("another rehearsal run is live (driver of run %s is running): refusing to start a second one" % ", ".join(others))


def claim(d, kind, name, run_id=RUN_ID):
    """Call before creating or reusing a fixed-name resource. Returns 'absent', 'ours' or 'stale-removed'; raises Refused."""
    have = labels_of(d, kind, name)
    if have is None:
        return "absent"
    if have.get(OWNER_KEY) != OWNER_VALUE:
        raise Refused("%s %s already exists and does not carry the %s label, so it is not the rehearsal's: refusing, nothing was "
                      "touched (remove or rename it yourself if it is junk)" % (kind, name, OWNER_LABEL))
    if have.get(RUN_KEY) == run_id:
        return "ours"
    others = other_live_runs(d, run_id)
    if others:
        raise Refused("%s %s belongs to another rehearsal run that is still live (%s): refusing" % (kind, name, ", ".join(others)))
    # labelled by the rehearsal, its run's driver is gone: stale, removable because it carries the ownership label
    d(*_REMOVE[kind], name, check_rc=False)
    if labels_of(d, kind, name) is not None:
        raise Refused("stale rehearsal %s %s (label %s) could not be removed: refusing" % (kind, name, OWNER_LABEL))
    return "stale-removed"
