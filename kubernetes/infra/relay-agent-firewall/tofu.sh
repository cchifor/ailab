#!/usr/bin/env bash
# OpenTofu for this module, with the certificate of the Proxmox API verified. Every command of the runbook that calls
# the API goes through it (docs/runbooks/relay-agent-vm-firewall.md, "The certificate of the API"):
#
#   bash kubernetes/infra/relay-agent-firewall/tofu.sh plan -var-file=generated/firewall.tfvars.json ...
#
# WHAT IT TRUSTS: `proxmox_ca_certificate` of ../relay-agent-identity/host-facts.yaml, the reviewed copy of the hosts'
# CA, and no other: not the public CAs of this machine either. It writes the certificate into a directory of this one run
# and names it twice, in SSL_CERT_FILE and in SSL_CERT_DIR. With only one of the two set, OpenTofu and the provider read
# the machine's own CAs from the other place. Nothing is installed on the machine and nobody copies a certificate.
# While no CA is reported, it runs nothing. `tofu init` needs the public CAs (the registry) and does not go through here.
#
# WHAT IT TAKES AWAY: every PROXMOX_VE_* and PM_VE_* variable. The provider reads them for each setting that the
# configuration does not give, and it takes `insecure = false` for "not given" (bpg/proxmox v0.127.0,
# proxmoxtf/provider/provider.go). The files of this module are the whole configuration.
#
# LINUX ONLY: on other systems a program may ask the system's own certificate store and read neither variable.
set -euo pipefail

die() {
  printf 'tofu.sh: %s. Nothing was run\n' "$*" >&2
  exit 2
}

[[ "$(uname -s)" == Linux ]] || die "run it in a Linux shell"
[[ $# -gt 0 ]] || die "name the OpenTofu command"
module=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(cd "$module/../../.." && pwd)

trust=$(mktemp -d)
trap 'rm -rf "$trust"' EXIT
python3 -B - "$root" >"$trust/pve-root-ca.pem" <<'PY' || die "there is no CA to verify the API with"
import sys

root = sys.argv[1]
sys.path.insert(0, root + "/scripts")
import relay_agent_host_facts as facts

try:
    certificate = facts.committed(root)["proxmox_ca_certificate"]
except facts.Problem as problem:
    sys.exit(str(problem))
if not certificate:
    sys.exit(f"{facts.FILE}: proxmox_ca_certificate is not reported yet")
sys.stdout.write(certificate)
PY

for name in $(compgen -e); do
  case $name in PROXMOX_VE_* | PM_VE_*) unset "$name" ;; esac
done

SSL_CERT_FILE="$trust/pve-root-ca.pem" SSL_CERT_DIR="$trust" tofu -chdir="$module" "$@"
