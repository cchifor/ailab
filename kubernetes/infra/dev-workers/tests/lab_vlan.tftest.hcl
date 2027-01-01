# C1, lab-vlan.tf: a dev worker is on the Lab VLAN only when its name is in lab_vlan_guests. A plan under a mock provider:
# no Proxmox, no state, no credential.
#
#   tofu -chdir=kubernetes/infra/dev-workers init -backend=false && tofu -chdir=kubernetes/infra/dev-workers test

# The image's id is a volume id in the real provider, and import_from checks its form: give the mock one.
mock_provider "proxmox" {
  mock_resource "proxmox_virtual_environment_download_file" {
    defaults = { id = "qnap-nfs:import/noble-server-cloudimg-amd64.qcow2" }
  }
}

variables {
  pve_endpoint              = "https://pve.invalid:8006/"
  pve_api_token             = "test@pve!test=00000000-0000-0000-0000-000000000000"
  pve_ssh_key_path          = "/dev/null"
  dev_worker_ssh_public_key = "ssh-ed25519 AAAAtest test"
}

run "with_the_list_empty_every_vm_keeps_its_home_values" {
  command = plan
  # The list as it is at the C1 merge, and as it is again once every move is undone.
  variables {
    lab_vlan_guests   = []
    infra_vlan_guests = []
  }

  assert {
    condition     = alltrue([for k, v in var.dev_worker_nodes : can(regex("^192\\.168\\.0\\.[0-9]+$", v.ip))])
    error_message = "a dev_worker_nodes entry has left its Home address: the Lab address comes from lab_vlan_guests only."
  }
  assert {
    condition     = alltrue([for k, vm in proxmox_virtual_environment_vm.dev_worker : coalesce(vm.network_device[0].vlan_id, 0) == 0])
    error_message = "a VM's NIC is tagged while lab_vlan_guests is empty."
  }
  assert {
    condition = alltrue([for k, vm in proxmox_virtual_environment_vm.dev_worker :
      vm.initialization[0].ip_config[0].ipv4[0].address == "${var.dev_worker_nodes[k].ip}/${var.network_prefix}" &&
    vm.initialization[0].ip_config[0].ipv4[0].gateway == var.gateway])
    error_message = "a VM's cloud-init address or gateway is not its Home one while lab_vlan_guests is empty."
  }
  assert {
    condition     = alltrue([for k, o in output.dev_worker_vms : o.ip == var.dev_worker_nodes[k].ip])
    error_message = "dev_worker_vms reports another address than the entry's."
  }
}

run "a_listed_worker_moves_and_no_other" {
  command = plan
  variables {
    lab_vlan_guests   = ["dev-worker-2"]
    infra_vlan_guests = []
  }

  assert {
    condition     = proxmox_virtual_environment_vm.dev_worker["dev-worker-2"].network_device[0].vlan_id == 3
    error_message = "dev-worker-2 is listed but its NIC is not tagged 3."
  }
  assert {
    condition     = proxmox_virtual_environment_vm.dev_worker["dev-worker-2"].initialization[0].ip_config[0].ipv4[0].address == "192.168.3.9/24"
    error_message = "dev-worker-2's Lab address is not 192.168.3.9/24 (its Home host number on the Lab /24)."
  }
  assert {
    condition     = proxmox_virtual_environment_vm.dev_worker["dev-worker-2"].initialization[0].ip_config[0].ipv4[0].gateway == "192.168.3.1"
    error_message = "dev-worker-2's gateway is not the Lab gateway."
  }
  assert {
    condition     = output.dev_worker_vms["dev-worker-2"].ip == "192.168.3.9"
    error_message = "dev_worker_vms does not report dev-worker-2's Lab address."
  }
  assert {
    condition = alltrue([for k, vm in proxmox_virtual_environment_vm.dev_worker : k == "dev-worker-2" || (
      coalesce(vm.network_device[0].vlan_id, 0) == 0 &&
      vm.initialization[0].ip_config[0].ipv4[0].address == "${var.dev_worker_nodes[k].ip}/${var.network_prefix}" &&
    vm.initialization[0].ip_config[0].ipv4[0].gateway == var.gateway)])
    error_message = "a VM that is not listed has left Home."
  }
}

run "a_name_that_is_not_a_vm_is_refused" {
  command = plan
  variables {
    lab_vlan_guests = ["dev-worker-2", "dev-worker-20"]
  }
  expect_failures = [proxmox_virtual_environment_vm.dev_worker]
}

run "a_repeated_name_is_refused" {
  command = plan
  variables {
    lab_vlan_guests = ["dev-worker-2", "dev-worker-2"]
  }
  expect_failures = [var.lab_vlan_guests]
}

run "dev_operator_never_moves" {
  command = plan
  variables {
    lab_vlan_guests = ["dev-operator"]
  }
  expect_failures = [var.lab_vlan_guests]
}

# C2, infra-vlan.tf: the operator VM is on the Infra VLAN only when its name is in infra_vlan_guests.
run "the_listed_operator_moves_to_infra_and_no_other" {
  command = plan
  variables {
    lab_vlan_guests   = []
    infra_vlan_guests = ["dev-operator"]
  }

  assert {
    condition     = proxmox_virtual_environment_vm.dev_worker["dev-operator"].network_device[0].vlan_id == 2
    error_message = "dev-operator is listed but its NIC is not tagged 2."
  }
  assert {
    condition     = proxmox_virtual_environment_vm.dev_worker["dev-operator"].initialization[0].ip_config[0].ipv4[0].address == "192.168.2.13/24"
    error_message = "dev-operator's Infra address is not 192.168.2.13/24 (its Home host number on the Infra /24)."
  }
  assert {
    condition     = proxmox_virtual_environment_vm.dev_worker["dev-operator"].initialization[0].ip_config[0].ipv4[0].gateway == "192.168.2.1"
    error_message = "dev-operator's gateway is not the Infra gateway."
  }
  assert {
    condition     = output.dev_worker_vms["dev-operator"].ip == "192.168.2.13"
    error_message = "dev_worker_vms does not report dev-operator's Infra address."
  }
  assert {
    condition = alltrue([for k, vm in proxmox_virtual_environment_vm.dev_worker : k == "dev-operator" || (
      coalesce(vm.network_device[0].vlan_id, 0) == 0 &&
      vm.initialization[0].ip_config[0].ipv4[0].address == "${var.dev_worker_nodes[k].ip}/${var.network_prefix}" &&
    vm.initialization[0].ip_config[0].ipv4[0].gateway == var.gateway)])
    error_message = "a VM that is not listed has left Home."
  }
}

run "a_dev_worker_is_never_an_infra_guest" {
  command = plan
  variables {
    infra_vlan_guests = ["dev-worker-2"]
  }
  expect_failures = [var.infra_vlan_guests]
}

run "an_infra_name_that_is_not_a_vm_is_refused" {
  command = plan
  variables {
    infra_vlan_guests = ["operator-9"]
  }
  expect_failures = [proxmox_virtual_environment_vm.dev_worker]
}
