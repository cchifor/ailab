"""The Proxmox identity of the Relay agent VMs (VM-per-agent provider, relay issue 1051).

    python3 -m unittest discover -s scripts/tests -p "test_relay_agent_identity.py" -v

Checks kubernetes/infra/relay-agent-identity/identity.yaml through scripts/relay_agent_identity.py, against the
inventory (inventory/hosts.yml) and the agent VNet list. No network, no credential, no Proxmox, no OpenBao.

Each refusal test changes ONE thing in a complete sample and expects the validator to name it, so a validator
that stopped checking would fail here, not pass silently.
"""
import contextlib
import copy
import io
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import agent_pins  # noqa: E402
import relay_agent_identity as identity  # noqa: E402

NODES = agent_pins.pve_nodes(agent_pins.load_yaml(agent_pins.INVENTORY))
COMMITTED = agent_pins.load_yaml(identity.IDENTITY)
COMMITTED_VNETS = agent_pins.load_yaml(identity.VNETS)

# Test-only values, in place of the estate's: a refusal test then does not depend on the numbers a pull request
# picks. The committed values are checked by CommittedFile.
SAMPLE_VNETS = {"version": 1, "hosts": {"ai-node3": {
    "apply": True, "zone": "agentz3", "vnet": "agentv3", "cidr": "172.31.253.0/24", "gateway": "172.31.253.1"}}}
SAMPLE_SITE = {"template": {"cores": 4, "memory_mib": 8192, "root_disk_gb": 40}, "test_vm": {"workspace_disk_gb": 30}}


def complete():
    spec = copy.deepcopy(COMMITTED)
    spec["vmid"] = {
        "agent_band": {"lower": 100000, "upper": 100999},
        "build_band": {"lower": 101000, "upper": 101099},
        "template": 102000,
        "next_id": {"lower": 200000, "upper": 299999},
    }
    spec["storage"] = {"vm_disk": "sample-thin", "image": "sample-dir", "dedicated": {
        "source_vg": "samplevg", "source_pool": "samplepool", "size_gib": 100, "image_gib": 10, "vg": "samplestore",
        "pool": "sampledisks"}}
    spec["host_pull"]["tag_pattern"] = r"^sample-host-v([0-9]+)$"
    for token in spec["tokens"].values():
        token["expire_days"] = 90
    return spec


def errors(spec, *, is_complete=True, vnets=SAMPLE_VNETS):
    return identity.validate(spec, NODES, complete=is_complete, vnets=vnets)


def one_error(test, spec, needle, **kwargs):
    found = errors(spec, **kwargs)
    test.assertEqual(len(found), 1, found)
    test.assertIn(needle, found[0])


def row(spec, token, path):
    return next(r for r in spec["acl"] if r["token"] == token and r["path"] == path)


