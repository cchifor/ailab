resource "talos_machine_secrets" "this" {
  talos_version = var.talos_config_contract
}

data "talos_machine_configuration" "cp" {
  cluster_name       = var.cluster_name
  cluster_endpoint   = "https://${var.cluster_vip}:6443"
  machine_type       = "controlplane"
  machine_secrets    = talos_machine_secrets.this.machine_secrets
  talos_version      = var.talos_config_contract
  kubernetes_version = var.kubernetes_version
}

locals {
  # The edge registry's LAN view (scripts/edge/render.py): the VIP and the cluster_access hosts.
  edge_lan = jsondecode(file("${path.module}/../edge/lan-hosts.json"))
  # The etcd ingress allow-list: every CP's current address plus both C2 address sets (variables.tf), sorted so
  # that moving one CP renders the same list on the other two.
  etcd_peer_ips = sort(distinct(concat([for _, c in var.control_planes : c.ip], var.etcd_peer_extra_ips)))
  cp_patches = {
    for k, v in var.control_planes : k => templatefile("${path.module}/machine-config/controlplane.yaml.tftpl", {
      node_ip            = v.ip
      prefix             = coalesce(v.network_prefix, var.network_prefix) # per-CP override (C2), else module-wide
      gateway            = coalesce(v.gateway, var.gateway)
      vip                = coalesce(v.vip, var.cluster_vip) # this CP's Talos VIP; cluster_endpoint stays var.cluster_vip
      nameservers        = jsonencode(var.nameservers)
      host_ip            = v.host_ip # WS2: next-hop for the TB storage /32 route
      storage_service_ip = var.storage_service_ip
      storage_tier       = v.storage_tier      # WS2: node label for fast-storage workload affinity
      net_zone           = v.net_zone          # C2: node label ailab.io/net-zone (the MetalLB advertisements select by it)
      cp_ips             = local.etcd_peer_ips # etcd ingress allow-list
      cert_sans          = var.api_cert_sans   # C2: both API VIPs and every CP address of both subnets
      install_image      = "factory.talos.dev/nocloud-installer/${talos_image_factory_schematic.this.id}:${var.talos_version}"
      edge_vip           = coalesce(v.edge_vip, local.edge_lan.vip)
      cluster_hosts      = local.edge_lan.cluster_hosts
    })
  }
}

resource "talos_machine_configuration_apply" "cp" {
  for_each = var.control_planes

  client_configuration        = talos_machine_secrets.this.client_configuration
  machine_configuration_input = data.talos_machine_configuration.cp.machine_configuration
  node                        = each.value.ip
  config_patches              = [local.cp_patches[each.key]]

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
  }
  # no_reboot (2026-10-07, plans/2026-10-07-etcd-leader-churn-plan.md step B). The default "auto"
  # reboots any node whose change cannot apply live, and this resource fans out to all three CPs in
  # one apply. A non-immediate change would therefore reboot the whole control plane at once and lose
  # etcd quorum. With no_reboot such an apply fails instead. Roll it per node: one controlled
  # `talosctl shutdown` + `qm start` at a time, with etcd 3/3 in sync between them
  # (docs/runbooks/node-maintenance.md).
  apply_mode = "no_reboot"

  depends_on = [proxmox_virtual_environment_vm.cp]
}

resource "talos_machine_bootstrap" "this" {
  client_configuration = talos_machine_secrets.this.client_configuration
  node                 = var.control_planes["cp1"].ip
  endpoint             = var.control_planes["cp1"].ip

  # C2: cp1's address changes when it moves to the Infra VLAN. A new node/endpoint here would REPLACE
  # this resource, i.e. bootstrap etcd again on a cluster that has been running since 2026-06. The
  # bootstrap happened once; its arguments only matter at create.
  lifecycle {
    ignore_changes = [node, endpoint]
  }

  depends_on = [talos_machine_configuration_apply.cp]
}

data "talos_client_configuration" "this" {
  cluster_name         = var.cluster_name
  client_configuration = talos_machine_secrets.this.client_configuration
  nodes                = [for _, v in var.control_planes : v.ip]
  endpoints            = [for _, v in var.control_planes : v.ip]
}

resource "talos_cluster_kubeconfig" "this" {
  client_configuration = talos_machine_secrets.this.client_configuration
  node                 = var.control_planes["cp1"].ip
  endpoint             = var.control_planes["cp1"].ip

  # C2. node/endpoint are only where the kubeconfig is fetched from: its server is the cluster endpoint.
  # Provider 0.12 changes them IN PLACE, with no fetch. It fetches again only on create, or when the
  # client certificate is inside certificate_renewal_duration (720h) of its expiry, and then it dials the
  # PLANNED endpoint. So they follow cp1's current address: no ignore_changes. With ignore_changes, that
  # renewal would dial cp1's old Home address after the move and fail.
  # The server inside the kubeconfig is the cluster endpoint at fetch time. Nothing in the provider
  # fetches again when the endpoint changes (S5, docs/runbooks/infra-zone-move.md), so the
  # terraform_data below replaces this resource when it does. The replace runs after the machine-config
  # apply (depends_on chain), so the new kubeconfig names the new endpoint.
  # create_before_destroy: a replace fetches the new kubeconfig FIRST. If that fetch fails, nothing is
  # destroyed: state and _out/kubeconfig keep the old one. Destroying this resource only drops it from
  # state; the old client certificate stays valid until it expires (same cluster CA). Nothing else reads
  # the resource: agent-nodes takes machine_secrets, client_configuration, schematic_id and the PATH
  # kubeconfig_path from this state, and its kubernetes provider reads the file at that path.
  lifecycle {
    replace_triggered_by  = [terraform_data.cluster_endpoint]
    create_before_destroy = true
  }

  depends_on = [talos_machine_bootstrap.this]
}

# The cluster endpoint as a resource, for replace_triggered_by above (a variable cannot be referenced
# there). The first apply after it lands creates it, and the create triggers the rule once: that apply
# also fetches a fresh admin kubeconfig from cp1 and rewrites _out/kubeconfig (the old one stays valid,
# same CA). Plan 2026-12-30 at the defaults: these two plus the three pending cp config updates, no VM.
resource "terraform_data" "cluster_endpoint" {
  input = "https://${var.cluster_vip}:6443"
}

# Note: talos_cluster_health is intentionally omitted here — nodes stay NotReady until Cilium
# (CNI) is installed, which would make a health-wait block. Verify health after Cilium.
