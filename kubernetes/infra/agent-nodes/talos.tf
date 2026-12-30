# Worker JOIN — reuse the EXISTING cluster PKI (do NOT mint a new talos_machine_secrets here).
#
# The machine_secrets + client_configuration that bootstrapped the CPs live only in the CP root
# module's state (infra/terraform.tfstate, resource talos_machine_secrets.this). This module reads
# them READ-ONLY via terraform_remote_state so the worker config is signed by the SAME CA and the
# node joins the live `ai` cluster. Prereq: infra/ must expose the two sensitive outputs
# (machine_secrets, client_configuration) — added to infra/outputs.tf — and have been `tofu apply`-d
# once so they are present in its state (adding outputs changes no infrastructure; the CPs are not
# touched). See ADR 0019 (Option B) + the spec §1.2.
data "terraform_remote_state" "infra" {
  backend = "local"
  config = {
    path = "${path.module}/../terraform.tfstate"
  }
}

# Worker machine-config data source. Differs from the CP data source (infra/talos.tf) ONLY by
# machine_type = "worker"; secrets come from remote state, not a local resource.
data "talos_machine_configuration" "worker" {
  cluster_name       = var.cluster_name
  cluster_endpoint   = "https://${var.cluster_vip}:6443"
  machine_type       = "worker"
  machine_secrets    = data.terraform_remote_state.infra.outputs.machine_secrets
  talos_version      = var.talos_config_contract
  kubernetes_version = var.kubernetes_version
}

locals {
  schematics = yamldecode(file("${path.module}/../talos-schematics.yaml"))
  # Per-node install schematic, overriding the CP schematic (infra output schematic_id). Keys must
  # be var.agent_nodes keys: a typo would silently fall back to the CP schematic and a reinstall
  # would drop kata/gvisor, so talos_machine_configuration_apply.worker has a precondition on it.
  install_schematics = {
    "agent-node-3" = local.schematics.kata_gvisor
  }
  # The edge registry's LAN view (scripts/edge/render.py): the VIP and the cluster_access hosts.
  edge_lan = jsondecode(file("${path.module}/../../edge/lan-hosts.json"))
  worker_patches = {
    for k, v in var.agent_nodes : k => templatefile("${path.module}/machine-config/worker.yaml.tftpl", {
      node_ip            = v.ip
      prefix             = coalesce(v.network_prefix, var.network_prefix) # per-node override (C1 VLANs), else module-wide
      gateway            = coalesce(v.gateway, var.gateway)
      nameservers        = jsonencode(var.nameservers)
      host_ip            = v.host_ip              # WS2/ADR 0011: next-hop (this node's Proxmox host) for the TB storage /32 route
      storage_service_ip = var.storage_service_ip # QNAP NFS/iSCSI service IP on the storage fabric
      install_image      = "factory.talos.dev/nocloud-installer/${lookup(local.install_schematics, k, data.terraform_remote_state.infra.outputs.schematic_id)}:${var.talos_version}"
      edge_vip           = coalesce(v.edge_vip, local.edge_lan.vip) # per-node override (C2), else the registry's VIP
      net_zone           = v.net_zone                               # C2: node label ailab.io/net-zone
      cluster_hosts      = local.edge_lan.cluster_hosts
    })
  }
  # The nodes whose schematic carries the sandbox runtimes (kata-containers + gvisor), derived from
  # install_schematics so a node gains this patch in the same change that gives it the extensions.
  #   * nodeLabels: the kata/gvisor RuntimeClasses select these (infrastructure/agentforge-
  #     runtimeclasses), so a sandbox pod can only land on a node that has the handler. Without
  #     them it could be placed on agent-node-1/2 and fail FailedCreatePodSandBox (Workbricks OR-1).
  #     The extensions' own labels (extensions.talos.dev/<name>=<version>) cannot be used: a
  #     RuntimeClass nodeSelector matches values exactly, and those values change on every upgrade.
  #   * user.max_user_namespaces: Talos defaults it to 0, and runsc's gofer then fails with
  #     "fork/exec /proc/self/exe: no space left on device", so no gvisor pod ever started (OR-2).
  #     Scoped to these nodes only. Kata does not need it (its guest has its own kernel). The
  #     kubelet runs with seccompDefault: true, so RuntimeDefault still refuses unshare(CLONE_NEWUSER)
  #     to ordinary containers. 11255 is the value Talos' user-namespaces guide uses.
  # Both settings apply without a reboot (Talos applies nodeLabels and sysctls live).
  sandbox_runtime_nodes = toset([for k, s in local.install_schematics : k if s == local.schematics.kata_gvisor])
  sandbox_runtime_patch = yamlencode({
    machine = {
      nodeLabels = {
        "ailab.io/runtime-gvisor" = "true"
        "ailab.io/runtime-kata"   = "true"
      }
      sysctls = {
        "user.max_user_namespaces" = "11255"
      }
    }
  })
}

# Apply the worker config to each node. No talos_machine_bootstrap / talos_cluster_kubeconfig — the
# cluster is already bootstrapped; a worker only needs configuration_apply. The node registers
# against the VIP and becomes Ready once Cilium schedules its agent DaemonSet onto the new node.
resource "talos_machine_configuration_apply" "worker" {
  # The relay worker is NOT in this map: it is talos_machine_configuration_apply.relay_worker
  # (relay-workers.tf, var.relay_worker_nodes), so it never gets the edge cluster host entries.
  for_each = var.agent_nodes

  client_configuration        = data.terraform_remote_state.infra.outputs.client_configuration
  machine_configuration_input = data.talos_machine_configuration.worker.machine_configuration
  node                        = each.value.ip
  config_patches = concat(
    [local.worker_patches[each.key]],
    contains(local.sandbox_runtime_nodes, each.key) ? [local.sandbox_runtime_patch] : [],
  )

  lifecycle {
    # lan-hosts.json is rendered by scripts/edge/render.py; refuse a stale or partial file at plan time
    # rather than pushing it into live node configs.
    precondition {
      condition = (
        can(regex("^([0-9]{1,3}[.]){3}[0-9]{1,3}$", local.edge_lan.vip)) &&
        can(cidrhost("${local.edge_lan.vip}/32", 0)) &&
        can(tolist(local.edge_lan.cluster_hosts)) &&
        alltrue([for h in local.edge_lan.cluster_hosts : can(regex("^[a-z0-9-]+([.][a-z0-9-]+)+$", h))])
      )
      error_message = "kubernetes/edge/lan-hosts.json must carry an IPv4 vip and a cluster_hosts list of FQDNs: run `just edge-render`."
    }
    precondition {
      condition     = alltrue([for k in keys(local.install_schematics) : contains(keys(var.agent_nodes), k)])
      error_message = "local.install_schematics has a key that is not in var.agent_nodes (renamed or mistyped node?): that node would silently get the CP schematic."
    }
  }

  depends_on = [proxmox_virtual_environment_vm.agent]
}
