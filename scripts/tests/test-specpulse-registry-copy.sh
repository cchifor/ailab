#!/bin/bash
# The nightly copy of the hosted site's registry (kubernetes/apps/specpulse-hosted/registry-copy) end to end, in
# throwaway containers without a network: the Job's own program under the Job's images, on a synthetic registry.
#   - sops and bao are copied out of their images by the init containers' own commands;
#   - OpenBao is a real `bao server -dev`, its key and roles made by the real provision script
#     (openbao/sp-identity-dump-provision-job.yaml), the login goes through a stand-in TokenReview;
#   - the owner's escrow key is an age identity made in the test;
#   - the program sees the registry's directory READ ONLY, while the test writes to it as the site does.
# The cases are in specpulse-registry-copy/driver.py: the file at rest, beside a writer that is never held up, a log
# left behind, rollback mode, the restore with either key (and not with the Job's own role), retention, the refusals,
# and a registry at the program's limit inside the Job's memory limit.
#
# The Python image is the site's (kustomization.yaml's pin). REGISTRY_COPY_IMAGE names another build of it, for a
# machine that cannot pull that digest. Requires docker.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LAYER="$REPO_ROOT/kubernetes/apps/specpulse-hosted/registry-copy"
JOB="$LAYER/cronjob.yaml"
PROVISION="$REPO_ROOT/kubernetes/apps/infrastructure/security/openbao/sp-identity-dump-provision-job.yaml"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

one() { # the one line of the Job that matches, or the test ends
  local found
  found="$(sed -n "$1" "$JOB")"
  [ -n "$found" ] && [ "$(printf '%s\n' "$found" | wc -l)" = 1 ] || { echo "cannot find $2 in $JOB" >&2; exit 1; }
  printf '%s\n' "$found"
}
SOPS_IMAGE="$(one 's/^ *image: *\(ghcr\.io\/getsops\/sops@sha256:[0-9a-f]*\).*/\1/p' "the sops image")"
BAO_IMAGE="$(one 's/^ *image: *\(quay\.io\/openbao\/openbao:[^ ]*\).*/\1/p' "the OpenBao image")"
MEMORY="$(one 's/^ *limits: { memory: \([0-9]*\)Gi }$/\1/p' "the copy's memory limit")"
SCRATCH="$(one 's/^ *sizeLimit: \([0-9]*\)Mi$/\1/p' "the size of the memory volume")"
LIMIT_MIB="$(sed -n 's/^LIMIT = \([0-9]*\) \* 2\*\*20$/\1/p' "$LAYER/copy.py")"
[ -n "$LIMIT_MIB" ] || { echo "cannot find LIMIT in copy.py" >&2; exit 1; }
IMAGE="${REGISTRY_COPY_IMAGE:-registry.chifor.me/specpulse/specpulse@$(sed -n 's/^ *digest: *\(sha256:[0-9a-f]*\)$/\1/p' "$LAYER/kustomization.yaml")}"
# The init containers' commands, as the Job has them.
grep -qF 'command: ["cp", "/usr/local/bin/sops", "/tools/sops"]' "$JOB" || { echo "the sops init command changed" >&2; exit 1; }
grep -qF "command: [\"/bin/sh\", \"-ec\", 'cp \"\$(command -v bao)\" /tools/bao']" "$JOB" ||
  { echo "the bao init command changed" >&2; exit 1; }
grep -qF 'command: ["python", "-I", "-B", "/opt/registry-copy/copy.py"]' "$JOB" || { echo "the copy's command changed" >&2; exit 1; }

mkdir "$WORK/tools" "$WORK/w" "$WORK/w/other" "$WORK/control" "$WORK/copies"
chmod 0777 "$WORK/tools" "$WORK/control" "$WORK/copies"
USER_IDS="$(id -u):$(id -g)"
docker run --rm --network none --read-only -u "$USER_IDS" -v "$WORK/tools:/tools" --entrypoint cp "$SOPS_IMAGE" \
  /usr/local/bin/sops /tools/sops
docker run --rm --network none --read-only -u "$USER_IDS" -v "$WORK/tools:/tools" --entrypoint /bin/sh "$BAO_IMAGE" \
  -ec 'cp "$(command -v bao)" /tools/bao'

# The provision script is the ConfigMap's one block scalar, indented by four.
sed -n '/^  provision\.sh: |$/,/^---$/p' "$PROVISION" | sed '1d;$d; s/^    //' > "$WORK/w/provision.sh"
grep -q '^set -eu$' "$WORK/w/provision.sh" || { echo "cannot extract provision.sh from $PROVISION" >&2; exit 1; }
# The auth method wants a CA beside a configured host; the stand-in speaks plain HTTP, so any public CA does.
cp "$REPO_ROOT/ansible/roles/openbao_agent/files/ailab-root-ca.crt" "$WORK/w/ca.crt"
cp "$REPO_ROOT/scripts/tests/specpulse-registry-copy/driver.py" "$WORK/w/driver.py"
# A sops that wraps for another owner than the Job names, and the same bao.
cat > "$WORK/w/other/sops" <<'OTHER'
#!/bin/sh
[ "$1 $2 $4" = "encrypt --hc-vault-transit --age" ] || exit 64
key="$3"
shift 5
exec /tools/sops encrypt --hc-vault-transit "$key" --age "$OTHER_OWNER" "$@"
OTHER
printf '#!/bin/sh\nexec /tools/bao "$@"\n' > "$WORK/w/other/bao"
chmod 0755 "$WORK/w/other/sops" "$WORK/w/other/bao"

# The container's memory limit is the Job's, and the memory volume its size: the driver, OpenBao and the test's own
# copies live in it too, so a pass is on the safe side.
docker run --rm --network none --read-only -u "$USER_IDS" --memory "${MEMORY}g" --memory-swap "${MEMORY}g" \
  --tmpfs "/work:size=${SCRATCH}m,mode=1777" --tmpfs /tmp:size=512m,mode=1777 \
  -e HOME=/tmp -e FILL_MIB="$((LIMIT_MIB - 4))" -e LIMIT="$((LIMIT_MIB * 1048576))" \
  -v "$WORK/tools:/tools:ro" -v "$WORK/w:/w:ro" -v "$LAYER/copy.py:/opt/registry-copy/copy.py:ro" \
  -v "$WORK/control:/site" -v "$WORK/control:/control:ro" -v "$WORK/copies:/copies" \
  --entrypoint python "$IMAGE" -I -B /w/driver.py
