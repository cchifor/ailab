# Separate, opt-in pool: no resource in this file iterates var.agent_nodes.
# Merge does not allocate a VM: the operator supplies relay-workers.tfvars.example
# only after the DHCP/edge rollout in docs/runbooks/relay-worker-capacity.md.
variable "relay_worker_nodes" {
  description = "Dedicated Relay workers, separately approved and applied. Empty until operator rollout."
  type = map(object({
    node_name  = string
    vm_id      = number
    ip         = string
    host_ip    = string
    cores      = number
    memory_mib = number
    disk_gb    = number
  }))
  default = {}
  # disk_gb: 200 is the 2026-11-08 rollout; 250 is the grow for one fleet agent and its workspace (relay#1027 A0,
  # docs/runbooks/relay-worker-capacity.md "Workspace storage"). Both stay valid so that merging this does not
  # break an agent-nodes plan before the operator's gitignored relay-workers.auto.tfvars changes. bpg only grows
  # a disk in place (a smaller value fails), and Talos grows EPHEMERAL (/var) at the next boot.
  validation {
    condition = alltrue([for k, v in var.relay_worker_nodes :
      k == "relay-worker-1" && v.node_name == "ai-node3" && v.vm_id == 4304 &&
      v.ip == "192.168.0.52" && v.host_ip == "192.168.0.4" &&
      v.cores == 12 && v.memory_mib == 24576 && contains([200, 250], v.disk_gb)
    ])
    error_message = "Only the measured ai-node3 pilot (4304, .52, 12 CPU/24 GiB, a 200 or 250 GiB disk) is approved by this capacity proposal; widening requires a reviewed change."
  }
}

locals {
  relay_worker_schematic = local.schematics.relay_workers
  relay_worker_image     = "talos-${var.talos_version}-relay-workers-${local.relay_worker_schematic}.raw"
  relay_worker_patches = {
    for k, v in var.relay_worker_nodes : k => templatefile("${path.module}/machine-config/relay-worker.yaml.tftpl", {
      hostname           = k
      node_ip            = v.ip
      prefix             = var.network_prefix
      gateway            = var.gateway
      nameservers        = jsonencode(var.nameservers)
      host_ip            = v.host_ip
      storage_service_ip = var.storage_service_ip
      install_image      = "factory.talos.dev/nocloud-installer/${local.relay_worker_schematic}:${var.talos_version}"
    })
  }
}

resource "proxmox_virtual_environment_vm" "relay_worker" {
  for_each  = var.relay_worker_nodes
  name      = each.key
  vm_id     = each.value.vm_id
  node_name = each.value.node_name
  pool_id   = "ailab"
  tags      = ["talos", "k8s", "worker", "relay-worker"]
  agent { enabled = true }
  stop_on_destroy = true
  cpu {
    cores = each.value.cores
    type  = "host"
  }
  memory { dedicated = each.value.memory_mib }
  scsi_hardware = "virtio-scsi-single"
  disk {
    datastore_id = var.vm_datastore
    import_from  = "${var.image_datastore}:import/${local.relay_worker_image}"
    interface    = "scsi0"
    size         = each.value.disk_gb
    file_format  = "raw"
    iothread     = true
    discard      = "on"
  }
  network_device { bridge = var.bridge }
  initialization {
    datastore_id = var.vm_datastore
    ip_config {
      ipv4 {
        address = "${each.value.ip}/${var.network_prefix}"
        gateway = var.gateway
      }
    }
  }
  operating_system { type = "l26" }
  serial_device {}
  lifecycle {
    prevent_destroy = true # an omitted opt-in file must never silently remove live capacity
    ignore_changes  = [initialization, disk[0].import_from]
    precondition {
      condition = alltrue([for v in values(var.agent_nodes) :
        v.vm_id != each.value.vm_id && v.ip != each.value.ip
      ]) && !contains(keys(var.agent_nodes), each.key)
      error_message = "Relay worker identity must not overlap the protected agent pool."
    }
  }
}

