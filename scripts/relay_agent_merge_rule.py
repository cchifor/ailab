#!/usr/bin/env python3
"""Is `main` of this repository held well enough for a Proxmox token to exist? Read on the forge, before one is created.

    printf '%s\\n' "$FORGE_TOKEN" | python3 relay_agent_merge_rule.py read    # exit 0: it is enough

WHY. What decides about the credentials of the VM automation is a file on `main`: a plan approval, an admission rule, the
release that a host applies. Whoever can merge such a file alone holds what the credentials hold. scripts/
relay-agent-owner-bootstrap.sh therefore asks here before it creates a Proxmox token, and creates none unless this says yes.

WHAT IS ENOUGH has one place, `missing` below, and three parts. docs/runbooks/relay-agent-bootstrap.md, "The merge rule of
main" and "No agent administers the cluster".
  The rule   only the owner and the two review bots merge into `main`, and only with green tests (the owner's decision of
             2026-12-26). At least one approval is required, and only those of these three count. The forge has no rule about
             single files: its protected-file patterns for `main` are empty.
  The list   so a bot could still merge a file that decides. The reviewers do not when its path is on their owner-only
             list, and the list they read is `policy.json` of another repository: every path of ours has to be there.
  The agent  dsh, once the one agent with rights in the whole cluster, has none there (the owner's decision of the same
             day): what runs in the cluster comes from `main`. Read is what `main` binds it to: nothing, or the
             file is gone (`dsh_manifest`). What the cluster holds is not read here, a Proxmox host has no access to it:
             LIVE is the command that does, and it is printed.

IT ONLY READS: the branch protection and files of `main`, with the token of the owner's own session at that moment (scope
read:repository, of an account that administers both), taken from standard input, never an argument, never written,
never printed. Standard library only, because it runs on a Proxmox host.
"""
import http.client
import json
import re
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "cchifor/ailab"
RULE_URL = f"https://git.chifor.me/api/v1/repos/{REPOSITORY}/branch_protections/main"
POLICY_URL = "https://git.chifor.me/api/v1/repos/chifor/reviewer-coord/raw/policy.json?ref=main"
DSH = "kubernetes/apps/apps/dsh/k8s-admin.yaml"  # every right that dsh has in the cluster
RAW_URL = f"https://git.chifor.me/api/v1/repos/{REPOSITORY}/raw/{{}}?ref=main"
DSH_URL = RAW_URL.format(DSH)
LIVE = "python3 scripts/relay_agent_final_cut.py administrators"
CONTEXTS = "scripts/owner-ops/required-contexts-ailab.txt"
OWNER_ONLY = "ansible/roles/pr_reviewer/defaults/main.yml"  # the reviewed copy of the bots' list
SEEN_URL = RAW_URL.format(OWNER_ONLY)
TOKEN = re.compile(r"[A-Za-z0-9_-]{20,255}")
FACTS = ("required_approvals", "enable_approvals_whitelist", "approvals_whitelist_username", "approvals_whitelist_teams",
         "enable_merge_whitelist", "merge_whitelist_usernames", "merge_whitelist_teams", "enable_status_check",
         "status_check_contexts", "enable_push", "enable_push_whitelist", "push_whitelist_usernames",
         "push_whitelist_teams", "push_whitelist_deploy_keys", "enable_force_push", "enable_bypass_allowlist",
         "block_on_official_review_requests", "block_admin_merge_override", "protected_file_patterns")
MOST = 4 * 1024 * 1024  # bytes of one answer: a longer one is refused, not cut
USER_AGENT = "relay-agent-merge-rule/1"  # the forge's public address refuses Python's default client name
OWNER, REVIEWERS = "chifor", ("reviewer-claude", "reviewer-codex")
APPROVALS = 1  # as the runbook names it: with 0 the list of who may approve proves nothing


RULE_ACT = ("scripts/gitea-owner-op.sh scripts/owner-ops/ailab-main-merge-rule.ops (docs/runbooks/owner-credentials.md, "
            f'"The merge rule of `{REPOSITORY}` `main`")')


DSH_ACT = ("merge the pull request of the branch fix/dsh-no-cluster-rights, which removes the binding: dsh has no rights in the "
           f"cluster (docs/runbooks/dsh-k8s-admin.md). Wait until Flux has applied it, then `{LIVE}`")


