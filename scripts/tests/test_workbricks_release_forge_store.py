"""ADR 0051 C6: the forge token reaches OpenBao from the operator's seed; every run rotates it, new token first.

1. Shape: the store CronJob, its one-Secret Role, its OpenBao role and policy, the seed script and the alert name the
   same Secret, namespace, role and audience; the Role is get + delete on that one name for that one account; the
   seed is labelled out of backups; the store's policy is create, update and read on the one document; its egress is
   DNS, the kube-apiserver, the OpenBao server pods and the forge's TLS port only, over https with the pinned CA; the
   signer's ExternalSecret refreshes every 5 minutes. The script mints the read token first with the CLI, and runs its
   one helper exec last; every change is fenced by a lock renewal.
2. The store (store.py from its ConfigMap) against a fake kube-apiserver, OpenBao and forge: it checks a seed's name
   token and generation before it logs in; it reads the document's version, name and generation, writes with
   check-and-set on that version (never over a token of the same or a later generation, whatever the names' clocks
   say; not again when it holds this one), reads it back whatever the write answered, and
   deletes the seed (uid and resourceVersion as the preconditions) only when the stored value has the seed's sha256.
   In every other case the seed stays, for the next run. It never prints the token, prints the annotation only when it
   is a token name, revokes its OpenBao token after every login, and never writes over a document written by hand.
3. The operator's script (scripts/workbricks-release-reader-seed.sh) against fake kubectl, git, live gate and owner-op:
   it refuses before any write unless the checkout is clean, the live gate passes, the store is in place, the lock is
   free (a held lock, expired or not, is never taken over), its record is whole, and the reader's CLI row is the
   recorded account (an account there with no record is never adopted); it renews the lock before every change and on
   every poll, stops when a renewal fails, checks the account again after the mint, and releases it on every exit
   unless an exec that did not answer as ended may still run in the pod; --recover-lock frees a lock only when the
   run's process is gone, no process on this host or in a Gitea pod names it, and its last renewal is over 600 s old
   (Shape: longer than a renewal and the call after it). Each take counts the lock's generation up by one, and the seed
   carries it (the fake Lease and apply check both). ProcScans: the two /proc scans, against a fake /proc.
   The read token is minted before the seed, and the tokens before it are deleted only after the store took
   the seed, the signer's Secret holds the new token (sha256) and no signer pod runs. Killed at any mutation, a run
   leaves the signer's token in place and at most its own read and helper tokens, which the next complete run
   deletes. It never prints the token or kubectl's error text, nor puts either in an argv, and touches no database
   itself.
4. RealOpenBao (docker): store.py in the CronJob's image against a real OpenBao dev server that carries the provision
   script's own forge-store policy, check-and-set and the generation order included.
5. HelperFake: the helper under a POSIX sh against a fake Gitea API and CLI with faults: every stop (exit 10..19), what
   each leaves (the helper token deleted, nothing handed over), the record checks, more than a page of tokens, a token
   newer than the new one (none deleted), its secrets kept out of its children's environment, and a SIGKILL at each
   delete (the signer's token stays; the next run leaves only its own).
6. RealGitea (docker): the helper itself, in the pinned Gitea image, against that Gitea: the account and the record
   are checked before any delete, every token older than the new one is deleted through the helper token as the Basic
   username, a newer one stops it before any delete, and the helper token is deleted and answers 401.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import uuid
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest import mock
from pathlib import Path, PurePosixPath

import yaml

ROOT = Path(__file__).resolve().parents[2]
OPENBAO = ROOT / "kubernetes/apps/infrastructure/security/openbao"
STORE_FILE = OPENBAO / "workbricks-release-forge-store.yaml"
PROVISION = OPENBAO / "workbricks-c1-provision-job.yaml"
SEED_RBAC = ROOT / "kubernetes/apps/infrastructure/workbricks-release/credentials/forge-seed.yaml"
SECRETS = ROOT / "kubernetes/apps/infrastructure/workbricks-release/credentials/secrets.yaml"
RULES = ROOT / "kubernetes/apps/infrastructure/monitoring/workbricks-release-forge-rules.yaml"
SCRIPT = ROOT / "scripts/workbricks-release-reader-seed.sh"
GATE = "kubernetes/apps/infrastructure/workbricks-c1-images/live_gate.py"
CA = ROOT / "ansible/roles/openbao_agent/files/ailab-root-ca.crt"
SEED, NS, ROLE = "workbricks-release-forge-seed", "workbricks-release", "workbricks-release-forge-store"
LOCK = "workbricks-release-forge-seed-lock"
AUDIENCE = "openbao-workbricks-release-forge-store"
FORGE = "https://gitea-tls.gitea.svc.cluster.local:3443"
TOKEN = "0123456789abcdef0123456789abcdef01234567"
NAME = "wbrr-20270101150000-a1b2c3d4"
DATA_LINE = "af/data/workbricks/release/forge"
EPOCH = "1970-01-01T00:00:00.000000Z"
BASH = shutil.which("bash")
ANN = ("ailab.io/reader-id", "ailab.io/reader-created", "ailab.io/live-token", "ailab.io/live-token-id",
       "ailab.io/generation")


def docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def one(path: Path, kind: str) -> dict:
    (d,) = [d for d in docs(path) if d["kind"] == kind]
    return d


def provision_script() -> str:
    return one(PROVISION, "ConfigMap")["data"]["provision.sh"]


def store_source() -> str:
    return one(STORE_FILE, "ConfigMap")["data"]["store.py"]


def load_store(tmp: Path):
    src = tmp / "store.py"
    src.write_text(store_source(), encoding="utf-8")
    spec = importlib.util.spec_from_file_location(f"store_{uuid.uuid4().hex}", src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def script_code() -> list[str]:
    return [ln for ln in SCRIPT.read_text(encoding="utf-8").splitlines() if not ln.lstrip().startswith("#")]


def helper_source() -> str:
    """The helper the script runs in the Gitea container: its heredoc, as $(cat <<'POD' ...) hands it over."""
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index("HELPER=$(cat <<'POD'\n") + len("HELPER=$(cat <<'POD'\n")
    return text[start:text.index("\nPOD\n)\n", start)]


def run_sh(argv, script, env=None, timeout=260):
    """Run a shell script given on stdin as bytes: text mode on Windows would turn its LFs into CRLFs."""
    r = subprocess.run(argv, input=(script + "\n").encode(), capture_output=True, env=env, timeout=timeout)
    return subprocess.CompletedProcess(r.args, r.returncode, r.stdout.decode(), r.stderr.decode())


def outside_code() -> str:
    """The script's code lines without the helper."""
    return "\n".join(ln for ln in SCRIPT.read_text(encoding="utf-8").replace(helper_source(), "").splitlines()
                     if not ln.lstrip().startswith("#"))


def b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


class Shape(unittest.TestCase):
    def setUp(self):
        self.cron = one(STORE_FILE, "CronJob")
        self.pod = self.cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]

    def test_the_role_is_get_and_delete_on_the_one_seed_for_the_store_account(self):
        role, binding = one(SEED_RBAC, "Role"), one(SEED_RBAC, "RoleBinding")
        self.assertEqual(role["metadata"]["namespace"], NS)
        self.assertEqual(role["rules"], [{"apiGroups": [""], "resources": ["secrets"], "resourceNames": [SEED],
                                          "verbs": ["get", "delete"]}])
        self.assertEqual(binding["roleRef"], {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role",
                                              "name": role["metadata"]["name"]})
        self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": ROLE, "namespace": "openbao"}])
        self.assertEqual(binding["metadata"]["namespace"], NS)
        listed = yaml.safe_load((SEED_RBAC.parent / "kustomization.yaml").read_text())["resources"]
        self.assertIn(SEED_RBAC.name, listed)

    def test_nothing_else_in_kubernetes_grants_on_the_seed(self):
        hits = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "kubernetes").rglob("*.yaml")
                      if SEED in p.read_text(encoding="utf-8", errors="replace"))
        self.assertEqual(hits, sorted([
            "kubernetes/apps/infrastructure/monitoring/workbricks-release-forge-rules.test.yaml",
            "kubernetes/apps/infrastructure/monitoring/workbricks-release-forge-rules.yaml",
            "kubernetes/apps/infrastructure/security/openbao/workbricks-release-forge-store.yaml",
            "kubernetes/apps/infrastructure/workbricks-release/credentials/forge-seed.yaml",
        ]))

    def test_the_cronjob_logs_in_with_its_own_audience_and_reaches_the_forge_over_pinned_tls(self):
        self.assertEqual(self.cron["metadata"]["namespace"], "openbao")
        self.assertEqual(self.cron["spec"]["concurrencyPolicy"], "Forbid")
        self.assertEqual(self.pod["serviceAccountName"], ROLE)
        self.assertIs(self.pod["automountServiceAccountToken"], True)
        sa = one(STORE_FILE, "ServiceAccount")
        self.assertEqual((sa["metadata"]["name"], sa["automountServiceAccountToken"]), (ROLE, False))
        (c,) = self.pod["containers"]
        self.assertRegex(c["image"], r"@sha256:[0-9a-f]{64}$")
        env = {e["name"]: e["value"] for e in c["env"]}
        self.assertEqual(env["BAO_ADDR"], "https://openbao-0.openbao-internal.openbao.svc.cluster.local:8200")
        self.assertEqual(env["FORGE_URL"], FORGE)
        volumes = {v["name"]: v for v in self.pod["volumes"]}
        mounts = {m["mountPath"]: m["name"] for m in c["volumeMounts"]}
        for ca in (env["BAO_CACERT"], env["FORGE_CACERT"]):
            vol = volumes[mounts[str(PurePosixPath(ca).parent)]]["secret"]
            self.assertEqual(vol["secretName"], "openbao-tls")  # its ca.crt is the ailab root, gitea-tls's issuer
            self.assertEqual(vol["items"], [{"key": "ca.crt", "path": PurePosixPath(ca).name}])
        (src,) = volumes[mounts[str(PurePosixPath(env["BAO_JWT_FILE"]).parent)]]["projected"]["sources"]
        self.assertEqual(src["serviceAccountToken"]["audience"], AUDIENCE)
        self.assertEqual(volumes["script"]["configMap"]["name"], one(STORE_FILE, "ConfigMap")["metadata"]["name"])
        self.assertTrue(c["securityContext"]["readOnlyRootFilesystem"])
        self.assertFalse(c["securityContext"]["allowPrivilegeEscalation"])
        listed = yaml.safe_load((OPENBAO / "kustomization.yaml").read_text())["resources"]
        self.assertIn(STORE_FILE.name, listed)
        # the store's logs are found by this label (the runbook's and the script's hint)
        self.assertEqual(self.cron["spec"]["jobTemplate"]["metadata"]["labels"], {"app.kubernetes.io/name": ROLE})

    def test_the_openbao_role_is_the_stores_audience_account_and_one_document_policy(self):
        script = provision_script()
        (line,) = re.findall(r"write_role workbricks-release-forge-store .*\\\n.*", script)
        # four uses: the version read, the write, the read-back, revoke-self
        self.assertEqual(line.split(), ["write_role", ROLE, ROLE, "openbao", '"$FSTORE_POLICY"', "\\",
                                        '"$FSTORE_AUDIENCE"', "300", "300", "4", "true"])
        self.assertIn(f"FSTORE_AUDIENCE={AUDIENCE}\n", script)
        self.assertIn(f"FSTORE_POLICY={ROLE}\n", script)
        heredoc = re.search(r"bao policy write \"\$FSTORE_POLICY\" - <<'EOF'\n(.*?)\nEOF", script, re.S).group(1)
        self.assertEqual(re.sub(r"\s", "", heredoc), re.search(r"FSTORE_BASELINE='([^']*)'", script).group(1))
        self.assertEqual(re.sub(r"\s", "", heredoc),
                         'path"af/data/workbricks/release/forge"{capabilities=["create","update","read"]}'
                         'path"auth/token/revoke-self"{capabilities=["update"]}')

    def test_the_store_names_what_the_manifests_name(self):
        src = store_source()
        self.assertIn(f'NS, NAME = "{NS}", "{SEED}"', src)
        self.assertIn(f'ROLE = "{ROLE}"', src)
        self.assertIn(f'DATA = "{DATA_LINE}"', src)
        self.assertNotIn("af/metadata/", src)

    def test_the_egress_is_dns_the_apiserver_the_openbao_servers_and_the_forges_tls_port(self):
        cnp = one(STORE_FILE, "CiliumNetworkPolicy")
        self.assertEqual(cnp["spec"]["endpointSelector"]["matchLabels"],
                         self.cron["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"])
        egress = cnp["spec"]["egress"]
        self.assertEqual(len(egress), 4)
        self.assertEqual(egress[0]["toEndpoints"][0]["matchLabels"]["k8s-app"], "kube-dns")
        self.assertEqual(egress[1], {"toEntities": ["kube-apiserver"],
                                     "toPorts": [{"ports": [{"port": "6443", "protocol": "TCP"}]}]})
        self.assertEqual(egress[2]["toEndpoints"], [{"matchLabels": {"k8s:io.kubernetes.pod.namespace": "openbao",
                                                     "app.kubernetes.io/name": "openbao", "component": "server"}}])
        self.assertEqual(egress[2]["toPorts"], [{"ports": [{"port": "8200", "protocol": "TCP"}]}])
        self.assertEqual(egress[3]["toEndpoints"], [{"matchLabels": {"k8s:io.kubernetes.pod.namespace": "gitea",
                                                     "app.kubernetes.io/name": "gitea",
                                                     "app.kubernetes.io/instance": "gitea"}}])
        self.assertEqual(egress[3]["toPorts"], [{"ports": [{"port": "3443", "protocol": "TCP"}]}])
        self.assertEqual(cnp["spec"]["egressDeny"][0], {"toEntities": ["world"]})
        self.assertNotIn("ingress", cnp["spec"])

    def test_the_seed_script_and_the_alert_name_the_same_seed(self):
        text = SCRIPT.read_text(encoding="utf-8")
        for want in (f"NS={NS}\n", f"SEED={SEED}\n", f"STORE={ROLE}\n", f"LOCK={LOCK}\n", "LOCK_TTL=3600\n",
                     '"velero.io/exclude-from-backup":"true"', f"GATE={GATE}\n", "ES=workbricks-release-forge\n",
                     "SIGNER=workbricks-image-signer\n", "PASS=unsigned-digest,statefulset-unsigned,daemonset-unsigned\n"):
            self.assertIn(want, text)
        rule = one(RULES, "PrometheusRule")["spec"]["groups"][0]["rules"][0]
        self.assertEqual(rule["expr"], f'count(kube_secret_info{{namespace="{NS}", secret="{SEED}"}}) > 0')
        self.assertEqual(rule["for"], "1h")

    def test_the_signers_secret_refreshes_every_five_minutes_from_the_one_document(self):
        (es,) = [d for d in docs(SECRETS) if d["kind"] == "ExternalSecret" and d["metadata"]["name"] == "workbricks-release-forge"]
        self.assertEqual(es["spec"]["refreshInterval"], "5m")
        self.assertEqual(es["spec"]["target"]["name"], "workbricks-release-forge")
        self.assertEqual(es["spec"]["data"], [{"secretKey": "token",
                                               "remoteRef": {"key": "workbricks/release/forge", "property": "token"}}])
        signer = ROOT / "kubernetes/apps/infrastructure/workbricks-release/signer-cronjob.yaml"
        labels = one(signer, "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"]
        self.assertEqual(labels["app.kubernetes.io/name"], "workbricks-image-signer")  # the script waits on these pods

    def test_the_script_keeps_the_token_out_of_bash_rematch_traces_and_prints(self):
        code = script_code()
        self.assertFalse([ln for ln in code if "=~" in ln and re.search(r"\$\{?(T|B64|BSUM|SEED_JSON)\b", ln)])
        self.assertFalse([ln for ln in code if re.search(r"\bset -[a-z]*x", ln)])
        self.assertIn("set +x", SCRIPT.read_text(encoding="utf-8"))
        self.assertFalse([ln for ln in code if re.search(r"\bexport\b.*\b(T|B64|BSUM|SEED_JSON)\b", ln)])
        # the synced Secret's value goes to sha256sum on a pipe, and only its digest is compared
        self.assertIn("s=$(kube -n \"$NS\" get secret \"$ES\" -o jsonpath='{.data.token}' 2>/dev/null | tr -d '\\r\\n' | "
                      "sha256sum | cut -c1-64) ||", "\n".join(code))
        self.assertEqual(len([ln for ln in code if "get secret \"$ES\"" in ln]), 1)

    def test_the_script_never_deletes_the_user_nor_touches_the_database_and_applies_the_seed_server_side(self):
        code = "\n".join(script_code())  # the helper included
        self.assertNotRegex(code, r"user delete|delete --username")
        self.assertNotRegex(code, r"psql|access_token|-n databases|infra-pg")
        applies = re.findall(r"kube apply[^\n]*", code)
        self.assertEqual(applies, ["kube apply --server-side --force-conflicts --field-manager=workbricks-release-reader-seed \\"])
        self.assertNotRegex(code, r"kube (create|replace)[^\n]*\bsecret\b")

    def test_the_read_token_is_minted_first_by_the_cli_and_the_one_helper_exec_comes_last(self):
        code = outside_code()
        self.assertEqual(len(re.findall(r"exec -i \"\$GP\" -c gitea -- \\\n\s*sh -s -- ", code)), 1)
        self.assertEqual(code.count("generate-access-token"), 1)
        self.assertIn('T=$(kube -n gitea exec "$GP" -c gitea -- timeout 20 gitea admin user generate-access-token '
                      '--username "$U" \\\n  --token-name "$N" --scopes read:repository --raw </dev/null 2>/dev/null', code)
        at = [code.index(s) for s in ("generate-access-token", "kube apply --server-side", 'renew "a poll of the wait"',
                                      "if synced; then", "if signers_idle; then", "sh -s -- ")]
        self.assertEqual(at, sorted(at))
        helper = helper_source()
        mints = re.findall(r"generate-access-token --username \"\$U\" --token-name \"\$(\w+)\" --scopes (\S+) --raw", helper)
        self.assertEqual(mints, [("JN", "write:user")])
        lines = [ln.strip() for ln in helper.splitlines()]
        uses_j = [ln for ln in lines if re.search(r"\$\{?#?J\b", ln)]
        self.assertEqual(uses_j, ['case $J in ""|*[!0-9a-f]*) J=""; say "minting $JN failed"; exit 10 ;; esac',
                                  '[ "${#J}" -eq 40 ] || { J=""; say "minting $JN failed"; exit 10; }',
                                  "A=$(printf '%s:' \"$J\" | base64 | tr -d '\\n')"])
        uses_a = [ln for ln in lines if re.search(r"\$A\b", ln.replace('[ -z "$A" ] || selfdel', ""))]
        self.assertEqual(len(uses_a), 1)
        self.assertEqual(len([ln for ln in lines if '[ -z "$A" ] || selfdel' in ln]), 1)  # due(): the emptiness test
        self.assertTrue(uses_a[0].startswith("call() { printf 'Authorization: Basic %s\\n' \"$A\" | curl "), uses_a[0])
        self.assertNotRegex(helper, r"\$\{?T\b|token: ")  # it holds no read token and prints none
        prints = [ln for ln in lines if ln.startswith("printf '") and ln != "printf '%s\\n' \"$ro\""]
        self.assertEqual(lines.count("printf '%s\\n' \"$ro\""), 1)  # rows(): the ids and names, into a variable
        self.assertEqual(prints, ["printf 'account: %s %s\\n' \"$aid\" \"$cr\"", "printf 'kept: %s %s\\n' \"$kid\" \"$NN\""])
        self.assertLess(lines.index("selfdel || exit $?"), lines.index(prints[0]))
        self.assertNotRegex(helper, r"set -[a-z]*x|>\s*/tmp|\bexport\b")
        # it deletes only tokens with an id below the new read token's (made before it), never itself; one with a
        # higher id (but itself) stops it before any delete. The list is read whole, page by page.
        self.assertIn("""newer=$(printf '%s\\n' "$LIST" | awk -v k="$kid" -v j="$JN" 'NF { i = substr($0, 1, index($0, "|") - 1); """
                      """if (i + 0 > k + 0 && substr($0, index($0, "|") + 1) != j) print i }')""", helper)
        self.assertIn("""ids=$(printf '%s\\n' "$LIST" | awk -v k="$kid" -v j="$JN" 'NF { i = substr($0, 1, index($0, "|") - 1); """
                      """if (i + 0 < k + 0 && substr($0, index($0, "|") + 1) != j) print i }')""", helper)
        self.assertEqual(len(re.findall(r'call DELETE "/users/\$U/tokens/\$id"', helper)), 1)
        self.assertLess(helper.index("selfdel; exit 15"), helper.index('call DELETE "/users/$U/tokens/$id"'))
        self.assertIn('r=$(call GET "/users/$U/tokens?page=$p&limit=50")', helper)
        self.assertEqual(helper.count("tokens?"), 1)
        # no step starts after the workstation's deadline (the exec's start + 150 s); every call is bounded at 20 s
        self.assertIn('due() { [ "$(date +%s)" -lt "$DL" ]', helper)
        self.assertIn("curl -q -s --noproxy '*' --max-time 20 ", helper)  # no .curlrc, no proxy
        self.assertEqual(helper.count("timeout 20 gitea admin user generate-access-token "), 1)
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("HELPER_TIMEOUT=240 ", text)
        self.assertIn("HELPER_STEPS=150 ", text)
        self.assertIn('DEADLINE=$(( $(date -u +%s) + HELPER_STEPS ))', text)
        self.assertIn('sh -s -- "$U" "$JN" "$N" "$EMAIL" "$DEADLINE" "$REC_ID" "${REC_CREATED:--}" "${REC_TOKEN:--}" 2>/dev/null',
                      text)
        # the account checks, the record's, and the proof of its own death (HelperFake runs each stop)
        for part in ('[ "$lo" != ok ] || [ "$adm" != false ] || [ "$res" != true ] || [ "$em" != ok ] || [ "$src" != 0 ] ||',
                     'ik=WRONG; [ -n "$aid" ] && [ "$aid" = "$RID" ] && ik=ok',
                     'ck=WRONG; [ -n "$cr" ] && { [ "$RCR" = - ] || [ "$cr" = "$RCR" ]; } && ck=ok',
                     '[ "$(body "$r")" = "[]" ] || { say "$U has SSH keys: no token deleted"; selfdel; exit 12; }',
                     '[ "$(code "$r")" = 401 ] || { say "$JN still answers $(code "$r") after its delete"; return 18; }'):
            self.assertIn(part, helper)
        # one function, called on the last line: a script cut short runs nothing
        self.assertEqual((lines[0], lines[1], lines[2].split(" #")[0], lines[3], lines[-2], lines[-1]),
                         ("set -u", "set +a", "unset J A r rb", "main() {", "}", 'main "$@"'))

    def test_every_change_of_the_script_is_fenced_by_a_lock_renewal(self):
        code = script_code()
        steps = {"the user create": "gitea admin user create --username", "the grant": "bash scripts/gitea-owner-op.sh",
                 "the mint": 'T=$(kube -n gitea exec "$GP" -c gitea -- timeout 20 gitea admin user generate-access-token', "the seed": "kube apply --server-side",
                 "the last step": "sh -s -- "}
        for step, call in steps.items():
            at = next(i for i, ln in enumerate(code) if call in ln)
            before = [ln.strip() for ln in code[max(0, at - 6):at]]
            self.assertIn(f'renew "{step}"', before, step)
        self.assertIn('  renew "a poll of the wait"', code)
        # the record's two writes are renewals themselves, the first before the mint
        self.assertIn('  renew "the record of the account" # writes it', code)
        self.assertIn('renew "the record of the new token" # writes it', code)
        self.assertLess(code.index('  renew "the record of the account" # writes it'),
                        next(i for i, ln in enumerate(code) if ln.startswith('T=$(kube -n gitea exec "$GP"')))
        # the lock is written only by its take (create, or replace of a released one), renew, the release, --recover-lock
        writes = [ln.strip() for ln in code if re.search(r"\blease \"[^|]*\| kube (create|replace) ", ln)]
        self.assertEqual(len([ln for ln in code if re.search(r"\| kube (create|replace|apply|patch|annotate|label|edit) ", ln)]),
                         len(writes) + 1)  # and the seed's apply
        self.assertEqual(len(writes), 5, writes)
        # and never taken over: nothing reads its duration or works out an expiry
        self.assertNotRegex(outside_code(), r"leaseDurationSeconds\}|expires=")

    def test_the_recovery_bound_covers_a_renewal_and_the_call_after_it(self):
        code = SCRIPT.read_text()

        def val(k):
            return int(re.search(rf"^{k}=(\d+)", code, re.M).group(1))

        kmax, fence, steps, skew, exec_bound = (val(k) for k in ("KUBE_MAX", "FENCE", "HELPER_STEPS", "SKEW_MAX",
                                                                 "HELPER_TIMEOUT"))
        # a renewal's time is set before its request (at most kmax), and the next call starts once it answered
        self.assertGreater(fence, kmax + kmax + 60 + 5)  # a write: kubectl's bound, then the API server's own 60 s
        self.assertGreater(fence, kmax + steps + 20 + 40 + skew)  # the helper: to its last step, that call, its delete
        self.assertGreater(fence, kmax + exec_bound)  # the helper's exec, cut at its own bound
        self.assertIn('[ "$KUBE_TIMEOUT" -le "$KUBE_MAX" ]', code)
        self.assertIn('[ $(( $(date -u +%s) - at )) -ge "$FENCE" ] ||', code)  # the recovery uses FENCE, not a setting


