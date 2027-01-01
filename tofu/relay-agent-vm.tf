# Relay agent VMs (VM-per-agent provider): NOTHING is created here any more.
#
# This file used to create the two pools and one role per ACL path. Creating a role, a user, a token or an ACL
# needs Permissions.Modify, and creating a pool needs Pool.Allocate; no automation token holds either (adopted
# executor design of 2026-12-25). Those objects are root-of-trust acts of the ONE-TIME owner bootstrap, which
# runs as root@pam on a host:
#
#   kubernetes/infra/relay-agent-identity/identity.yaml   the data: pools, users, tokens, roles, ACL rows,
#                                                         VMID bands, template VMID, storage ids, next-id
#   scripts/relay_agent_identity.py                       check | check --complete | plan (the validator)
#   scripts/relay-agent-owner-bootstrap.sh                the only thing that creates what the data names
#
# The OpenTofu modules that CONSUME the resulting tokens are kubernetes/infra/relay-agent-sdn (T-sdn),
# kubernetes/infra/relay-agent-template and kubernetes/infra/relay-agent-pool (T-vm). None of them is this
# root module, and this root module's credential (`tofu@pve!tofu`) is never used for an agent VM.
#
# tofu/relay-agent-vm-scope.tf is gone too: it repeated the pool id and the node of identity.yaml for two readers,
# and named a pool (relay-agent-vms-test) that nothing creates. The deadline stop now reads its pools from
# identity.yaml.
#
# The file is kept, comment-only, so that a reader of the history finds where the pools and roles went.
# scripts/tests/test_relay_agent_tofu_modules.py refuses a resource in it.