class CommittedFile(unittest.TestCase):
    def test_the_committed_file_passes_check(self):
        self.assertEqual(identity.validate(COMMITTED, NODES, vnets=COMMITTED_VNETS), [])
        self.assertEqual(identity.load()[0], COMMITTED)

    def test_every_choice_is_recorded(self):
        self.assertEqual(identity.validate(COMMITTED, NODES, complete=True, vnets=COMMITTED_VNETS), [])

    def test_the_committed_storage_is_capped_and_is_nobody_else_s(self):
        # Owner decision D23, and the operator's constraints on it.
        storage, capacity = COMMITTED["storage"], COMMITTED["capacity"]
        self.assertNotIn(storage["vm_disk"], identity.ESTATE_STORAGES)
        self.assertNotIn(storage["image"], identity.ESTATE_STORAGES)
        store = storage["dedicated"]
        self.assertEqual((store["source_vg"], store["source_pool"]), ("pve", "data"))
        self.assertGreater(store["size_gib"], identity.store_pool_gib(store) + store["image_gib"])
        # The preflight stops below the warning the pool already has.
        rules = (ROOT / "kubernetes/apps/infrastructure/monitoring/thin-pool-rules.yaml").read_text(encoding="utf-8")
        self.assertIn("> 85", rules)
        self.assertLess(capacity["source_pool_max_percent"], 85)
        self.assertEqual(capacity["guests"], 1)
        self.assertEqual(set(capacity["disk_limits"]), identity.DISK_LIMIT_KEYS)

    def test_cli_check_complete_and_plan(self):
        def run(*argv):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                status = identity.main(list(argv))
            return status, out.getvalue(), err.getvalue()

        status, out, _ = run("check")
        self.assertEqual(status, 0)
        self.assertIn("valid (nulls are 'not chosen yet')", out)
        self.assertEqual(run("check", "--complete")[0], 0)
        status, out, _ = run("plan")
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out)["store"]["vm_disk_id"], COMMITTED["storage"]["vm_disk"])
        with tempfile.TemporaryDirectory() as tmp:
            spec = copy.deepcopy(COMMITTED)
            spec["storage"]["vm_disk"] = None
            path = pathlib.Path(tmp) / "identity.yaml"
            path.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
            for command in ("check", "plan"):
                argv = [command, "--file", str(path)] + (["--complete"] if command == "check" else [])
                status, out, err = run(*argv)
                self.assertEqual((status, out), (1, ""), command)
                self.assertIn("storage.vm_disk: not set (--complete)", err)

    def test_the_four_tokens_and_their_openbao_paths(self):
        self.assertEqual(sorted(COMMITTED["tokens"]), sorted(identity.TOKEN_NAMES))
        paths = {name: f"{t['openbao']['mount']}/{t['openbao']['path']}#{t['openbao']['field']}"
                 for name, t in COMMITTED["tokens"].items()}
        self.assertEqual(paths, {
            "iac-vm": "af/relay-agent-iac/pve-vm#api_token",
            "iac-sdn": "af/relay-agent-iac/pve-sdn#api_token",
            "provider-test": "af/relay-agent-vm/provider-test#api_token",
            "provider": "af/relay-agent-vm/provider#api_token",
        })

    def test_the_applier_tokens_are_privilege_separated_from_each_other(self):
        held = {name: set() for name in identity.TOKEN_NAMES}
        for acl in COMMITTED["acl"]:
            held[acl["token"]] |= set(COMMITTED["roles"][acl["role"]])
        self.assertEqual(held["iac-sdn"], {"SDN.Allocate", "SDN.Audit"})
        self.assertEqual([row["path"] for row in COMMITTED["acl"] if row["token"] == "iac-sdn"], ["/sdn"])
        self.assertNotIn("Sys.Modify", identity.ALLOWED_PRIVILEGES)
        for name in ("iac-vm", "provider-test", "provider"):
            self.assertFalse(held[name] & {"SDN.Allocate", "Sys.Modify"}, name)
        self.assertFalse(any(p.startswith(("VM.", "Datastore.", "Pool.")) for p in held["iac-sdn"]))
        # A VM names its seed, a snippet: newer packages (qemu-server 9.2.11, libpve-storage-perl 9.1.13) want this right.
        self.assertIn("Datastore.AllocateSpace", COMMITTED["roles"]["RelayIacVmImage"])
        # The file read is the applier's, on the build pool only.
        self.assertNotIn("VM.GuestAgent.FileRead", held["provider"] | held["provider-test"])
        # ... and the agent pool has the file write and the audit: owner decision D22, exactly.
        for name in ("provider", "provider-test"):
            self.assertEqual({p for p in held[name] if p.startswith("VM.GuestAgent.")},
                             {"VM.GuestAgent.Audit", "VM.GuestAgent.FileWrite"}, name)
        # ... and the applier's VM token has no row on the agent pool at all.
        self.assertEqual([r for r in COMMITTED["acl"] if r["token"] == "iac-vm" and "agent_pool" in r["path"]], [])
        self.assertNotIn("RelayIacVmAgentPool", COMMITTED["roles"])
        self.assertNotIn("/pool/{agent_pool}", identity.TOKEN_PATHS["iac-vm"])
        self.assertIn("VM.GuestAgent.FileRead", COMMITTED["roles"][row(COMMITTED, "iac-vm", "/pool/{build_pool}")["role"]])

    def test_no_token_holds_a_privilege_of_the_never_list(self):
        never = {
            "Permissions.Modify", "VM.GuestAgent.Unrestricted", "VM.Console", "VM.Migrate", "Datastore.Allocate",
            "Pool.Allocate", "User.Modify", "Sys.Console", "Sys.PowerMgmt",
        }
        self.assertFalse(never & identity.ALLOWED_PRIVILEGES)
        for role, privs in COMMITTED["roles"].items():
            self.assertFalse(never & set(privs), role)
        # VM.Monitor is not a privilege of Proxmox VE 9.2.
        self.assertNotIn("VM.Monitor", identity.ALLOWED_PRIVILEGES)

    def test_the_provider_rows_are_the_s19_table(self):
        for token in ("provider-test", "provider"):
            rows = {r["path"]: sorted(COMMITTED["roles"][r["role"]]) for r in COMMITTED["acl"] if r["token"] == token}
            self.assertEqual(rows, {
                "/pool/{agent_pool}": sorted([
                    "VM.Allocate", "VM.Audit", "VM.PowerMgmt", "VM.Config.Options", "VM.Config.CPU",
                    "VM.Config.Memory", "VM.Config.Disk", "VM.GuestAgent.Audit", "VM.GuestAgent.FileWrite",
                    "Pool.Audit",
                ]),
                "/pool/{build_pool}": ["VM.Audit", "VM.Clone"],
                "/storage/{vm_disk_storage}": ["Datastore.AllocateSpace", "Datastore.Audit"],
                "/sdn/zones/{zone}/{vnet}": ["SDN.Use"],
            })

    def test_no_row_stands_on_a_vmid(self):
        """Proxmox deletes the rows on a VM's id together with the VM, and an image replaces the VM."""
        for paths in ([r["path"] for r in COMMITTED["acl"]], *identity.TOKEN_PATHS.values()):
            self.assertEqual([path for path in paths if path.startswith("/vms")], [])
        spec = complete()
        row(spec, "provider", "/pool/{build_pool}")["path"] = "/vms/{template_vmid}"
        one_error(self, spec, "not an ACL path of this token")

    def test_the_provider_tokens_change_nothing_in_the_build_pool(self):
        """They clone there and look. What starts, stops, configures or deletes a VM, or enters its guest, no row may give them."""
        for name in ("provider-test", "provider"):
            self.assertEqual(identity.TOKEN_PATHS[name]["/pool/{build_pool}"], ({"VM.Clone", "VM.Audit"}, False))
        wrong = set().union(*COMMITTED["roles"].values()) - {"VM.Clone", "VM.Audit"}
        self.assertLessEqual({"VM.Allocate", "VM.PowerMgmt", "VM.Config.Disk", "VM.Config.Options", "VM.GuestAgent.FileRead",
                              "VM.GuestAgent.FileWrite"}, wrong)
        for priv in sorted(wrong):
            with self.subTest(priv):
                spec = complete()
                spec["roles"]["RelayAgentVmTemplate"].append(priv)
                self.assertEqual(len(errors(spec)), 2)
                self.assertTrue(all(f"role RelayAgentVmTemplate holds {priv}, which this token may not have on this path" in line
                                    for line in errors(spec)), errors(spec))

    def test_every_token_with_a_pool_of_its_own_sees_which_vms_are_in_it(self):
        # Proxmox drops `pool` from an entry of /cluster/resources, and hides the pool from /pools, without
        # Pool.Audit on that pool. The provider and the Jobs' driver both find their VMs by it. The build pool is not the
        # provider's own: that row of the two provider tokens, by name, and no other.
        rows = [r for r in COMMITTED["acl"] if r["path"].startswith("/pool/")]
        self.assertEqual({r["token"] for r in rows}, {"iac-vm", "provider-test", "provider"})
        without = {(r["token"], r["path"], r["role"]) for r in rows if "Pool.Audit" not in COMMITTED["roles"][r["role"]]}
        self.assertEqual(without, {("provider-test", "/pool/{build_pool}", "RelayAgentVmTemplate"),
                                   ("provider", "/pool/{build_pool}", "RelayAgentVmTemplate")})
        self.assertEqual(identity.READS_NO_POOL, without)

    def test_a_second_row_without_the_pool_s_audit_is_refused(self):
        """Another token, another pool, another role with the same two rights: none is the row that is excepted."""
        needle = "lacks Pool.Audit: without it the pool reads as empty"
        for token, path in (("provider", "/pool/{agent_pool}"), ("provider-test", "/pool/{agent_pool}"),
                            ("iac-vm", "/pool/{build_pool}")):
            with self.subTest(token=token, path=path):
                spec = complete()
                row(spec, token, path)["role"] = "RelayAgentVmTemplate"
                self.assertEqual([line for line in errors(spec) if "lacks" in line and needle not in line], [])
                self.assertEqual(len([line for line in errors(spec) if f"({token} on {path})" in line and needle in line]), 1)
        for token in ("provider", "provider-test"):
            with self.subTest(token=token, role="another"):
                spec = complete()
                spec["roles"]["RelayAnother"] = ["VM.Clone", "VM.Audit"]
                row(spec, token, "/pool/{build_pool}")["role"] = "RelayAnother"
                one_error(self, spec, f"({token} on /pool/{{build_pool}}): role RelayAnother {needle}")
        # The row itself needs the audit of the VM.
        spec = complete()
        spec["roles"]["RelayAgentVmTemplate"] = ["VM.Clone"]
        self.assertEqual(len(errors(spec)), 2)
        self.assertTrue(all("role RelayAgentVmTemplate lacks VM.Audit" in line for line in errors(spec)), errors(spec))

    def test_only_two_rows_propagate(self):
        self.assertEqual(
            sorted((r["token"], r["path"]) for r in COMMITTED["acl"] if r["propagate"]),
            [("iac-sdn", "/sdn"), ("iac-vm", "/sdn/zones/{zone}")],
        )

    def test_nothing_else_in_this_repository_hands_out_a_vmid_of_ours(self):
        """Every number that a manifest, module or inventory here writes as a VMID. A VMID that is computed, or taken in
        the UI, is not seen: against the second the bootstrap sets the cluster's next-id range beside the bands."""
        vmid = COMMITTED["vmid"]
        bands = [(vmid[name]["lower"], vmid[name]["upper"]) for name in ("agent_band", "build_band")]
        ours = [*bands, (vmid["template"], vmid["template"])]
        listed = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(ROOT), "ls-files", "-z", "--cached", "--others",
                                 "--exclude-standard"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        found = {}
        for name in listed.stdout.split("\0"):
            if (re.search(r"\.(tf|tfvars|tfvars\.example|ya?ml|json)$", name) and not re.search("relay[-_]agent", name)
                    and (ROOT / name).is_file()):
                text = (ROOT / name).read_text(encoding="utf-8", errors="replace")
                for number in re.findall(r"""(?i)vm_?id["']?\s*[:=]\s*["']?([0-9]{3,9})\b""", text):
                    found.setdefault(int(number), name)
        self.assertTrue({4001, 4101, 4201, 4301, 4501, 5005} <= set(found), "the estate's own guests were not found")
        self.assertEqual({n: name for n, name in found.items() if any(low <= n <= high for low, high in ours)}, {})
        plan = (ROOT / "docs/network-plan.md").read_text(encoding="utf-8")
        for low, high in bands:
            self.assertIn(f"`{low}`–`{high}`", plan)
        self.assertIn(f"`{vmid['template']}`", plan)

    def test_the_mirror_is_the_git_source_flux_reads(self):
        sync = (ROOT / "kubernetes/apps/clusters/ai/flux-system/gotk-sync.yaml").read_text(encoding="utf-8")
        active = [line.split("url:", 1)[1].strip() for line in sync.splitlines()
                  if "url:" in line and not line.lstrip().startswith("#")]
        self.assertEqual(active, [COMMITTED["host_pull"]["mirror_url"]])