resource "talos_machine_configuration_apply" "relay_worker" {
  for_each                    = var.relay_worker_nodes
  client_configuration        = data.terraform_remote_state.infra.outputs.client_configuration
  machine_configuration_input = data.talos_machine_configuration.worker.machine_configuration
  node                        = each.value.ip
  config_patches              = [local.relay_worker_patches[each.key]]
  depends_on                  = [proxmox_virtual_environment_vm.relay_worker]
  lifecycle {
    # A replaced VM boots the staged image fresh, in maintenance mode, while this resource's inputs are
    # unchanged: without a trigger it would never re-apply and the node would never join (depends_on
    # only orders; the provider's Read cannot see a lost config). The VM's id is unknown during a
    # replacement and unchanged by an in-place update, so only a rebuild re-applies.
    replace_triggered_by = [proxmox_virtual_environment_vm.relay_worker[each.key].id]
  }
}

# Talos alone owns labels and taints through machine.nodeLabels/nodeTaints.
# Its config apply can finish before Kubernetes Node registration. Do not add
# Node PATCH resources here: they race initial registration and duplicate
# ownership. Readiness and exact placement are verified in the rollout runbook.

output "relay_worker_vms" {
  description = "Dedicated Relay worker capacity; runtime qualification is independent."
  value = { for k, v in var.relay_worker_nodes : k => {
    node         = v.node_name
    vmid         = v.vm_id
    ip           = v.ip
    schematic    = local.relay_worker_schematic
    staged_image = local.relay_worker_image
  } }
}

# Socket LB to the host namespace only on this pool, so relay-gvisor Pods get Cilium's per-packet service LB.
# With kubeProxyReplacement: true Cilium enables every KPR feature, socket LB included (socketLB.enabled is honored
# only when KPR is false/partial), so the cluster runs socket LB with FULL coverage ("Socket LB Coverage: Full" in
# `cilium-dbg status --verbose`). Full socket LB compiles the per-packet ClusterIP lookup out of bpf_lxc, and gVisor's
# netstack never makes the host connect() that socket LB hooks: relay-gvisor Pods reached pod IPs but no Service
# (2026-12-08, Relay ailab-k8s-1 qualification "could not reach cluster DNS TCP 53"). bpf-lb-sock-hostns-only keeps
# socket LB for the host namespace and restores per-packet LB for this node's Pods; netstack stays.
# MUST stay in kube-system: the agent reads cilium-node-config:kube-system only (--config-sources); anywhere else it
# is silently ignored. A node applies it when its cilium agent Pod is re-created. Cluster-wide convergence
# (socketLB.hostNamespaceOnly in kubernetes/infra/bootstrap/cilium-values.yaml) is a separate change.
resource "kubernetes_manifest" "relay_worker_socklb_hostns" {
  count = length(var.relay_worker_nodes) > 0 ? 1 : 0
  manifest = {
    apiVersion = "cilium.io/v2"
    kind       = "CiliumNodeConfig"
    metadata   = { name = "relay-worker-socklb-hostns", namespace = "kube-system" }
    spec = {
      nodeSelector = { matchLabels = { "ailab.io/relay-worker-pool" = "true" } }
      defaults     = { "bpf-lb-sock-hostns-only" = "true" }
    }
  }
  # First applied live on 2026-12-08; field ownership was then moved to agent-nodes-tofu alone (no Flux inventory
  # ever held it) and the object imported into state. No force_conflicts: a second owner surfaces as a plan error.
  field_manager {
    name = "agent-nodes-tofu"
  }
}

# Dedicated class; it cannot select the existing protected agent nodes.
resource "kubernetes_manifest" "relay_gvisor" {
  count = length(var.relay_worker_nodes) > 0 ? 1 : 0
  manifest = {
    apiVersion = "node.k8s.io/v1"
    kind       = "RuntimeClass"
    metadata   = { name = "relay-gvisor" }
    handler    = "runsc"
    # Initial estimates from the existing class; measure during qualification.
    overhead = { podFixed = { cpu = "80m", memory = "24Mi" } }
    scheduling = {
      nodeSelector = {
        "ailab.io/relay-worker-pool" = "true"
        "ailab.io/runtime-gvisor"    = "true"
      }
      tolerations = [{
        key      = "dedicated"
        operator = "Equal"
        value    = "relay-worker"
        effect   = "NoSchedule"
      }]
    }
  }
  depends_on = [talos_machine_configuration_apply.relay_worker]
}
