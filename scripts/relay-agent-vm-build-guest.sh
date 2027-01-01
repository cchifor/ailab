#!/usr/bin/env bash
# The Relay agent VM image build, as it runs INSIDE the build VM (relay#1051; docs/runbooks/relay-agent-jobs.md,
# "What runs in the build VM"). Started once, as root, by the detached unit the build seed installs
# (ansible/roles/relay_agent_vm_build_seed). Nothing reaches this machine over SSH: the image role purges the
# SSH server and cloud-init, so a local connection is the only transport that survives to the checks.
#
# Order, and each step is named in result.json while it runs:
#   apt-snapshot   the state of Ubuntu's archives that this VM was given, or `none`; the archive answers for it
#   checkout       this repository at exactly RELAY_AGENT_BUILD_AILAB_COMMIT; the running script must be the
#                  file of that commit
#   inputs         the inputs file of that commit: a relay release is pinned by its digest
#   relay          the release's files from the disk they are on, refused unless they are the pinned bytes
#   cache-disk     the cache disk gets its labelled file system if one is attached and blank
#   role           ansible/relay-agent-vm-image.yml with a local connection
#   image-check    relay-agent-vm-image-check, then tools-parity --check as the relay user
#   manifest       the image manifest; its sha256 is the image digest
#   guest-agent    qemu-guest-agent is started: the Job reads the verdict and writes the ack through it
#   wait-ack       result.json says `done`; the image-build Job checks it and writes the ack file
#   seal           machine-id `uninitialized`, logs, apt lists, history, this build's own files
#   sealed-check   relay-agent-vm-image-check --sealed
#   sealed         result.json says `done` once more, for the image that is now whole and on its disk
#   power-off      after RELAY_AGENT_BUILD_LINGER_SECONDS: the Job reads `sealed` while the VM is up. A VM that is
#                  off and never said it was switched off by something else, and the Job makes no template of it
#
# A failure before the ack writes state `failed` and powers off WITHOUT sealing, after a short wait so that the
# Job can read the verdict. A failure after the seal writes `failed` and does NOT power off: the Job converts
# only a VM that powered off, so a VM that stays up never becomes a template.
#
# result.json holds this script's own words, exit codes, digests and the two summary lines, and of a failure the name of
# the role's task and the names of the failed checks; never a command's output. The output of the role and of the checks
# goes to the build log on the VM's disk, which the seal removes.
#
# Environment (the seed sets the first two; the rest have defaults):
#   RELAY_AGENT_BUILD_AILAB_URL      https URL of the public mirror of this repository
#   RELAY_AGENT_BUILD_AILAB_COMMIT   the commit of the signed release tag the host verified, 40 hex characters
#   RELAY_AGENT_BUILD_INPUTS         the inputs file in the checkout (ansible/relay-agent-vm-image-inputs.yml)
#   RELAY_AGENT_BUILD_RELEASE_DEVICE the disk with the relay release (the VM's scsi3)
#   RELAY_AGENT_BUILD_ACK_SECONDS    how long to wait for the ack (3600)
#   RELAY_AGENT_BUILD_LINGER_SECONDS how long the last verdict can be read before the VM powers off (180)
#   RELAY_AGENT_BUILD_APT_SECONDS    how long between two questions to Ubuntu's snapshot archive, of five (30)
#   RELAY_AGENT_BUILD_ROOT           a directory to treat as /, for the offline test only
#
# THE STATE OF UBUNTU'S ARCHIVES. `apt_snapshot` of the site names a UTC time, and every package that this build takes from Ubuntu is of
# the state that the archives had then (snapshot.ubuntu.com). The time is the serial of the disk with the relay release; the build seed
# has read it before cloud-init installed the first package, has made it a setting of apt and has left it in a file for this script. When
# that archive does not answer or does not know the time, the build ends here: with that setting apt takes nothing from the archives of
# today, also when their lists are on the disk. `none` is a build without: packages as they are in Ubuntu's image, and installs of the day.
#
# THE RELAY RELEASE. The inputs file pins one relay release by the digest of its guest artifact, and CI has written
# beside it (relay_agent_vm_relay_release) the digest and the size of the root filesystem in it, a tar. That tar is the
# content of a disk: the Proxmox host downloads it by its digest and attaches it as scsi3, as with the cloud image
# (kubernetes/infra/relay-agent-template), and it is taken away again before the VM becomes a template. No machine of
# this network reaches the registry. scripts/relay_agent_guest_units.py takes nothing but those bytes and unpacks them,
# and the role gets the one directory it makes.
set -euo pipefail
umask 022

