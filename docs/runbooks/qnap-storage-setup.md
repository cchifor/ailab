# Runbook — QNAP QuTS hero storage setup

QuTS hero h5.2.9 on `ai-storage`. Most of this is scripted via `qcli` (persistent); exactly
**one** step needs the QNAP UI (the Thunderbolt bridge IP — qcli has no interface ID for the
system bridge). Nothing here destroys the existing **`zpool1`** RAID-Z1 pool (kept per ADR 0002).

## State captured at build time
- Pool **`zpool1`**: RAID-Z1, 5× 2 TB (Kingston KC3000, PCIe Gen3×2), ~6 TB usable, `dedup=off`. Kept.
- Shared folder **`pve-nfs`** created on it (ZFS dataset `zpool1/zfs18`), `compress=on`, thin, exported at **`/pve-nfs`** (NFS **v4.0**).
- NFS host access: `10.55.0.0/24` and `10.55.1.0/24` → `rw, no_root_squash`.

## 1. Scripted part (network + share) — `scripts/qnap-setup.sh`
```bash
bash scripts/qnap-setup.sh        # idempotent; uses qcli over SSH (.env creds)
```
This does, via `qcli`:
- `eth1` (10GbE → node3) → static **`10.55.1.254/24`**
- enable NFS (v3 + v4)
- create shared folder `pve-nfs` on `poolID=1` (thin, `compress=1`, `dedup=0`)
- NFS host access for `10.55.0.0/24` + `10.55.1.0/24` (`rw`, `no_root_squash`)

Equivalent raw qcli (for reference):
```
qcli -l user=<admin> pw=<pw> saveauthsid=yes
qcli_network -m interfaceID=eth1 IPType=STATIC IP=10.55.1.254 netmask=255.255.255.0 dns_type=manual
qcli_networkservice -n nfsServerEnabled=Enabled nfsServerEnabledV4=Enabled
qcli_sharedfolder -s sharename=pve-nfs poolID=1 comment=ProxmoxNFS guest=deny compress=1 dedup=0 type=1 size=5497558138880
qcli_sharedfolder -N sharename=pve-nfs Access=Enabled
qcli_sharedfolder -T sharename=pve-nfs HostIP=10.55.0.0/24 Permission=rw Squash=no_root_squash secure=1 sync=1 wdelay=0
qcli_sharedfolder -T sharename=pve-nfs HostIP=10.55.1.0/24 Permission=rw Squash=no_root_squash secure=1 sync=1 wdelay=0
```

## 2. Thunderbolt bridge service IP — static, in QNAP's own config
The two TB ports auto-bridge into the **"Thunderbolt Bridge (System Default)"** (`tbtbr0`, members `dummy0`,
`tbtnet0p0`, `tbtnet1p0`). When a host's Thunderbolt link comes up, QNAP's IP monitor adds the port to the bridge
(`qs_util -M thunderbolt -A add_thunderbolt_to_vswitch -I tbtnetNpM`, logged in `/var/log/network/nvs_event.log`), so
there is no manual "enable T2E" step. (`thunderbolt_net.sh` also calls `network.sh tbtrestart`, which this firmware
does not support: it does nothing.)