def dsh_rights(text):
    """What the committed manifest TEXT holds besides dsh's account, which alone has no right. Read as text like the list
    below, and only the plain form of an account counts: what this does not know is a right."""
    found = []
    for document in re.split(r"(?m)^---[ \t]*(?:#.*)?\r?$", text):
        lines = [line.rstrip() for line in document.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        kinds = [line.removeprefix("kind:").strip() for line in lines if line.startswith("kind:")]
        members = {line.partition(":")[0] for line in lines if not line.startswith(" ")}
        if not lines or kinds == ["ServiceAccount"] and members <= {"apiVersion", "kind", "metadata", "automountServiceAccountToken"}:
            continue
        role = re.search(r"(?m)^roleRef:\n((?:  .*(?:\n|\Z))+)", "\n".join(lines))
        role = f" to {', '.join(sorted(line.strip() for line in role[1].splitlines()))}" if role else ""
        found.append(f"an object of kind {', '.join(kinds) or 'unknown'}{role}")
    return found


def missing(rule, contexts, open_paths, dsh):
    """What is not as the owner decided, each with what is found and the owner's act that closes it; [] is enough. A field
    that is not in the answer counts as open. DSH is the committed manifest of dsh's rights."""
    def names(field):
        return sorted(str(name) for name in rule.get(field) or [])

    out, trusted = [], sorted([OWNER, *REVIEWERS])

    def lacks(what, act):
        out.append(f"{what}\n  the owner's act that closes it: {act}")

    for kind, users, without in (("merge", "merge_whitelist_usernames", "every account that may write may merge"),
                                 # The forge spells this one without an s.
                                 ("approvals", "approvals_whitelist_username", "the approval of every account that may write counts")):
        found = names(users) + [f"team {team}" for team in names(f"{kind}_whitelist_teams")]
        if rule.get(f"enable_{kind}_whitelist") is not True:
            lacks(f"no {kind} whitelist: {without}", RULE_ACT)
        elif found != trusted:
            lacks(f"the {kind} whitelist is {found}, and has to be exactly {trusted} and no team",
                  f"{RULE_ACT}. It leaves a team where it is: {kind}_whitelist_teams = [] in the rule of main takes it out. And the "
                  "forge leaves out, without an error, an account that cannot read the repository")
    required = rule.get("required_approvals")
    if not isinstance(required, int) or required < APPROVALS:
        lacks(f"the rule requires {required or 0} approvals, and has to require at least {APPROVALS}",
              f"in the rule of main, required_approvals = {APPROVALS}")
    if not contexts:
        lacks(f"{CONTEXTS} names no check that the rule has to require", f"merge the pull request that fills it, then {RULE_ACT}")
    elif rule.get("enable_status_check") is not True:
        lacks("no status check is required", RULE_ACT)
    elif names("status_check_contexts") != contexts:
        lacks(f"the required status checks are not those of {CONTEXTS}: missing {sorted(set(contexts) - set(names('status_check_contexts')))}, "
              f"not in the file {sorted(set(names('status_check_contexts')) - set(contexts))}", RULE_ACT)
    # Both go past the conditions above: a push is no merge, and an account that may bypass needs no green test.
    if rule.get("enable_push") is not False:
        if rule.get("enable_push_whitelist") is not True:
            lacks("every account that may write may push to main without a pull request",
                  f'in the rule of main, enable_push_whitelist = true and push_whitelist_usernames = ["{OWNER}"]')
        else:
            others = [name for name in names("push_whitelist_usernames") if name != OWNER]
            others += [f"team {team}" for team in names("push_whitelist_teams")]
            others += ["every deploy key that may write"] if rule.get("push_whitelist_deploy_keys") is not False else []
            if others:
                lacks(f"besides {OWNER} these may push to main without a pull request: {', '.join(others)}",
                      f'in the rule of main, push_whitelist_usernames = ["{OWNER}"], no team, push_whitelist_deploy_keys = false')
    # A push by force is asked for by itself: the forge has a list of its own for it, and the list above says nothing about it.
    if rule.get("enable_force_push") is not False:
        lacks("main may be pushed by force", "in the rule of main, enable_force_push = false, by the owner")
    if rule.get("enable_bypass_allowlist") is not False:
        lacks("the rule has a list of accounts that may bypass it", "in the rule of main, enable_bypass_allowlist = false")
    if open_paths:
        lacks(f"the list the reviewers read has not {len(open_paths)} of the owner-only paths: {', '.join(open_paths)}",
              f"add them to owner_approval_paths_by_repo, {REPOSITORY}, in policy.json on main of chifor/reviewer-coord "
              '(docs/runbooks/relay-agent-automation.md, "Who may approve")')
    if rights := dsh_rights(dsh):
        lacks(f"dsh has rights in the cluster: {DSH} on main has {'; '.join(rights)}", DSH_ACT)
    return out


NOT_READ = ("NOT READ HERE: who administers the cluster NOW. From a machine that may list role bindings, and it only reads: "
            f"{LIVE}")


class Problem(Exception):
    pass


class NotThere(Problem):
    """The forge answered 404: no such file, or no right to see it, or a wrong address. It does not say which."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def our_paths(root=ROOT):
    """This repository's entries of the owner-only list. A trailing slash is a whole directory."""
    return paths_of((Path(root) / OWNER_ONLY).read_text(encoding="utf-8"))


def paths_of(text):
    """Read as text, because a Proxmox host has no YAML reader for certain; a test holds that a YAML reader finds the same."""
    block = re.search(rf"(?ms)^pr_reviewer_owner_approval_paths_by_repo:\n.*?^  {REPOSITORY}:\n((?:    .*\n|\s*\n|\s*#.*\n)+)", text)
    found = re.findall(r"(?m)^    - ([^\s#]+)", block[1]) if block else []
    if not found:
        raise Problem(f"{OWNER_ONLY}: the owner-only list of {REPOSITORY} was not found")
    return sorted(set(found))


def uncovered(policy, paths):
    """The paths that the reviewers' live policy does not hold: neither the entry itself nor a directory above it."""
    held = (policy.get("owner_approval_paths_by_repo") or {}).get(REPOSITORY) or []
    return [path for path in paths
            if path not in held and not any(entry.endswith("/") and path.startswith(entry) for entry in held)]


def required_contexts(root=ROOT):
    """The checks the rule must require: the reviewed list that the owner's merge script reads too."""
    lines = (Path(root) / CONTEXTS).read_text(encoding="utf-8").splitlines()
    return sorted(line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#"))


def of_the_address(error):
    """What to say of a 403 that comes from the forge's public address, or "". Its whole answer is the documented
    `error code: 1010`. Every other answer, also one with another code, is not taken for it, and nothing of that is repeated.
    This function stands in three programs on purpose, because each of them runs alone."""
    try:
        said = re.fullmatch(rb"error code: 1010\r?\n?", error.read(64)) if error.code == 403 else None
    except (OSError, http.client.HTTPException):
        said = None
    return ": error code: 1010, from the forge's public address and not from the forge" if said else ""


def read_forge(url, token, opener=None, shape=dict):
    """The forge's answer, of the type SHAPE: JSON, or for `str` a file as it is."""
    if not TOKEN.fullmatch(token):
        raise Problem("standard input held no forge token")
    if opener is None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect,
                                             urllib.request.HTTPSHandler(context=ssl.create_default_context())).open
    request = urllib.request.Request(url, headers={"Authorization": "token " + token, "Accept": "application/json", "User-Agent": USER_AGENT})
    try:
        with opener(request, timeout=30) as response:
            # One byte more than the limit, so that a longer answer is seen and not held. With an amount http.client says nothing
            # about an answer that breaks off: what is left of its length does. One with neither a length nor chunks ends where the
            # connection does, and nobody can know that it is whole. (A stand-in of the tests has no `length`.)
            answer = response.read(MOST + 1)
            if len(answer) > MOST:
                raise Problem(f"the answer for {url} is longer than {MOST} bytes")
            left = getattr(response, "length", 0)
            if left or left is None and not response.chunked:
                raise http.client.IncompleteRead(answer, left)
            answer = answer.decode("utf-8") if shape is str else json.loads(answer)
    except urllib.error.HTTPError as error:
        with error:
            raise (NotThere if error.code == 404 else Problem)(
                f"the forge answered {error.code} for {url}{of_the_address(error)}") from None
    except (OSError, ValueError, http.client.HTTPException) as error:  # the last is an answer that breaks off
        raise Problem(f"{url} could not be read: {type(error).__name__}") from None
    if not isinstance(answer, shape):
        raise Problem(f"{url} is not what it should be")
    return answer


def dsh_manifest(token, opener=None, say=print):
    """The manifest of dsh's rights on main, or "" when the file is gone, as it is once dsh is retired. Gone is a 404 for this
    file while the same token reads another file of main at the same kind of address: else a missing right would look like it."""
    try:
        return read_forge(DSH_URL, token, opener, str)
    except NotThere:
        paths_of(read_forge(SEEN_URL, token, opener, str))
        say(f"main: {DSH} is gone, and the same token reads {OWNER_ONLY}: dsh is bound to nothing there")
        return ""


def main(argv=None, stdin=None, opener=None):
    argv = sys.argv[1:] if argv is None else argv
    stdin = sys.stdin if stdin is None else stdin
    if argv != ["read"]:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    try:
        token = stdin.readline().strip()
        rule = read_forge(RULE_URL, token, opener)
        lacking = missing(rule, required_contexts(), uncovered(read_forge(POLICY_URL, token, opener), our_paths()),
                          dsh_manifest(token, opener))
    except Problem as problem:
        print(f"the merge rule of main: {problem}", file=sys.stderr)
        return 2
    for fact in FACTS:
        print(f"main: {fact} = {json.dumps(rule.get(fact))}")
    print(NOT_READ)
    for line in lacking:
        print(f"NOT ENOUGH: {line}", file=sys.stderr)
    return 1 if lacking else 0


if __name__ == "__main__":
    sys.exit(main())