R="${RELAY_AGENT_BUILD_ROOT:-}"
RUN="$R/run/relay-agent-vm-build"
WORK="$R/var/lib/relay-agent-vm-build"
LOG="$R/var/log/relay-agent-vm-build"
MANIFEST="$R/usr/local/share/relay-agent-vm-image/manifest.json"
UNIT=relay-agent-vm-build.service
RESULT="$RUN/result.json"
ACK="$RUN/ack"
INPUTS_PATH="${RELAY_AGENT_BUILD_INPUTS:-ansible/relay-agent-vm-image-inputs.yml}"
ACK_SECONDS="${RELAY_AGENT_BUILD_ACK_SECONDS:-3600}"
LINGER_SECONDS="${RELAY_AGENT_BUILD_LINGER_SECONDS:-180}"
APT_SECONDS="${RELAY_AGENT_BUILD_APT_SECONDS:-30}"
CACHE_DEVICE="${RELAY_AGENT_BUILD_CACHE_DEVICE:-$R/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi2}"
CACHE_LABEL=relay-cache # relay_agent_vm_cache_label of the image role
RELEASE_DEVICE="${RELAY_AGENT_BUILD_RELEASE_DEVICE:-$R/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi3}"
PINS="$WORK/ailab/scripts/relay_agent_guest_units.py"

STEP=start
STATE=running
APT_SNAPSHOT=""
SOURCE_COMMIT=""
RELAY_COMMIT=""
INPUTS_SHA256=""
MANIFEST_SHA256=""
ROLE_RC=-1
IMAGE_CHECK_RC=-1
TOOLS_PARITY_RC=-1
IMAGE_CHECK_SUMMARY=""
TOOLS_PARITY_SUMMARY=""
CACHE_DISK=unknown
FAILED_TASK=""   # as JSON: one string
FAILED_CHECKS="" # as JSON: the members of a list
SEALED=0
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
FINISHED_AT=""

# Every value below was checked against a pattern, or is a word of this script, before it gets here.
write_result() {
  mkdir -p "$RUN"
  {
    printf '{"version":1,"state":"%s","step":"%s"' "$STATE" "$STEP"
    printf ',"started_at":"%s"' "$STARTED_AT"
    [ -z "$FINISHED_AT" ] || printf ',"finished_at":"%s"' "$FINISHED_AT"
    [ -z "$APT_SNAPSHOT" ] || printf ',"apt_snapshot":"%s"' "$APT_SNAPSHOT"
    [ -z "$SOURCE_COMMIT" ] || printf ',"source_commit":"%s"' "$SOURCE_COMMIT"
    [ -z "$RELAY_COMMIT" ] || printf ',"relay_commit":"%s"' "$RELAY_COMMIT"
    [ -z "$INPUTS_SHA256" ] || printf ',"inputs_sha256":"%s"' "$INPUTS_SHA256"
    [ -z "$MANIFEST_SHA256" ] || printf ',"manifest_sha256":"%s"' "$MANIFEST_SHA256"
    printf ',"role_rc":%d,"image_check_rc":%d,"tools_parity_rc":%d' "$ROLE_RC" "$IMAGE_CHECK_RC" "$TOOLS_PARITY_RC"
    printf ',"image_check_summary":"%s","tools_parity_summary":"%s"' "$IMAGE_CHECK_SUMMARY" "$TOOLS_PARITY_SUMMARY"
    [ -z "$FAILED_TASK" ] || printf ',"failed_task":%s' "$FAILED_TASK"
    [ -z "$FAILED_CHECKS" ] || printf ',"failed_checks":[%s]' "$FAILED_CHECKS"
    printf ',"cache_disk":"%s"}\n' "$CACHE_DISK"
  } > "$RESULT.tmp"
  chmod 0644 "$RESULT.tmp"
  mv -f "$RESULT.tmp" "$RESULT"
}