class CompleteSample(unittest.TestCase):
    def test_the_sample_is_complete(self):
        self.assertEqual(errors(complete()), [])

    def test_complete_needs_the_nodes_zone_and_vnet(self):
        found = errors(complete(), vnets=COMMITTED_VNETS)
        if COMMITTED_VNETS["hosts"]["ai-node3"]["zone"] is None:
            self.assertEqual(len(found), 2, found)
            self.assertIn("hosts.ai-node3.zone is not set", found[0])
        self.assertEqual(errors(complete(), is_complete=False, vnets=None), [])

    # ---- the one-field mutations of the success measure ----

    def test_a_band_inside_the_estate_range_is_refused(self):
        for band in ({"lower": 4500, "upper": 4599}, {"lower": 3990, "upper": 4000}, {"lower": 6999, "upper": 7100}):
            spec = complete()
            spec["vmid"]["agent_band"] = band
            one_error(self, spec, "touches 4000-6999")

    def test_a_next_id_range_over_the_estate_range_is_refused(self):
        for lower, upper in ((4000, 6999), (100, 4000), (6999, 9000), (5000, 5000), (100, 9000)):
            with self.subTest(lower=lower, upper=upper):
                spec = complete()
                spec["vmid"]["next_id"] = {"lower": lower, "upper": upper}
                one_error(self, spec, f"vmid.next_id: {lower}-{upper} touches 4000-6999")
        spec = complete()
        spec["vmid"]["next_id"] = {"lower": 100, "upper": 3999}
        self.assertEqual(errors(spec), [])

    def test_overlapping_bands_are_refused(self):
        spec = complete()
        spec["vmid"]["build_band"] = {"lower": 100999, "upper": 101099}
        one_error(self, spec, "overlaps vmid.build_band")

    def test_a_next_id_range_over_a_band_is_refused(self):
        spec = complete()
        spec["vmid"]["next_id"] = {"lower": 100500, "upper": 299999}
        found = errors(spec)
        self.assertTrue(found)
        self.assertTrue(all("overlaps vmid.next_id" in line or "is inside vmid.next_id" in line for line in found), found)

    def test_a_template_vmid_inside_a_band_is_refused(self):
        for vmid, band in ((100500, "agent_band"), (101000, "build_band"), (250000, "next_id")):
            spec = complete()
            spec["vmid"]["template"] = vmid
            one_error(self, spec, f"vmid.template: {vmid} is inside vmid.{band}")
        spec = complete()
        spec["vmid"]["template"] = 5000
        one_error(self, spec, "is inside 4000-6999")

    def test_an_acl_on_the_root_is_refused(self):
        for path in ("/", "/vms", "/nodes", "/access", "/access/groups", "/pool", "/storage", "/sdn"):
            # The provider rows share their roles with the test token's, so the path is the only finding.
            spec = complete()
            row(spec, "provider", "/pool/{agent_pool}")["path"] = path
            one_error(self, spec, "not an ACL path of this token")
        for path in ("/", "/vms", "/nodes", "/access", "/pool", "/storage", "/sdn"):
            spec = complete()
            row(spec, "iac-vm", "/pool/{build_pool}")["path"] = path
            found = errors(spec)
            self.assertIn(f"(iac-vm on {path}): not an ACL path of this token", found[0])
            self.assertEqual(found[1:], ["roles.RelayIacVmBuildPool: no ACL row uses it"])

    def test_a_role_with_a_privilege_outside_the_allowed_list_is_refused(self):
        for priv in ("Permissions.Modify", "VM.GuestAgent.Unrestricted", "VM.Console", "Datastore.Allocate",
                     "Pool.Allocate", "VM.Monitor", "Sys.Audit"):
            spec = complete()
            spec["roles"]["RelayIacVmBuildPool"].append(priv)
            found = errors(spec)
            self.assertEqual(len(found), 2, found)
            self.assertIn(f"{priv} is outside the allowed list of every token", found[0])
            self.assertIn(f"holds {priv}, which this token may not have on this path", found[1])

    def test_a_role_that_does_not_see_its_own_pool_is_refused(self):
        for role in ("RelayIacVmBuildPool", "RelayAgentVmPool"):
            for priv in ("VM.Audit", "Pool.Audit"):
                spec = complete()
                spec["roles"][role].remove(priv)
                found = errors(spec)
                self.assertTrue(found)
                for line in found:
                    self.assertIn(f"role {role} lacks {priv}: without it the pool reads as empty", line)

    def test_the_agent_pool_holding_the_template_is_refused(self):
        spec = complete()
        spec["template"]["pool"] = "agent"
        one_error(self, spec, "never of the agent pool")
        spec = complete()
        spec["pools"]["build"] = spec["pools"]["agent"]
        one_error(self, spec, "the build pool must not be the agent pool")

    # ---- privilege separation, path by path ----

    def test_a_privilege_allowed_elsewhere_is_refused_on_the_wrong_path(self):
        cases = (
            # the file read never reaches the agent pool
            ("RelayAgentVmPool", "VM.GuestAgent.FileRead"),
            # the VM token never changes the network
            ("RelayIacVmNet", "SDN.Allocate"),
            ("RelayIacVmNode", "SDN.Audit"),
            # the SDN token never touches a VM or a storage
            ("RelayIacSdn", "VM.Audit"),
            ("RelayIacSdn", "Sys.AccessNetwork"),
            # the provider's S19 table
            ("RelayAgentVmPool", "VM.Config.Network"),
            ("RelayAgentVmPool", "VM.Clone"),
            ("RelayAgentVmTemplate", "VM.Allocate"),
            ("RelayAgentVmBridge", "SDN.Audit"),
            ("RelayIacVmDisk", "Datastore.AllocateTemplate"),
        )
        for role, priv in cases:
            spec = complete()
            spec["roles"][role].append(priv)
            found = errors(spec)
            self.assertTrue(found, (role, priv))
            for line in found:
                self.assertIn(f"role {role} holds {priv}", line)

    def test_a_token_takes_no_path_of_another_token(self):
        for token, path in (("iac-vm", "/sdn"), ("iac-vm", "/nodes/ai-node1"), ("iac-sdn", "/pool/{agent_pool}"),
                            ("iac-vm", "/pool/{agent_pool}"),
                            ("provider", "/vms/{template_vmid}"), ("provider", "/storage/{image_storage}"),
                            ("provider-test", "/nodes/{node}"), ("iac-sdn", "/nodes/{node}"),
                            ("iac-sdn", "/nodes/ai-node2")):
            spec = complete()
            target = next(r for r in spec["acl"] if r["token"] == token)
            target["path"] = path
            found = errors(spec)
            self.assertTrue(any("not an ACL path of this token" in line for line in found), (token, path, found))

    def test_propagate_is_refused_where_it_is_not_allowed(self):
        for token, path in (("iac-vm", "/pool/{build_pool}"), ("iac-vm", "/nodes/{node}"),
                            ("provider", "/pool/{build_pool}"), ("provider", "/sdn/zones/{zone}/{vnet}")):
            spec = complete()
            row(spec, token, path)["propagate"] = True
            one_error(self, spec, "propagate must be false on this path")

    def test_a_node_outside_the_inventory_is_refused(self):
        spec = complete()
        spec["node"] = "ai-node9"
        self.assertIn("node: 'ai-node9' is not a Proxmox host of the inventory", errors(spec))

    # ---- users, tokens, roles ----

    def test_two_tokens_on_one_user_are_refused(self):
        spec = complete()
        spec["tokens"]["iac-sdn"]["user"] = spec["tokens"]["iac-vm"]["user"]
        found = errors(spec)
        self.assertTrue(any("one token per user" in line for line in found), found)

    def test_a_user_outside_the_pve_realm_is_refused(self):
        spec = complete()
        comment = spec["users"].pop("relay-iac-vm@pve")
        spec["users"]["relay-iac-vm@pam"] = comment
        spec["tokens"]["iac-vm"]["user"] = "relay-iac-vm@pam"
        one_error(self, spec, "not <name>@pve")

    def test_an_openbao_path_the_applier_could_read_is_refused_for_a_provider_token(self):
        spec = complete()
        spec["tokens"]["provider"]["openbao"]["path"] = "relay-agent-iac/provider"
        one_error(self, spec, "tokens.provider.openbao: must be af/relay-agent-vm/provider")

    def test_a_role_no_row_uses_and_a_row_with_no_role_are_refused(self):
        spec = complete()
        spec["roles"]["RelayExtra"] = ["VM.Audit"]
        one_error(self, spec, "roles.RelayExtra: no ACL row uses it")
        spec = complete()
        row(spec, "iac-vm", "/nodes/{node}")["role"] = "Missing"
        found = errors(spec)
        self.assertTrue(any("role 'Missing' is not under `roles`" in line for line in found), found)

    def test_a_second_row_for_a_path_and_an_unknown_key_are_refused(self):
        spec = complete()
        spec["acl"].append(copy.deepcopy(row(spec, "provider", "/pool/{agent_pool}")))
        one_error(self, spec, "a second row for the same token and path")
        spec = complete()
        spec["groups"] = {}
        one_error(self, spec, "unknown key 'groups'")
        spec = complete()
        spec["storage"]["extra"] = "x"
        one_error(self, spec, "storage: unknown key 'extra'")

    def test_storage_and_host_pull_rules(self):
        spec = complete()
        spec["storage"]["image"] = spec["storage"]["vm_disk"]
        one_error(self, spec, "vm_disk and image are two storages")
        for key in ("vm_disk", "image"):
            for taken in ("local", "local-lvm", "qnap-nfs"):
                spec = complete()
                spec["storage"][key] = taken
                one_error(self, spec, f"storage.{key}: {taken} holds other guests")
        for change, needle in (
            ({"vg": "samplevg"}, "a volume group of its own"),
            ({"size_gib": 40}, "GiB are left for VM disks"),
            ({"size_gib": 0}, "whole numbers from 1 to 4096"),
            ({"image_gib": "10"}, "whole numbers from 1 to 4096"),
            ({"pool": "vm-disks"}, "storage.dedicated.pool"),
            ({"quota": 1}, "unknown key 'quota'"),
        ):
            spec = complete()
            spec["storage"]["dedicated"].update(change)
            one_error(self, spec, needle)
        for key, bad in (("guests", 0), ("memory_reserve_mib", 100), ("source_pool_max_percent", 85),
                         ("source_pool_max_percent", True)):
            spec = complete()
            spec["capacity"][key] = bad
            one_error(self, spec, f"capacity.{key}: must be a whole number")
        spec = complete()
        spec["capacity"]["disk_limits"]["iops_write"] = 0
        one_error(self, spec, "capacity.disk_limits.iops_write: must be a whole number")
        spec = complete()
        spec["host_pull"]["mirror_url"] = "https://user:secret@example.org/x.git"
        one_error(self, spec, "host_pull.mirror_url")
        spec = complete()
        spec["host_pull"]["other_hosts"] = "all"
        one_error(self, spec, "host_pull.other_hosts: must be guard or nothing")
        spec = complete()
        spec["host_pull"]["tag_pattern"] = "sample-([0-9]+)"
        one_error(self, spec, "must be anchored")
        for pattern in (r"^sample-v[0-9]+$", r"^sample-v([0-9]+)\.([0-9]+)$"):
            spec = complete()
            spec["host_pull"]["tag_pattern"] = pattern
            one_error(self, spec, "exactly one group")

    def test_each_null_is_named_by_complete(self):
        for path in (("vmid", "template"), ("storage", "vm_disk"), ("storage", "image"), ("storage", "dedicated"),
                     ("capacity", "guests"), ("host_pull", "tag_pattern"), ("tokens", "provider", "expire_days")):
            spec = complete()
            target = spec
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = None
            one_error(self, spec, f"{'.'.join(path)}: not set (--complete)")
            self.assertEqual(errors(spec, is_complete=False), [])
        spec = complete()
        spec["vmid"]["agent_band"]["upper"] = None
        one_error(self, spec, "lower and upper are set together")