class ProcScans(unittest.TestCase):
    """The two /proc scans --recover-lock relies on, against a fake /proc: the one run in the Gitea container (pod_quiet)
    and the host's (host_quiet). A process whose command line cannot be read is reported, never taken as gone."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.proc = self.tmp / "proc"
        for pid, cmd in (("1", b"/usr/local/bin/gitea\0web\0"), ("20", b"sh\0-s\0--\0x\0wbrh-20270101000000-abcdef01\0")):
            (self.proc / pid).mkdir(parents=True)
            (self.proc / pid / "cmdline").write_bytes(cmd)
        self.code = SCRIPT.read_text()
        self.root = self.proc.as_posix()

    def unreadable(self):
        (self.proc / "30" / "cmdline").mkdir(parents=True)  # it is listed, and reading it fails

    def pod_scan(self):
        (snippet,) = re.findall(r"'(for f in /proc/\[0-9\]\*/cmdline; do .*?; echo end-of-list)'", self.code)
        r = subprocess.run([BASH, "-c", snippet.replace("/proc/", self.root + "/")], capture_output=True, text=True,
                           timeout=30)
        return r.stdout.splitlines()

    def host_quiet(self, run):
        (fn,) = re.findall(r"^host_quiet\(\) \{\n.*?^\}\n", self.code, re.M | re.S)
        r = subprocess.run([BASH, "-c", fn.replace("/proc/", self.root + "/") + 'host_quiet "$1"; echo "rc=$?"', "x", run],
                           capture_output=True, text=True, timeout=30)
        return r.stdout.strip()

    def test_the_pod_scan_lists_every_command_line_and_marks_one_it_cannot_read(self):
        listed = ["/usr/local/bin/gitea web ", "sh -s -- x wbrh-20270101000000-abcdef01 "]
        self.assertEqual(self.pod_scan(), [*listed, "end-of-list"])
        self.unreadable()
        self.assertEqual(self.pod_scan(), [*listed, "unreadable-process", "end-of-list"])

    def test_the_host_scan_finds_the_run_and_refuses_a_command_line_it_cannot_read(self):
        self.assertEqual(self.host_quiet("20270101000000-abcdef01"), "rc=1")
        self.assertEqual(self.host_quiet("20270101000000-00000000"), "rc=0")
        self.unreadable()
        self.assertEqual(self.host_quiet("20270101000000-00000000"), "rc=2")


GOOD_FORGE = {
    ("GET", "/repos/cchifor/workbricks"): (200, {"full_name": "cchifor/workbricks",
                                                "permissions": {"admin": False, "push": False, "pull": True}}),
    ("GET", "/repos/cchifor/ailab"): (404, {}),
    ("PATCH", "/repos/cchifor/workbricks"): (403, {}),
    ("GET", "/repos/search?limit=50"): (200, {"ok": True, "data": [{"full_name": "cchifor/workbricks"}]}),
    ("GET", "/user"): (403, {}),
    ("GET", "/repos/cchifor/workbricks/branches/main"): (200, {}),
    ("GET", "/repos/cchifor/workbricks/actions/runs?limit=1"): (200, {}),
}
NEWER = "wbrr-20270101160000-eeeeeeee"
OLDER = "wbrr-20261231000000-00000001"


class FakeCluster:
    """A kube-apiserver with the one seed, an OpenBao with the one KV v2 document (check-and-set enforced), and the
    forge, as store.py calls them. HELD is the token the document holds (None: no document), HELD_NAME its name and
    HELD_GEN its generation (None: not in the document); GEN is the seed's generation annotation (None: none)."""

    def __init__(self, seed=True, token=TOKEN, held=None, held_name=None, version=None, write="ok", read="ok",
                 login=200, delete=200, annotation=NAME, forge=None, created="2027-01-01T15:00:00Z", race=False,
                 gen="5", held_gen=None, held_doc=None, deleted=None):
        self.seed = None if not seed else {"metadata": {
            "creationTimestamp": created, "uid": "uid-1", "resourceVersion": "42",
            "annotations": {"ailab.io/token-name": annotation, **({"ailab.io/generation": gen} if gen is not None else {})}},
            "data": {"token": base64.b64encode(token.encode()).decode()}}
        self.token, self.held, self.held_name, self.write, self.read = token, held, held_name, write, read
        self.held_gen, self.held_doc = held_gen, held_doc  # HELD_DOC: the document's fields as they are, when given
        self.version = version if version is not None else (1 if held or held_doc is not None else 0)
        self.deleted = deleted  # DELETED: (version, destroyed) of a current version that is deleted
        if deleted:
            self.version = deleted[0]
        self.login, self.delete, self.race = login, delete, race
        self.forge = {**GOOD_FORGE, **(forge or {})}
        self.calls, self.forge_calls, self.revoked, self.versions, self.sent, self.wrote = [], [], False, 0, [], False

    def __call__(self, url, method="GET", headers=None, ctx=None, body=None):
        headers = headers or {}
        self.calls.append((method, url, headers, body))
        if url.startswith(FORGE + "/api/v1/"):
            assert headers.get("Authorization") == "token " + self.token, "the forge got another header"
            assert ctx is not None, "the forge call is not TLS-verified"
            path = url[len(FORGE) + len("/api/v1"):]
            self.forge_calls.append((method, path))
            code, data = self.forge[(method, path)]
            return code, (b"" if data is None else json.dumps(data).encode())
        if url.startswith("https://kubernetes.default.svc/"):
            assert headers.get("Authorization") == "Bearer sa-token", headers
            assert url.endswith(f"/namespaces/{NS}/secrets/{SEED}"), url
            if method == "GET":
                return (200, json.dumps(self.seed).encode()) if self.seed else (404, b"{}")
            assert method == "DELETE"
            assert json.loads(body)["preconditions"] == {"uid": "uid-1", "resourceVersion": "42"}, body
            if self.delete == 200:
                self.seed = None
            return self.delete, b"{}"
        path = url.split("/v1/", 1)[1]
        if path == "auth/kubernetes/login":
            assert json.loads(body) == {"role": ROLE, "jwt": "sa-jwt"}, body
            return self.login, json.dumps({"auth": {"client_token": "vault-token"}}).encode()
        assert headers.get("X-Vault-Token") == "vault-token", headers
        assert not self.revoked, "a call after revoke-self"
        if path == "auth/token/revoke-self":
            self.revoked = True
            return 204, b""
        assert path == DATA_LINE, (method, path)
        if method == "GET":
            if self.read == "denied" or (self.read == "after" and self.wrote):
                return 403, b""
            if self.read == "garbled":
                return 200, b"{not json"
            if self.deleted:
                v, destroyed = self.deleted
                return 404, json.dumps({"data": {"data": None, "metadata": {
                    "version": v, "destroyed": destroyed, "deletion_time": "2027-01-01T00:00:00Z"}}}).encode()
            if self.held_doc is not None:
                data = self.held_doc
            elif not self.held:
                return 404, b""
            else:
                data = {"token": self.held, **({"name": self.held_name} if self.held_name else {}),
                        **({"generation": self.held_gen} if self.held_gen is not None else {})}
            version = self.read if self.read in ("v-string", "v-bool") else self.version
            version = {"v-string": str(self.version), "v-bool": True}.get(version, version)
            return 200, json.dumps({"data": {"data": data, "metadata": {"version": version}}}).encode()
        assert method == "POST", method
        sent = json.loads(body)
        assert list(sent) == ["options", "data"] and list(sent["options"]) == ["cas"], sent
        assert sorted(sent["data"]) == ["generation", "name", "token"] and type(sent["data"]["generation"]) is int, sent
        self.sent.append(sent)
        self.wrote = True
        if self.race:  # another write lands between the store's version read and its write (RACE: its document)
            self.held, self.held_name, self.held_gen = self.race if isinstance(self.race, tuple) else ("e" * 40, NEWER, 6)
            self.version, self.race = self.version + 1, False
        if sent["options"]["cas"] != self.version:
            return 400, json.dumps({"errors": ["check-and-set parameter did not match the current version"]}).encode()
        if self.write in ("ok", "lost"):
            self.held, self.held_name, self.held_gen = sent["data"]["token"], sent["data"]["name"], sent["data"]["generation"]
            self.version += 1
            self.versions += 1
        return {"ok": 200, "lost": 0, "denied": 403, "nocommit": 0}[self.write], b"{}"


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = load_store(self.tmp)
        sa = self.tmp / "sa"
        sa.mkdir()
        (sa / "token").write_text("sa-token\n")
        shutil.copy(CA, sa / "ca.crt")
        (self.tmp / "jwt").write_text("sa-jwt\n")
        self.store.SA = str(sa)
        self.env = {"BAO_ADDR": "https://openbao.invalid:8200", "BAO_CACERT": str(CA), "BAO_JWT_FILE": str(self.tmp / "jwt"),
                    "FORGE_URL": FORGE, "FORGE_CACERT": str(CA)}

    def run_store(self, fake, age=120, env=None):
        now = datetime(2027, 1, 1, 15, 0, tzinfo=timezone.utc).timestamp() + age
        out = io.StringIO()
        with redirect_stdout(out):
            rc = self.store.run(env or self.env, http=fake, now=lambda: now)
        text = out.getvalue()
        for secret in (TOKEN, TOKEN[-8:], TOKEN[:8], "vault-token", "sa-token", "sa-jwt"):
            self.assertNotIn(secret, text)
        logged_in = any(u.endswith("/auth/kubernetes/login") for _, u, _, _ in fake.calls)
        self.assertEqual(fake.revoked, logged_in and fake.login == 200, text)
        return rc, text

    def writes(self, fake):
        return [c for c in fake.calls if c[0] == "POST" and c[1].endswith("/" + DATA_LINE)]

    def logins(self, fake):
        return [c for c in fake.calls if c[1].endswith("/auth/kubernetes/login")]

    def order(self, fake):
        return [(m, u.rsplit("/", 1)[-1]) for m, u, _, _ in fake.calls if not u.startswith(FORGE)]

    def test_without_a_seed_it_does_nothing(self):
        fake = FakeCluster(seed=False)
        rc, out = self.run_store(fake)
        self.assertEqual((rc, self.logins(fake), fake.forge_calls), (0, [], []), out)
        self.assertEqual(out, f"{SEED}: absent\n")

    def test_a_checked_seed_is_written_with_check_and_set_read_back_and_deleted(self):
        fake = FakeCluster()
        rc, out = self.run_store(fake)
        self.assertEqual((rc, fake.held, fake.held_name, fake.seed, fake.versions), (0, TOKEN, NAME, None, 1), out)
        self.assertEqual(fake.sent, [{"options": {"cas": 0}, "data": {"token": TOKEN, "name": NAME, "generation": 5}}])
        self.assertEqual(fake.held_gen, 5)
        self.assertEqual(sorted(fake.forge_calls), sorted(GOOD_FORGE))
        self.assertIn(f"write {DATA_LINE} (check-and-set on version 0) -> HTTP 200\n", out)
        self.assertIn(f"stored: {DATA_LINE} holds token {NAME} (its sha256 equals the seed's)\n", out)
        self.assertEqual(self.order(fake), [("GET", SEED), ("POST", "login"), ("GET", "forge"), ("POST", "forge"),
                                            ("GET", "forge"), ("DELETE", SEED), ("POST", "revoke-self")])

    def test_a_rerun_writes_its_token_over_an_older_one_on_its_version(self):
        fake = FakeCluster(held="f" * 40, held_name=OLDER, held_gen=4, version=3)
        rc, out = self.run_store(fake)
        self.assertEqual((rc, fake.held, fake.held_name, fake.seed, fake.version), (0, TOKEN, NAME, None, 4), out)
        self.assertEqual(fake.sent[0]["options"], {"cas": 3})

    def test_a_document_written_by_hand_is_never_written_over(self):
        # no name, a name not of the script's form, or no integer generation of 1 or more; this very token included
        for held, held_name, held_gen in (("f" * 40, None, None), ("f" * 40, "wbrr-1", 4), ("f" * 40, NEWER + "x", 4),
                                          ("f" * 40, "hand-made", 4), ("f" * 40, OLDER, None), ("f" * 40, OLDER, "4"),
                                          ("f" * 40, OLDER, 0), ("f" * 40, OLDER, True), (TOKEN, None, None),
                                          (TOKEN, NAME, None)):
            with self.subTest(same=held == TOKEN, held_name=held_name, held_gen=held_gen):
                fake = FakeCluster(held=held, held_name=held_name, held_gen=held_gen, version=3)
                rc, out = self.run_store(fake)
                self.assertEqual((rc, fake.sent, fake.held, fake.version), (1, [], held, 3), out)
                self.assertIsNotNone(fake.seed)
                self.assertIn(f"FAIL: {DATA_LINE} version 3 is not a document of this store's (a token, a token name of the seed script's and a generation, and nothing else): not "
                              "written, the seed stays", out)
                if held_name not in (None, NAME):
                    self.assertNotIn(held_name, out)

    def test_a_token_already_stored_is_not_written_again_and_its_seed_is_deleted(self):
        fake = FakeCluster(held=TOKEN, held_name=NAME, held_gen=5, version=4)
        rc, out = self.run_store(fake)
        self.assertEqual((rc, fake.sent, fake.seed, fake.version), (0, [], None, 4), out)
        self.assertIn(f"{DATA_LINE} version 4 already holds token {NAME}: not written again", out)

    def test_a_seed_never_replaces_a_token_of_the_same_or_a_later_generation(self):
        for held_gen in (6, 5):  # a later run's; the same generation
            with self.subTest(held_gen=held_gen):
                fake = FakeCluster(held="e" * 40, held_name=OLDER, held_gen=held_gen, version=2)
                rc, out = self.run_store(fake)
                self.assertEqual((rc, fake.sent, fake.held, fake.version), (1, [], "e" * 40, 2), out)
                self.assertIsNotNone(fake.seed)
                self.assertIn(f"holds token {OLDER} of generation {held_gen}, which is not earlier than the seed's 5: not "
                              "written, the seed stays", out)

    def test_a_deleted_or_destroyed_current_version_is_not_written_over_and_says_so(self):
        for destroyed, said in ((False, "deleted"), (True, "destroyed")):
            with self.subTest(said=said):
                fake = FakeCluster(deleted=(3, destroyed))
                rc, out = self.run_store(fake)
                self.assertEqual((rc, fake.sent), (1, []), out)
                self.assertIsNotNone(fake.seed)
                self.assertIn(f"FAIL: {DATA_LINE} version 3 is {said}: not written, the seed stays", out)

    def test_a_document_of_other_fields_or_with_more_fields_is_never_written_over(self):
        for doc in ({"notes": "managed manually"}, {}, {"token": "f" * 40, "name": OLDER, "generation": 4, "notes": "x"},
                    {"token": TOKEN, "name": NAME, "generation": 5, "owner": "someone"}):
            with self.subTest(doc=doc):
                fake = FakeCluster(held_doc=doc, version=3)
                rc, out = self.run_store(fake)
                self.assertEqual((rc, fake.sent, fake.version), (1, [], 3), out)
                self.assertIsNotNone(fake.seed)
                self.assertIn(f"FAIL: {DATA_LINE} version 3 is not a document of this store's (a token, a token name of the seed script's and a generation, and nothing else): not written, "
                              "the seed stays", out)

    def test_the_order_is_the_lock_generation_not_the_clock_in_the_names(self):
        # a later run on a host whose clock is behind: its name sorts earlier, its generation is later: written
        fake = FakeCluster(held="e" * 40, held_name=NEWER, held_gen=4, version=2)
        rc, out = self.run_store(fake)
        self.assertEqual((rc, fake.held, fake.held_name, fake.held_gen, fake.version), (0, TOKEN, NAME, 5, 3), out)
        # an earlier run's seed that lands late, its name sorting later: refused, the later run's token stays
        fake = FakeCluster(held="e" * 40, held_name=OLDER, held_gen=6, version=2, annotation=NEWER)
        rc, out = self.run_store(fake)
        self.assertEqual((rc, fake.sent, fake.held, fake.held_name, fake.held_gen), (1, [], "e" * 40, OLDER, 6), out)
        self.assertIsNotNone(fake.seed)

    def test_the_read_back_must_show_the_whole_document_as_the_seed_writes_it(self):
        # another write lands between the version read and the write, with this token but not the seed's name or
        # generation: the check-and-set write is refused, and the read-back does not count it as stored
        # each case differs from the seed's document in one thing: another token with the seed's name and generation;
        # no name or generation; another name; another generation, or one that is equal but no integer (a string, a
        # float, or JSON true, which Python takes as 1)
        for gen, doc in (("5", ("e" * 40, NAME, 5)), ("5", (TOKEN, None, None)), ("5", (TOKEN, NAME, None)),
                         ("5", (TOKEN, None, 5)), ("5", (TOKEN, OLDER, 5)), ("5", (TOKEN, NAME, 4)), ("5", (TOKEN, NAME, 6)),
                         ("5", (TOKEN, NAME, "5")), ("5", (TOKEN, NAME, 5.0)), ("1", (TOKEN, NAME, True))):
            with self.subTest(gen=gen, doc=doc):
                fake = FakeCluster(gen=gen, race=doc)
                rc, out = self.run_store(fake)
                self.assertEqual((rc, fake.versions, (fake.held, fake.held_name, fake.held_gen)), (1, 0, doc), out)
                self.assertIsNotNone(fake.seed)
                self.assertIn(f"FAIL: the read-back (HTTP 200) does not show token {NAME} with its name and generation "
                              f"{gen}", out)
                self.assertNotIn("stored:", out)
        fake = FakeCluster(race=(TOKEN, NAME, 5))  # the document this seed writes, by another run of the store: stored
        rc, out = self.run_store(fake)
        self.assertEqual((rc, fake.seed), (0, None), out)

    def test_a_seed_without_a_valid_generation_is_neither_checked_nor_written(self):
        for bad in (None, "", "0", "x", "05", "5\n", "1" * 19, "-5"):
            with self.subTest(bad=bad):
                fake = FakeCluster(gen=bad)
                rc, out = self.run_store(fake)
                self.assertEqual((rc, fake.forge_calls, self.logins(fake)), (1, [], []), out)
                self.assertIsNotNone(fake.seed)
                self.assertIn(f"FAIL: the seed of token {NAME} carries no valid generation: not written, the seed stays", out)
                self.assertIn(f"token {NAME}, generation <none valid>", out)

    def test_a_write_another_one_overtook_is_refused_and_the_seed_stays(self):
        fake = FakeCluster(held="f" * 40, held_name=OLDER, held_gen=4, version=1, race=True)
        rc, out = self.run_store(fake)
        self.assertEqual((rc, fake.held, fake.held_name, fake.held_gen), (1, "e" * 40, NEWER, 6), out)
        self.assertIsNotNone(fake.seed)
        self.assertIn(f"write {DATA_LINE} (check-and-set on version 1) -> HTTP 400", out)
        self.assertIn(f"does not show token {NAME} with its name and generation 5: the seed stays", out)

    def test_no_version_to_write_over_means_no_write(self):
        for read in ("denied", "garbled", "v-string", "v-bool"):
            with self.subTest(read=read):
                fake = FakeCluster(held="f" * 40, read=read)
                rc, out = self.run_store(fake)
                self.assertEqual((rc, fake.sent), (1, []), out)
                self.assertIsNotNone(fake.seed)
                self.assertIn(f"FAIL: {DATA_LINE} answered no version to write over: not written, the seed stays", out)

    def test_a_write_whose_answer_was_lost_is_found_by_the_read_back(self):
        fake = FakeCluster(write="lost")
        rc, out = self.run_store(fake)
        self.assertEqual((rc, fake.held, fake.seed), (0, TOKEN, None), out)
        self.assertIn(f"write {DATA_LINE} (check-and-set on version 0) -> HTTP 0\n", out)

    def test_a_write_that_did_not_land_keeps_the_seed(self):
        for write, held in (("denied", None), ("nocommit", None), ("denied", "f" * 40), ("denied", TOKEN[:-1] + "8")):
            with self.subTest(write=write, held=held):
                fake = FakeCluster(write=write, held=held, held_name=OLDER if held else None, held_gen=4 if held else None)
                rc, out = self.run_store(fake)
                self.assertEqual((rc, fake.held), (1, held), out)
                self.assertIsNotNone(fake.seed)
                self.assertIn(f"does not show token {NAME} with its name and generation 5: the seed stays, and the next "
                              "run checks it again", out)

    def test_a_read_back_refused_after_a_committed_write_keeps_the_seed_without_calling_it_unstored(self):
        fake = FakeCluster(read="after")
        rc, out = self.run_store(fake)
        self.assertEqual((rc, fake.held), (1, TOKEN), out)
        self.assertIsNotNone(fake.seed)
        self.assertIn(f"FAIL: the read-back (HTTP 403) does not show token {NAME}", out)
        self.assertNotIn("NOT stored", out)

    def test_a_token_a_check_refuses_is_not_written_and_the_seed_stays(self):
        repo = ("GET", "/repos/cchifor/workbricks")
        for name, forge in (
                ("push", {repo: (200, {"permissions": {"admin": False, "push": True, "pull": True}})}),
                ("admin", {repo: (200, {"permissions": {"admin": True, "push": False, "pull": True}})}),  # admin alone
                ("no pull", {repo: (200, {"permissions": {"admin": False, "push": False, "pull": False}})}),
                ("no permissions", {repo: (200, {})}),
                ("repo hidden", {repo: (404, {})}),
                ("ailab visible", {("GET", "/repos/cchifor/ailab"): (200, {})}),
                ("patch allowed", {("PATCH", "/repos/cchifor/workbricks"): (200, {})}),
                ("another repo listed", {("GET", "/repos/search?limit=50"): (200, {"data": [
                    {"full_name": "cchifor/workbricks"}, {"full_name": "cchifor/ailab"}]})}),
                ("user scope", {("GET", "/user"): (200, {})}),
                ("no runs", {("GET", "/repos/cchifor/workbricks/actions/runs?limit=1"): (403, {})}),
                ("no answer", {("GET", "/user"): (0, None)}),
                ("a 502", {("GET", "/repos/cchifor/workbricks/branches/main"): (502, None)})):
            with self.subTest(name):
                fake = FakeCluster(forge=forge)
                rc, out = self.run_store(fake)
                self.assertEqual((rc, self.logins(fake), self.writes(fake), fake.held), (1, [], [], None), out)
                self.assertIsNotNone(fake.seed)
                self.assertIn(f"FAIL: token {NAME} did not pass every check: not written, the seed stays", out)

    def test_a_token_that_is_not_a_gitea_token_is_not_checked_or_written(self):
        for bad in ("", "xyz", TOKEN.upper(), TOKEN + "0", TOKEN[:-1] + "\n", " " + TOKEN[1:]):
            with self.subTest(bad=bad):
                fake = FakeCluster(token=bad)
                rc, out = self.run_store(fake)
                self.assertEqual((rc, fake.forge_calls, self.logins(fake)), (1, [], []), out)
                self.assertIsNotNone(fake.seed)
                self.assertIn(f"FAIL: token {NAME} is not a Gitea token", out)

    def test_the_forge_is_reached_over_https_only(self):
        fake = FakeCluster()
        rc, out = self.run_store(fake, env={**self.env, "FORGE_URL": "http://gitea-http.gitea.svc:3000"})
        self.assertEqual((rc, fake.forge_calls, self.logins(fake)), (1, [], []), out)
        self.assertIsNotNone(fake.seed)

    def test_a_failed_login_keeps_the_seed(self):
        fake = FakeCluster(login=403)
        rc, out = self.run_store(fake)
        self.assertEqual((rc, self.writes(fake)), (1, []), out)
        self.assertIsNotNone(fake.seed)

    def test_a_stored_token_whose_seed_delete_fails_keeps_the_seed_for_the_next_run(self):
        fake = FakeCluster(delete=409)
        rc, out = self.run_store(fake)
        self.assertEqual((rc, fake.held), (1, TOKEN), out)
        self.assertIsNotNone(fake.seed)
        self.assertIn(f"stored: {DATA_LINE} holds token {NAME}", out)
        self.assertIn("delete the seed -> HTTP 409: not confirmed", out)

    def test_a_seed_that_names_no_token_is_neither_checked_nor_written_and_the_annotation_is_not_printed(self):
        for bad in ("evil\nstored: x", TOKEN, "wbrr-1-2", NAME + "x", ""):
            with self.subTest(bad=bad):
                fake = FakeCluster(annotation=bad)
                rc, out = self.run_store(fake)
                self.assertEqual((rc, fake.forge_calls, self.logins(fake)), (1, [], []), out)
                self.assertIn("token <no valid token name>", out)
                self.assertIn("FAIL: the seed names no valid token: not written, the seed stays", out)
                if bad:
                    self.assertNotIn(bad, out)

    def test_a_seed_older_than_an_hour_is_reported_while_it_stays(self):
        rc, out = self.run_store(FakeCluster(login=403), age=3700)
        self.assertEqual(rc, 1)
        self.assertIn("SEED OLDER THAN 1 HOUR", out)
        rc, out = self.run_store(FakeCluster(login=403), age=3500)
        self.assertNotIn("SEED OLDER THAN 1 HOUR", out)
        rc, out = self.run_store(FakeCluster(), age=3700)  # stored: the seed is gone
        self.assertEqual(rc, 0)
        self.assertNotIn("SEED OLDER THAN 1 HOUR", out)

    def test_http_answers_no_status_for_a_broken_answer(self):
        def serve(reply: bytes):
            srv = socket.socket()
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)

            def one_reply():
                conn, _ = srv.accept()
                conn.recv(65536)
                conn.sendall(reply)
                conn.close()
                srv.close()
            threading.Thread(target=one_reply, daemon=True).start()
            return f"http://127.0.0.1:{srv.getsockname()[1]}/x"
        no_proxy = {k: "" for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")}
        self.enterContext(mock.patch.dict(os.environ, {**no_proxy, "http_proxy": "http://127.0.0.1:9"}))  # never used
        for name, reply, want in (
                ("a status line that is not HTTP", b"garbage\r\n\r\n", 0),
                ("a body cut short", b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nshort", 0),
                ("an error with its body cut short", b"HTTP/1.1 503 X\r\nContent-Length: 100\r\n\r\nshort", 503),
                ("a redirect", b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:9/\r\nContent-Length: 0\r\n\r\n", 302)):
            with self.subTest(name):
                code, body = self.store.http(serve(reply))
                self.assertEqual(code, want)
        self.assertEqual(self.store.http("http://127.0.0.1:9/x")[0], 0)


FAKE_LEASE = r'''"""The fake kube-apiserver's Lease: create, or replace by resourceVersion. Prints the kind of write and the new
resourceVersion; exits 1 on a conflict. TAKEOVER_AFTER=K: after the K-th renewal someone else changes it."""
import json, os, sys

op, sent_path, state_path = sys.argv[1:4]
d = json.load(open(sent_path))
m, s = d["metadata"], d["spec"]
assert (d["apiVersion"], d["kind"], m["name"], m["namespace"]) == (
    "coordination.k8s.io/v1", "Lease", "workbricks-release-forge-seed-lock", "workbricks-release"), d
ann = m.get("annotations") or {}
assert sorted(ann) == sorted(["ailab.io/reader-id", "ailab.io/reader-created", "ailab.io/live-token",
                              "ailab.io/live-token-id", "ailab.io/generation"]), ann
assert s["acquireTime"] == s["renewTime"] and isinstance(s["leaseDurationSeconds"], int), s
new = {"holder": s["holderIdentity"], "renew": s["renewTime"], "dur": s["leaseDurationSeconds"], "ann": ann}
fake = os.environ["FAKE"]


def count(name):
    p = os.path.join(fake, name)
    n = int(open(p).read()) + 1 if os.path.exists(p) else 1
    open(p, "w").write(str(n))
    return n


if op == "create":
    assert "resourceVersion" not in m, m
    new["rv"], kind = 1, "lock-create"
else:
    old = json.load(open(state_path)) if os.path.exists(state_path) else None
    if old is None or m.get("resourceVersion") != str(old["rv"]) or os.environ.get("REPLACE", "ok") != "ok":
        sys.exit(1)
    new["rv"] = old["rv"] + 1
    if new["holder"] == "released":
        kind = "lock-release"
    elif new["holder"] != old["holder"]:
        assert old["holder"] == "released", ("a held lock was taken over", old)
        kind = "lock-take"
    elif ann["ailab.io/live-token"] != old["ann"]["ailab.io/live-token"]:
        kind = "record-token"
    elif ann["ailab.io/reader-id"] != old["ann"]["ailab.io/reader-id"]:
        kind = "record-account"
    else:
        kind = "renew"
    if kind == "record-token" and os.environ.get("RECORD_TOKEN_WRITE") == "fail":
        sys.exit(1)  # the record's write does not land


def unexpected(what):
    with open(os.path.join(fake, "log"), "a") as f:
        f.write(f"unexpected lease {what}\n")
    sys.exit(9)


gen = ann["ailab.io/generation"]
if op == "create":
    if gen != "1":
        unexpected(f"created with generation {gen!r}")
else:
    was = old["ann"].get("ailab.io/generation", "")
    if kind == "lock-take" and gen != str(int(was or 0) + 1):
        unexpected(f"taken with generation {gen!r} after {was!r}")
    if kind != "lock-take" and gen != was:
        unexpected(f"{kind} changed the generation {was!r} to {gen!r}")
json.dump(new, open(state_path, "w"))
answer = new["rv"]  # what this write's caller is told
if kind in ("renew", "record-account", "record-token"):
    if str(count("renewals")) == os.environ.get("TAKEOVER_AFTER"):
        new.update(rv=new["rv"] + 100, holder="20270101000000-99999999/elsewhere/1/1")
        json.dump(new, open(state_path, "w"))
print(kind, answer)
'''

FAKE_KUBECTL = r"""#!/usr/bin/env bash
# The fake kubectl: state in $FAKE/*. Logs every argv.
printf '%s\n' "$*" >> "$FAKE/argv"
[ "$1 $2" = "--context admin@ai" ] || { echo "wrong context: $*" >&2; exit 9; }
shift 2
a="$*"
py() { "$PYBIN" -c "$@"; }
inc() { local c; c=$(cat "$FAKE/$1" 2>/dev/null || echo 0); echo $((c + 1)) > "$FAKE/$1"; }
unexpected() { echo "unexpected $*" >> "$FAKE/log"; echo "unexpected $*" >&2; exit 9; }
# event E: counts it; KILL_AT=E:K blocks the K-th one (its effect has landed) until the test has killed the script
event() {
  inc "n-$1"
  [ "${KILL_AT:-}" = "$1:$(cat "$FAKE/n-$1")" ] || return 0
  touch "$FAKE/blocked"
  i=0; until [ -f "$FAKE/go" ]; do i=$((i + 1)); [ "$i" -lt 600 ] || break; sleep 0.1; done
  exit 143
}
# the store's order: it takes a seed only of a later generation than the document's (STORED_GEN: before the run)
later() {
  py 'import json,sys; s=json.load(open(sys.argv[1]))["metadata"]["annotations"]["ailab.io/generation"]
sys.exit(0 if int(s) > int(sys.argv[2]) else 1)' "$FAKE/applied.json" "$(cat "$FAKE/stored-gen" 2>/dev/null || echo "${STORED_GEN:-0}")"
}
# the store takes the seed: OpenBao holds its token
store_it() {
  py 'import json,sys; print(json.load(open(sys.argv[1]))["metadata"]["annotations"]["ailab.io/generation"], end="")' \
    "$FAKE/applied.json" > "$FAKE/stored-gen"
  py 'import json,sys; d=json.load(open(sys.argv[1])); print(d["data"]["token"], end="")' "$FAKE/applied.json" > "$FAKE/stored-b64"
  py 'import json,sys; d=json.load(open(sys.argv[1])); print(d["metadata"]["annotations"]["ailab.io/token-name"], end="")' \
    "$FAKE/applied.json" > "$FAKE/stored-name"
  rm -f "$FAKE/seed" "$FAKE/syncpolls"
}
for v in T B64 BSUM SEED_JSON OUT HELPER; do [ -z "$(eval "echo \${$v+x}")" ] || unexpected "$v in kubectl's environment"; done
case $a in
  "-n gitea exec -i gitea-0 -c gitea -- sh -s -- workbricks-release-reader "*)
    cat > "$FAKE/helper.sh"; echo "helper" >> "$FAKE/log"
    set -- ${a#*-- sh -s -- }; printf '%s\n' "$@" > "$FAKE/helper-args"
    jn=$2 nn=$3
    echo "$jn" >> "$FAKE/tokens"; echo "$jn" >> "$FAKE/made"
    event helper # killed here: its helper token is left, and nothing else is deleted
    echo "helper: $jn minted (write:user)"
    case ${HELPER_RC:-ok} in
      ok) echo "helper: account: login ok, is_admin false, restricted true, email ok, source_id 0 (a local account)"
        grep -vxF -e "$jn" -e "$nn" "$FAKE/tokens" | while read -r t; do echo "helper: token 1 ($t), deleted"; done
        grep -qxF "$nn" "$FAKE/tokens" && echo "$nn" > "$FAKE/tokens"
        echo "helper: $jn deleted, and it answers 401"
        echo "${ACCOUNT_LINE-account: 7 2027-01-01T10:00:00Z}"
        kl=${KEPT_LINE-kept: 42 NN}; echo "${kl//NN/$nn}" ;; # NN: the new token's name
      124|1) [ -z "${HANG:-}" ] || echo "sh -s -- workbricks-release-reader $jn $nn" > "$FAKE/running"; exit "$HELPER_RC" ;;
      *) grep -vxF "$jn" "$FAKE/tokens" > "$FAKE/tokens.n"; mv "$FAKE/tokens.n" "$FAKE/tokens"
        echo "helper: stopped"; exit "$HELPER_RC" ;;
    esac
    exit 0 ;;
  "-n gitea exec gitea-0 -c gitea -- timeout 20 gitea admin user generate-access-token --username workbricks-release-reader --token-name "*" --scopes read:repository --raw")
    n=${a#*--token-name }; n=${n%% *}
    echo "mint" >> "$FAKE/log"
    case ${MINT_RC:-0} in 0|124) echo "$n" >> "$FAKE/tokens"; echo "$n" >> "$FAKE/made" ;; esac
    event mint
    if [ "${MINT_RC:-0}" != 0 ] && [ -n "${HANG:-}" ]; then echo "gitea admin user generate-access-token --token-name $n" > "$FAKE/running"; fi
    [ "${MINT_RC:-0}" = 0 ] || exit "$MINT_RC"
    printf '%s\n' "${MINT_VALUE:-$TOKEN_VALUE}" ;;
  "-n gitea exec gitea-0 -c gitea -- sh -c for f in /proc/"*)
    [ "${QUIET:-ok}" != down ] || exit 1
    echo "/usr/local/bin/gitea -c /data/gitea/conf/app.ini web"
    [ "${QUIET:-ok}" != unreadable ] || echo unreadable-process
    [ -f "$FAKE/running" ] && cat "$FAKE/running"
    [ "${QUIET:-ok}" = cut ] || echo end-of-list ;;
  "-n gitea exec gitea-0 -c gitea -- sh -c for t in "*) [ "${TOOLS:-ok}" = ok ] || echo curl
    echo "now $(( $(date -u +%s) - ${SKEW:-0} ))" ;;
  *"exec gitea-0 -c gitea -- gitea "*) g=${a#*-- gitea }
    case $g in
      "admin user create --help") [ "${HELP:-new}" = new ] && echo "  --restricted  make a restricted user"; exit 0 ;;
      "admin user list") [ "${LIST:-up}" = up ] || exit 1
        echo "ID   Username   Email   IsActive IsAdmin 2FA   Type"; echo "1 chifor c@x true true false User"
        row=${READER_ROW:-7 workbricks-release-reader workbricks-release-reader@noreply.git.chifor.me true false false User}
        [ -z "${ROW_AFTER_MINT:-}" ] || [ ! -f "$FAKE/n-mint" ] || row=$ROW_AFTER_MINT # the account, once the mint ran
        if [ -f "$FAKE/user" ]; then echo "$row"; [ "${TWICE:-}" = yes ] && echo "$row"; fi; exit 0 ;;
      "admin user create --username workbricks-release-reader --email workbricks-release-reader@noreply.git.chifor.me --random-password --must-change-password=false --restricted")
        echo "create-user" >> "$FAKE/log"
        [ "${CREATE:-ok}" = fail ] && exit 1; touch "$FAKE/user"
        [ "${CREATE:-ok}" = commitfail ] && exit 1 # the user is made, and the create answers 1
        event create-user
        echo "generated random password is 'pw-Secret-9'" ;;
      *) unexpected "gitea $g" ;;
    esac ;;
  "-n gitea get pod "*) echo "pod/gitea-0" ;;
  "-n gitea get endpoints gitea-tls -o jsonpath="*) [ "${TLS:-up}" = up ] && printf '10.244.1.7'; exit 0 ;;
  "-n workbricks-release get secret workbricks-release-forge-seed --ignore-not-found -o name")
    [ -f "$FAKE/seed" ] || exit 0
    inc polls; event seedpoll
    if [ "${VERDICT:-stored}" = stored ] && [ "$(cat "$FAKE/polls")" -ge "${STORE_AFTER:-2}" ] && later; then
      store_it; exit 0
    fi
    echo "secret/workbricks-release-forge-seed" ;;
  "-n workbricks-release get secret workbricks-release-forge -o jsonpath={.data.token}")
    [ "${SYNC:-yes}" != fail ] || exit 1
    inc syncpolls; event syncpoll
    if [ "${SYNC:-yes}" = yes ] && [ -f "$FAKE/stored-b64" ] && [ "$(cat "$FAKE/syncpolls")" -ge "${SYNC_AFTER:-1}" ]; then
      cp "$FAKE/stored-b64" "$FAKE/live-b64"; cp "$FAKE/stored-name" "$FAKE/live-name"
    fi
    [ -f "$FAKE/live-b64" ] || exit 1
    cat "$FAKE/live-b64" ;;
  "-n workbricks-release get pods -l app.kubernetes.io/name=workbricks-image-signer -o jsonpath="*)
    inc signerpolls; event signerpoll
    [ "$(cat "$FAKE/signerpolls")" -le "${SIGNER_BUSY:-0}" ] && echo "${SIGNER_PHASE:-Running}"
    echo Succeeded ;;
  "-n openbao get cronjob workbricks-release-forge-store "*) [ "${CRON:-ok}" != missing ] || exit 1
    [ "${CRON:-ok}" = suspended ] && echo true || echo false ;;
  "-n workbricks-release get role,rolebinding workbricks-release-forge-store -o name")
    echo role.rbac.authorization.k8s.io/workbricks-release-forge-store
    [ "${RBAC:-ok}" = half ] || echo rolebinding.rbac.authorization.k8s.io/workbricks-release-forge-store ;;
  "-n openbao get configmap openbao-workbricks-c1-provision-script "*) printf '%s' "$(cat "$FAKE/provision.sh")" ;;
  "-n openbao get job openbao-workbricks-c1-provision "*) printf '%s %s' "${JOB_HASH:-$(cat "$FAKE/hash")}" "${JOB_OK-1}" ;;
  "-n workbricks-release get lease workbricks-release-forge-seed-lock --ignore-not-found -o jsonpath="*)
    [ "${LEASEGET:-up}" = up ] || exit 1
    [ -f "$FAKE/lease" ] || exit 0
    # kubectl's jsonpath, as asked: each {.field} in turn, "|" between them; a field it does not know is a failure
    py 'import json,re,sys; d=json.load(open(sys.argv[1])); a=d["ann"]; out=[]
top = {"metadata.resourceVersion": str(d["rv"]), "spec.holderIdentity": d["holder"], "spec.renewTime": d["renew"]}
for part in sys.argv[2].split("|"):
    m = re.fullmatch(r"\{\.(metadata\.resourceVersion|spec\.holderIdentity|spec\.renewTime|metadata\.annotations\.ailab\\\.io/([a-z-]+))\}", part)
    if not m:
        sys.exit(f"jsonpath {part!r}")
    out.append(a.get("ailab.io/" + m.group(2), "") if m.group(2) else top[m.group(1)])
print("|".join(out), end="")' "$FAKE/lease" "${a#*-o jsonpath=}" || unexpected "lease jsonpath" ;;
  "create -f - -o jsonpath={.metadata.resourceVersion}")
    cat > "$FAKE/sent.json"
    [ "${LEASE_CREATE:-ok}" = fail ] && exit 1 # the call failed, and nothing landed
    if [ -n "${LEASE_RACE:-}" ] && [ ! -f "$FAKE/lease" ]; then # another run creates it first
      printf '%s' '{"rv": 1, "holder": "20270101000000-99999999/elsewhere/1/1", "renew": "2027-01-01T00:00:00.000000Z", "dur": 3600, "ann": {"ailab.io/reader-id": "", "ailab.io/reader-created": "", "ailab.io/live-token": "", "ailab.io/live-token-id": "", "ailab.io/generation": "1"}}' > "$FAKE/lease"
    fi
    [ "${LEASE_RACE:-}" = noisy ] && { printf 7; exit 1; } # an answer on stdout, and a failure
    [ -f "$FAKE/lease" ] &&
      { echo 'Error from server (AlreadyExists): leases.coordination.k8s.io "x" already exists' >&2; exit 1; }
    r=$("$PYBIN" "$FAKE_BIN/lease.py" create "$FAKE/sent.json" "$FAKE/lease") || exit 9
    set -- $r; echo "$1" >> "$FAKE/log"; event "$1"
    [ "${TAKE_ANSWER:-}" = lost ] && exit 1 # it landed, and its answer is lost
    printf '%s' "$2" ;;
  "replace -f - -o jsonpath={.metadata.resourceVersion}"|"replace -f - -o name")
    cat > "$FAKE/sent.json"
    r=$("$PYBIN" "$FAKE_BIN/lease.py" replace "$FAKE/sent.json" "$FAKE/lease") ||
      { echo 'Error from server (Conflict): the object has been modified' >&2; exit 1; }
    set -- $r
    case $1 in renew) ;; *) echo "$1" >> "$FAKE/log" ;; esac
    event "$1"
    [ "$1" = lock-take ] && [ "${TAKE_ANSWER:-}" = lost ] && exit 1 # it landed, and its answer is lost
    case $a in *jsonpath*) printf '%s' "$2" ;; *) echo "lease.coordination.k8s.io/workbricks-release-forge-seed-lock" ;; esac ;;
  "apply --server-side --force-conflicts --field-manager=workbricks-release-reader-seed -f - -o name")
    cat > "$FAKE/applied.json"; echo "seed" >> "$FAKE/log"
    py 'import json,sys; s=json.load(open(sys.argv[1]))["metadata"]["annotations"]; g=json.load(open(sys.argv[2]))["ann"]["ailab.io/generation"]
sys.exit(0 if list(s) == ["ailab.io/token-name", "ailab.io/generation"] and g != "" and s["ailab.io/generation"] == g else 1)' \
      "$FAKE/applied.json" "$FAKE/lease" || unexpected "a seed whose generation is not the lock's"
    b64=$(py 'import json,sys; print(json.load(open(sys.argv[1]))["data"]["token"], end="")' "$FAKE/applied.json")
    [ "${SEEDAPPLY:-ok}" = fail ] && { echo "Error from server (Forbidden): data.token=$b64 ${b64:0:12} ${b64:4:12}" >&2; exit 1; }
    touch "$FAKE/seed"; rm -f "$FAKE/polls"
    event seed
    [ "${SEEDAPPLY:-ok}" = timeout ] && exit 124
    echo "secret/workbricks-release-forge-seed" ;;
  *) unexpected "kubectl $a" ;;
esac
exit 0
"""

FAKE_GIT = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE/argv"
case "$*" in
  "rev-parse HEAD") [ "${GIT:-ok}" = ok ] || exit 128; echo fedcba9876543210fedcba9876543210fedc0000 ;;
  "status --porcelain --untracked-files=no") [ "${GIT:-ok}" = ok ] || exit 128
    [ "${DIRTY:-}" = yes ] && echo " M scripts/workbricks-release-reader-seed.sh"; exit 0 ;;
  *) echo "unexpected git $*" >&2; exit 9 ;;
esac
"""

FAKE_OWNER_OP = r"""#!/usr/bin/env bash
echo "grant" >> "$FAKE/log"
if [ "${KILL_AT:-}" = grant:1 ]; then
  touch "$FAKE/blocked"; i=0; until [ -f "$FAKE/go" ]; do i=$((i + 1)); [ "$i" -lt 600 ] || break; sleep 0.1; done; exit 143
fi
exit "${GRANT_RC:-0}"
"""

FAKE_GATE = r"""import os, sys
with open(os.path.join(os.environ["FAKE"], "gate-argv"), "w") as f:
    f.write(" ".join(sys.argv[1:]))
rc = int(os.environ.get("GATE_RC", "0"))
print("OK" if rc == 0 else "unsigned-digest: skip, not pass")
sys.exit(rc)
"""


class FakesNotFirst(RuntimeError):
    pass


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")


class SeedScript(unittest.TestCase):
    """The operator's script in a copy of the tree, with fake kubectl, git, live gate and gitea-owner-op.sh. The helper's
    exec is faked here (what it prints and its exit code); RealGitea runs the helper itself."""

    OLD, OLD_HELPER, CREATED = OLDER, "wbrh-20261231000000-00000002", "2027-01-01T10:00:00Z"
    U, EMAIL = "workbricks-release-reader", "workbricks-release-reader@noreply.git.chifor.me"

    @classmethod
    def setUpClass(cls):
        missing = [t for t in ("bash", "timeout", "base64", "sha256sum", "od", "date") if not shutil.which(t)]
        if missing:  # a failure, not a skip
            raise AssertionError(f"the seed script's tests need these on PATH: {', '.join(missing)}")
        probe = subprocess.run([BASH, "-c", "hostname | tr -cd 'A-Za-z0-9.-' | cut -c1-63"], capture_output=True,
                               text=True, timeout=30)
        cls.host = probe.stdout.strip()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        tree = self.tmp / "tree"
        (tree / "scripts/owner-ops").mkdir(parents=True)
        (tree / PurePosixPath(GATE).parent).mkdir(parents=True)
        shutil.copy(SCRIPT, tree / "scripts" / SCRIPT.name)
        (tree / "scripts/owner-ops/workbricks-release-reader.ops").write_text("# preset\n")
        (tree / "scripts/gitea-owner-op.sh").write_text(FAKE_OWNER_OP, newline="\n")
        (tree / GATE).write_text(FAKE_GATE, newline="\n")
        self.tree, self.fake, self.bin = tree, self.tmp / "state", self.tmp / "bin"
        self.fake.mkdir()
        self.bin.mkdir()
        for name, body in (("kubectl", FAKE_KUBECTL), ("git", FAKE_GIT), ("curl", "#!/usr/bin/env bash\nexit 9\n")):
            (self.bin / name).write_text(body, newline="\n")
            (self.bin / name).chmod(0o755)
        (self.bin / "lease.py").write_text(FAKE_LEASE, newline="\n")
        live = "set -e\nwrite_role workbricks-release-forge-store workbricks-release-forge-store openbao x\n"
        (self.fake / "provision.sh").write_text(live, newline="\n")
        (self.fake / "hash").write_text(hashlib.sha256((live.rstrip("\n") + "\n").encode()).hexdigest()[:12])

    def env(self, **extra):
        e = dict(os.environ)
        e["PATH"] = str(self.bin) + os.pathsep + e["PATH"]
        e.update({"FAKE": str(self.fake).replace("\\", "/"), "FAKE_BIN": str(self.bin).replace("\\", "/"),
                  "TOKEN_VALUE": TOKEN, "PYBIN": sys.executable.replace("\\", "/"), "SEED_POLL_SECONDS": "1",
                  "SEED_WAIT_SECONDS": "20", "SEED_QUIET_SECONDS": "2", "KUBECONFIG": str(self.tmp / "no-such-kubeconfig")})
        for proxy in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            e[proxy] = "http://127.0.0.1:9"
        e.pop("NO_PROXY", None)
        e.pop("no_proxy", None)
        e.update(extra)
        return e

    def assert_fakes_first(self, env):
        """Abort unless every tool the script can reach the cluster or the forge with is a fake."""
        probe = ('for t in kubectl git curl; do p=$(command -v "$t") || p="<none>"; '
                 'if command -v cygpath >/dev/null 2>&1 && [ "$p" != "<none>" ]; then p=$(cygpath -m "$p"); fi; '
                 'echo "$t=$p"; done')
        out = subprocess.run([BASH, "-c", probe], capture_output=True, text=True, env=env, timeout=30).stdout
        tools = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        want = os.path.normcase(os.path.normpath(self.bin))
        for t in ("kubectl", "git", "curl"):
            got = tools.get(t, "<none>")
            if got == "<none>" or os.path.normcase(os.path.normpath(os.path.dirname(got))) != want:
                raise FakesNotFirst(f"{t} resolves to {got}, not the fake in {self.bin}: refusing to run the script")

    def script_argv(self, *args):
        return [BASH, str(self.tree / "scripts" / SCRIPT.name).replace("\\", "/"), *args]

    def check_out(self, out):
        argv = (self.fake / "argv").read_text() if (self.fake / "argv").exists() else ""
        b = b64(TOKEN)
        for secret in (TOKEN, TOKEN[-8:], TOKEN[:8], b, b[:12], b[4:16], "pw-Secret-9"):
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, argv)
        self.assertNotIn("Error from server", out)
        self.assertNotIn("token: ", out)
        log = self.log()
        self.assertFalse([ln for ln in log if ln.startswith("unexpected")], out)
        return log

    def run_script(self, *args, **extra):
        env = self.env(**extra)
        self.assert_fakes_first(env)
        r = subprocess.run(self.script_argv(*args), capture_output=True, text=True, timeout=240, env=env)
        out = r.stdout + r.stderr
        return r.returncode, out, self.check_out(out)

    def log(self) -> list[str]:
        p = self.fake / "log"
        return p.read_text().split("\n")[:-1] if p.exists() else []

    def reset(self):
        for f in self.fake.iterdir():
            if f.name not in ("provision.sh", "hash"):
                f.unlink()

    # -- the fake cluster's state ----------------------------------------------------------------------------------
    def applied(self) -> dict:
        return json.loads((self.fake / "applied.json").read_text())

    def lease(self) -> dict:
        return json.loads((self.fake / "lease").read_text())

    def write_lease(self, holder="released", renew=EPOCH, rv=5, dur=1, **ann):
        full = {**{k: "" for k in ANN}, "ailab.io/generation": "3"}  # a Lease has a generation from its first take
        full.update({("ailab.io/generation" if k == "generation" else
                      k.replace("_", "-").replace("reader-", "ailab.io/reader-").replace("live-", "ailab.io/live-")): v
                     for k, v in ann.items()})
        (self.fake / "lease").write_text(json.dumps({"rv": rv, "holder": holder, "renew": renew, "dur": dur, "ann": full}))

    def tokens(self) -> list[str]:
        p = self.fake / "tokens"
        return p.read_text().split() if p.exists() else []

    def live(self) -> str:
        p = self.fake / "live-name"
        return p.read_text() if p.exists() else ""

    def rerun_state(self):
        """The reader exists and is recorded; its live token is OLD, and a helper token an interrupted run left."""
        (self.fake / "user").touch()
        (self.fake / "tokens").write_text(f"{self.OLD}\n{self.OLD_HELPER}\n")
        (self.fake / "live-b64").write_text(b64("f" * 40))
        (self.fake / "live-name").write_text(self.OLD)
        self.write_lease(reader_id="7", reader_created=self.CREATED, live_token=self.OLD, live_token_id="3", generation="4")

    def assert_released(self):
        lease = self.lease()
        self.assertEqual((lease["holder"], lease["renew"], lease["dur"]), ("released", EPOCH, 1), lease)

    # -- the tests -------------------------------------------------------------------------------------------------
    def test_the_dry_run_checks_and_writes_nothing(self):
        rc, out, log = self.run_script()
        self.assertEqual((rc, log), (0, []), out)
        self.assertIn("DRY RUN: every check holds", out)
        self.assertEqual((self.fake / "gate-argv").read_text(),
                         "--context admin@ai --revision fedcba9876543210fedcba9876543210fedc0000 "
                         "--require-pass unsigned-digest,statefulset-unsigned,daemonset-unsigned")
        self.assertFalse((self.fake / "lease").exists())
        self.rerun_state()
        rc, out, log = self.run_script()
        self.assertEqual((rc, log), (0, []), out)
        self.assertIn(f"Gitea user {self.U}: id 7; record: id 7, created {self.CREATED}, token {self.OLD}", out)

    def test_it_refuses_before_any_write(self):
        row = f"7 {self.U} {self.EMAIL} true false false User"
        held = lambda renew: {"holder": f"20270101000000-00000000/{self.host}/999999/1", "renew": renew}
        for state, env, said in (
                ("first", {"GATE_RC": "1"}, "the live signature refusal is not proven"),
                ("first", {"GIT": "broken"}, "not a git checkout"),
                ("first", {"DIRTY": "yes"}, "the checkout has local changes"),
                ("first", {"TLS": "down"}, "Service gitea/gitea-tls, which the store checks a token through) has no ready address"),
                ("first", {"CRON": "missing"}, "is missing"),
                ("first", {"CRON": "suspended"}, "is suspended"),
                ("first", {"RBAC": "half"}, "1 of 2"),
                ("first", {"JOB_HASH": "000000000000"}, "has not succeeded with the live script"),
                ("first", {"JOB_OK": ""}, "has not succeeded with the live script"),
                ("first", {"TOOLS": "missing"}, "lacks a tool the helper needs: curl"),
                ("first", {"SKEW": "40"}, "s off this workstation's (at most 10)"),  # 40 s, give or take the second
                ("first", {"SKEW": "-40"}, "s off this workstation's (at most 10)"),
                ("first", {"LIST": "down"}, "the Gitea user list cannot be read"),
                ("first", {"HELP": "old"}, "has no --restricted"),
                ("first", {"LEASEGET": "down"}, "cannot be read"),
                ("first", {"SEED_WAIT_SECONDS": "2701"}, "at most 2700"),
                ("first", {"SEED_QUIET_SECONDS": "0"}, "SEED_QUIET_SECONDS must be"),
                (held(iso(time.time() - 60)), {}, "is held by 20270101000000-00000000/"),
                (held("2026-12-31T00:00:00.000000Z"), {}, "it is never taken over"),  # expired: still refused
                ({"reader_id": "x"}, {}, "or its record is not this script's"),
                ({"reader_id": "0"}, {}, "or its record is not this script's"),
                ({"live_token": "wbrr-1"}, {}, "or its record is not this script's"),
                ({"generation": ""}, {}, "or its record is not this script's"),  # a Lease without one
                ({"generation": "0"}, {}, "or its record is not this script's"),
                ({"generation": "x1"}, {}, "or its record is not this script's"),
                ({"generation": "1" * 18}, {}, "or its record is not this script's"),
                # a record that is not whole: none, the id alone, or all four
                ({"reader_created": "2027-01-01T10:00:00Z"}, {}, "or its record is not this script's"),
                ({"live_token": NAME, "live_token_id": "3"}, {}, "or its record is not this script's"),
                ({"reader_id": "7", "live_token": NAME, "live_token_id": "3"}, {}, "or its record is not this script's"),
                ({"reader_id": "7", "reader_created": "2027-01-01T10:00:00Z", "live_token": NAME}, {},
                 "or its record is not this script's"),
                ({"reader_id": "7", "reader_created": "2027-01-01T10:00:00Z"}, {}, "or its record is not this script's"),
                ("adopt", {}, "user workbricks-release-reader exists, and the record on the lock names no account"),
                ("first", {"SEED_KUBECTL_TIMEOUT": "121"}, "SEED_KUBECTL_TIMEOUT must be 1..120 seconds"),
                ("rerun", {"READER_ROW": row.replace(self.EMAIL, "x@example.com")}, "another email;"),
                ("rerun", {"READER_ROW": row.replace("true false false", "false false false")}, "not active;"),
                ("rerun", {"READER_ROW": row.replace("true false false", "true true false")}, "an admin"),
                ("rerun", {"READER_ROW": row.replace("true false false", "true false true")}, "2FA"),
                ("rerun", {"READER_ROW": row.replace("User", "Bot")}, "not type User;"),
                ("rerun", {"READER_ROW": row.replace(" User", "")}, "its row is not 7 columns;"),
                ("rerun", {"READER_ROW": row.replace("7 ", "8 ", 1)}, "its id is not the recorded 7 (the account was replaced)"),
                ("rerun", {"TWICE": "yes"}, "lists workbricks-release-reader twice"),
                ("gone", {}, "is gone, and the record on the lock names id 7")):
            with self.subTest(said=said, env=env):
                self.reset()
                if state == "rerun":
                    self.rerun_state()
                elif state == "gone":
                    self.rerun_state()
                    (self.fake / "user").unlink()
                elif state == "adopt":  # an account there already, with no record: not the script's own
                    (self.fake / "user").touch()
                elif isinstance(state, dict) and "holder" in state:
                    self.rerun_state()
                    self.write_lease(holder=state["holder"], renew=state["renew"], dur=3600, reader_id="7")
                elif isinstance(state, dict):
                    self.write_lease(**state)
                before = (self.fake / "lease").read_text() if (self.fake / "lease").exists() else None
                rc, out, log = self.run_script("--execute", **env)
                self.assertEqual((rc, log), (2, []), out)
                self.assertIn(said, out)
                self.assertIn("REFUSED", out)
                after = (self.fake / "lease").read_text() if (self.fake / "lease").exists() else None
                self.assertEqual(after, before)

    def test_the_first_run_records_the_reader_mints_first_and_deletes_nothing_before_the_sync(self):
        rc, out, log = self.run_script("--execute", STORE_AFTER="3")
        self.assertEqual(rc, 0, out)
        self.assertEqual(log, ["lock-create", "create-user", "record-account", "grant", "mint", "seed", "helper",
                               "record-token", "lock-release"])
        seed = self.applied()
        name = seed["metadata"]["annotations"]["ailab.io/token-name"]
        self.assertRegex(name, r"^wbrr-\d{14}-[0-9a-f]{8}$")
        helper_name = "wbrh-" + name[5:]
        args = (self.fake / "helper-args").read_text().split()
        self.assertEqual(args[:4], [self.U, helper_name, name, self.EMAIL])
        self.assertLessEqual(abs(int(args[4]) - 150 - datetime.now(timezone.utc).timestamp()), 60)
        self.assertEqual(args[5:], ["7", "-", "-"])  # the recorded id; no created time nor predecessor yet
        self.assertEqual((self.fake / "helper.sh").read_text().rstrip("\n"), helper_source())
        self.assertEqual(base64.b64decode(seed["data"]["token"]).decode(), TOKEN)
        self.assertEqual(list(seed["data"]), ["token"])
        self.assertEqual(seed["metadata"]["labels"]["velero.io/exclude-from-backup"], "true")
        self.assertEqual((seed["kind"], seed["type"], seed["metadata"]["name"], seed["metadata"]["namespace"]),
                         ("Secret", "Opaque", SEED, NS))
        self.assertEqual((self.tokens(), self.live()), ([name], name))
        self.assert_released()
        self.assertEqual(self.lease()["ann"], {"ailab.io/reader-id": "7", "ailab.io/reader-created": self.CREATED,
                                               "ailab.io/live-token": name, "ailab.io/live-token-id": "42",
                                               "ailab.io/generation": "1"})
        self.assertEqual(seed["metadata"]["annotations"], {"ailab.io/token-name": name, "ailab.io/generation": "1"})
        self.assertRegex(out, r"1\. lock \S+ taken by run \S+ \(holder \S+\), generation 1\n")
        run = name[5:]
        for said in (f"1. lock {NS}/{LOCK} taken by run {run} (holder {run}/{self.host}/",
                     f"2. user {self.U} (id 7; active, not an admin, no 2FA, type User) is recorded on the lock",
                     f"4. read token {name} minted (read:repository; Gitea's tokens do not expire)",
                     f"6. the store took the seed: token {name} is stored", f"6. Secret {NS}/workbricks-release-forge holds token {name}",
                     "6. no signer pod is Pending or Running", f"7. the last step: helper token {helper_name}",
                     f"8. the record on the lock: the reader id 7, created {self.CREATED}; the signer's token {name} (id 42)",
                     "DONE."):
            self.assertIn(said, out)
        self.assertLess(out.index("4. read token"), out.index("7. the last step"))

    def test_a_rerun_keeps_the_signers_token_until_the_new_one_is_synced_then_leaves_only_it(self):
        self.rerun_state()
        rc, out, log = self.run_script("--execute", SYNC_AFTER="3", SIGNER_BUSY="2")
        self.assertEqual(rc, 0, out)
        self.assertEqual(log, ["lock-take", "grant", "mint", "seed", "helper", "record-token", "lock-release"])
        name = self.applied()["metadata"]["annotations"]["ailab.io/token-name"]
        args = (self.fake / "helper-args").read_text().split()
        self.assertEqual(args[5:], ["7", self.CREATED, self.OLD])
        self.assertEqual((self.tokens(), self.live()), ([name], name))
        self.assertEqual(int((self.fake / "syncpolls").read_text()), 3)
        self.assertEqual(int((self.fake / "signerpolls").read_text()), 3)
        self.assertEqual(self.lease()["ann"], {"ailab.io/reader-id": "7", "ailab.io/reader-created": self.CREATED,
                                               "ailab.io/live-token": name, "ailab.io/live-token-id": "42",
                                               "ailab.io/generation": "5"})  # the take counted 4 up to 5
        self.assertEqual(self.applied()["metadata"]["annotations"]["ailab.io/generation"], "5")
        self.assert_released()

    def test_an_account_line_that_is_not_the_recorded_one_records_nothing(self):
        for env in (*({"ACCOUNT_LINE": line} for line in ("account: 8 2027-01-01T10:00:00Z", "account: 7 2027-01-01T11:00:00Z",
                                                          "account: 7", "", "account: 7 bad;time")),
                    *({"KEPT_LINE": line} for line in ("kept: 42 wbrr-20270101000000-00000000", "kept: x NN", "kept: NN",
                                                       "kept: 42", ""))):  # NN: the fake puts the new token's name
            with self.subTest(env=env):
                self.reset()
                self.rerun_state()
                rc, out, log = self.run_script("--execute", **env)
                self.assertEqual(rc, 3, out)
                self.assertIn("the last step handed over no account or token line", out)
                self.assertEqual(self.lease()["ann"]["ailab.io/live-token"], self.OLD)

    def test_its_variables_never_reach_a_childs_environment(self):
        rc, out, log = self.run_script("--execute", T="x", B64="x", BSUM="x", SEED_JSON="x", OUT="x", HELPER="x")
        self.assertEqual((rc, log[-1]), (0, "lock-release"), out)

    def test_a_lock_another_run_takes_meanwhile_stops_this_one_before_any_write(self):
        for race in ("yes", "noisy"):
            self.reset()
            rc, out, log = self.run_script("--execute", LEASE_RACE=race)
            self.assertEqual((rc, log), (2, []), out)
            self.assertIn("was not taken", out)

    def test_a_take_that_did_not_answer_is_resolved_by_the_lock(self):
        # it landed, and its answer is lost: the lock names this run, and the run goes on
        for state in ("first", "rerun"):
            with self.subTest(state=state):
                self.reset()
                if state == "rerun":
                    self.rerun_state()
                rc, out, log = self.run_script("--execute", TAKE_ANSWER="lost")
                self.assertEqual((rc, log[-1]), (0, "lock-release"), out)
                self.assertIn("the take did not answer (1), and the lock is this run's", out)
                self.assertIn("DONE.", out)
        # it failed with the lock as it was read (a replace; a create): it may still land, so exit 4, nothing released
        for state, env in (("rerun", {"REPLACE": "conflict"}), ("first", {"LEASE_CREATE": "fail"})):
            with self.subTest(state=state, env=env):
                self.reset()
                if state == "rerun":
                    self.rerun_state()
                before = self.lease() if state == "rerun" else None
                rc, out, log = self.run_script("--execute", **env)
                self.assertEqual((rc, log), (4, []), out)
                self.assertIn("LOCK MAY BE HELD: the take of", out)
                self.assertIn("and may still land", out)
                self.assertEqual(self.lease() if state == "rerun" else (self.fake / "lease").exists(),
                                 before if state == "rerun" else False)

    @unittest.skipIf(os.name == "nt", "a TERM that runs the trap needs POSIX signals")
    def test_a_take_cut_short_by_a_signal_is_released_when_it_landed(self):
        for state, at in (("rerun", "lock-take:1"), ("first", "lock-create:1")):
            with self.subTest(state=state):
                self.reset()
                if state == "rerun":
                    self.rerun_state()
                env = self.env(KILL_AT=at)
                p = subprocess.Popen(self.script_argv("--execute"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     env=env)
                end = time.time() + 120
                while not (self.fake / "blocked").exists():
                    if p.poll() is not None or time.time() > end:
                        p.kill()
                        self.fail(f"the run never reached {at}: {p.communicate()[0].decode()}")
                    time.sleep(0.05)
                p.send_signal(signal.SIGTERM)  # the trap runs once the blocked call returns
                (self.fake / "go").touch()
                out = p.communicate(timeout=120)[0].decode()
                for f in ("blocked", "go"):
                    (self.fake / f).unlink(missing_ok=True)
                self.assertEqual((p.returncode, self.log()[-1]), (130, "lock-release"), out)
                self.assertEqual(self.lease()["holder"], "released")
                self.assertNotIn("grant", self.log())

    def test_a_run_whose_lock_changed_makes_no_further_change_and_claims_nothing(self):
        for after, done, stopped in (
                (1, ["lock-take", "grant"], "stopped before the mint"),
                (2, ["lock-take", "grant", "mint"], "stopped before the seed"),
                (3, ["lock-take", "grant", "mint", "seed"], "stopped before a poll of the wait"),
                (7, ["lock-take", "grant", "mint", "seed"], "stopped before the last step"),
                (8, ["lock-take", "grant", "mint", "seed", "helper"], "stopped before the record of the new token")):
            with self.subTest(after=after):
                self.reset()
                self.rerun_state()
                rc, out, log = self.run_script("--execute", TAKEOVER_AFTER=str(after))
                self.assertEqual((rc, log), (3, done), out)
                self.assertIn(f"the lock {NS}/{LOCK} is no longer this run's", out)
                self.assertIn(stopped, out)
                self.assertNotIn("DONE", out)
                self.assertEqual(self.lease()["holder"], "20270101000000-99999999/elsewhere/1/1")  # left alone
                self.assertIn(self.live(), self.tokens())

    def test_a_failed_step_releases_the_lock_and_leaves_the_signers_token(self):
        for state, env, said, done in (
                ("first", {"CREATE": "fail"}, "user create answered 1: nothing recorded", ["create-user"]),
                ("rerun", {"GRANT_RC": "4"}, "the grant", ["grant"]),
                ("rerun", {"MINT_RC": "1"}, "the mint of wbrr-", ["grant", "mint"]),
                ("rerun", {"MINT_VALUE": "not-a-token"}, "not a Gitea token", ["grant", "mint"]),
                ("rerun", {"MINT_VALUE": TOKEN.upper()}, "not a Gitea token", ["grant", "mint"]),
                ("rerun", {"MINT_VALUE": TOKEN[:-1]}, "not a Gitea token", ["grant", "mint"]),
                ("rerun", {"MINT_VALUE": TOKEN + "0"}, "not a Gitea token", ["grant", "mint"]),
                ("rerun", {"ROW_AFTER_MINT": f"8 {self.U} {self.EMAIL} true false false User"},
                 "after the mint, user workbricks-release-reader is not the recorded reader: its id is not the recorded 7",
                 ["grant", "mint"]),
                ("rerun", {"HELPER_RC": "12"}, "is not the recorded account", ["grant", "mint", "seed", "helper"]),
                ("rerun", {"HELPER_RC": "15"}, "newer than wbrr-", ["grant", "mint", "seed", "helper"]),
                *(("rerun", {"HELPER_RC": str(c)}, f"the last step stopped (exit {c}", ["grant", "mint", "seed", "helper"])
                  for c in (10, 11, 13, 14, 16, 17, 18, 19))):
            with self.subTest(env=env):
                self.reset()
                first = state == "first"
                if not first:
                    self.rerun_state()
                rc, out, log = self.run_script("--execute", **env)
                self.assertEqual(rc, 3, out)
                self.assertIn(said, out)
                self.assertIn("Run the script again", out)
                self.assertEqual(log, ["lock-create" if first else "lock-take", *done, "lock-release"], out)
                self.assert_released()
                if not first:
                    self.assertIn(self.live(), self.tokens())
                    self.assertEqual(self.lease()["ann"]["ailab.io/live-token"], self.OLD)

    def test_the_release_writes_the_record_as_the_lock_last_carried_it(self):
        # the record's write does not land, after the helper handed over: the run stops, and its release writes the
        # record the lock carried, never the one assigned since (an exit between two of the record's assignments
        # reaches the same release)
        for state in ("first", "rerun"):
            with self.subTest(state=state):
                self.reset()
                if state == "rerun":
                    self.rerun_state()
                else:  # a first run: the lock carries the id alone once it has recorded the account
                    pass
                rc, out, log = self.run_script("--execute", RECORD_TOKEN_WRITE="fail")
                self.assertEqual((rc, log[-1]), (3, "lock-release"), out)
                self.assertIn("stopped before the record of the new token", out)
                self.assertNotIn("record-token", log)
                lease = self.lease()
                self.assertEqual(lease["holder"], "released")
                want = ({"ailab.io/reader-id": "7", "ailab.io/reader-created": "", "ailab.io/live-token": "",
                         "ailab.io/live-token-id": "", "ailab.io/generation": "1"} if state == "first" else
                        {"ailab.io/reader-id": "7", "ailab.io/reader-created": self.CREATED, "ailab.io/live-token": self.OLD,
                         "ailab.io/live-token-id": "3", "ailab.io/generation": "5"})
                self.assertEqual(lease["ann"], want, out)
                (self.fake / "log").unlink()
                rc, out, log = self.run_script("--execute")  # the next run is not refused for its record, and completes
                self.assertEqual(rc, 0, out)
                self.assertIn("DONE.", out)

    def test_a_create_that_did_not_answer_0_records_nothing_even_when_it_made_the_user(self):
        rc, out, log = self.run_script("--execute", CREATE="commitfail")
        self.assertEqual((rc, log), (3, ["lock-create", "create-user", "lock-release"]), out)
        self.assertIn("user create answered 1: nothing recorded", out)
        self.assertTrue((self.fake / "user").exists())  # the user was made
        self.assertEqual(self.lease()["ann"]["ailab.io/reader-id"], "")
        (self.fake / "log").unlink()
        rc, out, log = self.run_script("--execute")  # never adopted
        self.assertEqual((rc, log), (2, []), out)
        self.assertIn("user workbricks-release-reader exists, and the record on the lock names no account", out)

    def test_an_exec_cut_short_keeps_the_lock_while_its_process_may_run_in_the_pod(self):
        # kubectl's timeout, or a stream that broke (1): only the exec's own answer proves its process has ended
        for env, done in (({"MINT_RC": "124"}, ["grant", "mint"]), ({"HELPER_RC": "124"}, ["grant", "mint", "seed", "helper"]),
                          ({"MINT_RC": "1"}, ["grant", "mint"]), ({"HELPER_RC": "1"}, ["grant", "mint", "seed", "helper"])):
            with self.subTest(env=env):
                self.reset()
                self.rerun_state()
                rc, out, log = self.run_script("--execute", HANG="1", **env)
                self.assertEqual((rc, log), (4, ["lock-take", *done]), out)
                self.assertIn("LOCK KEPT: an exec of run", out)
                self.assertNotEqual(self.lease()["holder"], "released")
                self.assertIn(self.live(), self.tokens())
                self.reset()
                self.rerun_state()
                rc, out, log = self.run_script("--execute", **env)  # its process ended: released
                self.assertEqual((rc, log), (3, ["lock-take", *done, "lock-release"]), out)
                self.assert_released()

    def test_a_seed_write_that_did_not_answer_0_is_waited_for_before_the_release(self):
        for how, said in (("timeout", "writing the seed answered 124"), ("fail", "writing the seed answered 1")):
            with self.subTest(how=how):  # a timeout, or an error that may have come after the write landed
                self.reset()
                self.rerun_state()
                t0 = time.time()
                rc, out, log = self.run_script("--execute", SEEDAPPLY=how, SEED_KUBECTL_TIMEOUT="5")
                self.assertEqual((rc, log[-2:]), (3, ["seed", "lock-release"]), out)
                self.assertIn(said, out)
                self.assertRegex(out, r"waiting (6\d|70) s before the release: this run's last write may still land")
                self.assertGreaterEqual(time.time() - t0, 60)
                self.assert_released()
                self.assertIn(self.live(), self.tokens())

    def test_no_wait_stops_after_the_seed_and_deletes_nothing(self):
        self.rerun_state()
        rc, out, log = self.run_script("--execute", "--no-wait")
        self.assertEqual((rc, log[-2:]), (0, ["seed", "lock-release"]), out)
        self.assertTrue((self.fake / "seed").exists())
        self.assertNotIn("helper", log)
        self.assertEqual(self.tokens()[:2], [self.OLD, self.OLD_HELPER])

    def test_no_token_is_deleted_until_the_store_the_sync_and_the_signer_are_done(self):
        for env, said in (({"VERDICT": "never"}, "NOT STORED YET"), ({"SYNC": "never"}, "NOT SYNCED YET"),
                          ({"STORED_GEN": "9"}, "NOT STORED YET"),  # the document's generation is later: refused
                          ({"SYNC": "fail"}, "NOT SYNCED YET"), ({"SIGNER_BUSY": "99"}, "A SIGNER POD is still"),
                          ({"SIGNER_BUSY": "99", "SIGNER_PHASE": "Pending"}, "A SIGNER POD is still"),
                          ({"SIGNER_BUSY": "99", "SIGNER_PHASE": "Unknown"}, "A SIGNER POD is still")):
            with self.subTest(env=env):
                self.reset()
                self.rerun_state()
                rc, out, log = self.run_script("--execute", SEED_WAIT_SECONDS="5", **env)
                self.assertEqual((rc, log[-1]), (6, "lock-release"), out)
                self.assertIn(said, out)
                self.assertNotIn("helper", log)
                self.assertEqual(self.tokens()[:2], [self.OLD, self.OLD_HELPER])
                self.assertIn(self.live(), self.tokens())

    # -- --recover-lock --------------------------------------------------------------------------------------------
    def alive(self):
        """A process on this host that stays up for the test: its pid and start, as the script reads them."""
        r = subprocess.run([BASH, "-c", 'sleep 120 >/dev/null 2>&1 </dev/null & p=$!; s=$(cat /proc/$p/stat); s=${s##*) }; '
                                        'set -- $s; echo "$p ${20}"'],
                           capture_output=True, text=True, timeout=30)
        pid, start = r.stdout.split()
        self.addCleanup(subprocess.run, [BASH, "-c", f"kill {pid}"], capture_output=True)
        return pid, start

    def named(self, name):
        """A process on this host whose command line names NAME (as the grant's wrapper names its run)."""
        p = subprocess.Popen([BASH, "-c", "sleep 120; :", name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        self.addCleanup(p.wait, 30)
        self.addCleanup(p.kill)
        return p

    def test_recover_lock_frees_a_lock_only_once_its_run_has_provably_ended(self):
        run = "20270101000000-" + secrets.token_hex(4)
        other = "20270101000000-" + secrets.token_hex(4)
        old = iso(time.time() - 3600)
        pid, start = self.alive()
        grant = self.named(f"grant-{other}")
        time.sleep(0.5)
        for holder, renew, running, env, said, freed in (
                (f"{run}/{self.host}/999999/1", old, "", {}, "lock freed: run", True),
                (f"{run}/{self.host}/{pid}/{start}", old, "", {}, f"run {run}'s process {pid} is still running", False),
                (f"{run}/{self.host}/{pid}/{int(start) + 1}", old, "", {}, "lock freed", True),  # the pid was reused
                (f"{run}/other-host/999999/1", old, "", {}, f"run {run} ran on other-host: run --recover-lock there", False),
                # the bound is fixed: 600 s, whatever the recovering shell's own settings
                (f"{run}/{self.host}/999999/1", iso(time.time() - 30), "", {}, "renewed less than 600 s ago", False),
                (f"{run}/{self.host}/999999/1", iso(time.time() - 300), "", {"SEED_KUBECTL_TIMEOUT": "1"},
                 "renewed less than 600 s ago", False),
                (f"{run}/{self.host}/999999/1", iso(time.time() - 590), "", {}, "renewed less than 600 s ago", False),
                (f"{other}/{self.host}/999999/1", old, "", {}, f"a process on this host still names run {other}", False),
                (f"{run}/{self.host}/999999/1", old, f"sh -s -- x wbrh-{run}", {}, "still runs in a Gitea pod", False),
                (f"{run}/{self.host}/999999/1", old, "", {"QUIET": "down"}, "cannot be read", False),
                (f"{run}/{self.host}/999999/1", old, "", {"QUIET": "cut"}, "cannot be read", False),  # no end marker
                (f"{run}/{self.host}/999999/1", old, "", {"QUIET": "unreadable"}, "cannot be read", False),
                ("someone", old, "", {}, "is not a run of this script", False)):
            with self.subTest(holder=holder, running=running, env=env):
                self.reset()
                self.write_lease(holder=holder, renew=old if renew is old else renew, dur=3600, reader_id="7",
                                 reader_created=self.CREATED, live_token=self.OLD, live_token_id="3")
                if running:
                    (self.fake / "running").write_text(running + "\n")
                rc, out, log = self.run_script("--recover-lock", **env)
                self.assertIn(said, out)
                if freed:
                    self.assertEqual((rc, log), (0, ["lock-release"]), out)
                    self.assert_released()
                    self.assertEqual(self.lease()["ann"]["ailab.io/live-token"], self.OLD)  # the record is kept
                else:
                    self.assertEqual((rc, log), (2, []), out)
                    self.assertEqual(self.lease()["holder"], holder)
        self.reset()
        rc, out, log = self.run_script("--recover-lock")
        self.assertEqual((rc, log), (0, []), out)
        self.assertIn("is free: nothing to recover", out)
        rc, out, log = self.run_script("--recover-lock", "--execute")
        self.assertEqual(rc, 2, out)

    # -- killed at every mutation -----------------------------------------------------------------------------------
    def run_killed(self, at, before_go=None, **extra):
        env = self.env(KILL_AT=at, **extra)
        self.assert_fakes_first(env)
        p = subprocess.Popen(self.script_argv("--execute"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        end = time.time() + 120
        while not (self.fake / "blocked").exists():
            if p.poll() is not None or time.time() > end:
                p.kill()
                self.fail(f"the run never reached {at}: {p.communicate()[0].decode()}")
            time.sleep(0.05)
        p.kill()  # SIGKILL, or TerminateProcess: no trap runs, nothing is released
        p.wait(30)
        if before_go:  # the killed run's child is still blocked in its call
            before_go()
        (self.fake / "go").touch()
        out = p.communicate(timeout=60)[0].decode()
        time.sleep(0.5)
        for f in ("blocked", "go"):
            (self.fake / f).unlink(missing_ok=True)
        self.check_out(out)
        return out

    def cluster_moves_on(self):
        """What the cluster does by itself after the run died: the store takes a seed, and the ExternalSecret syncs."""
        if (self.fake / "seed").exists():
            applied = self.applied()
            (self.fake / "live-b64").write_text(applied["data"]["token"])
            (self.fake / "live-name").write_text(applied["metadata"]["annotations"]["ailab.io/token-name"])
            (self.fake / "seed").unlink()

    def recover(self):
        """--recover-lock, as the operator runs it once the killed run's children have ended (they may take a moment)."""
        for _ in range(40):
            rc, out, log = self.run_script("--recover-lock")
            if "still names run" not in out:
                return rc, out, log
            (self.fake / "log").unlink(missing_ok=True)
            time.sleep(0.5)
        return rc, out, log

    def test_killed_at_any_mutation_a_run_leaves_the_signers_token_and_at_most_its_own_two(self):
        points = [("rerun", p) for p in ("lock-take:1", "grant:1", "mint:1", "seed:1", "seedpoll:1", "syncpoll:1",
                                          "signerpoll:1", "helper:1", "record-token:1")]
        points += [("first", p) for p in ("lock-create:1", "create-user:1", "record-account:1", "mint:1")]
        for state, at in points:
            with self.subTest(state=state, at=at):
                self.reset()
                if state == "rerun":
                    self.rerun_state()
                before = set(self.tokens())

                def while_blocked():
                    """The grant, the mint and the helper's kubectl name the run: no recovery while one still runs."""
                    if at.split(":")[0] not in ("grant", "mint", "helper"):
                        return
                    lease = self.lease()
                    run = lease["holder"].split("/")[0]
                    lease["renew"] = iso(time.time() - 3600)
                    (self.fake / "lease").write_text(json.dumps(lease))
                    so_far = len(self.log())  # the killed run's calls
                    rc, out, log = self.run_script("--recover-lock")
                    self.assertEqual((rc, log[so_far:]), (2, []), out)  # it changes nothing
                    self.assertIn(f"a process on this host still names run {run}", out)
                    self.assertEqual(self.lease()["holder"], lease["holder"])

                self.run_killed(at, before_go=while_blocked)
                self.cluster_moves_on()
                made = set((self.fake / "made").read_text().split()) if (self.fake / "made").exists() else set()
                now = set(self.tokens())
                self.assertLessEqual(now - before, made)
                self.assertLessEqual(len([t for t in now - before if t.startswith("wbrr-")]), 1)
                self.assertLessEqual(len([t for t in now - before if t.startswith("wbrh-")]), 1)
                if self.live():
                    self.assertIn(self.live(), now, "the signer's token was deleted")
                lease = self.lease()
                self.assertNotEqual(lease["holder"], "released", lease)  # a killed run releases nothing
                # the next run refuses; --recover-lock frees the lock once the last renewal is old enough
                rc, out, _ = self.run_script("--execute")
                self.assertEqual(rc, 2, out)
                self.assertIn("it is never taken over", out)
                lease["renew"] = iso(time.time() - 3600)
                (self.fake / "lease").write_text(json.dumps(lease))
                (self.fake / "log").unlink(missing_ok=True)
                rc, out, log = self.recover()
                self.assertEqual((rc, log), (0, ["lock-release"]), out)
                (self.fake / "made").unlink(missing_ok=True)
                rc, out, log = self.run_script("--execute")
                if at == "create-user:1":  # created, not recorded: the script never adopts it; the operator deletes it
                    self.assertEqual(rc, 2, out)
                    self.assertIn("exists, and the record on the lock names no account", out)
                    (self.fake / "user").unlink()
                    rc, out, log = self.run_script("--execute")
                self.assertEqual(rc, 0, out)
                name = self.applied()["metadata"]["annotations"]["ailab.io/token-name"]
                self.assertEqual((self.tokens(), self.live()), ([name], name))
                self.assertEqual(self.lease()["ann"]["ailab.io/live-token"], name)


FAKE_API = r'''"""The helper's fake Gitea: `gitea admin user generate-access-token` and `curl` against the API, with faults."""
import base64, json, os, secrets, sys

state_path = os.path.join(os.environ["HFAKE"], "state.json")
st = json.load(open(state_path))
faults = set(filter(None, os.environ.get("FAULTS", "").split(",")))


def save():
    with open(state_path, "w") as f:
        json.dump(st, f)


def log(line):
    with open(os.path.join(os.environ["HFAKE"], "log"), "a") as f:
        f.write(line + "\n")


def check(cond, what):
    if not cond:
        log(f"ASSERT {what}")
        sys.exit(9)


mode, args = sys.argv[1], sys.argv[2:]
for v in ("J", "A", "r", "rb"):  # the helper's token, its Basic value and the API's answers stay in its own shell
    check(v not in os.environ, f"{v} in the environment of {mode}")
if mode == "base64":
    sys.stdout.write(base64.b64encode(sys.stdin.buffer.read()).decode() + "\n")
    sys.exit(0)
if mode == "gitea":
    check(args[:3] == ["admin", "user", "generate-access-token"] and args[-1] == "--raw", f"gitea {args}")
    u, n, s = (args[args.index(k) + 1] for k in ("--username", "--token-name", "--scopes"))
    if f"mintfail:{n[:4]}" in faults or u != st["cli_user"] or any(t["name"] == n for t in st["tokens"]):
        sys.exit(1)
    st["next"] += 1
    v = secrets.token_hex(20)
    st["tokens"].append({"id": st["next"], "name": n, "value": v, "scopes": s})
    save()
    log(f"mint {n} {s}")
    print(v)
    sys.exit(0)

# curl -q -s --noproxy '*' --max-time 20 -X METHOD -H @- -w '\n%{http_code}' URL; the header on stdin
check(args[:6] == ["-q", "-s", "--noproxy", "*", "--max-time", "20"] and "-H" in args and args[args.index("-H") + 1] == "@-",
      f"curl {args}")
method, url = args[args.index("-X") + 1], args[-1]
hdr = sys.stdin.read()
check(hdr.startswith("Authorization: Basic ") and hdr.endswith("\n") and hdr.count("\n") == 1, "the header")
raw = base64.b64decode(hdr[len("Authorization: Basic "):].strip()).decode()
check(raw.endswith(":"), "the token goes as the Basic username, with no password")
tok = raw[:-1]
check(url.startswith("http://localhost:3000/api/v1/"), url)
path = url[len("http://localhost:3000/api/v1"):]
me = next((t for t in st["tokens"] if t["value"] == tok), None)
if me is None and "no401" in faults and tok in st["deleted"]:
    me = {"name": "a deleted token", "scopes": "write:user"}


def out(code, body=""):
    sys.stdout.write(body + "\n" + str(code))
    sys.exit(0)


if me is None:
    out(401, '{"message":"token is required"}')
log(f"{method} {path} as {me['name']}")
check(me["scopes"] == "write:user", "only the helper token calls the API")
U = st["cli_user"]  # the tokens' owner, whatever GET /user says of the account
if method == "GET" and path == "/user":
    out(500, "{}") if "user500" in faults else out(200, json.dumps(st["user"], separators=(",", ":")))
if method == "GET" and path == "/user/keys":
    out(200, json.dumps(st["keys"], separators=(",", ":")))
if method == "GET" and path.startswith(f"/users/{U}/tokens?"):
    q = dict(kv.split("=", 1) for kv in path.split("?", 1)[1].split("&"))
    check(sorted(q) == ["limit", "page"] and q["limit"] == "50" and q["page"].isdigit() and int(q["page"]) >= 1, path)
    if "list500" in faults:
        out(500, "{}")
    if sorted(t["name"] for t in st["tokens"]) == sorted(st["pair"]) and "extra" in faults and "extra_done" not in st:
        st["next"] += 1  # a token appears once the deletes are done
        st["tokens"].append({"id": st["next"], "name": "intruder", "value": secrets.token_hex(20), "scopes": "all"})
        st["extra_done"] = True
        save()
    page = int(q["page"])
    rows = [{"id": t["id"], "name": t["name"], "sha1": "", "token_last_eight": t["value"][-8:], "scopes": [t["scopes"]]}
            for t in st["tokens"]][(page - 1) * 50:page * 50]
    body = json.dumps(rows, separators=(",", ":"))
    out(200, body.replace(',"name":', ',"nom":', 1) if "garbled" in faults else body)
if method == "DELETE" and path.startswith(f"/users/{U}/tokens/"):
    key = path.rsplit("/", 1)[1]
    if ("delete500" in faults and not key.startswith("wbrh")) or ("selfdel500" in faults and key.startswith("wbrh")):
        out(500, "{}")
    t = next((t for t in st["tokens"] if str(t["id"]) == key or t["name"] == key), None)
    if t is None:
        out(404, "{}")
    st["tokens"].remove(t)
    st["deleted"].append(t["value"])
    st["deletes"] = st.get("deletes", 0) + 1
    save()
    log(f"deleted {t['name']}")
    if f"killat:{st['deletes']}" in faults:  # SIGKILL to the helper's whole process group, once this delete has landed
        import signal
        os.killpg(os.getpgrp(), signal.SIGKILL)
    out(204, "")
out(404, "{}")
'''


class HelperFake(unittest.TestCase):
    """The helper under a POSIX sh, against a fake Gitea API and CLI: every stop, and what each leaves."""

    U = "workbricks-release-reader"
    EMAIL = "workbricks-release-reader@noreply.git.chifor.me"
    JN, NN = "wbrh-20270101000000-aaaaaaaa", "wbrr-20270101000000-aaaaaaaa"
    CREATED = "2027-01-01T10:00:00Z"

    @classmethod
    def setUpClass(cls):
        cls.sh = shutil.which("dash") or shutil.which("sh")
        if not cls.sh:
            raise AssertionError("a POSIX sh is needed to run the helper")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "bin").mkdir()
        (self.tmp / "fakeapi.py").write_text(FAKE_API, newline="\n")
        py = sys.executable.replace("\\", "/")
        api = str(self.tmp / "fakeapi.py").replace("\\", "/")
        for name in ("gitea", "curl", "base64"):
            (self.tmp / "bin" / name).write_text(f'#!/bin/sh\nexec "{py}" "{api}" {name} "$@"\n', newline="\n")
            (self.tmp / "bin" / name).chmod(0o755)

    def state(self, old=("old-0", "old-1", "old-2"), new=True, newer=(), **user):
        """The reader's tokens: OLD, then the new read token NN, then NEWER (made after it), ids in that order."""
        u = {"id": 7, "login": self.U, "login_name": "", "source_id": 0, "full_name": "", "email": self.EMAIL,
             "is_admin": False, "last_login": "1970-01-01T00:00:00Z", "created": self.CREATED, "restricted": True,
             "active": True}
        u.update(user)
        toks = [{"id": i + 1, "name": n, "value": f"{i:040x}", "scopes": "read:repository"} for i, n in enumerate(old)]
        if new:
            toks.append({"id": len(old) + 1, "name": self.NN, "value": "ab" * 20, "scopes": "read:repository"})
        for i, n in enumerate(newer):
            toks.append({"id": len(toks) + 1, "name": n, "value": f"{i + 100:040x}", "scopes": "read:repository"})
        return {"user": u, "cli_user": self.U, "tokens": toks, "next": len(toks), "deleted": [], "keys": [],
                "pair": [self.JN, self.NN]}

    def run_helper(self, st, faults="", deadline=150, rid="7", rcr=CREATED, pred="-", jn=None, nn=None, env_extra=None,
                   killable=False):
        jn, nn = jn or self.JN, nn or self.NN
        st = {**st, "pair": [jn, nn]}
        (self.tmp / "state.json").write_text(json.dumps(st))
        (self.tmp / "log").write_text("")
        env = dict(os.environ)
        env.update({"HFAKE": str(self.tmp).replace("\\", "/"), "FAULTS": faults,
                    "PATH": str(self.tmp / "bin") + os.pathsep + env["PATH"]})
        env.update(env_extra or {})
        dl = "" if deadline is None else str(int(time.time()) + deadline)
        argv = [self.sh, "-s", "--", self.U, jn, nn, self.EMAIL, dl, rid, rcr, pred]
        if killable:  # its own process group, which the fake API kills at a fault
            p = subprocess.run(argv, input=(helper_source() + "\n").encode(), capture_output=True, env=env, timeout=260,
                               start_new_session=True)
            r = subprocess.CompletedProcess(p.args, p.returncode, p.stdout.decode(), p.stderr.decode())
        else:
            r = run_sh(argv, helper_source(), env=env)
        self.assertNotIn("Traceback", r.stderr)
        lines = r.stdout.splitlines()
        said = [ln for ln in lines if ln.startswith("helper: ")]
        last = [ln for ln in lines if not ln.startswith("helper: ")]
        self.assertTrue(last == [] or (len(last) == 2 and last[0].startswith("account: ") and last[1].startswith("kept: ")),
                        r.stdout)
        self.assertEqual(lines[len(said):], last, "the account and kept lines come last")
        for ln in lines:
            self.assertNotRegex(ln, r"[0-9a-f]{40}")
        after = json.loads((self.tmp / "state.json").read_text())
        log = (self.tmp / "log").read_text().splitlines()
        self.assertFalse([ln for ln in log if ln.startswith("ASSERT")], log)
        return r.returncode, last, "\n".join(said), after, log

    def names(self, st):
        return sorted(t["name"] for t in st["tokens"])

    def test_it_deletes_every_token_but_the_new_one_and_itself_and_says_what_each_was(self):
        old = ("wbrr-20261231000000-00000001", "wbrh-20261230000000-00000009", "someone-elses-name")
        rc, last, said, st, log = self.run_helper(self.state(old=old), pred=old[0])
        self.assertEqual(rc, 0, said)
        self.assertEqual(self.names(st), [self.NN])
        self.assertEqual(last, [f"account: 7 {self.CREATED}", f"kept: 4 {self.NN}"])
        self.assertEqual(log, [f"mint {self.JN} write:user", f"GET /user as {self.JN}", f"GET /user/keys as {self.JN}",
                               f"GET /users/{self.U}/tokens?page=1&limit=50 as {self.JN}",
                               *[x for i in range(3) for x in (f"DELETE /users/{self.U}/tokens/{i + 1} as {self.JN}",
                                                               f"deleted {old[i]}")],
                               f"GET /users/{self.U}/tokens?page=1&limit=50 as {self.JN}",
                               f"DELETE /users/{self.U}/tokens/{self.JN} as {self.JN}", f"deleted {self.JN}"])
        for want in (f"token 1 ({old[0]}), the recorded predecessor: deleted",
                     f"token 2 ({old[1]}), a helper token an interrupted run left: deleted",
                     "token 3 (another name), a token the record does not name: deleted",
                     f"every token of {self.U} older than {self.NN} deleted (3)",
                     f"the tokens of {self.U} are exactly {self.JN} and {self.NN} (id 4)",
                     f"{self.JN} deleted, and it answers 401", f"id 7, created {self.CREATED}"):
            self.assertIn(want, said)
        self.assertNotIn(old[2], said)  # a name not of the script's form is never printed

    def test_the_first_run_records_the_created_time_and_a_gone_predecessor_is_said(self):
        rc, last, said, st, _ = self.run_helper(self.state(old=("old-0",)), rcr="-", pred="wbrr-20261231000000-00000001")
        self.assertEqual((rc, self.names(st), last), (0, [self.NN], [f"account: 7 {self.CREATED}", f"kept: 2 {self.NN}"]),
                         said)
        self.assertIn("token 1 (another name), a token the record does not name: deleted", said)
        self.assertIn("the recorded predecessor wbrr-20261231000000-00000001 is not listed: it was deleted before", said)

    def test_more_than_a_page_of_tokens_is_read_page_by_page_and_deleted(self):
        rc, last, said, st, log = self.run_helper(self.state(old=tuple(f"old-{i}" for i in range(60))))
        self.assertEqual((rc, self.names(st), len(last)), (0, [self.NN], 2), said)
        self.assertIn(f"every token of {self.U} older than {self.NN} deleted (60)", said)
        self.assertEqual(log[3:5], [f"GET /users/{self.U}/tokens?page=1&limit=50 as {self.JN}",
                                    f"GET /users/{self.U}/tokens?page=2&limit=50 as {self.JN}"])  # NN is on page 2

    def test_a_token_newer_than_the_new_one_is_never_deleted_and_then_no_token_is(self):
        # a later run's read and helper tokens (a run that overlapped this one), or a token made by hand since
        for newer in (("wbrr-20270101000100-bbbbbbbb",), ("wbrh-20270101000100-bbbbbbbb",), ("made-by-hand",),
                      ("wbrr-20270101000100-bbbbbbbb", "wbrh-20270101000100-bbbbbbbb")):
            with self.subTest(newer=newer):
                before = self.state(old=("wbrr-20261231000000-00000001", "old-1"), newer=newer)
                rc, last, said, st, log = self.run_helper(before, pred="wbrr-20261231000000-00000001")
                self.assertEqual((rc, last), (15, []), said)
                self.assertEqual(self.names(st), sorted(t["name"] for t in before["tokens"]))  # all there, but JN
                self.assertEqual([ln for ln in log if ln.startswith("deleted ")], [f"deleted {self.JN}"])
                self.assertIn(f"a token newer than {self.NN} is listed: no token deleted", said)
                for i, n in enumerate(newer):
                    shown = n if n.startswith("wbr") else "another name"
                    self.assertIn(f"token {4 + i} ({shown}) is newer than {self.NN}: not deleted", said)
                self.assertNotIn("made-by-hand", said)
                self.assertIn(f"{self.JN} deleted, and it answers 401", said)

    def test_its_token_and_the_apis_answers_never_reach_a_childs_environment(self):
        # exported in the container's environment: the helper unsets them, so base64, curl and gitea never see them
        rc, last, said, st, log = self.run_helper(self.state(old=("old-0",)),
                                                  env_extra={"J": "x", "A": "y", "r": "z", "rb": "w"})
        self.assertEqual((rc, self.names(st)), (0, [self.NN]), said)

    @unittest.skipUnless(hasattr(os, "killpg"), "SIGKILL of a process group")
    def test_killed_at_any_delete_it_leaves_the_signers_token_and_the_next_run_leaves_only_its_own(self):
        old = ("wbrr-20261231000000-00000001", "wbrh-20261230000000-00000009", "old-2")
        nn2, jn2 = "wbrr-20270101000100-bbbbbbbb", "wbrh-20270101000100-bbbbbbbb"
        for k in range(1, len(old) + 2):  # each delete of a token before NN, then its own
            with self.subTest(killed_at=k):
                before = self.state(old=old)
                rc, last, said, st, log = self.run_helper(before, f"killat:{k}", pred=old[0], killable=True)
                self.assertEqual((rc, last), (-9, []), said)
                self.assertIn(self.NN, self.names(st), "the signer's token was deleted")
                self.assertLessEqual(set(self.names(st)), {t["name"] for t in before["tokens"]} | {self.JN})
                self.assertEqual(len([ln for ln in log if ln.startswith("deleted ")]), k)
                # the next run: its read token is newer than all of them, and it leaves only that one
                st["next"] += 1
                st["tokens"].append({"id": st["next"], "name": nn2, "value": "cd" * 20, "scopes": "read:repository"})
                rc, last, said, st2, _ = self.run_helper(st, pred=self.NN, jn=jn2, nn=nn2)
                self.assertEqual((rc, self.names(st2)), (0, [nn2]), said)

    def test_an_account_that_is_not_the_recorded_one_stops_it_before_any_delete(self):
        for user, kw, said_part in (
                ({"is_admin": True}, {}, "is_admin true"), ({"restricted": False}, {}, "restricted false"),
                ({"email": "x@example.com"}, {}, "email WRONG"), ({"login": "someone"}, {}, "login WRONG"),
                ({"source_id": 2}, {}, "source_id 2"), ({"id": 8}, {}, "id 8 (WRONG)"),
                ({}, {"rid": "8"}, "id 7 (WRONG)"), ({}, {"rid": "-"}, "id 7 (WRONG)"),
                ({"created": "2027-01-01T11:00:00Z"}, {}, "created 2027-01-01T11:00:00Z (WRONG"),
                ({"created": "yesterday"}, {"rcr": "-"}, "created ? (WRONG")):
            with self.subTest(user=user, kw=kw):
                rc, last, said, st, log = self.run_helper(self.state(old=("old-0", "old-1"), **user), **kw)
                self.assertEqual((rc, last), (12, []), said)
                self.assertIn(said_part, said)
                self.assertIn("no token deleted", said)
                self.assertEqual(self.names(st), ["old-0", "old-1", self.NN])
                self.assertFalse([ln for ln in log if ln.startswith("deleted old")])
                self.assertIn(f"{self.JN} deleted, and it answers 401", said)
        st0 = self.state(old=("old-0", "old-1"))
        st0["keys"] = [{"id": 1, "key": "ssh-ed25519 AAAA", "title": "k"}]
        rc, last, said, st, _ = self.run_helper(st0)
        self.assertEqual((rc, last, self.names(st)), (12, [], ["old-0", "old-1", self.NN]), said)
        self.assertIn("has SSH keys", said)

    def test_every_other_stop_deletes_the_helper_token_and_hands_over_nothing(self):
        for faults, new, code, said_part in (("user500", True, 11, "GET /user answered 500"),
                                             ("list500", True, 13, "a token list this helper cannot read whole"),
                                             ("garbled", True, 13, "a token list this helper cannot read whole"),
                                             ("", False, 13, f"{self.JN} and {self.NN} are not each listed once: stopped"),
                                             ("delete500", True, 14, "deleting token 1 (another name) answered 500"),
                                             ("extra", True, 16, "are not exactly")):
            with self.subTest(faults=faults, new=new):
                rc, last, said, st, _ = self.run_helper(self.state(old=("old-0", "old-1"), new=new), faults)
                self.assertEqual((rc, last), (code, []), said)
                self.assertIn(said_part, said)
                self.assertNotIn(self.JN, self.names(st))
                self.assertEqual(self.NN in self.names(st), new)
                self.assertIn(f"{self.JN} deleted, and it answers 401", said)

    def test_a_helper_token_that_will_not_die_hands_over_nothing(self):
        for faults, code, said_part in (("selfdel500", 17, f"deleting {self.JN} answered 500"),
                                        ("no401", 18, f"{self.JN} still answers 200 after its delete")):
            with self.subTest(faults):
                rc, last, said, st, _ = self.run_helper(self.state(old=("old-0",)), faults)
                self.assertEqual((rc, last), (code, []), said)
                self.assertIn(said_part, said)
                self.assertEqual(self.names(st), [self.NN] if faults == "no401" else sorted([self.JN, self.NN]))

    def test_no_mint_no_deadline_no_step(self):
        rc, last, said, st, log = self.run_helper(self.state(old=("old-0",)), "mintfail:wbrh")
        self.assertEqual((rc, last, self.names(st), log), (10, [], ["old-0", self.NN], []), said)
        for deadline, why in ((-1, "out of time before the helper's mint"), (None, "no deadline")):
            rc, last, said, st, log = self.run_helper(self.state(old=("old-0",)), deadline=deadline)
            self.assertEqual((rc, last, self.names(st), log), (19, [], ["old-0", self.NN], []), said)
            self.assertIn(why, said)


GITEA_IMAGE_RE = re.compile(r"image: *(docker\.gitea\.com/gitea:\S+-rootless@sha256:[0-9a-f]{64})")
GITEA_MERGE_KEY = ROOT / "kubernetes/apps/apps/gitea/merge-key/merge-key.yaml"


class RealGitea(unittest.TestCase):
    """The helper itself, in the pinned Gitea image (the same busybox), against that Gitea's own API: the account and
    the record, the deletes through a token as the Basic username, the exactly-two check, its own delete and 401."""

    EMAIL = "workbricks-release-reader@noreply.git.chifor.me"
    ADMIN_PW = "admin-pass-for-the-test-1"

    @classmethod
    def setUpClass(cls):
        if not shutil.which("docker"):
            raise AssertionError("docker is required: the helper is proven against a real Gitea")
        cls.image = GITEA_IMAGE_RE.search(GITEA_MERGE_KEY.read_text(encoding="utf-8")).group(1)
        cls.ctr = "wbgt-" + uuid.uuid4().hex[:10]
        subprocess.run(["docker", "run", "-d", "--rm", "--name", cls.ctr,
                        "-e", "GITEA__security__INSTALL_LOCK=true", "-e", "GITEA__database__DB_TYPE=sqlite3",
                        "-e", "GITEA__server__ROOT_URL=http://localhost:3000/", "-e", "GITEA__server__HTTP_PORT=3000",
                        "-e", "GITEA__service__DISABLE_REGISTRATION=true", cls.image], check=True, capture_output=True)
        cls.sh("i=0; until curl -sf http://localhost:3000/api/healthz >/dev/null; do i=$((i+1)); [ $i -lt 120 ] || exit 1; "
               "sleep 1; done")
        cls.gitea("admin", "user", "create", "--admin", "--username", "boss", "--password", cls.ADMIN_PW,
                  "--email", "boss@example.com", "--must-change-password=false")

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["docker", "rm", "-f", cls.ctr], capture_output=True)

    @classmethod
    def sh(cls, script, stdin=None, check=True):
        return subprocess.run(["docker", "exec", "-i", cls.ctr, "sh", "-c", script], input=stdin, capture_output=True,
                              text=True, check=check, timeout=180)

    @classmethod
    def gitea(cls, *args):
        return subprocess.run(["docker", "exec", cls.ctr, "gitea", *args], capture_output=True, text=True, check=True,
                              timeout=60).stdout

    def user(self, name, *, restricted=True, email=None):
        args = ["admin", "user", "create", "--username", name, "--email", email or f"{name}@noreply.git.chifor.me",
                "--random-password", "--must-change-password=false"]
        self.gitea(*args, *(["--restricted"] if restricted else []))
        (row,) = [ln.split() for ln in self.gitea("admin", "user", "list").splitlines()[1:] if ln.split()[1] == name]
        self.assertEqual(row[3:], ["true", "false", "false", "User"])  # IsActive IsAdmin 2FA Type, as the script checks
        return row[0]

    def mint(self, user, name, scopes="read:repository"):
        t = self.gitea("admin", "user", "generate-access-token", "--username", user, "--token-name", name,
                       "--scopes", scopes, "--raw").strip()
        self.assertRegex(t, r"^[0-9a-f]{40}$")
        return t

    def names(self, user):
        r = self.sh(f'curl -sf -u "boss:$(cat)" http://localhost:3000/api/v1/users/{user}/tokens?limit=50',
                    stdin=self.ADMIN_PW)
        return sorted(t["name"] for t in json.loads(r.stdout))

    def answers(self, token):
        r = self.sh("read -r t; printf 'Authorization: token %s\\n' \"$t\" | curl -s -o /dev/null -w '%{http_code}' "
                    "-H @- http://localhost:3000/api/v1/repos/search", stdin=token + "\n")
        return r.stdout

    def helper(self, user, jn, nn, rid, rcr="-", pred="-", email=EMAIL, deadline=150, source=None):
        r = run_sh(["docker", "exec", "-i", self.ctr, "sh", "-s", "--", user, jn, nn, email,
                    str(int(time.time()) + deadline), rid, rcr, pred], helper_source() if source is None else source)
        lines = r.stdout.splitlines()
        said = [ln for ln in lines if ln.startswith("helper: ")]
        last = [ln for ln in lines if not ln.startswith("helper: ")]
        for ln in lines:
            self.assertNotRegex(ln, r"[0-9a-f]{40}")
        return r.returncode, last, "\n".join(said)

    def test_the_reader_ends_with_only_the_new_token_and_a_rerun_replaces_it(self):
        u = "workbricks-release-reader"
        rid = self.user(u)
        old = [self.mint(u, "wbrr-20261231000000-00000001"), self.mint(u, "wbrh-20261231000000-00000001", "write:user"),
               self.mint(u, "someone-elses-name")]
        first = self.mint(u, "wbrr-20270101000000-aaaaaaaa")
        rc, last, said = self.helper(u, "wbrh-20270101000000-aaaaaaaa", "wbrr-20270101000000-aaaaaaaa", rid)
        self.assertEqual(rc, 0, said)
        self.assertEqual(self.names(u), ["wbrr-20270101000000-aaaaaaaa"])
        self.assertEqual([self.answers(t) for t in old], ["401"] * 3)
        self.assertEqual(self.answers(first), "200")
        (acct, kept) = last
        self.assertRegex(acct, rf"^account: {rid} \d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\d(Z|[+-]\d\d:\d\d)$")
        self.assertRegex(kept, r"^kept: \d+ wbrr-20270101000000-aaaaaaaa$")
        created = acct.split()[2]
        for want in ("account: login ok, is_admin false, restricted true, email ok, source_id 0", "ssh keys: none",
                     f"every token of {u} older than wbrr-20270101000000-aaaaaaaa deleted (3)",
                     "a helper token an interrupted run left: deleted",
                     "wbrh-20270101000000-aaaaaaaa deleted, and it answers 401"):
            self.assertIn(want, said)
        second = self.mint(u, "wbrr-20270101000100-bbbbbbbb")
        rc, last, said = self.helper(u, "wbrh-20270101000100-bbbbbbbb", "wbrr-20270101000100-bbbbbbbb", rid, created,
                                     "wbrr-20270101000000-aaaaaaaa")
        self.assertEqual(rc, 0, said)
        self.assertIn("(wbrr-20270101000000-aaaaaaaa), the recorded predecessor: deleted", said)
        self.assertEqual(self.names(u), ["wbrr-20270101000100-bbbbbbbb"])
        self.assertEqual((self.answers(first), self.answers(second)), ("401", "200"))

    def test_a_token_made_after_the_new_one_stops_it_before_any_delete(self):
        # a later run's token, minted after this run's own: Gitea gives it a higher id, and the helper deletes nothing
        u = "overlapped-reader"
        rid = self.user(u)
        older = self.mint(u, "wbrr-20261231000000-00000001")
        mine = self.mint(u, "wbrr-20270101000000-aaaaaaaa")
        later = self.mint(u, "wbrr-20270101000100-bbbbbbbb")
        rc, last, said = self.helper(u, "wbrh-20270101000000-aaaaaaaa", "wbrr-20270101000000-aaaaaaaa", rid,
                                     email=f"{u}@noreply.git.chifor.me")
        self.assertEqual((rc, last), (15, []), said)
        self.assertIn("(wbrr-20270101000100-bbbbbbbb) is newer than wbrr-20270101000000-aaaaaaaa: not deleted", said)
        self.assertEqual(self.names(u), ["wbrr-20261231000000-00000001", "wbrr-20270101000000-aaaaaaaa",
                                         "wbrr-20270101000100-bbbbbbbb"])
        self.assertEqual([self.answers(t) for t in (older, mine, later)], ["200"] * 3)
        self.assertIn("wbrh-20270101000000-aaaaaaaa deleted, and it answers 401", said)

    def test_a_record_that_does_not_match_stops_it_before_any_delete(self):
        u = "recorded-reader"
        rid = self.user(u)
        keep, new = self.mint(u, f"{u}-kept"), self.mint(u, f"wbrr-{u}")
        for kw in ({"rid": str(int(rid) + 1)}, {"rid": rid, "rcr": "2000-01-01T00:00:00Z"}):
            with self.subTest(kw):
                rc, last, said = self.helper(u, f"wbrh-{u}", f"wbrr-{u}", email=f"{u}@noreply.git.chifor.me", **kw)
                self.assertEqual((rc, last), (12, []), said)
                self.assertIn("(WRONG", said)
                self.assertIn(f"wbrh-{u} deleted, and it answers 401", said)
                self.assertEqual(self.names(u), sorted([f"{u}-kept", f"wbrr-{u}"]))
                self.assertEqual((self.answers(keep), self.answers(new)), ("200", "200"))

    def test_past_its_deadline_or_cut_short_it_changes_nothing(self):
        u = "late-reader"
        rid = self.user(u)
        keep = self.mint(u, f"{u}-kept")
        self.mint(u, f"wbrr-{u}")
        rc, last, said = self.helper(u, f"wbrh-{u}", f"wbrr-{u}", rid, email=f"{u}@noreply.git.chifor.me", deadline=-1)
        self.assertEqual((rc, last), (19, []), said)
        self.assertIn("out of time before the helper's mint", said)
        src = helper_source()
        for cut in (src[:src.rindex('\nmain "$@"')], src[:src.index('say "every token of')]):
            rc, last, said = self.helper(u, f"wbrh-{u}", f"wbrr-{u}", rid, email=f"{u}@noreply.git.chifor.me", source=cut)
            self.assertEqual((last, said), ([], ""))
        self.assertEqual(self.names(u), sorted([f"{u}-kept", f"wbrr-{u}"]))
        self.assertEqual(self.answers(keep), "200")

    def test_a_wrong_flag_or_a_key_stops_it_before_any_delete(self):
        ids = {"plain-user": self.user("plain-user", restricted=False),
               "other-mail": self.user("other-mail", email="someone@example.com"), "keyed-user": self.user("keyed-user")}
        blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + os.urandom(32)
        key = "ssh-ed25519 " + base64.b64encode(blob).decode() + " test"
        r = self.sh(f'curl -s -o /dev/null -w "%{{http_code}}" -u "boss:$(cat)" -H "Content-Type: application/json" '
                    f"-d '{{\"title\":\"k\",\"key\":\"{key}\"}}' http://localhost:3000/api/v1/admin/users/keyed-user/keys",
                    stdin=self.ADMIN_PW)
        self.assertEqual(r.stdout, "201")
        for u, email, said in (("plain-user", "plain-user@noreply.git.chifor.me", "restricted false"),
                               ("other-mail", self.EMAIL, "email WRONG"),
                               ("keyed-user", "keyed-user@noreply.git.chifor.me", "has SSH keys")):
            with self.subTest(u):
                keep = self.mint(u, f"{u}-kept")
                rc, last, out = self.helper(u, f"wbrh-{u}", f"wbrr-{u}", ids[u], email=email)
                self.assertEqual((rc, last), (12, []), out)
                self.assertIn(said, out)
                self.assertIn(f"wbrh-{u} deleted, and it answers 401", out)
                self.assertEqual(self.names(u), [f"{u}-kept"])
                self.assertEqual(self.answers(keep), "200")


OPENBAO_IMAGE_RE = re.compile(r"image: *(quay\.io/openbao/openbao:\S+)")
HARNESS = textwrap.dedent('''
    import base64, importlib.util, io, json, sys, urllib.error, urllib.request
    from contextlib import redirect_stdout
    spec = importlib.util.spec_from_file_location("store", "/w/store.py"); store = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(store)
    BAO = "http://openbao:8200"
    FORGE = "https://forge.invalid"
    case = sys.argv[1]
    def bao(method, path, body=None, token="root"):
        req = urllib.request.Request(f"{BAO}/v1/{path}", method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"X-Vault-Token": token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, {}
    def store_token():  # stands in for the k8s login: a token of the role's policy and limits
        c, d = bao("POST", "auth/token/create", {"policies": ["workbricks-release-forge-store"], "no_default_policy": True,
                                                "ttl": "300s", "explicit_max_ttl": "300s", "num_uses": 4, "renewable": False})
        return c, d["auth"]["client_token"]
    seed = {"metadata": {"creationTimestamp": "2027-01-01T15:00:00Z", "uid": "u1", "resourceVersion": "7",
                         "annotations": {"ailab.io/token-name": "wbrr-20270101150000-a1b2c3d4", "ailab.io/generation": "5"}},
            "data": {"token": base64.b64encode(sys.argv[2].encode()).decode()}}
    state = {"seed": seed, "lose": case == "lost", "race": case == "race", "logins": 0}
    if len(sys.argv) > 3:  # the document before the store runs, written with the root token (JSON: an integer stays one)
        assert bao("POST", "af/data/workbricks/release/forge", {"data": json.loads(sys.argv[3])})[0] == 200
    perms = {"admin": False, "push": case == "reject", "pull": True}
    FORGE_ANSWERS = {("GET", "/repos/cchifor/workbricks"): (200, {"permissions": perms}),
                     ("GET", "/repos/cchifor/ailab"): (404, {}), ("PATCH", "/repos/cchifor/workbricks"): (403, {}),
                     ("GET", "/repos/search?limit=50"): (200, {"data": [{"full_name": "cchifor/workbricks"}]}),
                     ("GET", "/user"): (403, {}), ("GET", "/repos/cchifor/workbricks/branches/main"): (200, {}),
                     ("GET", "/repos/cchifor/workbricks/actions/runs?limit=1"): (200, {})}
    def http(url, method="GET", headers=None, ctx=None, body=None):
        if url.startswith(FORGE):
            code, data = FORGE_ANSWERS[(method, url.split("/api/v1", 1)[1])]
            return code, json.dumps(data).encode()
        if url.startswith("https://kubernetes.default.svc/"):
            if method == "GET":
                return (200, json.dumps(state["seed"]).encode()) if state["seed"] else (404, b"")
            assert json.loads(body)["preconditions"] == {"uid": "u1", "resourceVersion": "7"}
            state["seed"] = None
            return 200, b"{}"
        path = url.split("/v1/", 1)[1]
        if path == "auth/kubernetes/login":
            state["logins"] += 1
            c, t = store_token()
            return c, json.dumps({"auth": {"client_token": t}}).encode()
        if state["race"] and method == "POST" and path.startswith("af/data/"):  # another write lands first
            state["race"] = False
            bao("POST", path, {"data": {"token": "f" * 40, "name": "wbrr-20270101160000-eeeeeeee", "generation": 6}})
        code, out = store.http(BAO + "/v1/" + path, method, headers, None, body)
        if state["lose"] and method == "POST" and path.startswith("af/data/"):
            state["lose"] = False
            return 0, b""
        return code, out
    store.ssl.create_default_context = lambda cafile=None: None
    store.SA = "/w/sa"
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = store.run({"BAO_ADDR": BAO, "BAO_CACERT": "x", "BAO_JWT_FILE": "/w/sa/token", "FORGE_URL": FORGE,
                        "FORGE_CACERT": "x"}, http=http)
    _, meta = bao("GET", "af/metadata/workbricks/release/forge")
    _, data = bao("GET", "af/data/workbricks/release/forge")
    denied = []  # each with a fresh token of the store's policy, so a spent use is never the reason for a 403
    for method, path, body in (("GET", "af/data/workbricks/release/registry", None),
                               ("GET", "af/metadata/workbricks/release/registry", None),
                               ("GET", "af/metadata/workbricks/release/forge", None),
                               ("DELETE", "af/data/workbricks/release/forge", None),
                               ("POST", "af/destroy/workbricks/release/forge", {"versions": [1]}),
                               ("DELETE", "af/metadata/workbricks/release/forge", None),
                               ("POST", "af/data/workbricks/release/forge2", {"data": {"token": "x"}}),
                               ("LIST", "af/metadata/workbricks/release", None)):
        _, t = store_token()
        denied.append(bao(method, path, body, token=t)[0])
    held = (data.get("data") or {}).get("data") or {}
    print(json.dumps({"rc": rc, "seed_left": state["seed"] is not None, "out": buf.getvalue(), "logins": state["logins"],
                      "version": (meta.get("data") or {}).get("current_version"),
                      "token": held.get("token"), "name": held.get("name"), "generation": held.get("generation"),
                      "denied": denied}))
''')


class RealOpenBao(unittest.TestCase):
    """store.py in the CronJob's own image against a real OpenBao dev server with the provision script's policy."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which("docker"):
            raise AssertionError("docker is required: the store is proven against a real OpenBao")
        cls.bao_image = OPENBAO_IMAGE_RE.search(PROVISION.read_text()).group(1)
        (c,) = one(STORE_FILE, "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
        cls.py_image = c["image"]
        cls.tmp = Path(tempfile.mkdtemp())
        (cls.tmp / "sa").mkdir()
        (cls.tmp / "sa/token").write_text("jwt\n")
        (cls.tmp / "store.py").write_text(store_source())
        (cls.tmp / "harness.py").write_text(HARNESS)
        for p in (cls.tmp, cls.tmp / "sa"):
            p.chmod(0o755)
        for p in ("store.py", "harness.py", "sa/token"):
            (cls.tmp / p).chmod(0o644)
        policy = re.search(r"bao policy write \"\$FSTORE_POLICY\" - <<'EOF'\n(.*?)\nEOF", provision_script(), re.S).group(1)
        (cls.tmp / "policy.hcl").write_text(textwrap.dedent(policy) + "\n")
        (cls.tmp / "policy.hcl").chmod(0o644)
        cls.net = "wbfs-" + uuid.uuid4().hex[:10]
        cls.server = "wbfs-bao-" + uuid.uuid4().hex[:10]
        subprocess.run(["docker", "network", "create", cls.net], check=True, capture_output=True)
        subprocess.run(["docker", "run", "-d", "--rm", "--name", cls.server, "--network", cls.net, "--network-alias", "openbao",
                        "-v", f"{cls.tmp}:/w:ro", "--entrypoint", "sh", cls.bao_image, "-c",
                        "bao server -dev -dev-root-token-id=root -dev-listen-address=0.0.0.0:8200"], check=True,
                       capture_output=True)
        cls.bao("sh", "-c", "i=0; until bao status >/dev/null 2>&1; do i=$((i+1)); [ $i -lt 50 ] || exit 1; sleep 0.2; done")
        cls.bao("bao", "secrets", "enable", "-path=af", "kv-v2")
        cls.bao("bao", "policy", "write", "workbricks-release-forge-store", "/w/policy.hcl")
        cls.bao("bao", "kv", "put", "-mount=af", "workbricks/release/registry", "password=other")

    @classmethod
    def bao(cls, *cmd):
        return subprocess.run(["docker", "exec", "-e", "BAO_ADDR=http://127.0.0.1:8200", "-e", "BAO_TOKEN=root",
                               cls.server, *cmd], check=True, capture_output=True, text=True).stdout

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["docker", "rm", "-f", cls.server], capture_output=True)
        subprocess.run(["docker", "network", "rm", cls.net], capture_output=True)
        shutil.rmtree(cls.tmp, True)

    def setUp(self):
        for path in ("workbricks/release/forge", "workbricks/release/forge2"):
            subprocess.run(["docker", "exec", "-e", "BAO_ADDR=http://127.0.0.1:8200", "-e", "BAO_TOKEN=root", self.server,
                            "bao", "kv", "metadata", "delete", "-mount=af", path], capture_output=True)

    def store(self, case: str, pre: dict | None = None) -> dict:
        r = subprocess.run(["docker", "run", "--rm", "--network", self.net, "--read-only", "--user", "65532:65532",
                            "-v", f"{self.tmp}:/w:ro", "--entrypoint", "python3", self.py_image, "-I", "/w/harness.py",
                            case, TOKEN, *([json.dumps(pre)] if pre is not None else [])],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertNotIn(TOKEN, res["out"])
        self.assertEqual(res["denied"], [403] * 8, "the store's token reaches past its one document")
        return res

    def test_the_first_version_is_written_with_check_and_set_read_back_and_the_seed_deleted(self):
        res = self.store("fresh")
        self.assertEqual((res["rc"], res["seed_left"], res["version"], res["token"], res["name"], res["generation"]),
                         (0, False, 1, TOKEN, NAME, 5), res["out"])
        self.assertIn("write af/data/workbricks/release/forge (check-and-set on version 0) -> HTTP 200", res["out"])
        self.assertIn("stored: af/data/workbricks/release/forge holds token wbrr-20270101150000-a1b2c3d4", res["out"])
        self.assertIn("revoke-self -> HTTP 204", res["out"])

    def test_a_lost_answer_is_found_by_the_read_back(self):
        res = self.store("lost")
        self.assertEqual((res["rc"], res["seed_left"], res["version"], res["token"]), (0, False, 1, TOKEN), res["out"])

    def test_a_rerun_writes_a_new_version_over_an_earlier_token(self):
        res = self.store("fresh", pre={"token": "earlier", "name": NEWER, "generation": 4})  # a later name, an earlier run
        self.assertEqual((res["rc"], res["seed_left"], res["version"], res["token"], res["name"], res["generation"]),
                         (0, False, 2, TOKEN, NAME, 5), res["out"])
        self.assertIn("(check-and-set on version 1) -> HTTP 200", res["out"])
        # a document written by hand is never written over: no name; or `bao kv put`, whose generation is a string
        for put in (("token=earlier",), ("token=earlier", f"name={OLDER}", "generation=4")):
            with self.subTest(put=put):
                self.setUp()
                self.bao("bao", "kv", "put", "-mount=af", "workbricks/release/forge", *put)
                res = self.store("fresh")
                self.assertEqual((res["rc"], res["seed_left"], res["version"], res["token"]), (1, True, 1, "earlier"),
                                 res["out"])
                self.assertIn("is not a document of this store's", res["out"])
        for gone, cmd in (("deleted", ("delete",)), ("destroyed", ("destroy", "-versions=1"))):  # by a plain kv delete
            with self.subTest(gone=gone):
                self.setUp()
                self.bao("bao", "kv", "put", "-mount=af", "workbricks/release/forge", "token=earlier")
                self.bao("bao", "kv", cmd[0], "-mount=af", *cmd[1:], "workbricks/release/forge")
                res = self.store("fresh")
                self.assertEqual((res["rc"], res["seed_left"], res["version"]), (1, True, 1), res["out"])
                self.assertIn(f"version 1 is {gone}: not written", res["out"])
        self.setUp()  # a document of other fields only
        res = self.store("fresh", pre={"notes": "managed manually"})
        self.assertEqual((res["rc"], res["seed_left"], res["version"], res["token"]), (1, True, 1, None), res["out"])
        self.assertIn("is not a document of this store's", res["out"])

    def test_a_newer_token_is_never_replaced_and_the_same_one_is_not_written_again(self):
        for gen in (6, 5):  # a later run's token (its name sorts earlier: the clock is not the order); the same generation
            with self.subTest(gen=gen):
                self.setUp()
                res = self.store("fresh", pre={"token": "e" * 40, "name": OLDER, "generation": gen})
                self.assertEqual((res["rc"], res["seed_left"], res["version"], res["name"], res["generation"]),
                                 (1, True, 1, OLDER, gen), res["out"])
                self.assertIn(f"of generation {gen}, which is not earlier than the seed's 5", res["out"])
        self.setUp()
        res = self.store("fresh", pre={"token": TOKEN, "name": NAME, "generation": 5})
        self.assertEqual((res["rc"], res["seed_left"], res["version"]), (0, False, 1), res["out"])
        self.assertIn("version 1 already holds token", res["out"])

    def test_a_write_another_one_overtook_is_refused_by_openbao_and_the_seed_stays(self):
        res = self.store("race")
        self.assertEqual((res["rc"], res["seed_left"], res["version"], res["name"]), (1, True, 1, NEWER), res["out"])
        self.assertIn("(check-and-set on version 0) -> HTTP 400", res["out"])

    def test_a_rejected_token_is_not_written_and_its_seed_stays(self):
        res = self.store("reject")
        self.assertEqual((res["rc"], res["seed_left"], res["version"], res["token"], res["logins"]),
                         (1, True, None, None, 0), res["out"])
        self.assertIn("did not pass every check: not written, the seed stays", res["out"])


if __name__ == "__main__":
    unittest.main()