step() {
  STEP=$1
  write_result
}

# The last line of a check's output, kept only when it is the plain summary line; anything else is dropped.
summary_of() {
  local line
  line="$(grep -v '^[[:space:]]*$' "$1" | tail -n 1 || true)"
  if [[ "$line" =~ ^[A-Za-z0-9\ .:,_\(\)/-]{1,200}$ ]]; then printf '%s' "$line"; fi
}

# ---- why a build failed: names, and nothing that a command said ----
# Lines on stdin as the members of a JSON list: eight of them, and how many more there are. Whatever is in none of our names becomes `_`.
names() {
  local LC_ALL=C name list="" count=0
  while IFS= read -r name; do
    count=$((count + 1))
    [ "$count" -le 8 ] || continue
    name="${name:0:120}"
    list+="${list:+,}\"${name//[^A-Za-z0-9 .:,_()\/-]/_}\""
  done
  [ "$count" -le 8 ] || list+=",\"and $((count - 8)) more\""
  printf '%s' "$list"
}

# The role ends at the first task that fails, so the last task in its log is that one. The log is a text with the output of commands in
# it: the name is taken only when it stands in the role's files, where a `{{ ... }}` may be any one word.
last_task() {
  python3 - "$LOG/role.log" "$WORK/ailab/ansible/roles/relay_agent_vm/tasks" << 'PY'
import pathlib
import re
import sys

log = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
last = (re.findall(r"(?m)^TASK \[relay_agent_vm : (.+)\] \*+$", log) or [""])[-1]
for path in sorted(pathlib.Path(sys.argv[2]).glob("*.yml")):
    for name in re.findall(r"(?m)^ *- name: +(.+?) *$", path.read_text(encoding="utf-8")):
        parts = re.split(r"\{\{.*?\}\}", name.strip("\"'"))
        if re.fullmatch("[A-Za-z0-9._-]{1,40}".join(map(re.escape, parts)), last):
            print(last)
            sys.exit()
PY
}

# The tools that failed, each one a name of the manifest. In the role the check may not have come to them.
failed_tools() {
  local parity="$R/usr/local/bin/tools-parity" tools name rest
  [ -x "$parity" ] || return 0
  if [ "$STEP" = role ]; then
    (cd / && timeout 300 runuser -u relay -- env HOME=/home/relay "$parity" --check) > "$LOG/tools-parity.log" 2>&1 || true
  fi
  tools="$("$parity" --list 2> /dev/null)"
  while read -r name rest; do
    [[ "${rest%%  (*}" == *" fail" ]] || continue
    grep -qxF -- "$name" <<< "$tools" && printf 'tool %s\n' "$name"
  done < "$LOG/tools-parity.log"
}

why() {
  local check="$R/usr/local/sbin/relay-agent-vm-image-check" sealed=()
  case "$STEP" in
    role) FAILED_TASK="$(last_task | names)" ;;
    image-check) ;;
    sealed-check) sealed=(--sealed) ;;
    *) return 0 ;;
  esac
  FAILED_CHECKS="$(
    {
      [ ! -x "$check" ] || timeout 60 "$check" --names "${sealed[@]}" 2> /dev/null || true
      [ "$STEP" = sealed-check ] || failed_tools
    } | names
  )"
}