class Plan(unittest.TestCase):
    def setUp(self):
        self.plan = identity.plan(complete(), SAMPLE_VNETS, SAMPLE_SITE, agent_pins.load_yaml(agent_pins.INVENTORY))

    def test_every_path_is_concrete(self):
        paths = sorted({r["path"] for r in self.plan["acls"]})
        self.assertEqual(paths, [
            "/nodes/ai-node3",
            "/pool/relay-agent-vms", "/pool/relay-agent-vms-build",
            "/sdn", "/sdn/zones/agentz3", "/sdn/zones/agentz3/agentv3",
            "/storage/sample-dir", "/storage/sample-thin",
        ])
        self.assertNotIn("{", "".join(r["path"] for r in self.plan["acls"]))

    def test_shape(self):
        self.assertEqual(self.plan["schema"], "relay-agent-identity-plan/1")
        self.assertEqual(self.plan["nodes"], ["ai-node1", "ai-node2", "ai-node3"])
        self.assertEqual(self.plan["node"], "ai-node3")
        self.assertEqual(self.plan["networks"], {"ai-node3": {
            "zone": "agentz3", "vnet": "agentv3", "cidr": "172.31.253.0/24", "gateway": "172.31.253.1"}})
        self.assertEqual([p["id"] for p in self.plan["pools"]], ["relay-agent-vms", "relay-agent-vms-build"])
        self.assertEqual([t["name"] for t in self.plan["tokens"]], list(identity.TOKEN_NAMES))
        self.assertEqual(self.plan["template_vmid"], 102000)
        self.assertEqual(self.plan["vmid_bands"], [{"lower": 100000, "upper": 100999}, {"lower": 101000, "upper": 101099}])

    def test_the_store_is_one_volume_and_everything_fits_in_it(self):
        store = self.plan["store"]
        self.assertEqual(store, {
            "vm_disk_id": "sample-thin", "image_id": "sample-dir", "source_vg": "samplevg", "source_pool": "samplepool",
            "vg": "samplestore", "pool": "sampledisks", "size_gib": 100, "image_gib": 10, "pool_gib": 86,
            "metadata_gib": 1,
        })
        self.assertLess(store["pool_gib"] + store["image_gib"] + 2 * store["metadata_gib"], store["size_gib"])

    def test_the_size_of_a_guest_comes_from_site_yaml(self):
        self.assertEqual(self.plan["guest"], {"cores": 4, "memory_mib": 8192, "root_gib": 40, "workspace_gib": 30})
        unset = identity.plan(complete(), SAMPLE_VNETS, None)
        self.assertEqual(set(unset["guest"].values()), {None})
        self.assertIsNone(unset["api_address"])
        # Where the node's API is asked: the inventory's address, typed nowhere else.
        inventory = agent_pins.load_yaml(agent_pins.INVENTORY)
        self.assertEqual(self.plan["api_address"],
                         inventory["all"]["children"]["pve_nodes"]["hosts"]["ai-node3"]["ansible_host"])
        # The keys this reads are keys of the committed site.yaml: a rename there fails here.
        site = agent_pins.load_yaml(identity.SITE)
        for section, key in (("template", "cores"), ("template", "memory_mib"), ("template", "root_disk_gb"),
                             ("test_vm", "workspace_disk_gb")):
            self.assertIn(key, site[section], section)

    def test_the_owner_bootstrap_accepts_the_plan(self):
        # The reader of this JSON is scripts/relay_agent_bootstrap_lib.py (`plan-check`). It is another work
        # item's file; when it is in the checkout, its own check must accept what `plan` prints.
        if not (ROOT / "scripts/relay_agent_bootstrap_lib.py").exists():
            self.skipTest("scripts/relay_agent_bootstrap_lib.py is not in this checkout")
        import relay_agent_bootstrap_lib as lib

        self.assertEqual(lib.PLAN_SCHEMA, identity.PLAN_SCHEMA)
        checked = lib.check_plan(json.loads(json.dumps(self.plan)))
        self.assertEqual(len(checked["acls"]), len(self.plan["acls"]))

    def test_cli_plan_prints_the_json_of_a_complete_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = {}
            for name, doc in (("identity.yaml", complete()), ("vnets.yaml", SAMPLE_VNETS), ("site.yaml", SAMPLE_SITE)):
                files[name] = pathlib.Path(tmp) / name
                files[name].write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                status = identity.main(["plan", "--file", str(files["identity.yaml"]), "--vnets", str(files["vnets.yaml"]),
                                        "--site", str(files["site.yaml"])])
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(out.getvalue()), self.plan)

    def test_an_unreadable_file_is_exit_2(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            status = identity.main(["check", "--file", str(ROOT / "no-such-identity.yaml")])
        self.assertEqual(status, 2)


if __name__ == "__main__":
    unittest.main()
