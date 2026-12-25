# Runbook: the Relay agent VM image role

Status: **DRAFT, nothing applied.** The role has not run under Ansible, on a machine or in a
container, and its CI workflow has never run. What was checked offline is under
[Checks](#checks); what was not is under [What is not proved](#what-is-not-proved).

This is stages S17a and S17b of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, section A4 "Guest contract"). The role
`ansible/roles/relay_agent_vm` turns a fresh Ubuntu 24.04 machine into the content of the template
that every agent VM is cloned from. Building the qcow2 from it and signing it is S18a; importing it
as a Proxmox template is S18b (`docs/runbooks/relay-agent-vm-template.md`, not written yet).

ailab #2660 (the tool manifest) is merged on the branch this was drafted from:
`ansible/roles/dev_worker/files/tool-manifest.json` is there, and the role reads it.

The role is applied to a throwaway **build machine** only. It purges the SSH server and never
starts Docker, so it must never reach a host of `inventory/hosts.yml`. It refuses any host that is
in an inventory group other than `relay_agent_vm_image`, and that group is not in the inventory.

## What the image holds

Everything with a version comes from the dev_worker tool manifest. The role repeats no version,
package name, URL or checksum, and `scripts/tests/test_relay_agent_vm_image.py` fails if it does.

| Part | Source | Task file |
| --- | --- | --- |
| Base packages, `yq`, `tmux`, `qemu-guest-agent` | the manifest's `packages.yml` tools, less `ufw` and `postgresql-client` | `packages.yml` |
| The user and group `relay`, uid and gid 2000, no password, no key, no sudo rule | the guest units name them | `user.yml` |
| Docker CE, buildx, Compose; `data-root` `/workspace/docker`; `default-address-pools` `10.251.0.0/16` in /24s; enabled, not started; `docker.service` requires the `/workspace` mount | the manifest's `docker.yml` tools, less `oxker` | `docker.yml` |
| `kernel.panic=10` | the dev_worker role's value | `kernel_panic.yml` |
| bubblewrap and the `bwrap-userns` AppArmor profile | the dev_worker role's profile file, read from that role | `sandbox.yml` |
| Node (NodeSource, the manifest's major) | the manifest | `node.yml` |
| Claude Code and Codex in `~relay/.npm-global`; Pi on its own Node in `/opt/qwen-pi` | the manifest | `harness.yml` |
| Python, Go, Rust (`/opt/rust`) | the manifest's `toolchains.yml` tools | `toolchains.yml` |
| `kubectl`, Helm, k9s | the manifest's `k8s_tools.yml` tools | `k8s_tools.yml` |
| Playwright's OS libraries (no browser, no npm package) | the role's own list, see below | `playwright.yml` |
| The eight guest unit files, three of them enabled; `/opt/relay/{bin,runtime,etc}`; a PATH drop-in for the two units the harness runs below | the relay repository's `deploy/vm-guest/`, pinned by sha256 | `guest_units.yml` |
| `tools-parity` and `relay-agent-vm-image-check` | `scripts/tools-parity.py`, the role | `checks.yml` |

`vars/main.yml` lists every manifest tool the image does **not** take, each with its reason. A tool
added to the manifest stops the role, and the offline test, until it is put in one list or the other.

## What the image must not hold

Plan A4 excludes sshd, ttyd, Caddy, cloudflared, any user key and any credential.

- `exclusions.yml` purges `openssh-server`, `openssh-sftp-server`, `ttyd`, `caddy` and
  `cloudflared`, removes SSH host keys, and tells cloud-init to create no user, import no key and
  generate no host key.
- The role never deletes a user key or a credential. A key in a build machine means the build was
  done wrong, so `relay-agent-vm-image-check` fails the build and names the path. It never prints a
  file's content.
- The check also fails on a Docker daemon with a TCP listener, a guest unit that is missing or not
  enabled as the relay repository's README says, and a build guard left behind.

Run it again on a mounted image with `--root <mount point>`.

## Proposed values, not decisions

Each is a default in `defaults/main.yml`. None has been agreed with the plan owner.

| Value | Proposed | Why it needs a decision |
| --- | --- | --- |
| uid and gid of `relay` | 2000 | Files on a workspace volume outlive the instance. Once a volume exists the numbers cannot change. |
| `relay` in the `docker` group | yes | Compose parity needs the socket. It is root in the guest, which the contract already assumes. |
| `relay` has no sudo rule | none | The contract says guest code is root; whether the harness also gets `sudo` is not stated anywhere. |
| PATH for the harness | a drop-in on `relay-holder.service` and `relay-turn-driver.service` | systemd reads no `profile.d` file, so without it the harness finds no `claude`, `codex`, `pi` or `cargo`. The units are the relay repository's; it may prefer to carry the PATH in `holder.env`. |
| Claude Code and Codex versions | exactly the manifest's | On a dev-worker the Claude Code version is a floor and the role installs `@latest`. An image must build the same twice. Both CLIs can still update themselves in a running guest. |
| `features.containerd-snapshotter` | `false` | See [What is not proved](#what-is-not-proved). |
| Kubernetes clients and language toolchains in the image | yes | Plan A4 does not list them. The relay repository's parity probe has rows for both. |
| `bao`, `gh` | not in the image | Not in A4. How a guest reaches OpenBao is O11 and S44b; the forge is reached through the gateway (S47, S48). |

The agent segment's subnet is **not** set: `relay_agent_vm_segment_cidr` is empty, operator decides
(O1), and `docs/network-plan.md` gets its row in the change that creates the segment (S20b). Once it
is set, the role refuses a Docker pool that overlaps it.

## What the build job hands over

Three things are not in this repository, because the relay repository owns them.

1. `relay_agent_vm_guest_units_source_dir`: a directory on the controller with the release's
   `deploy/vm-guest/` files.
2. `relay_agent_vm_guest_units_sha256`: the reviewed hash of each of the eight files. Compute them
   from the release, not from a Windows checkout (CRLF changes the bytes):

   ```bash
   cd <relay release>/deploy/vm-guest && sha256sum *.service *.path *.mount *.conf
   ```

   Record them where the build job is reviewed, as `relay_agent_skill_release` does for the skill.
3. `relay_agent_vm_release_files`: the content the units start, each with `src`, `dest`, `sha256`
   and `mode`. The units need `/opt/relay/bin/relay-connector`, `/opt/relay/bin/relay-holder`,
   `/opt/relay/runtime/fleet-devvm.mjs`, `/opt/relay/etc/profiles.json`,
   `/opt/relay/etc/holder-approval.json` and `/opt/relay/etc/holder.env`. None is a secret.

Without 1 and 2 the role stops in its first seconds. Without 3 it builds an image whose units have
nothing to start; `relay-agent-vm-image-check --require-release-content` fails on that image.

## How the build job applies it (for S18a)

1. Start from the Ubuntu 24.04 cloud image, on a machine with its own kernel (a KVM guest), so that
   `relay_agent_vm_kernel_checks` stays `true`: the AppArmor profile is loaded and bubblewrap is
   exercised as `relay`.
2. Run `ansible/relay-agent-vm-image.yml` **inside** the build machine with a local connection, or
   over a channel that is not SSH. `exclusions.yml` purges the SSH server near the end; a play that
   arrived over SSH would lose its transport before `checks.yml`.
3. The role denies service starts from package installs while it runs (`/usr/sbin/policy-rc.d`) and
   removes that file at the end. If the role fails midway the file stays; discard the machine.
4. Seal the image as the last step, after the role: `/etc/machine-id` holding the single line
   `uninitialized`, logs, apt lists and shell history cleared. The role does not seal.
5. On the sealed image run both checks and keep their output with the image's digest:

   ```bash
   relay-agent-vm-image-check --root <mount> --require-release-content --sealed
   runuser -u relay -- env HOME=/home/relay tools-parity --check    # in a boot of the image
   ```

   Both end with a line that says `0 failed`.

## Checks

Offline, no machine and no network:

```bash
python3 -m unittest discover -s scripts/tests -p "test_relay_agent_vm_image.py" -v
RELAY_GUEST_UNITS=<relay>/deploy/vm-guest python3 -m unittest discover -s scripts/tests -p "test_relay_agent_vm_image.py" -v
```

The second form also compares the role's unit list, install targets and user with a relay checkout.

In a container, with the network and no credential (several minutes; not privileged):

```bash
bash ansible/roles/relay_agent_vm/tests/test-converge-docker.sh
RELAY_GUEST_UNITS=<relay>/deploy/vm-guest PLAYWRIGHT_VERSION=<x.y.z> bash ansible/roles/relay_agent_vm/tests/test-converge-docker.sh
```

It starts from an Ubuntu 24.04 with an SSH server, applies the role, applies it again (no change),
and asserts the exclusions, both `0 failed` lines, and that the image check fails when a key or the
SSH server is put back. With `PLAYWRIGHT_VERSION` it also compares the library list with that
Playwright release.

### CI

`.gitea/workflows/relay-agent-vm-image.yaml` runs the lint and the container converge on a PR that
touches the role or what it reads. Before it is merged the operator confirms:

- the runners may reach the hosts the converge downloads from (the workflow's header lists them);
- the `ansible-lint` and `yamllint` versions, which this repository pins nowhere else;
- the repository variable `RELAY_AGENT_VM_UBUNTU_IMAGE`, `ubuntu:24.04` by digest.

## Operator acts

1. Owner: the rows of [Proposed values](#proposed-values-not-decisions), the uid and gid first.
2. Operator: the three CI points above; then see the workflow green on the PR. That run is the
   plan's success measure for S17a and S17b, and the first time the role runs at all.
3. Operator, with the Relay release the image is built for: the eight unit hashes and the release
   files with their hashes (S18a).
4. Owner or operator: a Playwright version to compare the library list with, and that comparison
   run once.
5. Whoever commits: `git update-index --chmod=+x` on
   `ansible/roles/relay_agent_vm/files/relay-agent-vm-image-check.py`,
   `ansible/roles/relay_agent_vm/tests/test-converge-docker.sh` and
   `ansible/roles/relay_agent_vm/tests/converge/converge.sh`, to match the neighbouring scripts.

No act here touches Proxmox, OpenBao, Gitea's settings or the cluster.

## What is not proved

- **The role under Ansible.** No task has been run. The offline test parses every YAML file and
  every Jinja string and evaluates the list variables and templates with plain jinja2 and stand-ins
  for Ansible's filters. Whether each task does what its name says is the converge check's.
- **`ansible-lint`.** It does not run on the workstation the draft was written on. Expect findings on
  the first CI run.
- **Idempotence.** "A second run changes nothing" is asserted by the converge check and has not been
  seen. The apt tasks that refresh the cache after adding a repository are the likeliest to report a
  change.
- **Playwright's library list.** Written from memory of Playwright's table for Ubuntu 24.04, not read
  from a release. A wrong name fails the converge; a missing one shows only in the comparison with
  `PLAYWRIGHT_VERSION`, or when a browser fails to start.
- **The Chromium sandbox.** Playwright's Chromium needs an unprivileged user namespace, which Ubuntu
  24.04's AppArmor restricts, and its binary is in the user's cache, where a profile cannot safely
  attach. The role adds the bubblewrap profile only. Whether Chromium starts with its sandbox on in a
  guest is the parity probe's row (S52b on a dev-worker, S53 on an agent VM).
- **Docker's image store.** The role writes `containerd-snapshotter: false` so that images stay
  below `data-root` on the workspace. That a new installation of the Docker version the build gets
  would otherwise use the containerd image store on the root disk is from general knowledge, not
  read on that version. `dockerd --validate` in the role catches a key it does not know. Docker's
  own `containerd` keeps `/var/lib/containerd` on the root disk either way.
- **dockerd on the workspace.** Never started in the build or in the converge check. That it waits
  for the mount and starts on a fresh, labelled volume is S22.
- **`systemctl enable` without a running systemd**, in the container check and in a chroot build.
- **The AppArmor profile loaded and bubblewrap as `relay`.** Skipped in the container check
  (`relay_agent_vm_kernel_checks: false`); they run only in a real build.
- **cloud-init.** The drop-in's keys are not checked against the cloud image's cloud-init version.
- **Rust.** Installed by rustup's script at `stable`, unpinned and with no checksum, as on a
  dev-worker. It is the one part of the image that differs between two builds.
- **npm tools at an exact version on Node 20.** The dev_worker role notes that recent Claude Code
  releases declare Node 22 and install on Node 20 with a warning. Not tried here.
- **The guest units.** Read from the relay repository's working tree on 2026-12-25, where they were
  not yet committed. If S13 renames a file, changes an `[Install]` section or the user,
  `vars/main.yml` and the offline test change with it.
- **A guest boot.** Nothing here boots the image. S22 is the first.