finish() {
  local rc=$?
  trap - EXIT
  if [ "$STATE" = done ] && [ "$rc" -eq 0 ]; then
    exit 0
  fi
  STATE=failed
  FINISHED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  why || true
  write_result || true
  if [ "$SEALED" -eq 1 ]; then
    # Sealed but not sound: stay up, so that nothing converts this VM to a template.
    exit 1
  fi
  sleep "$LINGER_SECONDS" || true
  sync || true
  poweroff || true
  exit 1
}
trap finish EXIT

sha256_of() { sha256sum "$1" | cut -d' ' -f1; }

# A repository at exactly one commit. The commit is the pin: HEAD is compared with it after the fetch.
checkout() { # <https url> <commit> <directory>
  local url=$1 commit=$2 dir=$3 head
  [[ "$url" =~ ^https://[A-Za-z0-9._~/:-]+$ ]] || return 1
  [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || return 1
  rm -rf "$dir"
  mkdir -p "$dir"
  git init -q "$dir"
  git -C "$dir" fetch -q --depth 1 "$url" "$commit"
  git -C "$dir" checkout -q --detach FETCH_HEAD
  head="$(git -C "$dir" rev-parse HEAD)"
  [ "$head" = "$commit" ]
}

mkdir -p "$RUN" "$WORK" "$LOG"
chmod 0755 "$RUN"
rm -f "$ACK"
write_result

# ---- the state of Ubuntu's archives ----
# First of all, because the next step needs git, which cloud-init has installed from that very state.
step apt-snapshot
GIVEN="$(cat "$RUN/apt-snapshot")"
[[ "$GIVEN" =~ ^(none|[0-9]{8}T[0-9]{6}Z)$ ]]
APT_SNAPSHOT=$GIVEN
if [ "$APT_SNAPSHOT" != none ]; then
  # A time that the calendar has and that is over: the archive takes one that is still to come for the newest state.
  GIVEN_SECONDS="$(date -u -d "${GIVEN:0:4}-${GIVEN:4:2}-${GIVEN:6:2}T${GIVEN:9:2}:${GIVEN:11:2}:${GIVEN:13:2}Z" +%s)"
  [ "$GIVEN_SECONDS" -le "$(date -u +%s)" ]
  # apt goes by it.
  [ "$(apt-config dump --format '%v' APT::Snapshot)" = "$APT_SNAPSHOT" ]
  # And the archive has it. Five times, because Ubuntu's own timer may hold the lock on the lists just now.
  tries=1
  until apt-get update > "$LOG/apt-snapshot.log" 2>&1; do
    [ "$tries" -lt 5 ]
    tries=$((tries + 1))
    sleep "$APT_SECONDS"
  done
fi

# ---- this repository at the verified commit ----
step checkout
AILAB_URL="${RELAY_AGENT_BUILD_AILAB_URL:?the build seed must set RELAY_AGENT_BUILD_AILAB_URL}"
AILAB_COMMIT="${RELAY_AGENT_BUILD_AILAB_COMMIT:?the build seed must set RELAY_AGENT_BUILD_AILAB_COMMIT}"
checkout "$AILAB_URL" "$AILAB_COMMIT" "$WORK/ailab"
SOURCE_COMMIT=$AILAB_COMMIT
# The running script is the one of that commit, byte for byte.
[ "$(sha256_of "${BASH_SOURCE[0]}")" = "$(sha256_of "$WORK/ailab/scripts/relay-agent-vm-build-guest.sh")" ]

# ---- the inputs ----
step inputs
INPUTS="$WORK/ailab/$INPUTS_PATH"
[ -f "$INPUTS" ]
INPUTS_SHA256="$(sha256_of "$INPUTS")"
# The offline check: the generated block is the one of the pinned digest. Then the values this script reports.
# A null, a missing key or a value of another shape is an error, and no value is echoed.
python3 -B "$PINS" check > "$LOG/pins.log" 2>&1
python3 - "$INPUTS" > "$WORK/plan" << 'PY'
import re
import sys

import yaml

with open(sys.argv[1], encoding="utf-8") as handle:
    document = yaml.safe_load(handle) or {}
release = document.get("relay_agent_vm_relay_release") or {}
values = (release.get("commit"), release.get("version"), release.get("artifact"))
for value, shape in zip(values, (r"[0-9a-f]{40}", r"v[0-9]+\.[0-9]+\.[0-9]+", r"sha256:[0-9a-f]{64}")):
    if not isinstance(value, str) or not re.fullmatch(shape, value):
        sys.exit("the inputs name no relay release")
    print(value)
PY

# ---- the relay release ----
# Its root filesystem is a disk of this VM, put there by whoever made the VM: the VM's network reaches no registry
# and no credential is given to it. `unpack` takes nothing but the bytes the inputs pin.
step relay
RELAY_PIN="$(sed -n 1p "$WORK/plan")"
RELAY_VERSION="$(sed -n 2p "$WORK/plan")"
RELAY_ARTIFACT="$(sed -n 3p "$WORK/plan")"
# Proxmox names its disks to the guest from QEMU's machine version 10.0 on. Before that a disk with a serial has the serial for a name.
[ -e "$RELEASE_DEVICE" ] || RELEASE_DEVICE="$R/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_$APT_SNAPSHOT"
[ -e "$RELEASE_DEVICE" ]
rm -rf "$WORK/relay"
python3 -B "$PINS" unpack --from "$RELEASE_DEVICE" --into "$WORK/relay" > "$LOG/relay.log" 2>&1
RELAY_COMMIT=$RELAY_PIN

# ---- the cache disk ----
# The image role mounts it by label and never formats. A disk that already carries any signature is not touched.
step cache-disk
if [ -e "$R/dev/disk/by-label/$CACHE_LABEL" ]; then
  CACHE_DISK=present
elif [ -e "$CACHE_DEVICE" ]; then
  if blkid -p "$CACHE_DEVICE" > /dev/null 2>&1; then
    CACHE_DISK=foreign
    exit 1
  fi
  mkfs.ext4 -q -L "$CACHE_LABEL" -m 0 "$CACHE_DEVICE"
  CACHE_DISK=formatted
else
  CACHE_DISK=absent
fi

# ---- the role ----
step role
printf '[relay_agent_vm_image]\nlocalhost ansible_connection=local\n' > "$WORK/inventory"
ROLE_RC=0
(
  cd "$WORK/ailab/ansible"
  ANSIBLE_NOCOLOR=1 ANSIBLE_ROLES_PATH="$WORK/ailab/ansible/roles" ansible-playbook \
    -i "$WORK/inventory" relay-agent-vm-image.yml \
    -e "relay_agent_vm_release_dir=$WORK/relay" -e "relay_agent_vm_apt_snapshot=$APT_SNAPSHOT"
) > "$LOG/role.log" 2>&1 || ROLE_RC=$?
write_result
[ "$ROLE_RC" -eq 0 ]

# ---- the two checks ----
step image-check
IMAGE_CHECK_RC=0
"$R/usr/local/sbin/relay-agent-vm-image-check" > "$LOG/image-check.log" 2>&1 || IMAGE_CHECK_RC=$?
IMAGE_CHECK_SUMMARY="$(summary_of "$LOG/image-check.log")"
TOOLS_PARITY_RC=0
(cd / && runuser -u relay -- env HOME=/home/relay "$R/usr/local/bin/tools-parity" --check) \
  > "$LOG/tools-parity.log" 2>&1 || TOOLS_PARITY_RC=$?
TOOLS_PARITY_SUMMARY="$(summary_of "$LOG/tools-parity.log")"
write_result
# One test per line: under `set -e` only the last command of an `&&` list stops the script.
[ "$IMAGE_CHECK_RC" -eq 0 ]
[ "$TOOLS_PARITY_RC" -eq 0 ]
[[ "$IMAGE_CHECK_SUMMARY" == *", 0 failed" ]]
[[ "$TOOLS_PARITY_SUMMARY" == *", 0 failed" ]]

# ---- the manifest ----
step manifest
mkdir -p "$(dirname "$MANIFEST")"
PACKAGES_SHA256="$(dpkg-query -W -f '${Package} ${Version} ${Architecture}\n' | LC_ALL=C sort | sha256sum | cut -d' ' -f1)"
printf '{"version":1,"source_commit":"%s","relay_commit":"%s","relay_release":"%s","relay_artifact":"%s","apt_snapshot":"%s","inputs_sha256":"%s","packages_sha256":"%s","image_check_summary":"%s","tools_parity_summary":"%s"}\n' \
  "$SOURCE_COMMIT" "$RELAY_COMMIT" "$RELAY_VERSION" "$RELAY_ARTIFACT" "$APT_SNAPSHOT" "$INPUTS_SHA256" "$PACKAGES_SHA256" \
  "$IMAGE_CHECK_SUMMARY" "$TOOLS_PARITY_SUMMARY" > "$MANIFEST"
chmod 0644 "$MANIFEST"
MANIFEST_SHA256="$(sha256_of "$MANIFEST")"

# ---- the guest agent ----
# The verdict is read, and the ack is written, through the guest agent. The role installed it while service
# starts were denied (its policy-rc.d), so nothing has started it yet.
step guest-agent
systemctl start qemu-guest-agent.service

# ---- the verdict, and the ack ----
STATE=done
FINISHED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
step wait-ack
STATE=running # for anything that fails from here on
waited=0
until [ -s "$ACK" ]; do # not -f: the guest agent makes the file first and writes into it after that
  [ "$waited" -lt "$ACK_SECONDS" ]
  sleep 1
  waited=$((waited + 1))
done
# The ack names this build: another commit or another digest is not an ack of it.
python3 - "$ACK" "$SOURCE_COMMIT" "$MANIFEST_SHA256" << 'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    ack = json.load(handle)
wanted = {"version": 1, "ack": True, "source_commit": sys.argv[2], "manifest_sha256": sys.argv[3]}
sys.exit(0 if ack == wanted else 1)
PY

# ---- the seal ----
STEP=seal
SEALED=1
systemctl disable "$UNIT" > /dev/null 2>&1 || true
rm -f "$R/etc/systemd/system/$UNIT" "$R/usr/local/sbin/relay-agent-vm-build-guest"
rm -rf "$R/etc/relay-agent-vm-build" "$WORK" "$LOG"
printf 'uninitialized\n' > "$R/etc/machine-id"
rm -f "$R/var/lib/dbus/machine-id"
rm -rf "$R/var/lib/apt/lists" "$R/var/log/journal"
mkdir -p "$R/var/lib/apt/lists/partial"
find "$R/var/cache/apt/archives" -type f -name '*.deb' -delete 2> /dev/null || true
find "$R/var/log" -type f -exec truncate -s 0 {} + 2> /dev/null || true
find "$R/root" "$R/home" -maxdepth 2 -type f \( -name '.bash_history' -o -name '.python_history' -o -name '.lesshst' -o -name '.viminfo' \) -delete 2> /dev/null || true
find "$R/tmp" "$R/var/tmp" -mindepth 1 -delete 2> /dev/null || true

# ---- the sealed image is still sound ----
STEP=sealed-check
"$R/usr/local/sbin/relay-agent-vm-image-check" --sealed > /dev/null 2>&1

# First onto the disk, then said: `sealed` means that the image is whole.
sync
STATE=done
STEP=sealed
write_result
sleep "$LINGER_SECONDS" || true
trap - EXIT
poweroff