**The bridge has the static address `10.55.0.254/255.255.255.0`, no gateway** (set 2026-11-27). This is QNAP's
supported setting ([FAQ](https://www.qnap.com/en/how-to/faq/con_show.php?cid=3434)): Network & Virtual Switch →
Advanced → Virtual Switch → Thunderbolt Bridge (system default) → Configure → IPv4 → Use static IP address. With it,
`S45network` (~86 s uptime) creates the bridge with the address, before `S46iSCSItrgt` binds the iSCSI portals (§12)
and before `S99nfs`. `qcli_network` cannot do this: it lists virtual switches without an interface ID.

Read-only check (all five must read as shown):

```bash
python scripts/qnap-ssh.py --sudo 'for k in ip4_type ip subnet_mask domain_name_server_type domain_name_server4_type; do printf "%s=%s " $k "$(/usr/local/bin/nacli getcfg -f /etc/config/nm.conf tbtbr0 $k)"; done; echo'
# ip4_type=STATIC ip=10.55.0.254 subnet_mask=255.255.255.0 domain_name_server_type=1 domain_name_server4_type=1
```

**The DNS type matters.** A static interface must have DNS type 1 ("manual", even with no DNS server): QNAP's network
library rejects STATIC with DNS type 0 at boot (`check_config_value() >>> Incompatible dns_type: 0 due to ipv4 type is
STATIC`), and then **does not create the bridge at all**. The UI sets it by itself. On 2026-11-24 the address was
written with `nacli setcfg` instead, which changed only `ip4_type`, `ip` and `subnet_mask`, so the 2026-11-27 cold boot
came up with no `tbtbr0`: no NFS (the control planes stayed stopped) and every iSCSI target bound to `127.0.0.1` only
(§12). Fixed the same evening.

**If the UI refuses to edit the bridge** ("Invalid interface name"), its own list of interfaces still has the state
of a boot where the bridge failed (it is rebuilt when QNAP's network service starts). QNAP's network library can still
validate and apply the bridge in place, with no outage. This is what fixed 2026-11-27 (bridge built by hand that
night, see `plans/2026-11-24-qnap-tbtbr0-static-ip-plan.md`, "Results"):

```bash
python scripts/qnap-ssh.py --sudo 'N=/usr/local/bin/nacli; for f in /etc/config/nm.conf /var/run/network/nm.curr; do
  $N setcfg -f $f tbtbr0 domain_name_server_type 1; $N setcfg -f $f tbtbr0 domain_name_server4_type 1; done
  $N setup_by_config tbtbr0; echo rc=$?'
# rc=0, and main.log shows check_config_value() >>> Exit 0. Without the nm.curr edit it fails on the boot-time
# record and copies that record back over nm.conf.
```

**The cron reconciler** (`scripts/qnap-tb-storage-ip.sh`, deployed as `/etc/config/tb-storage-ip.sh` by
`bash scripts/qnap-tb-storage-ip-install.sh`; `DRY_RUN=1` first) is the fallback:
- it re-adds `10.55.0.254/24` if the bridge ever lacks it (redundant with the static config: drop this line once a NAS
  boot has proven the config);
- once per boot it compares the kernel export table's read-write entries of the `pve-nfs` share for the Thunderbolt
  subnet with the 10GbE subnet's, and restarts NFS only if the Thunderbolt subnet has fewer on two runs in a row
  (2026-06-14: node1/node2 were read-only after a NAS reboot). It logs when it acts (`grep tb-storage-ip /var/log/messages`). Until 2026-11-27 it restarted NFS on
  every boot, which lands under control planes that have just started from this share.

## 3. Optional cleanup of default datasets
The factory left empty datasets (`ZFS1_DATA`, `ZFS530_DATA`, `Public`, `zfs1107`). They're harmless
(~51 MB). Remove via the UI (Control Panel → Shared Folders) if you want a tidy box — not required.

## Outputs consumed by the rest of the IaaC
| Value | Where |
|---|---|
| NFS server IP `10.55.0.254` | `tofu` `qnap_nfs_server`, `inventory` `storage_service_ip` |
| Export path `/pve-nfs` | `tofu` `qnap_nfs_export` |
| NFS version `vers=4.0` | `tofu` `qnap_nfs_options` |

## Validation
```bash
python scripts/node-ssh.py 192.168.0.2 'mount -t nfs -o vers=4.0 10.55.0.254:/pve-nfs /mnt/t && \
  dd if=/dev/zero of=/mnt/t/x bs=1M count=3072 conv=fdatasync; rm /mnt/t/x; umount /mnt/t'
# expect ~1.1 GB/s write over Thunderbolt
```

---

# Ongoing operation (added by the 2026-08-16 storage audit)

The build steps above leave a working NAS but an **unmaintained and unwatched** one. These four items
are what the audit added; all are on the box itself, so a factory reset or a firmware update that
resets config can silently undo them — re-check them after either.

## 4. Pool scrubbing — monthly

The pool had **never been scrubbed** in the 68 days since `zpool create` (`zpool status` read
`scan: none requested`; `zpool history` held only the create line). Note that `auto_data_scrubbing = 1`
*was* set in `uLinux.conf` and meant nothing — do not trust that flag as evidence a scrub runs.

On RAID-Z1 a scrub is the only thing that finds latent corruption before a second fault makes it
unrecoverable. Now scheduled in the persistent QNAP crontab:

```
0 5 1 * * /sbin/zpool scrub zpool1     # /etc/config/crontab, 05:00 on the 1st
```

Added idempotently and reloaded with `crontab /etc/config/crontab`. Original saved as
`/etc/config/crontab.bak.audit`. First run took **3m43s** on this pool (985 G allocated, all NVMe) and
repaired 0 with 0 errors — cheap enough that monthly is not worth debating.

```bash
python scripts/qnap-ssh.py "zpool status zpool1 | head -4"   # check scan: line
```

## 5. SNMP — the NAS's only Prometheus scrape

The NAS was the one major component with **no metrics scrape at all** (only a blackbox TCP probe to
2049/3260), and it has no SMTP either, so a failed drive in the RAID-Z1 would have alerted **nobody**.

SNMP is now enabled, and `kubernetes/apps/infrastructure/monitoring/qnap-snmp-exporter.yaml` scrapes
it. Security matters here: the factory `/etc/config/snmpd.conf` ships **`rwcommunity public`** — a
writable agent — so it was rewritten before the service was started:

- `rwcommunity` removed entirely; a single random read-only community
- source-restricted to `192.168.0.0/23` + `10.55.0.0/24` + `10.55.1.0/24`, plus `192.168.2.41/32`,
  `192.168.2.42/32` and `192.168.2.43/32` (added 2026-12-30): the Talos control planes on Infra. The exporter runs
  on a control plane, and Cilium masquerades its SNMP requests to that node's address. It is not pinned: it lands
  only on a control plane because the agent nodes carry the `dedicated=agent:NoSchedule` taint and it has no
  toleration. If that changes, the new node's address needs a line too.
- community lives in the SOPS secret `qnap-snmp-auth` (monitoring ns); original config saved as
  `/etc/config/snmpd.conf.bak.audit`, the config before the 2026-12-30 change as
  `/etc/config/snmpd.conf.bak-c2-20261230`
- the file also carries a bare `rocommunity6` line (no community, no source), left as found; its effect is not
  verified yet

To add a source, back the file up beside it first (`snmpd.conf.bak-<tag>-<date>`), then copy an existing
`rocommunity` line in the file and change only its source, so the community never leaves the NAS. Then restart
only the agent: `/etc/init.d/snmp restart` (it starts `snmpd -c /etc/config/snmpd.conf` and does not regenerate
that file), and check it listens: `netstat -anu | grep ':161 '`. That shows the agent is up, not that the new
source is accepted: confirm that in Prometheus, where `up{job="qnap-snmp-exporter"}` is 1 and
`qnap_disk_smart_status` has fresh samples.

**If you ever re-enable SNMP from the QNAP UI, re-check that `rwcommunity` did not come back.**

Covered: per-disk SMART verdict + temperature, disk model/capacity, fan RPM, system + CPU temperature,
RAM. **Not covered** — the QNAP MIB does not expose ZFS pool state or capacity at all; the only
"volume" table it serves describes the 1 GB system volume. Pool DEGRADED is caught indirectly via the
per-disk SMART metric. Verify with:

```bash
python scripts/qnap-ssh.py 'getcfg SNMP "Service Enable"'    # TRUE
# then, in-cluster:
kubectl --context admin@ai -n monitoring logs deploy/qnap-snmp-exporter
```

## 6. Thin-LUN reclaim — UNRESOLVED, and why

The `qnap-iscsi` LUNs are thin zvols (`refreservation=none`). Nothing ever tells the array which
blocks the guest freed, so allocation only ratchets up: **103.5 GB allocated on the NAS against
55.4 GiB actually used** inside the filesystems (~48 GB stale). Worst case is the Prometheus LUN at
43.1 G of a 48 G volsize (90%) while holding 17.2 GiB — the source of the recurring `LUN has reached
the threshold (90%)` events (275 since June, across several LUNs, seen by no one until the audit).

**`mountOptions: [discard]` does not work on this backend.** It was implemented, measured, and
reverted. The Kubernetes half is fine — kubelet passes the option down faithfully:

```
volume_capability:<mount:<fs_type:"ext4" mount_flags:"discard" > >    # NodeStageVolume request
```

but `csi.trident.qnap.io` drops it. Its `NodeStageVolume` performs no mount at all (`target=` empty);
the real mount happens during publish and logs as:

```
mount_linux.MountDevice device=/dev/sdf mountpoint=/var/lib/kubelet/... options=
```

`options=` is empty. The driver mounts using its own `publish_context.mountOptions`, which is `""`,
and there is no knob for it in either the StorageClass parameters or the TridentBackendConfig — the
`qnap_config` storage pools expose only `serviceLevel` / `labels` / `features`, with no `defaults`
block. Confirm for yourself with:

```bash
kubectl --context admin@ai -n trident logs trident-node-linux-<pod> -c trident-main \
  | grep -E "MountDevice|mount_flags"
```

**What is left.** Reclaim on this backend needs a periodic `fstrim` against the kubelet mount paths,
which requires a **privileged pod with hostPath** — a real security-posture decision on a cluster
that runs `baseline` PSA and deliberately set `nodeAgent.disableHostPath` on Velero. That trade-off
is the operator's to make, so nothing was built. Weigh it against the actual impact: this is wasted
capacity and alert noise on a pool with 5.62 TB free, not a availability risk — ZFS is copy-on-write,
so a thin LUN that reaches its volsize keeps serving writes normally.

**What was done here:** set `compression=lz4` on all 15 LUN zvols (they were `compression=off` while
the parent share had it on). Applies to newly written blocks only.

## 7. QNAP-native notifications — cluster side DONE, NAS side is a UI step

Prometheus can tell you the NAS is sick; it cannot tell you anything when the *cluster* is down.
That is why the NAS needs its own outbound alerting, independent of Kubernetes. Two channels, doing
different jobs — set up **both**:

### 7a. ntfy (rich, self-hosted, open source — but shares the cluster's fate)

Everything on the cluster side is built and verified:

- ntfy user **`qnap`**, **write-only** on topic **`qnap-alerts`** — seeded declaratively by the
  `postStart` hook in `monitoring/ntfy.yaml`, password in `ntfy-qnap-auth.sops.yaml`. Write-only is
  load-bearing: the credential necessarily rides in a URL query string (below), so it must not be
  able to read alerts back. Verified: publish `200`, read `403`.
- Verified reachable **from the NAS itself** (`curl` → `200`), so DNS, egress, Cloudflare TLS and
  the credential are all proven from the box that will actually send.

The remaining step is UI-only. QuTS hero exposes **no CLI and no usable API** for Notification
Center: there is no `qcli_notification`, `qsh nc.*` is undocumented and silent, and `nc.cgi` returns
403 for CGI-derived sessions (`authLogin.cgi` yields `authPassed=1` but the sid then fails with
`authPassed=0`). Its config lives in a multi-table MyISAM schema under `/etc/config/nc/db/nc/`
(`event_channel`, `event_receiver`, `policy`, `policy_apps`, …) — hand-writing rows there is how you
get notification config that looks correct and never fires, so don't.

**Notification Center → Service Account and Device Pairing → SMS → Add SMSC Service → provider
`custom`**, then paste the URL below. Leave the provider's own Username/Password fields blank — ntfy
needs its credential inside the `auth` query parameter, and QNAP cannot send an `Authorization`
header.

```
https://ntfy.chifor.me/qnap-alerts/publish?message=@@Text@@&title=ai-storage%20@@SEVERITY@@&priority=high&tags=floppy_disk&auth=<AUTH>
```

`<AUTH>` = `base64url("Basic " + base64("qnap:<password>"))`, `=` padding stripped.

> **Rotating `ntfy-qnap-auth` is a TWO-SIDED operation.** The postStart hook reconciles ntfy to the
> Secret on every pod start, so changing the Secret alone re-points ntfy and leaves the NAS holding
> the old credential — its publishes then 401. The NAS's `?auth=` value is entered by hand in
> Notification Center and exists nowhere in git, so nothing will reconcile it for you. Rotate the
> Secret **and** re-paste the URL below, or don't rotate. This is deliberate: before the hook
> reconciled, a rotation would have left the two silently diverged instead, which is worse — but it
> is a coupling that did not exist when the hook only created users.

Regenerate `<AUTH>` after any password rotation:

```bash
python - <<'EOF'
import base64
pw = "<the ntfy-qnap-auth password>"
print(base64.urlsafe_b64encode(b"Basic " + base64.b64encode(f"qnap:{pw}".encode())).decode().rstrip("="))
EOF
```

Then a notification rule (**Notification Center → Notification Rules → Alert Notifications**) scoped
to Storage & Snapshots / Hardware at severity Warning+, delivering to that SMS service.

Available placeholders: `@@Text@@`, `@@SEVERITY@@`, `@@SERVER_NAME@@`, `@@DATE@@`, `@@TIME@@`,
`@@APP@@`, `@@MODEL@@`. Check with the test-send button that `@@Text@@` arrives URL-encoded — if the
NAS does not encode it, spaces and newlines will truncate the URL.

Subscribe on the phone to `qnap-alerts` on the ntfy.chifor.me server you already use, as `ailab`.

### 7b. myQNAPcloud push (the one that survives the cluster being down)

Free with the QNAP ID this NAS is already registered under (`ai-storage`). This is the channel that
still works when Kubernetes is the thing that has failed — ntfy cannot cover that case, because it
runs in the cluster on a PVC backed by this very NAS. Enable **Notification Center → Service Account
and Device Pairing → Push Service**, pair the Qmanager mobile app, and route the same
Storage/Hardware rules to it. Not open source and event metadata transits QNAP's cloud, which is the
price of the independence.

## 8. versitygw supervisor — the USB failure domain (W3, 2026-09-08)

versitygw is the S3 gateway serving `talos-etcd-backups` and Velero, and it is a **single-node POSIX
gateway on a USB disk** (`/dev/sdb2` → `/share/external/DEV3302_2`). It is not managed by Flux or
OpenTofu; that is a recorded residual risk in `plans/2026-09-08-usb-failure-domain-plan.md`. It is
started from **root's crontab** — there is no init script and no QPKG.

### What went wrong on 2026-09-08

A USB stall wedged the gateway and took the git forge down for ~4.5 h. The watchdog that was supposed
to catch it was itself part of the failure. It lived at `<USB>/versitygw/watchdog.sh` — **on the disk
it was watching** — and cron ran it every 3 minutes with no mutual exclusion:

- it tested `ps | grep versitygw`, so a gateway that accepted TCP but answered nothing looked healthy;
- `[ -f "$f" ]` (a cached stat) still succeeded while `/bin/sh "$f"` (a read) blocked, so a fresh copy
  wedged every 3 minutes — **25 accumulated in D-state**;
- it appended to a **478 MB unrotated log on the same USB disk**, so the gateway blocked on its own
  logging (`ls -l /proc/<pid>/fd/1` confirmed the fd).

### What is deployed now

| | |
|---|---|
| Source of truth | `scripts/qnap-versitygw-watchdog.sh` (in git — **do not hand-edit the NAS copy**) |
| Installer | `scripts/qnap-versitygw-install.sh` (idempotent; `DRY_RUN=1` to preview) |
| Tests | `just test-versitygw-watchdog` (91 cases, run under WSL) |
| Deployed to | `/share/ZFS2_DATA/.versitygw-supervisor/` — the **internal** pool, never the USB |
| Cron | `*/3 * * * * /bin/bash /share/ZFS2_DATA/.versitygw-supervisor/watchdog.sh` |
| Retired | `<USB>/versitygw/watchdog.sh.retired` (kept for reference; nothing invokes it) |

The installer refuses to run if the supervisor base resolves to the same block device as the gateway,
so a symlink or remount can never quietly re-arm the original bug. It also refuses if the USB is not
mounted at `VGW_MOUNT` (default `/share/external/DEV3302_2`) — checked in `/proc/mounts`, because a
bare "does the directory exist" check is fooled by exactly the 2026-09-29 litter described below.
Before it contacts the NAS at all, it refuses the same `VGW_MOUNT`/`VGW_DIR` spellings the supervisor
refuses (`/`, a trailing slash, a `VGW_DIR` outside `VGW_MOUNT`), so a typo reads as a config error
rather than as "the USB disk is missing".

### How it decides

It probes the **disk before** deciding anything, because that determines whether a restart is even
capable of helping. "The disk" is identified by its **mountpoint**: `VGW_DIR` must resolve, in
`/proc/mounts` (never `statfs`, which blocks on a wedged USB), to exactly `VGW_MOUNT`. The device
name is deliberately *not* pinned — a re-enumerated USB disk can come back as `sdc` instead of `sdb`.

| Disk | Gateway answers | Action |
|---|---|---|
| not mounted | either | `disk-missing` — **never probe, never restart, create nothing under `VGW_DIR`**, raise a QuLog event |
| mounted, but `VGW_DIR` absent | either | `gwdir-missing` — never restart (there is no `start.sh`), create nothing, raise a QuLog event |
| ok | yes | nothing (`healthy`); restart ledger cleared |
| ok | no | stop the stale process, restart, confirm it answers — up to **3 times per 30 min** |
| ok | no, budget spent | `restart-budget-exhausted` — stop trying, raise a QuLog event |
| bad | either | `disk-unhealthy` / `disk-wedged` — **never restart**, raise a QuLog event |

A restart that never answers is also reaped, and if its startup is itself stuck on the USB the
status is `start-wedged`. The mount is re-checked right before a stop/restart, so a disk that
disappears after the probe passed still ends in `disk-missing`, not an `exec` off the bare mountpoint.

**Why `disk-missing` exists (2026-09-29).** The USB disk dropped off the bus (`usb4-port1: Cannot
enable. Maybe the USB cable is bad?`) and QTS unmounted it, leaving `/share/external/DEV3302_2` an
empty directory on the `/share` **tmpfs**. The supervisor of the time had no notion of "mounted": the
same-device guard resolved `VGW_DIR` to that tmpfs (not the base's device, so it passed), and the
disk probe's `mkdir -p` *created* `VGW_DIR/.health` in RAM and read its own write back — `disk=ok`
for ~6.5 h while it "restarted" a `start.sh` that did not exist (`execvp: No such file or directory`
in `versitygw.log`) until `restart-budget-exhausted`. Had a `start.sh` existed there, it would have
served an empty S3 store out of RAM. The probe now creates only `.health` itself (no `-p`), and
nothing under `VGW_DIR` is touched unless the mount is present.

**A restart cannot repair uninterruptible disk I/O**, so a bad disk suppresses restarts entirely;
retrying would only add more processes that hang. The supervisor **never reboots the NAS** — it is
shared infrastructure (etcd backups, Velero, the `pve-nfs` export).

### The pile-up guard

A `mkdir` lock, because the NAS has no `flock`. It names an **owner**, and which owner changes over
the run:

- `kind=supervisor` — the script itself, by pid + `/proc` start-time (a recycled pid cannot make a
  dead lock look alive). Held for the **whole** run including the stop/restart sequence; naming only
  the probe would make the lock look stale the moment the probe exited, while the supervisor was
  still mid-restart — a window for two gateways on `:7070`.
- `kind=abandoned-probe` / `abandoned-start` — owned by a **process group**. A process in D-state
  ignores `SIGKILL` (kubelet ignored it for 6 minutes in this incident), so the parent **polls and
  abandons** rather than `wait`ing, and deliberately **leaves the lock held**. It must be the group,
  not the pid: `mkdir`/`cat`/`rm` are children of the probe subshell, so `SIGKILL` can reap the
  subshell while the command actually stuck on the disk lives on.

That turns the old 25-copy pile-up into a hard ceiling of one, and it self-heals: when the disk
recovers the abandoned group empties and the next run reclaims the lock.

Two subtleties worth knowing before changing any of it:

- **Reclaiming a stale lock is serialised by a second mutex** (`state/reclaim`), and re-checks
  ownership while holding it. Without that, two runs that both saw a dead holder could both proceed
   — the second deleting the *winner's freshly created* lock. The guard is held for milliseconds; an
  older one means a run died inside it and is broken with a logged message.
- **The `/proc` scan skips unreadable entries** rather than aborting. Globbing `/proc/[0-9]*/stat`
  into one `awk` looks equivalent but is not: the shell expands the glob before `awk` opens
  anything, so a process exiting in between makes `awk` exit non-zero, which reads as "the group is
  gone" and releases an abandoned probe's lock while its D-state child is still alive.
  `PROC_ROOT` exists solely so this is unit-testable; never set it in operation. Likewise
  `VGW_MOUNTS_FILE`, which lets the tests feed a synthetic mount table while the process scanners
  keep reading the real `/proc`. The two are independent: `PROC_ROOT` alone does not move the mount
  table, which stays `/proc/mounts`.

### Triage

```bash
python scripts/qnap-ssh.py --sudo "cat /share/ZFS2_DATA/.versitygw-supervisor/state/status"
python scripts/qnap-ssh.py --sudo "tail -40 /share/ZFS2_DATA/.versitygw-supervisor/watchdog.log"
```

A `disk-wedged` status means **storage intervention**, not a restart: the USB bridge has stopped
answering and only re-seating the device (or a NAS reboot, which is an operator decision) clears it.

A `disk-missing` status means the disk is **not mounted at all** — it needs **physical attention**:

```bash
python scripts/qnap-ssh.py --sudo "grep DEV3302_2 /proc/mounts; cat /proc/partitions | grep sd"
python scripts/qnap-ssh.py --sudo "dmesg | grep -iE 'usb|sd[b-z]' | tail -20"
```

- `usb usbN-portM: Cannot enable. Maybe the USB cable is bad?` repeating, and only `sda` in
  `/proc/partitions` → the device has fallen off the bus. **Re-seat the USB cable / power-cycle the
  enclosure.** Nothing on the supervisor's side can help, and a hand remount is not the fix. (A NAS
  reboot is an operator decision, as for `disk-wedged`.)
- On re-attach, QTS re-enumerates (`sdb: sdb1 sdb2`, `EXT4-fs (sdb2): recovery complete`) and mounts
  it back at `/share/external/DEV3302_2` by itself. The next cron run (≤ 3 min) sees the mount, probes
  it, and restarts the gateway; the restart ledger was not charged while the disk was missing.
- If it comes back under a **different** `/share/external/DEV33xx_y` name, the status stays
  `disk-missing` on purpose — the supervisor's `VGW_DIR`/`VGW_MOUNT` defaults (which the cron line
  runs with) name `DEV3302_2`. Find out why it moved before re-pointing anything; a disk that
  silently changes path is itself a finding.
- **Litter from before this fix:** the old probe left `versitygw/.health/` on the `/share` tmpfs under
  the empty mountpoint. The re-mounted disk hides it; it lives in RAM, is a few bytes, and disappears
  at the next NAS reboot. Nothing to clean up.

A `gwdir-missing` status means the disk **is** mounted and answering — the probe listed its root —
but `VGW_DIR` is not on it. This is **not** a USB wedge; do not go hunting for D-state in `dmesg`.
Look at what is actually on the mount:

```bash
python scripts/qnap-ssh.py --sudo "grep DEV3302_2 /proc/mounts; ls -la /share/external/DEV3302_2/"
```

- An empty or unfamiliar filesystem → the disk was wiped or replaced, or a **different** disk now
  sits at that mountpoint. The S3 data went with it: that is a restore/re-provisioning decision for
  an operator, not something the supervisor attempts (it creates nothing there).
- `versitygw/` there when you look → the next run (≤ 3 min) probes it normally; `watchdog.log` shows
  when it reappeared.
- If the mount root could **not** be listed either, the status is `disk-unhealthy` with
  `mountroot-unreadable` instead — `[ -d ]` is false on an I/O error too, so absence alone is never
  taken as proof that the disk is fine.

This supervisor is **not** what pages you. Detection and alerting are cluster-side: the
`versitygw-probe` CronJob (§ `kubernetes/apps/backup/talos-backup/versitygw-probe.yaml`)
does an authenticated PUT → GET → verify → DELETE every 10 minutes and raises `VersitygwProbeFailed`.
That alert compares the newest failed probe against the **CronJob's** last success, not against the
probe Jobs' completion times: on 2026-09-29 the Job-based form went silent an hour into the outage,
when `ttlSecondsAfterFinished: 3600` deleted the last successful Job, leaving only the warning-level
`VersitygwProbeStale`.
The split is deliberate — cluster-side answers *"is the object store usable?"*, the NAS-side answers
*"can a local restart fix it?"*. The NAS-side check stops short of a signed S3 round-trip on purpose:
the NAS ships **bash 3.2.57 with no `flock`, `timeout`, or `pgrep`**, and hand-rolling SigV4 there
would put fragile code in the one path that must never fail.

> **Gotcha — the NAS's `base64` rejects a trailing newline.** `echo "$b64" | base64 -d` decodes
> correctly but **exits 1**, which silently aborts any `set -e` script. Use `printf '%s'`.

## 9. Attach/detach timeout — the per-LUN sweep, the Kyverno policy, stale transactions (2026-09-27)

**What the driver does (qnap-csi v1.6.0, ailab#865).** Every ControllerPublish/Unpublish/Delete is
served by the `storage-api-server` sidecar as a full `Qvolume List` + one `Get Volume` per LUN,
~2.5–3 s each; each Get is one `disk_manage.cgi` call on the NAS that walks ALL volume labels
(`/var/log/storage_lib.log` shows ~490 `Volume_Get_Label` lines per 3 min, 41 distinct volumes per
CGI pid) — O(n²) per sweep. At 45 LUNs a sweep is ≈110–135 s, so the `csi-attacher` sidecar's stock
`--timeout=60s` fails EVERY attach and detach (`FailedAttachVolume … DeadlineExceeded`, then
Trident logs `client rate limiter Wait returned an error: context canceled` when it finally tries
to save the publication record). Retries re-queue sweeps until the controller is saturated. A
publish was observed to take 5 min; two detaches of a dead pod's volumes sat 3 h.

**The fix is GitOps state, not a hand patch.** `kubernetes/apps/storage-policies/trident-attacher-timeout.yaml`
is a Kyverno mutate policy (Flux Kustomization `storage-policies`, after `platform-kyverno`) that
rewrites the attacher's `--timeout=*` to `--timeout=600s` at admission on `trident/trident-controller`.
It is needed because the Deployment is rendered by `qnap-csi-operator` from a template inside its
image (`TridentOrchestrator` exposes only `debug/namespace/tridentImage`) and the operator reverts a
direct patch within 30 s. Offline fixtures: `python kubernetes/apps/storage-policies/tests/run.py`
(needs the kyverno CLI). 600 s is a mitigation, not a bound: it is ONE RPC budget (the provisioner
already runs 600 s, resizer/snapshotter 300 s), and queueing or LUN growth can still consume it.

```bash
# Post-check (run after any Trident/operator upgrade, and if attaches start failing again):
kubectl --context admin@ai -n trident get deploy trident-controller \
  -o jsonpath='{.spec.template.spec.containers[?(@.name=="csi-attacher")].args}'   # must contain --timeout=600s
kubectl --context admin@ai get clusterpolicy trident-attacher-timeout               # READY True
# Integration proof (the live object is already 600s, so a value check alone cannot tell a working
# policy from a dead one): send the operator's 60s through the webhook as a server-side dry-run.
kubectl --context admin@ai -n trident get deploy trident-controller -o json \
  | python -c 'import json,sys; d=json.load(sys.stdin); d.pop("status",None)
[c.__setitem__("args",["--timeout=60s" if a.startswith("--timeout=") else a for a in c["args"]]) for c in d["spec"]["template"]["spec"]["containers"] if c["name"]=="csi-attacher"]
print(json.dumps(d))' > /tmp/dep60.json
kubectl --context admin@ai -n trident replace --dry-run=server -f /tmp/dep60.json -o jsonpath='{.spec.template.spec.containers[?(@.name=="csi-attacher")].args}'
# expect --timeout=600s in the answer, and the live generation/resourceVersion unchanged.
```

**Why `failurePolicy: Ignore`.** With `Fail`, a Kyverno outage blocks every update of
`trident-controller`, including the operator's own repair path. With `Ignore` the worst case is one
un-mutated write during an outage — the post-check above catches it and the next operator write
repairs it. The policy is admission-only (no `mutateExisting`), so installing it does NOT touch the
live Deployment: the operator's next UPDATE (it re-applies on every start) is what gets mutated.

**Operator interaction / rollback.** The operator's write carries 60s; admission turns it into 600s,
which equals the stored object, so nothing is persisted and no ReplicaSet rolls. Rollback trigger:
`resourceVersion` churn on `trident-controller`, a fresh ReplicaSet, or repeating update errors in the
operator log → `kubectl --context admin@ai -n trident scale deploy trident-operator --replicas=0`,
confirm the args are 600s, fix the policy, then scale back. Never delete the policy while the
operator runs: the next reconcile restores 60s and every attach breaks again. Remove the policy only
when a qnap-csi release exposes the sidecar timeout or fixes the per-LUN sweep.

**Stale `tridenttransactions` wedge Trident's bootstrap.** After a controller restart,
`csi-attacher` logs `CSI driver probe failed: Trident initialization failed; error attempting to
clean up volume pvc-… from backend qts: Resource was not found` and NOTHING provisions or attaches
until that one transaction is gone. The error names ONE transaction; it is stale only if ALL of
these hold — `kubectl --context admin@ai -n trident get tridenttransaction <name> -o yaml` is an
`addVolume` for a volume that has no PV, no PVC, no `tridentvolume`, and `qcli_iscsi -l` on the NAS
shows no LUN of that name. Save the CR (`-o yaml > kubernetes/infra/_out/…`) before deleting it. A
transaction whose volume still has a PV/PVC/`tridentvolume` or a LUN is NOT stale and must be left to
Trident. Each failed provisioning retry also leaves an `addVolume` transaction behind
("unable to process the preexisting transaction"); the same test applies.

**Orphan testpool PVs — cleaned up 2026-10-10 (ADR 0037).** This closes the NAS-side cleanup that
ailab#880 (the 09-26 warm-pool pause) left open; nothing of it is pending any more. The `Released` testpool PVs (reclaim
policy flipped to `Retain` on 2026-09-27, because each failed delete re-queued a full sweep) and
their NAS side went with the test-env pool. What worked, for the next orphan of this kind:
- **NAS first, one LUN at a time.** Resolve the `lunID` from the exact `trident-pvc-<uuid>` name
  right before each call (QNAP reuses indexes), and confirm it is unmapped. Remove it with
  `qcli_iscsi -r lunID=<n>` (in a `qcli -l … saveauthsid=yes` session). Then diff the full LUN and
  target lists against a backup taken before the run: only that entry may be gone, and its zvol and
  SCST device with it. Four testpool LUNs (55 → 51) went this way with no side effects; healthy LUNs
  (pool 1, a real zvol) remove cleanly, unlike the 09-27 dangling LUN 9.
- **Then the PV objects.** With `Retain`, `kubectl delete pv` makes no CSI call. A leftover
  `external-attacher/csi-trident-qnap-io` finalizer is dropped by the attacher itself when no
  VolumeAttachment names the PV ("no VA found, removing finalizer"). Delete one and watch
  `csi-attacher`, `trident-main` and `storage-api-server` before doing the rest.
- **Trident's own records stay** (TridentVolumes/TridentSnapshot listed in ADR 0037). Deleting them
  through Trident re-enters the not-found loop.
- **Health signal = a provisioning probe, not the LUN-list CGI.**
  `iscsi_lun_setting.cgi?func=extra_get&lunList=1` returned `result -1` / `errorcode -22` on
  2026-10-10 while provisioning was healthy, so it is not the 09-27 symptom by itself. Prove the
  NAS with a 1 Gi `qnap-iscsi` PVC + pod, and patch its PV to `Delete` before deleting the PVC
  (`qnap-iscsi` is `Retain`, so a plain delete leaks a LUN).
- **QuTS refuses `zfs destroy` of snapshots from the shell** ("permission denied", even as root, no
  holds). `zpool1/orphan_placeholder_from_lun9_20260927` (84.8K, no LUN, no SCST device, from the
  09-27 repair) is left for that reason. It is harmless; remove it from the QuTS UI if it ever
  matters.

**Recycling airlock sandboxes** (so a new pod picks up new resource defaults): never delete the
pod; `scripts/airlock-recycle-sandbox.sh` runs airlock's own teardown → deploy with a tenant
member's session and verifies the new pod.

## 10. Thunderbolt TSO/GSO must stay OFF on the NAS (2026-09-29)

**Symptom it prevents:** iSCSI from the Thunderbolt-tier CPs (cp1/cp2) at 150-420 ms and ~6 MB/s while the
same LUN from cp3 (ethernet) answers in single-digit ms. Host-to-NAS ping is 0.2 ms and host-local transfers
are fast, so it looks like "the NAS" or "the LUN" — it is neither.

**Mechanism:** `tbtbr0` (members `tbtnet0p0`/`tbtnet1p0`) runs MTU 65522 with TSO/GSO on, so the NAS sends
up-to-64 KB frames over Thunderbolt. ai-node1/2 receive each as one oversized packet (`dmesg`: "thunderbolt0:
Driver has suspect GRO implementation"). Fine for the host itself, but the hosts **route** the CP VMs' iSCSI
(ADR 0011, VM MTU 1500): a DF packet bigger than the VM bridge MTU is dropped + ICMP frag-needed →
`nstat IpFragFails` climbs (60.6M on node1) → TCP retransmits. Disabling GRO on the host side does nothing:
the frames are built at the NAS.

**Fix (as code):** `scripts/qnap-tbnet-offload.sh`, installed by `bash scripts/qnap-tbnet-offload-install.sh`
into `/share/ZFS2_DATA/.tbnet-offload/` with one root cron line (every minute — a link flap/re-plug re-creates
`tbtnetNpM` with offloads on). Measured after: 700 KB GET from a cp1 pod 0.495 s → 0.009 s, IpFragFails +0,
iSCSI 2-4 ms on all three CPs.

```bash
# verify (NAS side): every Thunderbolt port must say off (ports discovered, not hard-coded)
python scripts/qnap-ssh.py --sudo 'for i in tbtbr0 $(ls /sys/class/net | grep -E "^tbtnet[0-9]+p[0-9]+$"); do echo -n "$i "; ethtool -k $i | grep -E "^(tcp-seg|generic-seg)" | tr "\n" " "; echo; done'
# the enforcer logs at ERROR every minute if it cannot disable them:
python scripts/qnap-ssh.py --sudo 'grep tbnet-offload /var/log/messages | tail -5'
# verify (host side): must NOT grow during iSCSI load
python scripts/node-ssh.py 192.168.0.2 "nstat -az IpFragFails"
```

## 11. The NAS holds the Talos control-plane disks (2026-11-20, ADR 0043)

Since 2026-11-20 the three Talos control-plane disks are raw files in `/pve-nfs/images/400N/` (the `qnap-nfs`
storage). So a NAS reboot (a firmware update included), pool work that takes the pool or the export offline, or
work on its Thunderbolt or network stalls every etcd member at once: **plan it as control-plane maintenance**. The
monthly scrub (§4) is not on that list: it is a latency event to watch, not an outage (ADR 0043 risk 5). The
checklist is in `docs/runbooks/node-maintenance.md`, "QNAP maintenance is control-plane maintenance". Never move,
rename or snapshot-roll-back `images/` by hand.

## 12. After a cold boot, iSCSI targets can be bound to a vanished address (2026-10-30, 2026-11-24, 2026-11-27)

**Symptom:** after a site power cut every node is `Ready`, but every `qnap-iscsi` volume fails
`MountDevice … failed to stage volume: iSCSI login failed` (Trident logs `iscsiadm` exit 19, a non-retryable
login rejection; Talos `ext-iscsid` logs `target not found (02/03)`). infra-pg, gitea, openbao, prometheus,
the strive/trueswarm/relay databases stay `Unknown`. authelia, keycloak and grafana crashloop on the missing
databases, oauth2-proxy fails OIDC discovery, and the edge 502s. The Flux gitea sources report `no such host`
(the headless service has no endpoints), so `infrastructure` and everything after it stalls. On the NAS
everything looks fine: the zpool is ONLINE, `iscsi-scstd` listens on 3260, and `iscsiadmin get_target` lists
all targets `enable`. Yet SendTargets discovery answers "No portals found" from every initiator.

**Mechanism:** the targets are bound to interfaces (`tbtbr0,lo`), and `scst_util --load` (`S46iSCSItrgt`, uptime
~116-191 s) resolves each one to an IPv4 **once**, and nothing re-resolves them later. Whatever `tbtbr0` holds at
that moment is what the targets allow:
- 2026-10-30 and 2026-11-24: the bridge was DHCP in QNAP's config, so it held only a link-local `169.254.6.247`;
  `10.55.0.254` came later from the cron reconciler (§2; crond is `S70`).
- 2026-11-27: the bridge was not created at all (§2, the DNS type), so every target allowed `127.0.0.1` only.

**Root-cause fix:** §2's static config, which puts `10.55.0.254` on the bridge at `S45network` (~86 s), before `S46`.
Check it with §2's read-only check. Check the binding directly:

```bash
python scripts/qnap-ssh.py --sudo 'iscsiadmin get_allow_portal "$(iscsiadmin get_target | sed -n "1s/^target = \([^,]*\),.*/\1/p")"'
# healthy: "Allow portal = 10.55.0.254" plus 127.0.0.1
# broken:  "Allow portal = 169.254.6.247" plus 127.0.0.1, or 127.0.0.1 alone
```

**Fix (as code):** `scripts/qnap-iscsi-portal-watchdog.sh`, installed by
`bash scripts/qnap-iscsi-portal-watchdog-install.sh` (`DRY_RUN=1` first) into
`/share/ZFS2_DATA/.iscsi-portal-watchdog/` with one root cron line (every minute). It restarts the target
service (`/etc/init.d/iscsitrgt.sh restart`, ~80 s), which re-resolves the interfaces, when ALL of these hold:
- some target's allowed portal is an IPv4 that no local interface holds, or its only portals are loopback
  (`127.0.0.1`, `::1`; `0.0.0.0` and other IPv6 count as reachable);
- the NAS holds `10.55.0.254` now (`EXPECT_PORTAL`; empty disables the condition): without it, a restart binds the
  targets to loopback again, so it logs once, raises a QuLog event, and waits;
- every target's portal query succeeded and listed a portal (a failed query is "cannot judge", never
  "healthy");
- the same picture showed on two consecutive runs (a bridge mid-rebuild moves the addresses); a run that
  cannot judge (service loading, no addresses, no targets, a failed query) breaks the sequence;
- **no iSCSI session is logged in** (a restart drops every session), read again right before the restart, and an
  unparseable count counts as "some". If one is, it logs an error and a QuLog event and leaves the decision to
  a person;
- the boot's budget (3 restarts, 10 min apart) is not spent.

It writes actions and refusals to syslog (tag `iscsi-portal-watchdog`), a QuLog event, and
`/share/ZFS2_DATA/.iscsi-portal-watchdog/watchdog.log` (on the pool, so it survives the reboot it is for).
`sh …/watchdog.sh --check` is the read-only verdict (exit 0 ok, 1 stale, 2 cannot judge).

**Manual fallback** (what fixed all three incidents, if the watchdog is absent or refuses). `10.55.0.254` must be
on `tbtbr0` first (§2). Adding the portal per target with `iscsiadmin add_allow_portal` is not a fix: tested
2026-11-27, the target listed the new portal but SendTargets still answered "No portals found".
1. Back up `/etc/config/hero_iscsi_scst.json`, `hero_iscsi_scst_init_lun_acl.json` and `hero_zfs_lun.json`
   to `kubernetes/infra/_out/qnap-*.<date>-before-iscsi-restart`.
2. Confirm nothing is logged in **NAS-wide**: the restart drops every initiator's sessions, not just one node's.
   Count on the NAS, from every target:

   ```bash
   python scripts/qnap-ssh.py --sudo <<'EOF'
   iscsiadmin get_target | awk '/^target = / { n++; if (match($0, /sess_cnt = [0-9]+/)) { s += substr($0, RSTART + 11, RLENGTH - 11); k++ } }
     END { print n + 0 " targets, " k + 0 " parsed counts, sessions=" s + 0 }'
   EOF
   ```

   Restart only if the targets are non-zero, the parsed counts equal the targets, and `sessions=0`. Anything
   else (a failed query, an unparseable line, a live session) means **do not restart**. With the watchdog
   installed, `sh /share/ZFS2_DATA/.iscsi-portal-watchdog/watchdog.sh --check` reports the same NAS-wide
   `sessions=` (`unknown` when unparseable). A per-node look is supplementary only:
   `iscsiadm -m session -P 1 | grep -c LOGGED_IN` in a trident node container (`IN LOGIN` / `FREE` is an
   attempt, not a session).
3. On the NAS (its busybox has no `nohup`):
   `python scripts/qnap-ssh.py --sudo "( trap '' HUP; exec /etc/init.d/iscsitrgt.sh restart ) > /tmp/iscsi-restart.log 2>&1 < /dev/null &"`
4. Wait for `scst_util` to leave `ps`. Re-check the allowed portal, then SendTargets from a host:
   `iscsiadm -m discovery -t st -p 10.55.0.254 -o nonpersistent`. Kubelet's mount retries (backoff ≤ 2 min)
   do the rest; dependants recover as their crashloop backoff (≤ 5 min) expires.

**After it is fixed,** compare each re-staged volume's ext4 `s_mkfs_time` with its PV creation time. The CSI
driver once ran mkfs over an in-use volume on re-stage (relay-data, 2026-10-09), and that loss is silent.
Neither incident reformatted a volume, but the check is cheap. Per trident node pod (`trident-main` has no
`sh`, only `busybox`):

```bash
MSYS_NO_PATHCONV=1 kubectl --context admin@ai -n trident exec <trident-node-linux-pod> -c trident-main -- busybox sh -c \
  'busybox awk '"'"'$2 ~ /kubernetes.io~csi\/pvc-/ {print $1, $2}'"'"' /proc/mounts | while read dev mp; do
     echo "$mp" | busybox sed -n "s#.*kubernetes.io~csi/\(pvc-[^/]*\)/mount.*#\1#p" | busybox tr "\n" " "
     busybox dd if=$dev bs=1 skip=1288 count=4 2>/dev/null | busybox od -An -tu4; done | busybox sort -u'
# prints "<pv> <mkfs epoch>"; an mkfs time after the boot, or long after the PV's creationTimestamp, is a reformat
```

Then force-sync any ExternalSecret whose hourly refresh hit the OpenBao outage
(`kubectl annotate externalsecret <name> force-sync=$(date +%s) --overwrite`).

## 13. Thunderbolt TX wedge (2026-12-12, ailab#2308)

**Symptom:** a Talos VM on ai-node1 or ai-node2 goes NotReady ("Kubelet stopped posting node status"), and the host
logs `nfs: server 10.55.0.254 not responding`. etcd keeps quorum (2/3): only that host's member stalls (ADR 0043
risk 2). On 2026-12-12 (~09:05-09:16Z) it was ai-node2: talos-cp2 was NotReady ~11 min, and iSCSI volumes of the
host's Talos VMs remounted read-only.

**Signature.** Both ends say the link is up with carrier, and neither kernel logs anything. The host has stopped
**transmitting** on `thunderbolt0`:
- host: a ping to `10.55.0.254` through `thunderbolt0` loses everything; `ip neigh` for `10.55.0.254` stays in
  `PROBE`; across the ping `statistics/tx_packets` does not move while `statistics/rx_packets` grows;
- NAS (`python scripts/qnap-ssh.py --sudo ...`): the host's port (`tbtnet0p0` for ai-node2 on 12-12) has rx frozen and
  tx growing; the host's MAC has aged out of `brctl showmacs tbtbr0`; `ip neigh` for the host's `10.55.0.x` is
  `INCOMPLETE`.

ai-node3 cannot have it: its storage link is the PCIe-tunnelled 10GbE NIC `enp99s0`, not Thunderbolt networking.

**Detection (alert only).** `pve-storage-link-watch` (role `pve_base`, tag `storage_link_watch`; on the inventory's
`storage_role: tb` hosts, ai-node1/2) runs every 30 s. Each run pings the NAS once through the interface, then
compares `tx_packets`/`rx_packets` with the previous run. A healthy run always moves tx, because the ping goes out
before the counters are read. Three runs in a row (~60-90 s) with the link up, the ping sent but unanswered (exit 1),
tx flat and rx moving set `pve_storage_link_wedged`. A ping that could not send at all (exit 2: no address or route
on the interface) never counts, and is said once in the journal. The alerts are in `kubernetes/apps/infrastructure/monitoring/pve-storage-link-rules.yaml`:
- `ProxmoxStorageLinkTxWedged` (critical) pages 1 min after that, while the detector's file is fresh (3 min);
- `ProxmoxStorageLinkWatchStale`, `ProxmoxStorageLinkWatchMissing` and `ProxmoxStorageLinkWatchUnhealthy` (warning)
  say the detector itself is broken: its file is old, gone, or fresh but written by runs that could not read the
  interface, save their counters or run their ping (`pve_storage_link_read_errors`,
  `pve_storage_link_state_write_ok`, `pve_storage_link_probe_ok`: a ping that hung past its timeout or is
  missing; ping's own "could not send", exit 2, is a verdict, not a fault);
- `ProxmoxStorageLinkTxStalledNetdev` (critical) is the fallback from node_exporter's own counters while the
  detector has no usable verdict (stale, missing or unhealthy).

Every change is also in the host's journal, which does not depend on the cluster:
`journalctl -u pve-storage-link-watch` (the wedge is logged at priority err, so `journalctl -p err` shows it).
Prometheus can be blind during this failure. On 12-12 the hosts' netdev series went absent from ~09:07Z, and nothing
was stored for any host from 09:10 to 09:18Z. Its volume is on `qnap-iscsi` too.

**Nothing bounces the link by itself.** That is the owner's decision: a bounce leaves read-only iSCSI remounts
behind, and those need the manual sweep below. The detector never changes the link. `tb-link.timer` (role
`thunderbolt_net`, every 30 s) only runs `ip link set up` and `ifup`, which do nothing to a link that is already up,
so it does not clear the wedge either.

**Confirm (read-only), on the host the alert names** (ai-node1 `192.168.0.2`, ai-node2 `192.168.0.3`):

```bash
python scripts/node-ssh.py 192.168.0.3 'grep -v "^#" /var/lib/prometheus/node-exporter/pve_storage_link.prom; journalctl -u pve-storage-link-watch -n 20 --no-pager'
python scripts/node-ssh.py 192.168.0.3 'ip -br link show thunderbolt0; ip -br addr show thunderbolt0; ip neigh show 10.55.0.254; s=/sys/class/net/thunderbolt0/statistics; a=$(cat $s/tx_packets); b=$(cat $s/rx_packets); ping -c 3 -W 1 -I thunderbolt0 10.55.0.254; echo "tx +$(( $(cat $s/tx_packets) - a )) rx +$(( $(cat $s/rx_packets) - b ))"'
```

It is the wedge when the link is `UP` with its `10.55.0.x/24` address, the ping loses all 3, and the last line says
`tx +0` with `rx` above 0. If tx moves but the ping fails, the host is transmitting: this is not the wedge, so look at
the NAS (§2, §12). If the address is missing, `tb-link.timer` runs `ifup` every 30 s; check
`systemctl status tb-link.timer`.

**Fix (manual, ~5 s), on that host only.** Detach it, so that the `up` runs even if the SSH session drops:

```bash
python scripts/node-ssh.py 192.168.0.3 'nohup sh -c "ip link set thunderbolt0 down; sleep 3; ip link set thunderbolt0 up" > /root/tb-bounce.log 2>&1 &'
```

The interface's config (`/etc/network/interfaces.d/thunderbolt0.cfg`, role `storage_net`) is one static address, and it
survives the bounce. On 12-12 NFS said `OK` in ~20 s, cp2 was Ready in ~45 s, and etcd was 3/3 after that. Verify:
the confirm commands above (`tx` moves, the ping answers), the Talos node `Ready`, `talosctl ... etcd status` 3/3
in sync, and the detector's journal line "TX wedge ... is over". If tx is still flat after the bounce, do not reboot
the host on a hunch: its guests are processing data. Escalate to the owner.

**After every bounce: sweep that host's Talos VMs for read-only iSCSI remounts.** Every Talos VM on the host sends
its iSCSI over this link: talos-cp1 (`.41`) and agent-node-1 (`.47`) on ai-node1, talos-cp2 (`.42`) and agent-node-2
(`.48`) on ai-node2 (`qm list` on the host is the truth). An ext4 that hit I/O errors during the wedge has remounted
read-only, and it stays so after the link recovers. **The node's `/proc/mounts` may still say `rw`** (it did on 12-12),
so do not judge by mount flags:
1. The Talos kernel log, per VM, names the devices that went read-only:

   ```bash
   kubernetes/infra/_out/talosctl-1142.exe -n 192.168.0.42 dmesg | grep -iE 'remounting filesystem read-only|EXT4-fs error|I/O error'
   ```
2. **Every** pod with a PVC on those nodes, whatever its start time. A pod that started after the recovery is not
   proof. If the volume stayed mounted on the node while it started, because another pod or the node's own staging
   mount still held it, the pod has the same errored, read-only filesystem. Start time only says which to check
   first: a pod that started before the bounce carried its volume through the wedge. Node names:
   `kubectl --context admin@ai get nodes -o wide`.

   ```bash
   kubectl --context admin@ai get pods -A --field-selector spec.nodeName=<node> \
     -o custom-columns='NS:.metadata.namespace,POD:.metadata.name,STARTED:.status.startTime,PVC:.spec.volumes[*].persistentVolumeClaim.claimName' \
     | grep -v '<none>$'
   ```

   For each one, check that the volume is writable and that the application is healthy:
   - with a shell in the container, write and remove a file on the volume (the mount path is under `volumeMounts` in
     `kubectl --context admin@ai -n <ns> get pod <pod> -o yaml`):
     `kubectl --context admin@ai -n <ns> exec <pod> -c <container> -- sh -c 'f=<mountPath>/.rw-check; touch "$f" && rm "$f" && echo writable'`;
   - without a shell (distroless images, Prometheus among them), use the application's own health and errors: its
     logs (`Read-only file system`, `I/O error`, `Input/output error`), its restarts and readiness, and for Prometheus
     the head's `maxTime` in `/api/v1/status/tsdb` against the current time.

   Write access only comes back when the filesystem is mounted again on the node. `kubectl --context admin@ai delete pod` does that
   only when nothing else on the node holds the volume. So after a delete, check the new pod the same way, and look
   in the node's kernel log (step 1) for a new `EXT4-fs (sdX): mounted filesystem` line after the bounce. If the
   volume is still read-only, scale the workload to 0, so that kubelet unmounts it from the node. Confirm that no pod
   on that node uses the PVC any more, scale back, and check again. If it is still read-only, escalate to the owner.
   Do one database at a time. On 12-12 cp2's pods had been evicted and re-staged. `relay-budget-postgres-0` on
   agent-node-2, a pod from 11-27, crash-looped on "Read-only file system". Deleting it gave it a writable volume,
   and its WAL recovery was clean.
3. Prometheus: if its pod is on one of these nodes, check that it ingests again. Its TSDB is on `qnap-iscsi`, and a
   read-only remount there stores nothing while every target still looks up.
4. Flux: controllers evicted off the CP can leave Kustomizations `Progressing`
   (`kubectl --context admin@ai get ks -A`). Nudge them with
   `kubectl --context admin@ai annotate ks <name> -n <namespace> reconcile.fluxcd.io/requestedAt="$(date +%s)" --overwrite`.

**Rollout of the detector:** one host at a time, check mode first: `just storage-link-watch --limit ai-node1 --check
--diff`, then without `--check`. Then on the host, `systemctl list-timers pve-storage-link-watch.timer` and
`grep -v '^#' /var/lib/prometheus/node-exporter/pve_storage_link.prom`, which should show `up 1`, `ping_ok 1`,
`wedged 0` and a tx delta in the thousands. ai-node3 gets the "off" branch (nothing installed). The alert rules ship
with Flux (monitoring kustomization). Tests: `scripts/tests/test_pve_storage_link_watch.py` (script-tests), the
fixtures `kubernetes/apps/infrastructure/monitoring/pve-storage-link-rules.test.yaml` (rules-lint), and by hand
`bash ansible/roles/pve_base/tests/test-storage-link-watch-converge-docker.sh`, which reproduces the signature on a
veth pair with `tc netem`.

## 14. Archive share `ailab-archive` (2026-12-20)

The owner approved a dedicated NAS share for evidence archives and other write-once copies on 2026-12-20. Evidence
does not go on `pve-nfs`, which holds the control-plane disks (§11).

```bash
bash scripts/qnap-archive-share.sh   # idempotent; SHARE (ailab-* only), SIZE, SETTLE, WAIT override; the pool is fixed
```

- **What it creates.** A thin shared folder `ailab-archive` on `zpool1` (pool 1), with a 500 GiB quota, compression on
  and dedup off. Guest access is denied. The pool is not an override: the checks below expect a `zpool1` dataset, and
  how QNAP names the datasets of another pool has not been checked on this NAS.
- **What it doesn't change.** No NFS export, no global SMB or network setting, and no existing share. Nothing mounts
  the share. Creating a shared folder does publish it over SMB: QNAP does that by itself (see **Exposure**).
- **How copies arrive.** Over SSH as the ordinary `QNAP_SSH_USER`, which belongs to `administrators`, so the share's
  default `0777` root is writable.
- **How copies are verified.** On the NAS itself: `cd /share/ailab-archive/<dir> && sha256sum -c SHA256SUMS`. A
  workstation-side check would read the copy through the workstation's own RAM.
- **The restart guard.** The script requires a non-empty baseline of `[nfsd]` kernel threads, and refuses to do
  anything without one. Once it has attempted the creation, it compares twice: right after `qcli_sharedfolder`
  returns, and at exit after a settling interval (`SETTLE`, 30 s). The settled comparison runs on every exit path,
  failed ones included, and exit 3 wins over any other code when either comparison saw a change. An NFS server
  restart stalls all three etcd members at once (§11). On exit 3, check etcd straight away with
  `kubernetes/infra/_out/talosctl-1142.exe … etcd status`. The guard is evidence after the fact, not prevention.
- **Verification (after creating, and on every rerun).** A rerun creates nothing: any `/share/<name>` entry, a dangling
  symlink included, sends the script to verification, never to `qcli_sharedfolder`. Both paths check the same things:
  - `/share/<name>` is the QNAP share symlink, it resolves, and it points into a `zpool1/zfs*` dataset;
  - `zfs get -p` reads back `refquota`, `quota`, `compression` and `dedup`. One of the two quotas must equal `SIZE`,
    and the other must be unlimited (`0`, `none` or `-`) or no smaller. Compression must not be `off`, and dedup
    must be `off`;
  - the share's `[<name>]` section in `/etc/config/smb.conf` must exist and refuse guests. The check reads the
    effective value of each setting: the share's own, or the `[global]` one it inherits when it sets neither the key
    nor its synonym. Either `invalid users` lists `guest` as a whole entry, or neither `guest ok`/`public` nor
    `guest only`/`only guest` is true (`yes`, `true`, `on` or `1`);
  - a `mktemp` write probe succeeds.

  A property that differs or can't be read exits 9. Creation must exit 0, print `ok`, and print no `not ok`, `fail`
  or `error`, and the share must appear within `WAIT` (60 s). Otherwise the script exits 7. The other codes are listed
  in the script's header, and `qnap-ssh.py` returns them unchanged. `scripts/tests/test_qnap_archive_share.py` runs the
  script through the real `qnap-ssh.py` against a fake NAS, case by case. The property and guest checks were written
  after the 09:23Z run and haven't run on the NAS yet, so the first rerun is their first live test. Record the share's
  `[ailab-archive]` section from `smb.conf` here then, so the guest rule is checked against what QNAP really writes.
  The script accepts only `ailab-*` names, so it can never touch `pve-nfs` or another share.
- **Exposure.** QNAP publishes the folder as an SMB share by itself. `guest=deny` blocks guests only; members of
  `administrators` can still reach it. The `0777` root is writable by them, so the share is not write-once by
  itself. An evidence set's `SHA256SUMS` shows that its files still match that manifest. It does not show that the
  manifest itself is unchanged, because the manifest sits on the same writable share. Record each manifest's own
  SHA-256 somewhere the share's writers cannot reach, such as the PR, handoff or report that names the set.
- **Layout.** `/share/ailab-archive/evidence/<name>-<yyyymmdd>/`, one directory per evidence set, each with its own
  `SHA256SUMS`.

## 15. Alarm buzzer and the infra-pg-6 LUN threshold warning (2026-12-28)

The owner asked for silent warnings and audible errors after several beeps a night. On those nights the NAS event log
holds one warning, repeated: infra-pg-6's LUN has reached its 90% allocation threshold. That warning's handler sounds
the buzzer (below). No beep has been matched to a timestamp, and a UPS and the workstation were not checked: see
"Evidence" below.

**What drives the buzzer.** `hal_daemon` handles the kernel event `HIT_iSCSI_LUN_THRESHOLD`. It writes the warning
`[LUN <name>] LUN has reached the threshold (90%)`, calls `SE_Set_Sound_Alert(0, 0x14)` and sets the status LED. This
is from the disassembly of `/sbin/hal_daemon` (QuTS hero 5.2.9, build 20260514). `SE_Set_Sound_Alert` ends in
`SE_Set_Buzzer` in `/lib/libuLinux_hal.so`, which gets no severity. It reads `/etc/config/uLinux.conf` `[Misc]`:

| Buzzer mode | Gated by | UI checkbox (Control Panel, Hardware, General, Alarm buzzer) |
|---|---|---|
| 100, 101 (startup, shutdown, firmware) | `Buzzer Quiet Enable` (`TRUE` = silent) | System operations |
| every other mode: warnings and errors alike | `Buzzer Warning Enable` (`FALSE` = silent) | System events (errors and warnings) |

So there is no errors-only setting. Unticking "System events" would also silence a failed disk, a fan, an overheat
or a degraded pool. Both keys are left as they are. Read them back with:

```bash
python scripts/qnap-ssh.py --sudo 'for k in "Buzzer Warning Enable" "Buzzer Quiet Enable"; do echo "$k=$(getcfg Misc "$k" -f /etc/config/uLinux.conf -d UNSET)"; done'
# 2026-12-28: Buzzer Warning Enable=TRUE, Buzzer Quiet Enable=FALSE (no voice-alert setting on this model)
```

`-d UNSET` tells an absent key from an empty one. The firmware's value for an absent key was not checked;
`scripts/qnap-lun-thresholds.sh` reports an absent key as drift.

**Which LUN.** `trident-pvc-ac7d1aba-2345-44e4-83a2-cf9646bf5b7b` is `databases/infra-pg-6`, zvol `zpool1/zfs293`,
with `threshold = 90` in its `/etc/config/qzfs.conf` section. 54.0 G of its 60 G are allocated, while its ext4 holds
10.9 GiB. Those are the stale blocks of §6: the LUN is not filling up. Every write burst past the threshold raises the
event again; the shortest gap between two events in the log is 4 s.

**Evidence, and what it covers.**

- **NAS event log** (UTC; the NAS keeps EET, UTC+2). From 2026-12-26 20:00Z to 2026-12-28 07:00Z there were 33
  warnings, all for this LUN, and no error. 10 came on the night of 12-26 (21:14Z to 02:43Z), 5 in the day of 12-27,
  and 18 on the night of 12-27 (20:56Z to 01:31Z). Since the night of 12-23 it has fired 10 to 18 times a night
  (18:00Z to 07:00Z), and 1 to 6 times in the day. On 12-28 it fired 10 times between 00:00:27Z and 00:01:44Z
  (02:00 EET).
- **`nc.log`.** It shows every message of the window, these included, as `not match any policy`: Notification Center
  sent nothing on.
- **What that shows.** On those nights the NAS logged this warning and no other, and the code path below sounds the
  buzzer for it. Nobody has yet matched a beep heard at night to a timestamp.
- **Phone.** ntfy received `NtfyUpstreamBudgetHigh` (firing and flapping 12-26 21:23Z to 05:29Z, and again on 12-27
  and 12-28) and `GatusEndpointDown` (12-28 05:25Z). The phone had no working push until 2026-12-28 15:32Z, when the
  ntfy app's registration was fixed. So those messages made no phone sound on those nights; from now on they can (open
  items).
- **Hosts.** On 12-28, ai-node1/2/3 and cloud1/2/3 had no beep tool, BMC or UPS daemon.
- **Not checked.** A UPS's own beeper (open items), and the workstation.

**The fix: the LUN's threshold goes to 0 (owner, 2026-12-28).** The buzzer switch stays on, so errors keep sounding.
The other options were an `fstrim` of the filesystem (§6), which frees about 43 GB only until the allocation climbs
back, and unticking "System events", which silences errors too. A thin zvol that nothing trims ratchets towards 100%,
so any threshold under 100 fires again. 0 means no threshold.

QNAP accepts 0 per LUN, but the evidence for 0 on an iSCSI LUN is one zvol. Of the 63 zvols, only the Trident zvol
`zpool1/zfs289` is at 0; the other 62 are at 90. Of the 68 filesystems, 63 are at 0: the pool root, shared folders and
their `RecentlySnapshot` children. 4 are at 80 and 1 at 50. These counts are from `zfs list -t volume|filesystem -o
qthresh`, 2026-12-28.

Fullness stays covered by `CNPGVolumeNearlyFull` (over 85% used, critical, `cnpg-replication-rules.yaml`), by the
chart's `KubePersistentVolumeFillingUp`, and by the pool's own threshold (`[POOL_1] threshold = 80` in
`qzpool.conf`), which nothing here changes.

**`scripts/qnap-lun-thresholds.sh`** holds the list. It is keyed to claims, not to LUN names: the committed entry is
the selector `cnpg.io/cluster=infra-pg` in namespace `databases`.

- **Resolution.** At run time, read-only, the script follows each claim to its current PV (`kubectl --context
  admin@ai`), and from the PV's Trident `internalName` to the zvol.
- **What it covers.** The selector covers both instances: infra-pg-5's LUN (63.7% allocated) goes to 0 too, being the
  same kind of LUN. It also covers the PVC that CNPG creates when it re-clones an instance under a new serial, and a
  claim that is bound to a new PV.
- **Failures.** An entry that resolves to no LUN is named, the others are still handled, and the run exits 4. A
  `kubectl` failure exits 7 before the NAS is contacted.
- **Dry run (no flag).** It checks the two buzzer keys (report only) and lists every zvol at or within 10 points of
  its threshold. For each resolved LUN, it prints the current `qthresh` and `qzfs.conf` threshold against the desired
  value.
- **`--apply`.** It writes only the LUNs that differ. It runs in two SSH sessions; the first only reads.

Run it with the control plane watched: the CP disks are on this NAS.

**How `--apply` writes, and how to recover.**

1. Before any write, it writes each LUN's old `qthresh` and old `qzfs.conf` threshold to a record file on the machine
   it runs on, and prints the path. That file is `RECORD_FILE`, by default `qnap-lun-thresholds-<UTC>.record` in the
   directory you run it from. It is never written on the NAS and never overwritten.
2. Right before the writes, it resolves the claims again and reads every zvol, its section and both values again. If
   anything changed since the read, it writes nothing and exits 8.
3. For each LUN it decides by reading both stores back, never by a command's exit code. Unless both hold the desired
   value, it restores both to the old values and reads them back again. Then it stops with `rolled back` or
   `INCONSISTENT` (exit 9).
4. A LUN that already reads back as desired is left as it is, so a failure on the second LUN leaves the first one
   applied. Both are consistent.
5. If the run is killed between two writes, nothing restores. To go forward, rerun the dry run and then `--apply`,
   which writes only the store that differs. To go back, the record file holds each LUN's old values and the two
   commands that put them back.

```bash
bash scripts/qnap-lun-thresholds.sh            # dry run
bash scripts/qnap-lun-thresholds.sh --apply    # operator, with etcd watched
```

**Why the write is safe for iSCSI (read from the NAS's own binaries, 2026-12-28).**

- The live threshold is the zvol's ZFS property `qthresh`. QNAP's kernel module checks it (`qnap/zfs_qthresh.c` in
  `zfs.ko`). On a crossing it sends `hal_daemon` the netlink event `HIT_iSCSI_LUN_THRESHOLD`; that handler logs the
  warning and calls `SE_Set_Buzzer`. It also informs the target through the in-kernel call
  `zvol_scst_set_qthreshold_or_not`.
- QNAP's own setter, `Zfs_Set_Threshold` in `libuLinux_Storage.so`, makes two writes: `/sbin/zfs set 'qthresh=N'`,
  and the `threshold` field of `[ZFS_<id>]` in `qzfs.conf`, under the ini write lock. It calls nothing in the iSCSI
  stack.
- The script makes the same two writes: `zfs set` (a property sync task) and `setcfg`, which takes the same lock. It
  never calls `scst_util`, `iscsitrgt.sh` or `qcli`. As evidence after the fact, it records the PIDs of
  `iscsi-scstd` and of the `[scst*]`/`[iscsi*]` kernel threads. It exits 3 if they change.

**Caveat.** QNAP's setter, like the script, leaves two older copies at 90: the creation-time user property
`qnap:zfs_threshold`, and `threshold` in `/etc/config/hero_zfs_lun.json` (the iSCSI service's config). Whether a NAS
boot re-applies `qthresh` from them is unknown. A LUN that Trident creates for a new claim starts at 90 whatever the
list says, because nothing runs the script on its own. Run the dry run after every NAS boot and after every CNPG
re-clone. It shows `DIFFERS` when a LUN needs `--apply`.

**Other LUNs near their threshold (dry run, 2026-12-28).** `monitoring/prometheus-…-prometheus-0` is at 99.0% and
`databases/postgres-dumps` at 94.8%. Both sit over 90 (`overqthresh=yes`), and only a crossing raises the event, so
neither beeped in the window. A dip and a re-cross would sound once each. `llm-router/llm-router-data` is at 87.9%
(near). Adding a claim to the list is the owner's call.

**The phone paths, for the record.** Notification Center holds nine default email rules (every level, for firmware,
App Center, QuLog and the like) and `NTFY SMS Rule`. That rule sends Warning and Error from Storage & Snapshots and
Hardware to the `ntfy-qnap-alerts` SMSC of §7a, whose URL fixes `priority=high`. A storage or hardware warning would
therefore sound on the phone like an error. Yet the rule matched none of the 64 messages of the window, the LUN
warnings included (`nc.log`: `not match any policy`). Whether its category covers this event was not checked (open
items). To keep only errors audible, untick Warning in that rule, or add a second SMSC whose URL says `priority=low`
(silent in ntfy) and send warnings there. Both are UI steps (§7). The iPhone paired under Push Service on 2026-10-30
is in no rule.

## Open items this audit did NOT close

| Gap | Why it is still open |
|---|---|
| **UPS (owner-reported 2026-11-20)** | The owner reports the NAS is on a UPS with a clean-shutdown path. **As of 2026-12-28 no clean-shutdown path is configured.** The NAS's UPS support is off (`[UPS] Enable = FALSE`, `UPS IP = 0.0.0.0`; QNAP's `upsutil` idles and no `upsd` or `upsmon` runs). No UPS is on its USB, and no ai or cloud host runs NUT. So a power cut that outlasts the battery is a hard power loss for the NAS, and therefore for the control-plane disks on it (ADR 0043: QNAP maintenance is control-plane maintenance). That fits all 5 SSDs reporting `unsafe_shutdowns: 2` on 2026-08-16 and **11 of 15 power cycles** on 2026-11-24, after a site power cut that rebooted the NAS together with the hosts (§12). Not checked: whether a UPS is physically there, how it is cabled, and whether it beeps. Until the owner confirms on site, it stays a candidate source of night sounds. The owner decides what to do. The pool's KC3000 drives have volatile write caches and no power-loss protection: the owner accepted that residual risk (#1753 comment 133410; ADR 0043). |
| **QNAP-native notification** | Cluster side is built and verified (§7). In Notification Center, `NTFY SMS Rule` exists (§15) but matched none of the 64 messages of 2026-12-26 to 12-28 (`nc.log`: `not match any policy`), the Storage LUN warnings included. Why is not known. Checking the rule is a UI step, because QuTS hero exposes no CLI and no usable API for it. |
| **`/mnt/ext` at 93%** | 29 MB free on the 417 MB QTS app partition (`/dev/md13`). All QNAP system files — nothing safe to prune by hand. Firmware updates and app installs write here, so it is a known wedge point. Not exposed over SNMP; check by hand. |
| **Thin-LUN reclaim** | See §6. Needs a privileged `fstrim` DaemonSet; deliberately not built without an operator decision on the PSA/hostPath trade-off. |
| **`scripts/qnap-ssh.py` trusts any host key** | It uses paramiko's `AutoAddPolicy`, so it does not pin the NAS's SSH host key. The admin password it sends for `--sudo` would go to whatever answers at the NAS's address. This is older than §15's script, which uses it. Not changed here. |
| **Night beeps (§15)** | The infra-pg-6 LUN's threshold warning is logged most nights, and its handler sounds the buzzer. The only buzzer switch covers errors and warnings together, so it stays on. The owner chose threshold 0 for that LUN (2026-12-28). The script holds it for the infra-pg cluster's claims, so infra-pg-5's LUN goes to 0 too. `bash scripts/qnap-lun-thresholds.sh --apply` makes the change; the operator runs it with the control plane watched. Until then, the dry run shows both LUNs as `DIFFERS`. Rerun the dry run after a NAS boot or a CNPG re-clone. |
| **Night phone alerts (from 2026-12-28 15:32Z)** | The phone's push works again since 15:32Z. The named warning `NtfyUpstreamBudgetHigh`, which fired and flapped on the nights of 12-26 and 12-27, can now sound at night. The options are `active_time_intervals: [daytime]` for it, or a templated `priority` for warnings. Monitoring is frozen until the owner's phone test. |
