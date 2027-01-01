# Runbook: the Relay agent VM image role

Status: **an image is built from it since 2026-12-29.** A later change of the role is in no VM until another image is built
([How old an image gets](#how-old-an-image-gets)). What was checked is under
[Checks](#checks); what was not is under [What is not proved](#what-is-not-proved).

This is stages S17a, S17b and D13 of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, section A4 "Guest contract"). D13 is the adopted
design of 2026-12-25: [What D13 changed](#what-d13-changed). The role
`ansible/roles/relay_agent_vm` turns a fresh Ubuntu 24.04 machine into the content of the template
that every agent VM is cloned from. Building the qcow2 from it and signing it is S18a; importing it
as a Proxmox template is S18b (`docs/runbooks/relay-agent-vm-template.md`, not written yet).

ailab #2660 (the tool manifest) is merged on the branch this was drafted from:
`ansible/roles/dev_worker/files/tool-manifest.json` is there, and the role reads it.

The role is applied to a throwaway **build machine** only. It purges the SSH server and never
starts Docker, so it must never reach a host of `inventory/hosts.yml`. It refuses any host that is
in an inventory group other than `relay_agent_vm_image`, and that group is not in the inventory.

## What the image holds

Everything with a version comes from the dev_worker tool manifest, except Codex and Pi, whose versions are the
relay release's ([below](#the-image-contract)), and Rust, which has none there. The tasks and variables of the role repeat no
version of the manifest, and `scripts/tests/test_relay_agent_vm_image.py` fails if they do. What each version's bytes are is in
the role's files ([What is fixed, and how it moves](#what-is-fixed-and-how-it-moves)).

| Part | Source | Task file |
| --- | --- | --- |
| The packages of Ubuntu's image, all but the kernel, at one state of Ubuntu's archives. Only when the site names one | `image.apt_snapshot` of `kubernetes/infra/relay-agent-identity/site.yaml`. See [One state of Ubuntu's archives](#one-state-of-ubuntus-archives) | `apt_snapshot.yml` |
| Base packages, `yq`, `tmux`, `qemu-guest-agent` | the manifest's `packages.yml` tools, less `ufw` and `postgresql-client` | `packages.yml` |
| The user and group `relay`, uid and gid 2000, no password, no key, no sudo rule | the guest units name them | `user.yml` |
| zram swap of half of memory (`systemd-zram-generator`, `zram-size = ram / 2`); no disk swap; `virtio_balloon` neither loaded nor blacklisted | plan A4, D13 | `memory.yml` |
| `/cache`, a directory of the root disk. Only with `relay_agent_vm_cache_disk`: `cache.mount`, which mounts `/dev/disk/by-label/relay-cache` there, enabled, never formatted | plan A4, D13 | `cache.yml` |
| Docker CE, buildx, Compose; `data-root` `/cache/docker`; `default-address-pools` `10.251.0.0/16` in /24s; enabled, not started. Only with `relay_agent_vm_cache_disk`: `docker.service` requires the `/cache` mount | the manifest's `docker.yml` tools, less `oxker` | `docker.yml` |
| `kernel.panic=10` | the dev_worker role's value | `kernel_panic.yml` |
| bubblewrap and the `bwrap-userns` AppArmor profile | the dev_worker role's profile file, read from that role | `sandbox.yml` |
| The `relay-agent-chromium` AppArmor profile: Playwright's Chromium, which is not in the image, may build its own sandbox | the role | `sandbox.yml` |
| Node 22 (NodeSource) | the major the relay release's programs are tested on | `manifest.yml`, `node.yml` |
| Claude Code and Codex in `~relay/.npm-global`; Pi on its own Node in `/opt/qwen-pi`; `claude`, `codex` and `pi` in `/usr/local/bin`, where the guest launcher looks | the manifest; the versions of Codex and Pi: the relay release | `manifest.yml`, `harness.yml` |
| Python, Go | the manifest's `toolchains.yml` tools | `toolchains.yml` |
| Rust (`/opt/rust`) | one release, by the role's own file: the manifest says `stable` | `manifest.yml`, `toolchains.yml` |
| `kubectl`, Helm, k9s | the manifest's `k8s_tools.yml` tools | `k8s_tools.yml` |
| Playwright's OS libraries (no browser, no npm package) | the role's own list, see below | `playwright.yml` |
| Everything a relay release brings: its units and the links that enable them, its programs in `/opt/relay`, the command `/opt/relay/bin/relay-turn`, its tmpfiles rule, and the preset with which the first boot enables no unit that the image did not | the release's guest artifact, pinned by one digest. See [The relay release](#the-relay-release) | `guest_units.yml` |
| A PATH drop-in for the two units the harness runs below | the role | `guest_units.yml` |
| `/opt/relay/etc/hub-ca.pem`, the certificates the guest trusts for the hub and the Router | `hub.ca_file` of `kubernetes/infra/relay-agent-identity/site.yaml` | `guest_units.yml` |
| `fd` and `rg`, which Pi needs and may not download (`PI_OFFLINE=1`) | Ubuntu's `fd-find`; the manifest | `packages.yml`, `harness.yml` |
| `/etc/netplan/60-relay-agent-vm.yaml`: DHCP for IPv4 on `en*`, no address | the role (cloud-init is purged) | `network.yml` |
| Ubuntu's own upgrades masked: `apt-daily` and `apt-daily-upgrade`, timer and service of each, and `unattended-upgrades.service`. See [How old an image gets](#how-old-an-image-gets) | the role | `own_upgrades.yml` |
| The guest side of the parity probe: `relay-agent-vm-probe.path` (enabled), its service, the runner, the directories' tmpfiles rule. See [The parity probe in the guest](#the-parity-probe-in-the-guest) | the role | `probe.yml` |
| `tools-parity` and `relay-agent-vm-image-check` | `scripts/tools-parity.py`, the role | `checks.yml` |

`vars/main.yml` lists every manifest tool the image does **not** take, each with its reason. A tool
added to the manifest stops the role, and the offline test, until it is put in one list or the other.

## What is fixed, and how it moves

Two builds of one commit take the same bytes from everywhere but the three added apt repositories, which are signed and move, and,
while `apt_snapshot` is `none`, Ubuntu's archives, which do the same. Each row is a pull request; the offline test and the role's first
tasks refuse a version that has none of what the last column names.

| What | Fixed by | To move it |
| --- | --- | --- |
| Ubuntu's packages | The three lines of Ubuntu's image under `image` of `site.yaml`; and `apt_snapshot` there, a time of Ubuntu's snapshot archive, once it is one | [A new image of the same relay release](#a-new-image-of-the-same-relay-release) |
| Packages of Docker, NodeSource and Kubernetes | The repository's signing key: `files/apt-keys/<name>.asc`, its fingerprint in `relay_agent_vm_apt_key_fingerprints` | A repository with a new key stops the build at `apt`. Take the file from the manifest's `key_url`, compare the fingerprint with a second source, change both |
| `yq`, Helm, k9s | The manifest's version and `files/download-digests.json` | With the version in the tool manifest: the sha256 from the release's own checksum file |
| Rust | `files/rust-toolchain.json`: one release, rustup's installer, and the sha256 of each file. The dev-workers have `stable` | The version, the day in the paths and each `<file>.sha256` of `static.rust-lang.org`; the parts are those of the default profile |
| Pi's own Node | The manifest's `qwen-node`, with its sha256 | With the manifest |
| Claude Code, Codex and Pi, and every npm package below them | `files/npm/<tool>/<version>/package-lock.json`: each package by its version and the integrity the registry published. Pi's family is held at Pi's own version | `bash scripts/relay-agent-vm-npm-lock.sh <tool> <version>`, in the pull request that moves the version: for Codex and Pi the one that pins the relay release, for Claude Code the one that moves the tool manifest. The pin tool refuses a release that names a version without a lock, also one of Claude Code. Renovate leaves these files alone |

## What the image must not hold

Plan A4 excludes sshd, ttyd, Caddy, cloudflared, any user key, any credential, and any OpenBao
client or `cred` helper. It also says cloud-init is dead in the image.

- `exclusions.yml` purges `openssh-server`, `openssh-sftp-server`, `ttyd`, `caddy`, `cloudflared`,
  `cloud-init`, `openbao` and `vault`, and removes SSH host keys.
- cloud-init is **purged**, the first of the plan's two ways. The role also removes what cloud-init
  generated on the build machine (`/etc/netplan/50-cloud-init.yaml`, `/var/lib/cloud`,
  `/etc/ssh/sshd_config.d/50-cloud-init.conf`) and leaves
  `/etc/cloud/cloud-init.disabled` and `datasource_list: [ None ]`, which keep a cloud-init that
  came back as a dependency off. Nothing is put on the kernel command line.
- **cloud-init's default user goes too.** At its first boot it makes the user `ubuntu` with a sudo rule, and an
  `authorized_keys` for that user and for root, which is empty when it was given no key. The role removes a file without
  a key, then the user with its home and its sudo rule. It leaves a file that holds a key, and the user when a key or
  anything else of somebody's is in the home, and then the image check fails the build.
- The role removes no OpenBao client that is not a package. A `bao`, `openbao`, `vault` or `cred`
  command, an `/etc/openbao-agent`, `/etc/openbao` or `/etc/vault.d` directory, or a `.vault-token`
  in a home directory fails the image check, like a user key.
- The role removes no disk swap either. An fstab swap line, a swap unit, `/swap.img` or
  `/swapfile` fails the image check.
- The role never deletes a user key or a credential. A key in a build machine means the build was
  done wrong, so `relay-agent-vm-image-check` fails the build and names the path. It never prints a
  file's content.
- The check also fails on a Docker daemon with a TCP listener, a build guard left behind, and any part of
  [the image contract](#the-image-contract) that is missing.
- And on every package that is on hold, by its name, whether the role or the base image holds it: an upgrade would pass over it.

Run it again on a mounted image with `--root <mount point>`.

## The image contract

**What a release holds is not listed in this repository.** Its guest artifact says it: every unit, program,
link, owner and mode. The role installs what that list names, leaves the list in the image
(`/usr/local/lib/relay-agent-vm/release.json`), and the image check compares the image with it, at the end
of the role and once more at the end of the build. A new unit in a release needs no change here.

What the role decides is in `ansible/roles/relay_agent_vm/vars/main.yml`, and a release that does not fit is
refused twice, on the pull request that pins it and by the role's preflight:

| List | What it says |
| --- | --- |
| `relay_agent_vm_release_places` | The directories a release may put a file into. Besides these it may only enable its own units |
| `relay_agent_vm_release_not_installed` | `/etc/machine-id`: the build's last step seals the image, after everything that needs the machine's identity |
| `relay_agent_vm_guest_programs` | `/usr/bin/node` 22, `/usr/bin/tmux` 3.2, `/usr/sbin/blkid`, `/usr/sbin/wipefs`, `/usr/sbin/mkfs.ext4` 1.43 (each version or newer), with the Ubuntu package of each |
| `relay_agent_vm_harness_programs` | `claude`, `codex`, `pi`, linked into `/usr/local/bin`, one of the four directories the guest launcher searches |
| `relay_agent_vm_search_programs` | `fd` 8.7 or newer and `rg`, in one of the same directories, with the Ubuntu package of each. The version is compared with the release's where the release names one |
| `relay_agent_vm_harness_from_release` | `codex`, `pi`: the image installs exactly the versions a release names for them, and refuses a release that names none, see below |
| `relay_agent_vm_guest_site_content` | What a release leaves to the site, and what this image does about each |

Decisions about the content:

- **The hub's CA is in the image** (`/opt/relay/etc/hub-ca.pem`), because the connector checks the hub against
  this file. The role refuses a file without a certificate, and one with a private key.
  Today it is the public CA bundle that the researcher agent uses for the same hub, whose certificate is from
  Let's Encrypt. A Router policy that pins a CA digest must name the digest of this file.
- **There is no `/etc/relay/site.env`.** No unit and no program reads one. A VM learns the hub's address with its
  enrolment, and the hub knows the site. So the hub's URL and the site id are not inputs of the image.
- **`openssl` is not installed for the release.** No unit, program or script of it runs it.
- **Codex and Pi are exactly the versions the release names** (`screensOf` in its guest manifest; on 2026-12-26
  Codex 0.159.1 and Pi 1.1.0), because its turn driver reads the screens of those versions. They travel with the
  pin: CI writes them into the generated block, the build VM's role installs them, and `tools-parity --check` in the
  image fails on any other version, a newer one too. A release that names others changes the image with the pull
  request that pins it, and the only edit in the role is the npm lock of the new version
  ([What is fixed, and how it moves](#what-is-fixed-and-how-it-moves)). The dev-workers keep the tool manifest's versions
  (Codex 0.180.0 as a floor, Pi 1.8.0). What it costs: a model that the vendor serves only to a newer Codex is not
  served to an agent VM. `gpt-6.3-astra` is one: it needs 0.177.4 (`docs/runbooks/dev-workers.md`).
- **Claude Code is exactly the tool manifest's version** (2.1.311 on 2026-12-26). **Its screen has not been captured
  yet**: no release names a version, so nothing shows that the turn driver reads this one. That comes before the
  first agent turn with it (R2); R0 and R1 run none. A release that names a version for it is followed like the two others.

The role formats nothing. `blkid`, `wipefs` and `mkfs.ext4` are in the image for
`relay-workspace-init.service`, which makes the file system on a blank workspace volume in the guest.

## The first boot

A clone's first boot is a first boot for systemd: the seal leaves `uninitialized` in `/etc/machine-id`. Three
things can go wrong then that no file check of a single unit shows, and the role refuses an image with one:

| What | What it did | What refuses it |
| --- | --- | --- |
| An **ordering cycle**. systemd drops one of the jobs in it, which can be any unit | `workspace.mount` without `nofail` (relay commits before `3f2c691a8`, for example `06ce21823`) cost `systemd-tmpfiles-setup.service`, and with it `/run/relay/bootstrap` and the probe's directories | `checks.yml` runs `systemd-analyze verify multi-user.target` and stops on a cycle |
| A unit's **sandbox names a path that is not there** when it starts. systemd sets the sandbox up before the unit's first command, also before an `ExecStartPre` that would make the path | `relay-bootstrap.service` listed `/run/relay/router` and made it itself: five failures with `226/NAMESPACE`, then nothing could enrol | the image check: each such path is made by a tmpfiles rule or the unit's `RuntimeDirectory`, or is in the image |
| The **preset pass** enables every unit that has an `[Install]` section | some twenty units nobody chose, among them `systemd-sysupdate.timer` and, where installed, `nftables.service` | the release's preset file says `disable *` and sorts first; the pin tool and the image check look at both |

`tests/test-boot-docker.sh` boots what the converge check built, sealed, under a real systemd, and asserts all
three, the directories, that `systemd-networkd` is still part of the boot, and with a real relay release
the chain from a delivered enrolment to `relay-turn-driver.service`.

## How old an image gets

**An agent VM is replaced and not upgraded.** Ubuntu's two daily timers would change packages and the kernel under an agent's work,
and restart the services that use a changed library. In a clone whose image is from an earlier day both are overdue at the first start.
The role masks them in the image, and the image check fails a build in which one of them is on. Who works in a VM still installs
with `apt` as before. So security updates reach an agent VM with a new image, and only with one. That holds for an image from a host
release whose image role has `tasks/own_upgrades.yml`; in one from an earlier release the timers are Ubuntu's own.

**An image has two ages**, and a rebuild for another relay release changes neither:

- **The age of the Ubuntu image in it**, by the day in the name of its dated directory. That is the age of its kernel, which no build
  upgrades.
- **The age of its packages.** With a time in `apt_snapshot` it counts from that time
  ([One state of Ubuntu's archives](#one-state-of-ubuntus-archives)). With `none` a build takes the packages of the Ubuntu image as they
  are, so they are as old as that image, and renews one of them when a package that it installs asks for a newer one. What the role
  installs beside them is of the build day then, as Ubuntu's archives hold it.

What comes from the three added repositories is of the build day in both cases.

- **How old each may get** is decided, with the reason, [below](#how-old-each-may-get). The alerts go by `build.max_age_days` and
  `build.max_packages_age_days` of `jobs.json` (`kubernetes/apps/relay-agent-jobs/probe-config.yaml`); a test holds the two rows to them.
- **Who sees it.** Four labels on ConfigMap `relay-agent-vm-image`, which the CronJob `relay-agent-vm-image-build` writes:
  `relay-agent-jobs/image-ubuntu`, the day of the Ubuntu image, and `relay-agent-jobs/image-age`, `fresh`, `old` or `unknown`;
  `relay-agent-jobs/image-packages`, the day of `apt_snapshot`, and `relay-agent-jobs/image-packages-age`, the same words, and both of these
  are `none` while there is no such time. The days are those that the template was built from. They are written once for each template, so
  a newer image that `main` asks for and nobody has built yet changes nothing. Each run that ends well compares them with the limits. Three
  alerts read the labels (`relay-agent-image-rules.yaml`), and all go to the operators' stream and never to the phone:
  - `RelayAgentVmImageOld`: the Ubuntu image is older than its limit. To do:
    [a new image of the same relay release](#a-new-image-of-the-same-relay-release), with a newer Ubuntu image. It goes on until there is
    another image;
  - `RelayAgentVmImagePackagesOld`: the packages are older than their limit. The same page, with a newer time;
  - `RelayAgentVmImageAgeUnknown`: [nothing says how old the image is](#nothing-says-how-old-the-image-is).

  All three speak of the image that new VMs are made from, and they begin with the first one. The last one waits while the build VM is
  building or has failed. A deleted ConfigMap comes back from Flux without the labels, and a run writes them again when it finds the image
  that `main` asks for.

  **For one image only there is a fourth**, `RelayAgentVmTemplateNotReplaced`: `relay-vm/image-7-a-way-free` takes the protection off the
  template for that image, and 24 hours after the alert was loaded the new one is not there. What to do stands in the alert; the head of
  the file says what it goes by, and that a request takes it out again after the trial.
- **What builds a new one**: a pull request that pins another relay release, and a host release that contains it
  (`docs/runbooks/relay-agent-jobs.md`, "The image build"). An old image alone leads to none, because the automation compares the relay
  releases and not the days. Then a person asks for it, as below.

### How old each may get

Decided by the owner on 2026-12-31. Another number is a decision too: it changes here and in `jobs.json`, in one request.

| What | At most | Why |
| --- | --- | --- |
| How old its packages may get | 30 days from the day of the state that `apt_snapshot` names | Security updates reach an agent VM with a new image only, and there is a newer state on every day. So this number says how often somebody asks for a new image, and each one replaces the template. While `apt_snapshot` is `none`, only the row below counts. |
| How old an image may get | 60 days from the day of the Ubuntu image in it | The kernel is as old as that image, and while `apt_snapshot` is `none` every package of it. The alert has to come when there is a newer Ubuntu image to take: of the 58 dated releases in Ubuntu's list, read on 2026-12-31, six came more than 30 days after the one before, and the longest gap was 58 days. So the margin is two days: after a gap longer than any so far the alert stands until Ubuntu publishes. |

### One state of Ubuntu's archives

`apt_snapshot` under `image` of `kubernetes/infra/relay-agent-identity/site.yaml` is a UTC time, `20261224T000000Z`, or `none`. Ubuntu keeps
what its archives held at every moment (`snapshot.ubuntu.com`), and with a time the build takes every package that comes from Ubuntu from
that state: it upgrades the packages of Ubuntu's image to it and installs the others from it. So a security update comes by moving one
line, on any day, and two builds of one commit get the same packages from Ubuntu. **With a first time and with every other one a new image
is built, and the template is replaced.**

- **How it gets there.** The template workspace gives the time to the build VM as the serial of the disk with the relay release (`scsi3`),
  because the build seed belongs to a host release and the time has to move without one. The seed reads it before cloud-init installs the
  first package and makes it a setting of apt. The disk goes before the VM becomes the template; the role removes the setting at its end,
  and the image check fails on an image that still has it. So who installs a package in an agent VM gets it as Ubuntu has it on that day.
  Without a time there is no such setting: the seed takes away what an earlier boot of the build VM has set. Then the role asks for apt's
  configuration (`apt-config`) and looks through the sources in `/etc/apt`, and stops when one of the two names a time.
- **There is no way around it.** When the archive does not answer, or refuses the time, the build ends red and takes nothing from the
  archives of the day instead; the Job names it (`apt_snapshot_failed`, or `no_guest_agent` when not even the guest agent could be
  installed). The build says which state it used, and the Job makes no template of another one (`apt_snapshot_differs`):
  `docs/runbooks/relay-agent-jobs.md`, "The image build".
- **Which times are taken.** One that is over and later than the day of the Ubuntu image. The archive itself takes a time that is still to
  come for the newest state, so `scripts/relay_agent_site.py check` and the build refuse one.
- **Phased updates.** Ubuntu hands some updates out to a part of the machines first, by their machine id. What the build gets never hangs on
  that id, because its seed sets apt to leave them out: such an update comes with a later time. **With one exception, which is apt's own.**
  A security update is itself never phased
  (<https://ubuntu.com/server/docs/explanation/software/about-apt-upgrade-and-phased-updates/>), but a phased version of the same package
  can lie above it. While the image has neither of the two, apt takes the phased one, on every machine, and the package does not stay
  behind the security update. How often: counted from the versions of the first day of 24.04, one package of Ubuntu's image lay so at three
  of seven states from September to December 2026. That is an upper bound, because a newer Ubuntu image has many of those security updates
  already. Only one of the seven is later than the image of 2026-12-13, that of 30 December, and it has no phased update at all.

  A package that the build installs anew comes in the newest version of the state, phased or not. After the upgrade the build looks again.
  When a package was left without a version that is there for every machine, the build ends red, and another time is the way on.
- **The kernel stays the one of the Ubuntu image.** The build VM runs it, and the image gets the modules of the kernel that runs; a second
  one beside it would be the one that a clone starts. So a security update of the kernel comes with a newer Ubuntu image only. This limit is
  acceptable because the kernel of an agent VM separates nobody from anybody: the guest's code is root in it already
  ([Proposed values](#proposed-values-not-decisions), the `docker` group). What separates an agent VM from the rest is its host, whose
  kernel this image does not touch. When the archives no longer have the modules of that kernel at the time that is asked for, the build
  ends before it upgrades anything, and says so in its log of the role.

### A new image of the same relay release

**First look what is old, and whether there is something newer.**

- **The packages** (`RelayAgentVmImagePackagesOld`): there is always something newer. The new time is one that is over, for example the end
  of yesterday, `<yesterday>T235959Z`. Nothing else has to be looked up. A time should be some hours old, because nothing here has shown how
  soon the archive holds a moment completely. And the next time takes another day than the one before: the labels of the image carry days,
  so the automation cannot tell two times of one day apart.
- **The Ubuntu image** (`RelayAgentVmImageOld`): a directory `release-<day>` in <https://cloud-images.ubuntu.com/releases/noble/> with a
  later day than the alert names. While there is none, there is nothing to ask for: another build of the same Ubuntu image makes its kernel
  no younger, and the alert goes on until Ubuntu publishes and the new one is built. A new Ubuntu image also needs a new time, a later one
  than its own day, or `none`.

**Then look which release builds it, before anything is changed.** The image is built from the host release that `image_release_tag` of
`kubernetes/infra/relay-agent-identity/host-facts.yaml` names, with the image role, the seed and the build program of that release, and
not with those of `main`. The build in a virtual machine of step 2 takes those of its own commit. Where the two differ, a green trial
says nothing about the real build. And the plan removes the old template before it makes the new build VM, because both have one VMID: a
build that fails then leaves no template, and another one needs another host release. So:

- **The request of step 2 names a release with the same files.** `scripts/relay_agent_site.py check` refuses the request while one of them
  differs and names it (`BUILD_FILES` there; the tests of the role do not count). It compares the storage of the seed as well, and each
  variable of the image role and of the seed role in `ansible/group_vars/all.yml` and in the `host_vars` of the host with the seed. Where
  one of these files is not there, in the release or in the request, that is a difference too. Then the same request also sets
  `image_release_tag` to a host release that has them, `relay-agent-host-<number>`. When there is none, a host release comes first.
- **The host with the build seed must have applied that release**, because its seed file is on the host only from then on. Read the number
  before the merge: `relay_agent_host_pull_applied_sequence` in Prometheus, for the node that `identity.yaml` names. The automation
  offers that release by itself only for another relay release or a failed build.

Then three requests, one after the other. None of them needs a new relay release. CI prints the generated files of each as a patch for the
same request, and the plans are offered, approved and cleared like every other one (`docs/runbooks/relay-agent-automation.md`, acts 16 to
18).

1. **The way is made free**, in `kubernetes/infra/relay-agent-identity/site.yaml`: `protection: false` under `template` (act 37), and
   `enabled: false` under `test_vm` when the test VM is there (act 39). Both plans are applied and cleared before step 2: a plan that
   replaces a protected VM fails. From then on the automation offers `relay-agent/template-protection`, which puts the protection back.
   **Leave that request alone until step 3.** While a plan of the template waits or is approved, it closes the request by itself, and it
   offers it again afterwards; after the plan of step 2 not before a run has written both days of the new image. It does not offer it
   either while the report lacks one of the two days, and when that lasts, `RelayAgentVmImageAgeUnknown` comes. Until step 3 the template
   is without its protection. So the plan of step 2 is approved, or step 2 is taken back, and neither is left for later.
2. **The new image is asked for.** For newer packages, in the same file, the one line `apt_snapshot` under `image`. For a newer Ubuntu
   image, under `image`, the three lines `url`, `sha256` and `file_name` name the newest dated release of Ubuntu's cloud image; the comment
   above them says where the hash comes from and how it is checked. Before the merge run
   `ansible/roles/relay_agent_vm/tests/base-image-kernel.py` when the Ubuntu image is another one, and in both cases start
   [the build in a virtual machine](#the-build-in-a-virtual-machine) on that commit: it uses the time that the commit names. The plan
   replaces the template, and the CronJob builds the new image in the VM that comes.
   **Before the first newer Ubuntu image the module needs a change:** it would replace the file of Ubuntu's image, and the applier may not
   delete the old one, so that apply would end red. The module has to keep that file first, as it keeps those of the former relay releases
   ([How the release reaches the build VM](#how-the-release-reaches-the-build-vm)).
3. **The protection comes back**, when ConfigMap `relay-agent-vm-image` says `template` again: merge
   `relay-agent/template-protection`. The word on the age changes by itself, with the next run.

**To take step 2 back while its plan is not approved**, revert its merge as a whole, `image_release_tag` with it when it was set there, and
merge that first. `main` then says again what the template was built from, so the plan has nothing to change, and the automation closes the
request for its approval. After that it offers `relay-agent/template-protection`, which is step 3. The check of the release lets the revert
through, also when the role has moved on since: what `main` asked for right before it went over to another image may always come back.
**Once the plan is approved the old template goes**, and the same revert is one more new image, of the old lines: with a plan, an approval
and a build of its own, and step 3 after that.

**That way back is meant for lines from which an image was built.** When none was, because the request for them was taken back too or its
build failed, going back to them removes the template all the same and makes that build then, from the release they name. The build in a
virtual machine that counts for it is the one of the first request, and not a new one on today's files.

**The ages count from Ubuntu's day and from the time in `apt_snapshot`** and not from the merge, so the next image is due earlier than the
limit after this one.

Open: **agent VMs that exist while the template is replaced.** They are linked clones of it. `docs/runbooks/relay-agent-jobs.md` says that
Proxmox refuses to remove a template with clones; Proxmox's source, as it was read for this, says that it does not refuse on thin LVM.
Nobody has tried it, nor what such a VM does afterwards. It is to be shown with one agent VM alive, before agents run for real. If
Proxmox does refuse, there is no new image while one agent VM exists.

### Nothing says how old the image is

Two readings say which of these it is: `kubectl -n relay-agent-vm get cronjob relay-agent-vm-image-build`, and the last line of the newest
run (`kubectl -n relay-agent-vm logs -l app.kubernetes.io/name=relay-agent-vm-image-build --tail=50`).

- **The last run is long ago**, or the CronJob is suspended: look at the Flux unit `relay-agent-jobs`.
- **The run ends with `failed`** (exit code 1): its `code` names what it could not read or write; `image_age_not_written` is the ConfigMap.
  The first run that ends well ends the alert.
- **It ends with `refused`** (exit code 2): it does not work with what it was given, a setting or a file of its pod. `code` and the words
  beside it say which one. The repair is a commit.
- **It ends with `build_done`**, and the label `relay-agent-jobs/image-ubuntu` of ConfigMap `relay-agent-vm-image` is `unknown`: the
  address under `image` of `site.yaml` is none of a dated directory, `…/releases/noble/release-<day>/…`. The program takes such an address
  and writes `unknown`. A test in CI is red for one, so look also whether the test or the program's pattern (`UBUNTU_IMAGE`) was changed.
  The next run after the repair writes the day. When `relay-agent-jobs/image-packages` is the one that is `unknown`, `apt_snapshot` there is
  a day that no calendar has; `scripts/relay_agent_site.py check` is red for one.
- **It ends with `build_done`**, and those labels are not there: the run could not write them and said `image_state_not_written` before its
  end. The next run writes them.
- **It ends with `build_waiting`**, and those labels are not there. Either there is no template yet, and then there is nothing whose age
  could be said. Or there is one, and `main` already asks for another image than the one that it was built from, and then nobody can say its
  days. In both cases the build that it waits for brings them.
- **It ends with `build_done`**, and all four labels say something: kube-state-metrics does not export them. They are in
  `metricLabelsAllowlist` of `kubernetes/apps/infrastructure/monitoring/kube-prometheus-stack.yaml`.

### What else a clone does by itself

That stays as Ubuntu has it. Read from the packages of the pinned cloud image; the packages of the
three added repositories were not read for this:

| Unit | What it does | In an agent VM |
| --- | --- | --- |
| `snapd`, its socket and `snapd.seeded` | refreshes the snaps that are installed, and there are none | on: somebody who installs a snap gets its refreshes too |
| `motd-news.timer` | twice a day one request to `motd.ubuntu.com`, for the text of a login | on: changes nothing |
| `fwupd-refresh.timer` | fetches the list of firmware, and installs none | on: changes nothing |
| `update-notifier-motd.timer`, `update-notifier-download.timer`, `apt-news`, `esm-cache` | ask for a newer Ubuntu release and for news about packages | on: change no package |
| `man-db.timer`, `logrotate.timer`, `dpkg-db-backup.timer` | the index of the manuals, the logs, a copy of dpkg's lists, each once a day | on: a little disk work, `man-db` at idle priority |
| `systemd-tmpfiles-clean.timer` | 15 minutes after the boot and once a day: removes from `/tmp` what is older than 30 days | on: a file there does not stay for ever |
| `fstrim.timer` | once a week: gives freed blocks back to the storage | on, and wanted: the storage pool is thin |
| `e2scrub_all.timer`, `xfs_scrub_all.timer`, `mdcheck_start.timer` | check volumes of LVM, XFS and RAID | on or waiting: a clone has none of the three |
| `needrestart`, no timer: `apt` calls it after each install | restarts the services that use a library which the install has changed, but not Docker, D-Bus and the network | on: **an install by hand can restart a relay unit, and with it a turn that runs** |

## The cache disk is optional, and off

`relay_agent_vm_cache_disk` is `false` by default, and the first version is built that way: the
template has no cache disk. The image then has no mount unit and `docker.service` waits for no disk;
Docker starts with its data on the root disk, below the same `/cache/docker`.

Set to `true` for a template that has a cache disk (`scsi2`), the role installs `cache.mount` and makes
`docker.service` require it. In that image a clone whose disk lacks the label gets no cache mount and
its Docker does not start: it must not fill the root disk unnoticed. Turned off again on the same build
machine, the role removes both files. Any word other than true or false stops the role.

The build wrapper (`scripts/relay-agent-vm-build-guest.sh`) formats and labels a blank cache disk it
finds, but does **not** pass this variable yet. A template with a cache disk needs that change first.

## The parity probe in the guest

The cluster's probe Job (`docs/runbooks/relay-agent-jobs.md`, "The parity probe") has no login to the
guest. It writes two files through the QEMU guest agent and reads one back. The probe itself is a file of the relay
release, `/opt/relay/guest/fleet-parity-probe.mjs`; nothing starts it but such a request. The image holds the part in
between:

| Path below `/run/relay-agent-vm-probe` | Who writes | Who reads |
| --- | --- | --- |
| `request/`: `config.json`, then `request.json` last | the Job, as root through the guest agent | the runner, as root |
| `work/`: the checked probe, its configuration, the accepted request | the runner, as root | the agent user's group |
| `out/`: what the probe printed and how it ended | the probe, as the agent user | the runner, as root |
| `result/<run_id>.json` | the runner, as root, mode 0600 | the Job, as root through the guest agent |
| `result/<run_id>.exit-<code>/`, or `.exit-failed/` | the runner, as root, after the result | the gate of R1, whose token may write a file in the guest and read none: a write into a directory that is there is taken |

A request names one of three modes: `baseline` and `agent` are the cluster's Jobs', and `disk` is the disk step of the R1
gate, which relay's operator CLI sends (`gate disk`): the probe writes one file on the workspace's disk, or compares it, and
its exit code is the whole answer. What the CLI sends is a contract of the two repositories, and the runner's test holds it
to a copy (`scripts/tests/fixtures/relay-vm-probe-request.json`). An image whose runner does not take the mode fails the
gate with `request-refused`.

`relay-agent-vm-probe.path` watches for `request.json` and starts one run of
`relay-agent-vm-probe.service`:

1. **take** (root): checks the request's shape, compares the sha256 of the release's probe and of the
   configuration with the request's, then removes the request. Everything in it is untrusted: names, sizes, counts and nesting
   have limits, and no link is followed.
2. **probe** (the agent user, with the environment the harness units give a turn): runs it with Node.
3. **record** (root): writes the result, also when the probe never started, was killed or timed out.
   What the probe printed is untrusted too: only a JSON object of the expected shape becomes a report,
   and exit code 0 without a report is recorded as failed.

The root steps keep two capabilities, `CAP_CHOWN` and `CAP_DAC_OVERRIDE`. The probe step is **not**
confined more tightly than a turn is: it measures what a turn can do, and a tighter sandbox would change
the answer. Nothing listens, and no credential is involved. A run id with a result is not run again.
`/run` is a tmpfs, so a reboot forgets every run.

On the guest's console: `journalctl -u relay-agent-vm-probe.service` has one line per step, with a
reason and the run id, never the probe's output. The time limit is `relay_agent_vm_probe_timeout_s`; the
offline test keeps it above what the Jobs wait for an answer.

## What D13 changed

| Item of plan D13 | In the role | Asserted by |
| --- | --- | --- |
| zram swap at half of memory, no disk swap | `memory.yml`, `templates/zram-generator.conf.j2` | image check: the generator's file, fstab, swap units, swap files |
| `virtio_balloon` kept | nothing loads or configures it | image check: not blacklisted; in a real build, in every installed kernel's `modules.dep` or `modules.builtin` |
| Cache disk mounted by label, when there is one | `cache.yml`, `templates/cache.mount.j2` | image check: with the disk, the unit's `What=` and `Where=` and its link; without it, neither; no fstab line for the mount point either way |
| Docker's `data-root` below the cache path | `templates/daemon.json.j2`, the drop-in `10-relay-cache.conf` | image check: `data-root`; `RequiresMountsFor` with a cache disk, and none without |
| The site file with the hub URL | **withdrawn**: nothing reads one ([The image contract](#the-image-contract)) | nothing: the role writes no such file |
| No OpenBao client or `cred` helper | nothing installs one; `exclusions.yml` purges the two packages | image check: packages, units, commands, paths |
| cloud-init purged | `exclusions.yml`, `network.yml` | image check: package, units, commands, generator, leftovers, its default user, the two off switches |

Each row is also a case of the container converge check and of the offline test.

Nothing is built for the enrolment channel. Owner decision O20 is open, so the role reads no SMBIOS
field, confines no `qemu-guest-agent` and makes no enrolment directory.

Three things follow from the purge of cloud-init, because cloud-init did them on the cloud image:

- **Network.** The role writes the guest's only netplan file. A clone of an image that kept
  cloud-init's file would match the build machine's MAC address and get no address.
- **Root file system size.** cloud-init grew the root partition at first boot. Nothing in the image
  does now. The build job (S18a) sizes the root disk to the profile's 40 GiB **before** the build
  machine's first boot, while cloud-init is still there, or the import (S18b) grows it.
- **Hostname.** Every clone keeps the build machine's hostname unless the relay repository's
  `relay-identity-reset.service` sets one.

## Proposed values, not decisions

Each is a default in `defaults/main.yml`. None has been agreed with the plan owner.

| Value | Proposed | Why it needs a decision |
| --- | --- | --- |
| uid and gid of `relay` | 2000 | Files on a workspace volume outlive the instance. Once a volume exists the numbers cannot change. |
| `relay` in the `docker` group | yes | Compose parity needs the socket. It is root in the guest, which the contract already assumes. The profile for Playwright's Chromium depends on it: with `no` the role stops before that profile (`tasks/sandbox.yml`), because it would then be a real grant and has to be decided again. |
| `relay` has no sudo rule | none | The contract says guest code is root; whether the harness also gets `sudo` is not stated anywhere. |
| PATH for the harness | a drop-in on `relay-holder.service` and `relay-turn-driver.service` | systemd reads no `profile.d` file, so without it the harness finds no `claude`, `codex`, `pi` or `cargo`. The units are the relay repository's; it may prefer to carry the PATH in `holder.env`. |
| Claude Code's version | exactly the manifest's | On a dev-worker it is a floor and the role installs `@latest`. An image must build the same twice. The CLI can still update itself in a running guest. |
| `features.containerd-snapshotter` | `false` | See [What is not proved](#what-is-not-proved). |
| Kubernetes clients and language toolchains in the image | yes | Plan A4 does not list them. The relay repository's parity probe has rows for both. |
| `bao` | not in the image | Decided, not proposed: plan A4 excludes every OpenBao client. The hub brokers credentials. |
| `gh` | not in the image | Not in A4. The forge is reached through the gateway (S47, S48). |
| Cache mount point, label, file system, options | `/cache`, `relay-cache`, `ext4`, `noatime,discard` | The plan names none. The build wrapper writes the label on a blank cache disk, so it is fixed once a template with one exists. The mount point is Docker's place in every image. |
| `docker.service` requires no workspace | the cache mount at most | A secretless test VM may have no workspace volume (S22, S26a). The relay repository's `deploy/vm-guest/README.md` still asks for the workspace mount. |
| BuildKit GC | the dev-worker's `20GB` used, `20GB` free | Not resized. Without a cache disk the free floor is taken from the root disk, which also holds the system. On the `default` profile's 30 GiB cache disk it leaves the build cache about 10 GB less the images. |
| Network without cloud-init | DHCP on `en*`, `optional: true`, `dhcp-identifier: mac` | `optional` means boot does not wait for an address (the S22 template has no NIC); a unit that needs the network must retry. |

The agent subnets are allocated in `docs/network-plan.md` and are not repeated in the role.
`scripts/tests/test_relay_agent_network.py` compares each of them with the image's Docker pool before a
merge. `relay_agent_vm_segment_cidr` (empty) is for one more range the role itself must refuse.

## The relay release

**One value is decided, in a reviewed pull request:** `relay_agent_vm_build.relay_artifact` in
`ansible/relay-agent-vm-image-inputs.yml`, the digest of a relay release's guest artifact,
`registry.chifor.me/relay/vm-guest@sha256:...`. Nobody types it: `.gitea/workflows/relay-agent-relay-release.yaml`
(`scripts/relay_agent_relay_release.py`) takes the newest signed release in the registry that has one, does the five steps
below on it, and opens the pull request `relay-agent/relay-release`. What is pinned is never a tag:
relay's tag `v<X.Y.Z>-<run>` is there from the push on, also for a run that failed afterwards, so the signature decides: a run
without one waits, and the one before it is looked at. The release that the signed artifact names has to be the tag's. Three things
are left to a person. Before the merge they read the three lists of targets of that release's parity probe again:
`docs/runbooks/relay-agent-jobs.md`, "The network rows". They also make the installer's part of the comparison with Relay from that release
([how](relay-agent-runtime.md#at-each-relay-release)). What they write goes onto a branch of their own that starts from that pull
request, and the owner merges that one: the automation makes its own branch anew at its next run. And a release that names a version of
Codex, Pi or Claude Code without a lock in the role is not proposed before that lock is on main: `scripts/relay-agent-vm-npm-lock.sh`.

The artifact is one OCI manifest. Its config is the list of what is in the release (the relay repository's
`deploy/vm-guest/README.md`, "Guest artifact"; its `deploy/vm-guest-artifact/allowlist.json` holds a release to exactly 25
files and 4 links; what may be in it was agreed in comments 209412 and 210051 of relay issue 1051, the second one for the
parity probe), its first layer is the root filesystem as a plain tar, and its
second is an unpack program that nothing here fetches or runs. For a digest that a person put into a pull request, for
example to go back to an older release, `.gitea/workflows/relay-agent-site-render.yaml`:

1. reads the artifact from the registry, by the digest and without a credential, and checks each part against
   its digest;
2. verifies its **signature** with `docs/keys/relay-image-signing.pub`, else with the standby key. Nothing after the
   merge verifies a signature on a host, so the root filesystem that the Proxmox host downloads later is the one
   the signed manifest names. It also finds the VM agent's and the installer's image of the same release and
   verifies theirs ([what for](relay-agent-automation.md#the-relay-release-and-the-image-built-from-it));
3. compares the artifact's list with its content and with [the image contract](#the-image-contract), and refuses a
   private key in it;
4. writes the generated block of the inputs file: the release, its commit, the digest once more, the digest
   and size of the root filesystem, and the harness versions the image installs;
5. runs the tests that read the block, and prints the difference in one patch with everything else that is generated.
   The job is red until whoever holds the branch has applied the patch and pushed
   ([how](relay-agent-automation.md#what-is-generated-and-is-never-typed)).

Any failure in 1 to 3 fails the job, and nothing is written.

- **A release is published first and signed by the operator afterwards** (`docs/runbooks/relay-image-signing.md`).
  Between the two, step 2 fails: run the job again after the signing.
- **No host gets a tree that was not verified again.** `.gitea/workflows/relay-agent-guest-units.yaml` does 1 to 3 on
  every push to `main`, compares the block and writes nothing, and `relay-agent-host-release.yaml` publishes a release for the hosts only when the commit has its success.
  When the VM agent's or the installer's image of the pinned release is published or signed after the merge that pinned it, every push is
  red until `main` has it: once both are signed, a pull request that touches `vm-guest-release.json` gets it printed by the job
  `relay-agent-site-render`. Two signed images of one name for the pinned commit are refused as well; there the pin has to move to another
  release.
- `python3 scripts/relay_agent_guest_units.py check` is part of the offline check. It fails when the block was not
  computed for the digest above it. It cannot see a well-formed block that somebody typed, and the workflow can.
- To see what a release holds: `fetch --into <dir>`, then `show --artifact <dir>`.
- **While `relay_artifact` is null, so is the block.** The build seed then refuses, no release is downloaded, the
  build VM gets no disk with one, and the build and the role's preflight stop.

What a release must have, or it cannot be pinned: the `/run/relay/router` line in its tmpfiles rule, `nofail` in
`workspace.mount`, and a preset that says `disable *` ([The first boot](#the-first-boot)).

### How the release reaches the build VM

**No guest reaches the registry.** The build VM's network reaches nothing of the estate but the edge, and the VM has no
credential. So the root filesystem comes as a **disk**, `scsi3`, the same way as the cloud image:

1. `kubernetes/infra/relay-agent-template` reads the generated block. The Proxmox host downloads
   `https://registry.chifor.me/v2/relay/vm-guest/blobs/<rootfs>` to the image storage and compares its sha256. The
   file's name carries the digest. While the block is null there is no download of a release and no disk with one.
   **The files of former releases stay there**, some 20 MB each: the applier may not delete a file of the image storage, so the module
   keeps their digests (`former_rootfs` in its `main.tf`), and a plan has nothing to do with them. The disk takes the pinned one alone.
2. In the build VM `scripts/relay-agent-vm-build-guest.sh` reads the pinned number of bytes from the disk, compares
   their digest with the checkout's own block, and unpacks them. It stops at its `relay` step when the disk is
   missing or holds anything else.
3. `kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py` takes the disk off before the VM becomes a template.

The serial of this disk is no name of it: it is the time of [Ubuntu's archives](#one-state-of-ubuntus-archives) that the build uses.

**The order of a new release**: the pull request with the digest, then `plan_commit` for the template module, then the
release tag that asks for the build. A tag before the module is applied gives a build that stops at `relay`: the
disk still holds the old release. Nothing is damaged; apply, and tag again.

**The same pull request adds the digest that the pin leaves** to `former_rootfs`: the old `rootfs` of the generated block, without
`sha256:`. The automation's own proposal (`relay-agent/relay-release`) has it. For a digest that a person types,
`scripts/tests/test_relay_agent_tofu_modules.py` names it and is red until it is there. Without it the plan says `will be
destroyed` for the old file, and that apply ends red, and so does each one after it. Such a plan is not approved. Nobody just takes a
digest out of the list again, and nobody removes such a file by hand: the next plan would load it once more.

**A pin that goes back** to a former release finds its file there and in the state. The plan neither loads it nor removes the newer one,
whose digest goes into the list with that pull request.

**What the list costs.** The test asks for every digest that `main` has pinned, also for one that was never applied. Such a file is loaded
once: the next plan says one more `to add`, some 20 MB, and nothing else. An estate built from scratch loads every file of the list, so **the
registry has to keep the blobs of these releases**. It does today: its retention deletes nothing below `relay/**` ([registry-cache.md](registry-cache.md)).
Whoever changes that reads this list first. Another storage or another node would replace the files, and that plan deletes the old ones,
which the applier may not do.

**To give one entry up without a delete** takes a pull request of its own. Nothing needs it today. OpenTofu takes no `removed` block for a
single key. So a `moved` block takes that one file to a name of its own, a `removed` block with `destroy = false` gives up that name, and
the digest leaves the list. The plan then says `0 to destroy, 1 to forget`, and the file stays on the storage. The module's tests have to be
told of it in the same pull request: the one on the history, those that want an entry in the list, the one that knows no `moved` and no
`removed` block, and the one that wants a single place that names the files. This was tried with OpenTofu 1.12.1 on stand-ins, and never on
the estate.

## How the build job applies it (for S18a)

1. Start from the Ubuntu 24.04 cloud image, on a machine with its own kernel (a KVM guest), so that
   `relay_agent_vm_kernel_checks` stays `true`: the two AppArmor profiles are loaded, bubblewrap and
   the right to a user namespace are exercised as `relay`, and the kernel is asked for `zram` and `virtio_balloon`. The cloud image has
   no `zram` module; the role installs the package that carries it for the kernel that runs
   (`relay_agent_vm_kernel_extra_packages`, `linux-modules-extra-<kernel>`), and stops if `modinfo`
   finds none after that. Size the root disk before the first boot
   ([What D13 changed](#what-d13-changed)).
2. Run `ansible/relay-agent-vm-image.yml` **inside** the build machine with a local connection, or
   over a channel that is not SSH. `exclusions.yml` purges the SSH server near the end; a play that
   arrived over SSH would lose its transport before `checks.yml`.
3. The role denies service starts from package installs while it runs (`/usr/sbin/policy-rc.d`) and
   removes that file at the end. If the role fails midway the file stays; discard the machine.
4. Seal the image as the last step, after the role: `/etc/machine-id` holding the single line
   `uninitialized`, logs, apt lists and shell history cleared. The role does not seal.
5. On the sealed image run both checks and keep their output with the image's digest:

   ```bash
   relay-agent-vm-image-check --root <mount> --sealed
   runuser -u relay -- env HOME=/home/relay tools-parity --check    # in a boot of the image
   ```

   Both end with a line that says `0 failed`.

## Checks

Offline, no machine and no network:

```bash
python3 -m unittest discover -s scripts/tests -p "test_relay_agent_vm_image.py" -v
RELAY_GUEST_RELEASE=<what `relay_agent_guest_units.py unpack` made> python3 -m unittest discover -s scripts/tests -p "test_relay_agent_vm_image.py" -v
```

The second form also compares the paths that a real release's programs use with the role's lists. Both run the probe
Job's own code (`kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py`) against the guest's runner, in a temporary directory.
`test_relay_agent_guest_units.py` holds the pin script's cases, against releases and a registry it makes itself.
`scripts/tests/relay_agent_template_plan.py` plans the template and the pool module with a mocked Proxmox: the template
with and without a release, the test VM as a clone, and what each module refuses. It downloads the provider, so CI runs
it and the offline check does not.

In a container, with the network and no credential (several minutes; not privileged):

```bash
bash ansible/roles/relay_agent_vm/tests/test-converge-docker.sh
PLAYWRIGHT_VERSION=<x.y.z> bash ansible/roles/relay_agent_vm/tests/test-converge-docker.sh
RELAY_GUEST_RELEASE=<what `relay_agent_guest_units.py unpack` made> bash ansible/roles/relay_agent_vm/tests/test-converge-docker.sh
```

It uses Ubuntu's own `ansible-core`, the package the build VM installs. `ANSIBLE_CORE=<x.y.z>` takes that version
from PyPI instead. At the end it commits the container and boots it ([The first boot](#the-first-boot)); that
container has no network and is not privileged, but it has `CAP_SYS_ADMIN` and no AppArmor profile.

It starts from an Ubuntu 24.04 with an SSH server and what cloud-init's own first boot leaves on its disk (`first-boot.sh` runs its
init stage with the build VM's user-data), applies the role, applies it again
(no change) and once more on what a run leaves that ended in the middle of an install (it is finished, and its downloads are
gone), and asserts the exclusions, both `0 failed` lines, and that the image check fails when
a key or the SSH server is put back. For D13 it asserts each row of
[What D13 changed](#what-d13-changed), the image without a cache disk, then with one, then without it
again. For [the image contract](#the-image-contract) it asserts each file and link against the release's own list, the
hub's CA, that a release which does not fit is refused, the programs and their packages, that `claude`, `codex` and `pi` start from the guest launcher's PATH, and that
the image check fails when one part is taken away, and the role on an `fd` there that is too old or does not start. It also asserts that the image check fails on cloud-init
put back, a `bao`
or `cred` command, an OpenBao agent directory, a swap line, a swap file, a capped zram size and
cloud-init's network file. Without `RELAY_GUEST_RELEASE` it makes a release up, and pins, compares and unpacks it with
the real tool. With `PLAYWRIGHT_VERSION` it also compares the library list with that Playwright
release.

### The build in a virtual machine

A container has no kernel of its own, no cloud-init that ran, and no Job on the other side. So before a release tag that asks
for an image build, the whole build runs once in a virtual machine that is thrown away:
`.gitea/workflows/relay-agent-vm-build-trial.yaml`, started by hand on the commit that is to be tested. It publishes nothing and
gets no secret. QEMU runs in a container that gets `/dev/kvm` and nothing else of the runner. The job takes a runner with the
label `vm-boot`; one without that device, with less than 9 GiB of memory available or with less than 20 GiB of disk free where Docker
keeps its data ends the job at once, red. While no runner has the label the job waits, and nothing is red.

| Real | Not in it |
| --- | --- |
| The pinned cloud image with its kernel, and cloud-init with the build VM's own user-data | The mirror: this repository comes from a git server in the container, by one line more in the build's environment |
| The build program and the role of the commit, to the sealed image and the power-off | Proxmox: the API, the seal in the VM's description, the drives taken off, the template, a clone |
| The image-build Job's own code: it reads the verdict through the guest agent, acknowledges it and waits for the seal | The host: its outer filter, its disk limits, its own download of the release |
| The pinned relay release, its signature verified, as the disk `scsi3`, with the commit's `apt_snapshot` as its serial and then Ubuntu's snapshot archive itself | The size: 6 GiB of memory instead of 8 |

The build machine has to switch itself off. That QEMU ended with 0 does not show it, because it also does that for a machine that
started again. So the kernel's own line, `reboot: Power down`, has to be on the serial console after the Job has read `sealed`.

Then the sealed disk starts once more, as a clone does: without cloud-init, with another network card and with an empty
workspace disk. It must bring up the guest agent, an address from DHCP, swap on zram at half of the memory, `docker.service` and no
failed unit, and it must have no user `ubuntu`, no SSH host key and a machine id of its own. The five units of Ubuntu's upgrades must
be masked and inactive, and the kernel's list must have the role's AppArmor profiles, each in its own mode.

A red run shows the lines of the failed checks and the end of the build's logs. What the build stops at there is repaired
and tried again without a release of the hosts.

### CI

`.gitea/workflows/relay-agent-vm-image.yaml` runs the lint and the container converge. **It starts by hand only**
(`workflow_dispatch`): somebody starts it on the branch of a request that changes the role or what the role reads, before that
request is merged. The paths are in the file. The first run that passed as a whole was on 2026-12-30 (run 218374, on `9d2e2f819`,
with relay v0.30.0). It took 14 minutes.

**Why no request starts it by itself.** The merge rule of `main` waits for every check that reports on a pull request, so with
a trigger this one would be required. It installs from Ubuntu's archive and the other hosts that the workflow's header lists, as they
are on that day, so it can be red without a fault of the request, and then it would hold up a request that has none. It also
starts a container with more rights than the other checks have. The role's offline tests run on every request, in
`script-tests`. What only an install shows is the reason to start this one by hand.

That run also answered what had to be confirmed before a first one: the runner reached those hosts and `registry.chifor.me`, its
Docker started a container with `CAP_SYS_ADMIN` and without an AppArmor profile, and `ansible-lint` and `yamllint` in the versions
of the file found nothing. It took the tag `ubuntu:24.04`, which can be another image on another day. Since 2026-12-31 the
repository variable `RELAY_AGENT_VM_UBUNTU_IMAGE` holds that image by digest, and a run that starts now takes it from there.

## Operator acts

1. Owner: the rows of [Proposed values](#proposed-values-not-decisions), the uid and gid first.
2. Operator: the repository variable of [CI](#ci), set on 2026-12-31. The first run there, the plan's success measure for S17a and
   S17b, passed on 2026-12-30.
3. Operator: a branch from the pull request `relay-agent/relay-release`, with the commit of the parity probe that was read and the installer's
   part of the comparison with Relay; the owner merges that one ([The relay release](#the-relay-release)). When the proposal keeps the image
   that stands, the branch has the installer's part alone.
4. Nothing for the hub's address or a site id: the image has neither. The hub's CA is `hub.ca_file` of `site.yaml`.
5. Nothing for the cache disk: the first version has none. For a template with one, see
   [The cache disk is optional, and off](#the-cache-disk-is-optional-and-off).
6. Operator, at template import (S18b): the root disk at the profile's size with its file system
   grown, since no cloud-init grows it in the guest.
7. Nothing for the kernel's modules: the role names the package. Whoever moves the pinned cloud image (`image` in
   `site.yaml`) runs `ansible/roles/relay_agent_vm/tests/base-image-kernel.py`; the workflow does it too.
8. Owner or operator: a Playwright version to compare the library list with, and that comparison
   run once.

No act here touches Proxmox, OpenBao, Gitea's settings or the cluster.

## What is not proved

- **The role on Proxmox, as it is now.** Two runs of 2026-12-30 show it elsewhere, both with the real relay release v0.30.0 and both
  before the last changes, which the list below names:
  - in a container, the whole converge check and the boot of its result (run 218374, on `9d2e2f819`, Ubuntu's ansible-core 2.16.3).
    The second and the third apply changed nothing, and the chain from an enrolment to `relay-turn-driver.service` ran with the
    release's own units. A container has no kernel of its own, so what needs one was skipped or only read as a file;
  - on the pinned cloud image with its own kernel, the whole [build in a virtual machine](#the-build-in-a-virtual-machine) (run
    218356, on `c48039e4e`, which had the same role): 171 checks of the image and 41 of its tools, none failed. Its
    clone had an address from DHCP, zram of half of its memory, `docker.service` and no failed unit.

  **Newer than both runs,** and tried by offline tests only:
  - in the role (`8e7c46701`): it stops before the browser profile when the `relay` user cannot use Docker (`tasks/sandbox.yml`). The
    profile's text has four more lines of comment;
  - in the image check: it also compares the browser profile with what the role writes, line by line and without the comments;
  - in the role: it loads the two AppArmor profiles on every run, and no longer only when their file changed;
  - in the build in a virtual machine: the kernel's line on the power-off, and the loaded AppArmor profiles of the clone. Its question for
    20 GiB of free disk (`9d2e2f819`) is newer than run 218356 too;
  - [one state of Ubuntu's archives](#one-state-of-ubuntus-archives), all of it: the serial and the seed's first step, the upgrade in the
    role, and what the build program and the Job make of it. apt's own part was tried in a container of Ubuntu 24.04 against
    `snapshot.ubuntu.com` on 2026-12-31. That the build VM's network reaches that archive was only read in the hosts' outer filter,
    which lets it reach public addresses.

  What shows them is a start of `.gitea/workflows/relay-agent-vm-build-trial.yaml` on a commit that has them, and nothing starts it by
  itself. Of the role's stop it shows only that today's setting passes.

  VMs that Proxmox cloned from the image of 2026-12-29 have started since: the test VM of R0, and the VMs of the gate R1, whose run
  `r1-3` passed on 2026-12-30 (`docs/runbooks/relay-agent-jobs.md`). What they showed stands below. None of them had the role as it
  is now, and where S22 is named, their runs do not judge it.
- **`author` and `license` in `meta/main.yml`** are placeholders. The linter's schema requires them.
- **Idempotence on a real build machine.** In the container a second apply changed nothing. The first such
  run found one task that did: purging the SSH server removes empty directories below
  `/etc/systemd/system`, and the role made one again each time. It is now made only when it holds a file.
- **Playwright's library list.** Written from memory of Playwright's table for Ubuntu 24.04, not read
  from a release. A wrong name fails the converge; a missing one shows only in the comparison with
  `PLAYWRIGHT_VERSION`, or when a browser fails to start.
- **The Chromium sandbox.** Chromium's sandbox needs an unprivileged user namespace, which Ubuntu
  24.04's AppArmor restricts. The `relay-agent-chromium` profile allows it for the paths Playwright gives
  the browser in the home of the `relay` user, and in the one an older relay release gives a harness below
  `/run` (`relay_agent_vm_browser_dirs`). Those directories are that user's own, so the profile
  is no wall between the user and the kernel; the wall is the VM. The build tries the profile on its own
  kernel with a stand-in for the browser, and that the same program is refused elsewhere. It tries the directory in
  the home only. The one below `/run` is made by the launcher, in a VM: that the profile names it is compared, and
  that a program may be started there at all has not been tried. Not covered: a
  browser that another tool downloads, and a repository that sets `PLAYWRIGHT_BROWSERS_PATH`. Whether Chromium
  itself starts with its sandbox on in a guest is the parity probe's row (S52b on a dev-worker, S53 on an agent VM).
- **Docker's image store.** The role writes `containerd-snapshotter: false` so that images stay
  below `data-root` on the cache path. That a new installation of the Docker version the build gets
  would otherwise use the containerd image store on the root disk is from general knowledge, not
  read on that version. `dockerd --validate` in the role catches a key it does not know. Docker's
  own `containerd` keeps `/var/lib/containerd` on the root disk either way.
- **dockerd.** Never started in the build or in the converge check. That it starts in a clone without a
  cache disk is S22. With one, that it waits for the mount and starts on a fresh, labelled disk, and
  that it stays down when the label is missing, waits for the first template that has a cache disk.
- **The parity probe in a guest: shown since.** The rendered units had run under a user manager on a workstation only, without
  what needs root. In R0 and in the gate they came up with the VM, took their requests through the guest agent and answered.
  What the browser's row says of this role is open, see "The Chromium sandbox" above.
- **zram.** `systemd-zram-generator` and its `zram-size = ram / 2` expression are from general
  knowledge of the generator, not read on Ubuntu 24.04's version. The converge check proves the
  package name and the file; no device is made in a container. A zram device of half of `MemTotal`
  and no disk swap in a guest is S22. The package with `zram.ko` was read from Ubuntu's archive and the pinned
  image's package list; that it installs on the build machine is the first real build. **A second kernel** is not
  expected: the build seed upgrades nothing, and the role stops Ubuntu's own upgrades before its first install. If one brought a
  kernel before that, the image check would stop the build, because it asks every installed kernel for the modules. Tag again then.
- **Installing `systemd-zram-generator` on the build machine.** The role starts nothing, but whether
  the package's own scripts turn a zram device on in the build machine was not seen. It would not be
  in the image either way.
- **The network without cloud-init.** A clone gets its address from the segment's DHCP server with the role's netplan file: the
  network rows of R0 (`r0-2`) and of the gate (`r1-3`) held in their VMs. That no service waits for an address that is not there is
  S22 and S25a. `netplan generate` is not run by the role.
- **The first build in a VM.** It ran on 2026-12-29 and stopped at its own check of the image, on what the build machine's first
  boot makes for its user ([What the image must not hold](#what-the-image-must-not-hold)); no container check had such a boot.
  Everything before that check was green on the cloud image and its kernel, the purge of cloud-init and the modules
  included. The second build, on the same day, became the template. The two off switches for a cloud-init that comes back were not
  tried with a cloud-init.
- **`systemctl enable` without a running systemd** in a chroot build. In the container check the links it made
  were there after the boot.
- **The AppArmor profiles loaded, and bubblewrap and a user namespace as `relay`.** Skipped in the container check
  (`relay_agent_vm_kernel_checks: false`). They run in a real build and in the one in a virtual machine, and the role stops when one
  fails. A green run's log does not name them: it has the role's output only when the build fails. That a clone loads the profiles at
  its own boot, without a command, is a question of the build in a virtual machine that is newer than run 218356.
- **Ubuntu's packages and those of the three added repositories** are what the archives have on the build day, signed, but for those
  that the pinned Ubuntu image already has ([How old an image gets](#how-old-an-image-gets)).
  They are the part of the image that differs between two builds of one commit
  ([What is fixed, and how it moves](#what-is-fixed-and-how-it-moves)). `dpkg -l` in the image says which.
- **A session of the npm tools.** The converge check of 2026-12-26 installed `claude`, `codex` and `pi` from their locks
  with Node 22, and each printed its version. The tree of the first two is file for file what `npm install -g` of the same
  versions makes, but for the role's mark, and the registry's own signatures of the packages verified. No session was started.
- **An image with another relay release than v0.30.0.** That was the first release with a guest artifact, and it is the only one that an
  image was built from so far. v0.31.3 is pinned after it, and its image comes with a later host release.
- **A guest boot.** The boot test has no kernel, workspace disk, network or hub, and its redemption, connector,
  holder and turn driver are stand-ins; the units, their order and their sandboxes are the image's. The VMs of R0 and of the gate
  had a kernel, a workspace disk and the network. None was enrolled, so none has been connected to a hub.
