# C1, lab-vlan.tf: a reviewer is on the Lab VLAN only when its name is in lab_vlan_guests. A plan under a mock provider:
# no Proxmox, no state, no credential.
#
#   tofu -chdir=kubernetes/infra/reviewers init -backend=false && tofu -chdir=kubernetes/infra/reviewers test

# The image's id is a volume id in the real provider, and import_from checks its form: give the mock one.
mock_provider "proxmox" {
  mock_resource "proxmox_virtual_environment_download_file" {
    defaults = { id = "qnap-nfs:import/noble-server-cloudimg-amd64.qcow2" }
  }
}

variables {
  pve_endpoint            = "https://pve.invalid:8006/"
  pve_api_token           = "test@pve!test=00000000-0000-0000-0000-000000000000"
  pve_ssh_key_path        = "/dev/null"
  reviewer_ssh_public_key = "ssh-ed25519 AAAAtest test"
}

run "with_the_list_empty_every_vm_keeps_its_home_values" {
  command = plan
  # The list as it is at the C1 merge, and as it is again once every move is undone.
  variables {
    lab_vlan_guests = []
  }

  assert {
    condition     = alltrue([for k, v in var.reviewer_nodes : can(regex("^192\\.168\\.0\\.[0-9]+$", v.ip))])
    error_message = "a reviewer_nodes entry has left its Home address: the Lab address comes from lab_vlan_guests only."
  }
  assert {
    condition     = alltrue([for k, vm in proxmox_virtual_environment_vm.reviewer : coalesce(vm.network_device[0].vlan_id, 0) == 0])
    error_message = "a VM's NIC is tagged while lab_vlan_guests is empty."
  }
  assert {
    condition = alltrue([for k, vm in proxmox_virtual_environment_vm.reviewer :
      vm.initialization[0].ip_config[0].ipv4[0].address == "${var.reviewer_nodes[k].ip}/${var.network_prefix}" &&
    vm.initialization[0].ip_config[0].ipv4[0].gateway == var.gateway])
    error_message = "a VM's cloud-init address or gateway is not its Home one while lab_vlan_guests is empty."
  }
}

run "a_listed_reviewer_moves_and_no_other" {
  command = plan
  variables {
    lab_vlan_guests = ["reviewer-2"]
  }

  assert {
    condition     = proxmox_virtual_environment_vm.reviewer["reviewer-2"].network_device[0].vlan_id == 3
    error_message = "reviewer-2 is listed but its NIC is not tagged 3."
  }
  assert {
    condition     = proxmox_virtual_environment_vm.reviewer["reviewer-2"].initialization[0].ip_config[0].ipv4[0].address == "192.168.3.25/24"
    error_message = "reviewer-2's Lab address is not 192.168.3.25/24 (its Home host number on the Lab /24)."
  }
  assert {
    condition     = proxmox_virtual_environment_vm.reviewer["reviewer-2"].initialization[0].ip_config[0].ipv4[0].gateway == "192.168.3.1"
    error_message = "reviewer-2's gateway is not the Lab gateway."
  }
  assert {
    condition = alltrue([for k, vm in proxmox_virtual_environment_vm.reviewer : k == "reviewer-2" || (
      coalesce(vm.network_device[0].vlan_id, 0) == 0 &&
      vm.initialization[0].ip_config[0].ipv4[0].address == "${var.reviewer_nodes[k].ip}/${var.network_prefix}" &&
    vm.initialization[0].ip_config[0].ipv4[0].gateway == var.gateway)])
    error_message = "a VM that is not listed has left Home."
  }
}

run "a_name_that_is_not_a_vm_is_refused" {
  command = plan
  variables {
    lab_vlan_guests = ["reviewer-2", "reviewer-20"]
  }
  expect_failures = [proxmox_virtual_environment_vm.reviewer]
}

run "a_repeated_name_or_another_kind_of_vm_is_refused" {
  command = plan
  variables {
    lab_vlan_guests = ["reviewer-2", "reviewer-2", "dev-operator"]
  }
  expect_failures = [var.lab_vlan_guests]
}
