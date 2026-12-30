# C1, lab-vlan.tf: a runner is on the Lab VLAN only when its name is in lab_vlan_guests. A plan under a mock provider:
# no Proxmox, no state, no credential.
#
#   tofu -chdir=kubernetes/infra/runners init -backend=false && tofu -chdir=kubernetes/infra/runners test

# The image's id is a volume id in the real provider, and import_from checks its form: give the mock one.
mock_provider "proxmox" {
  mock_resource "proxmox_virtual_environment_download_file" {
    defaults = { id = "qnap-nfs:import/noble-server-cloudimg-amd64.qcow2" }
  }
}

variables {
  pve_endpoint          = "https://pve.invalid:8006/"
  pve_api_token         = "test@pve!test=00000000-0000-0000-0000-000000000000"
  pve_ssh_key_path      = "/dev/null"
  runner_ssh_public_key = "ssh-ed25519 AAAAtest test"
}

run "with_the_list_empty_every_runner_keeps_its_home_values" {
  command = plan
  # The list as it is at the C1 merge, and as it is again once every move is undone.
  variables {
    lab_vlan_guests = []
  }

  assert {
    condition     = alltrue([for k, v in var.runner_nodes : can(regex("^192\\.168\\.0\\.[0-9]+$", v.ip))])
    error_message = "a runner_nodes entry has left its Home address: the Lab address comes from lab_vlan_guests only."
  }
  assert {
    condition     = alltrue([for k, vm in proxmox_virtual_environment_vm.runner : coalesce(vm.network_device[0].vlan_id, 0) == 0])
    error_message = "a runner's NIC is tagged while lab_vlan_guests is empty."
  }
  assert {
    condition = alltrue([for k, vm in proxmox_virtual_environment_vm.runner :
      vm.initialization[0].ip_config[0].ipv4[0].address == "${var.runner_nodes[k].ip}/${var.network_prefix}" &&
    vm.initialization[0].ip_config[0].ipv4[0].gateway == var.gateway])
    error_message = "a runner's cloud-init address or gateway is not its Home one while lab_vlan_guests is empty."
  }
  assert {
    condition     = alltrue([for k, o in output.runner_vms : o.ip == var.runner_nodes[k].ip])
    error_message = "runner_vms reports another address than the entry's."
  }
}

run "a_listed_runner_moves_and_no_other" {
  command = plan
  variables {
    lab_vlan_guests = ["ci-runner-2"]
  }

  assert {
    condition     = proxmox_virtual_environment_vm.runner["ci-runner-2"].network_device[0].vlan_id == 3
    error_message = "ci-runner-2 is listed but its NIC is not tagged 3."
  }
  assert {
    condition     = proxmox_virtual_environment_vm.runner["ci-runner-2"].initialization[0].ip_config[0].ipv4[0].address == "192.168.3.15/24"
    error_message = "ci-runner-2's Lab address is not 192.168.3.15/24 (its Home host number on the Lab /24)."
  }
  assert {
    condition     = proxmox_virtual_environment_vm.runner["ci-runner-2"].initialization[0].ip_config[0].ipv4[0].gateway == "192.168.3.1"
    error_message = "ci-runner-2's gateway is not the Lab gateway."
  }
  assert {
    condition     = output.runner_vms["ci-runner-2"].ip == "192.168.3.15"
    error_message = "runner_vms does not report ci-runner-2's Lab address."
  }
  assert {
    condition = alltrue([for k, vm in proxmox_virtual_environment_vm.runner : k == "ci-runner-2" || (
      coalesce(vm.network_device[0].vlan_id, 0) == 0 &&
      vm.initialization[0].ip_config[0].ipv4[0].address == "${var.runner_nodes[k].ip}/${var.network_prefix}" &&
    vm.initialization[0].ip_config[0].ipv4[0].gateway == var.gateway)])
    error_message = "a runner that is not listed has left Home."
  }
}

run "a_name_that_is_not_a_runner_is_refused" {
  command = plan
  variables {
    lab_vlan_guests = ["ci-runner-2", "ci-runner-20"]
  }
  expect_failures = [proxmox_virtual_environment_vm.runner]
}

run "dev_operator_or_a_repeated_name_is_refused" {
  command = plan
  variables {
    lab_vlan_guests = ["ci-runner-2", "ci-runner-2", "dev-operator"]
  }
  expect_failures = [var.lab_vlan_guests]
}
