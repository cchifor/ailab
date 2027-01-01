#!/usr/bin/env bash
# Offline test of scripts/relay-agent-vm-build-guest.sh (relay#1051; docs/runbooks/relay-agent-jobs.md).
#
#   bash scripts/tests/test-relay-agent-vm-build-guest.sh
#
# Runs the wrapper in a scratch root with stubs for every command that would touch a machine or the network:
# git, curl, ansible-playbook, mkfs.ext4, blkid, systemctl, poweroff, runuser, dpkg-query, apt-config and apt-get. The test
# ABORTS unless each stub is the first of its name on PATH. Nothing is fetched, formatted, sealed or powered off.
# Needs bash, python3 with PyYAML, sha256sum. Exit 1 if any case fails, 2 if the test could not be set up.
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WRAPPER="$HERE/../relay-agent-vm-build-guest.sh"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
STUBS="git curl ansible-playbook mkfs.ext4 blkid systemctl poweroff runuser dpkg-query apt-config apt-get"
STAMP=20261224T000000Z
COMMIT=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
RELAY_COMMIT=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
NOISE="NOISE-command-output-that-must-not-leave-the-vm"

fail=0
ok() { echo "PASS: $*"; }
bad() {
  echo "FAIL: $*"
  fail=1
}
eq() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: expected '$2', got '$3'"; fi; }

# python3 with PyYAML, or `python` where that is the interpreter's name (a Windows workstation's Git Bash has
# a `python3` that is a launcher stub). The wrapper under test calls python3 too, so the fallback is a
# python3 in the stub directory, which is first on PATH below, and not a shell function.
mkdir -p "$T/bin"
if ! python3 -c 'import yaml' 2> /dev/null; then
  python -c 'import sys, yaml; sys.exit(0 if sys.version_info[0] == 3 else 1)' 2> /dev/null || {
    echo "ABORT: python3 (or python) with PyYAML is needed"
    exit 2
  }
  printf '#!/bin/sh\nexec python "$@"\n' > "$T/bin/python3"
  chmod 0755 "$T/bin/python3"
  PATH="$T/bin:$PATH"
fi

stub() { # <name>, body on stdin; every stub records its call first
  {
    printf '#!/bin/sh\nprintf "%%s\\n" "%s $*" >> "$STUB_CALLS"\n' "$1"
    cat
  } > "$T/bin/$1"
  chmod 0755 "$T/bin/$1"
}

stub git << 'EOF'
# init -q DIR | -C DIR fetch -q --depth 1 URL COMMIT | -C DIR checkout ... | -C DIR rev-parse HEAD
case "$1" in
  init) mkdir -p "$3" ;;
  -C)
    dir=$2
    case "$3" in
      fetch)
        commit=$8
        cp -R "$STUB_AILAB_TREE/." "$dir/"
        echo "${STUB_GIT_HEAD:-$commit}" > "$dir/.head"
        ;;
      rev-parse) cat "$dir/.head" ;;
    esac
    ;;
esac
EOF
# The build VM reaches no registry and downloads nothing of a release: a call is a failure of its own.
stub curl << 'EOF'
exit 9
EOF
stub ansible-playbook << 'EOF'
echo "$STUB_NOISE"
[ -z "${STUB_ROLE_SAYS:-}" ] || cat "$STUB_ROLE_SAYS"
# What the role was given: every file below the directory of the release.
for word in "$@"; do
  case "$word" in
    relay_agent_vm_release_dir=*) (cd "${word#*=}" && find . -type f | sed "s|^\\./||") >> "$STUB_CALLS.given" ;;
  esac
done
# What the role would leave behind: the two checks.
mkdir -p "$STUB_ROOT/usr/local/sbin" "$STUB_ROOT/usr/local/bin"
cat > "$STUB_ROOT/usr/local/sbin/relay-agent-vm-image-check" << 'CHECK'
#!/bin/sh
printf '%s\n' "image-check $*" >> "$STUB_CALLS"
case " $* " in
  *" --names "*)
    echo "$STUB_NOISE" >&2
    [ -n "${STUB_NAMES:-}" ] || exit 0
    cat "$STUB_NAMES"
    exit 1 ;;
esac
echo "$STUB_NOISE"
case " $* " in
  *" --sealed "*)
    [ "$(cat "$STUB_ROOT/etc/machine-id")" = uninitialized ] || exit 9
    exit "${STUB_SEALED_RC:-0}" ;;
esac
echo "relay-agent-vm-image-check: 3 checks, ${STUB_IMAGE_FAILED:-0} failed"
[ "${STUB_IMAGE_FAILED:-0}" = 0 ]
CHECK
cat > "$STUB_ROOT/usr/local/bin/tools-parity" << 'CHECK'
#!/bin/sh
if [ "$1" = --list ]; then
  printf 'codex\nfd\n'
  exit 0
fi
printf '%s\n' "tools-parity $*" >> "$STUB_CALLS"
echo "$STUB_NOISE"
[ -z "${STUB_PARITY_ROWS:-}" ] || cat "$STUB_PARITY_ROWS"
echo "${STUB_PARITY_LINE:-tools-parity: 2 tools, 0 failed}"
CHECK
chmod 0755 "$STUB_ROOT/usr/local/sbin/relay-agent-vm-image-check" "$STUB_ROOT/usr/local/bin/tools-parity"
exit "${STUB_ROLE_RC:-0}"
EOF
stub mkfs.ext4 << 'EOF'
:
EOF
stub blkid << 'EOF'
exit "${STUB_BLKID_RC:-2}"
EOF
stub systemctl << 'EOF'
:
EOF
stub poweroff << 'EOF'
# The last verdict the Job could have read while the VM was still up.
cp "$STUB_ROOT/run/relay-agent-vm-build/result.json" "$STUB_ROOT/verdict-at-poweroff.json"
EOF
stub runuser << 'EOF'
while [ "$1" != -- ]; do shift; done
shift
exec "$@"
EOF
stub dpkg-query << 'EOF'
printf 'bash 5.2 amd64\napt 2.8 amd64\n'
EOF
# What apt goes by, and whether the archive answers: not to the first STUB_APT_SILENT questions.
stub apt-config << 'EOF'
[ "$*" = "dump --format %v APT::Snapshot" ] || exit 9
printf '%s' "${STUB_APT_SNAPSHOT:-}"
EOF
stub apt-get << 'EOF'
echo "$STUB_NOISE"
[ "$*" = update ] || exit 9
[ "$(grep -c '^apt-get update$' "$STUB_CALLS")" -gt "${STUB_APT_SILENT:-0}" ] || exit 100
EOF

export PATH="$T/bin:$PATH"
for name in $STUBS; do
  if [ "$(command -v "$name")" != "$T/bin/$name" ]; then
    echo "ABORT: the $name stub is not first on PATH ($(command -v "$name"))"
    exit 2
  fi
done
ok "every stub is first on PATH"

# ---- one case: a fresh scratch root and a fresh copy of the repository tree the git stub hands out ----
ROOT=""
CALLS=""
# A made-up relay release on a disk, and the inputs file that pins it, by the pin tool and its own tests' helper.
made_release() { # <repository tree to write into> <disk>
  python3 -B - "$1" "$2" "$RELAY_COMMIT" "$HERE" << 'PY'
import pathlib, sys
sys.path[:0] = [sys.argv[4], sys.argv[4] + "/.."]
import relay_agent_guest_units as tool
import relay_guest_release as made
tree, disk = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
parts = made.make(commit=sys.argv[3])
digest = made.write(disk.parent / "fetched", parts)
(tree / tool.INPUTS).write_text("relay_agent_vm_build:\n  relay_artifact: %s\n\n%s" % (digest, tool.block(tool.NO_RELEASE)),
                                encoding="utf-8", newline="\n")
tool.render(tree, disk.parent / "fetched")
disk.write_bytes(parts[2] + b"\0" * 4096)
print(digest)
PY
}
setup() { # <case name>
  ROOT="$T/$1/root"
  CALLS="$T/$1/calls"
  local tree="$T/$1/ailab" rel
  mkdir -p "$ROOT/etc" "$ROOT/var/log" "$ROOT/root" "$ROOT/var/lib/apt/lists" "$tree/scripts" "$tree/ansible"
  : > "$CALLS"
  echo 0123456789abcdef0123456789abcdef > "$ROOT/etc/machine-id"
  echo "a log line" > "$ROOT/var/log/syslog"
  echo "history" > "$ROOT/root/.bash_history"
  echo "list" > "$ROOT/var/lib/apt/lists/archive_list"
  cp "$WRAPPER" "$tree/scripts/relay-agent-vm-build-guest.sh"
  : > "$tree/ansible/relay-agent-vm-image.yml"
  for rel in scripts/relay_agent_guest_units.py ansible/roles/relay_agent_vm/vars/main.yml ansible/roles/relay_agent_vm/defaults/main.yml; do
    mkdir -p "$tree/$(dirname "$rel")"
    cp "$HERE/../../$rel" "$tree/$rel"
  done
  mkdir -p "$tree/ansible/roles/relay_agent_vm/files" # the pin tool refuses a release without the locks of its Codex and Pi
  cp -R "$HERE/../../ansible/roles/relay_agent_vm/files/npm" "$tree/ansible/roles/relay_agent_vm/files/npm"
  cp -R "$HERE/../../ansible/roles/relay_agent_vm/tasks" "$tree/ansible/roles/relay_agent_vm/tasks" # whose names a failed build may say
  DISK="$ROOT/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi3"
  mkdir -p "$(dirname "$DISK")"
  INPUTS_FILE="$tree/ansible/relay-agent-vm-image-inputs.yml"
  ARTIFACT="$(made_release "$tree" "$DISK")"
  : > "$CALLS.given"
  GIVEN="$ROOT/run/relay-agent-vm-build/apt-snapshot" # as the seed leaves it
  mkdir -p "$(dirname "$GIVEN")"
  echo none > "$GIVEN"
  export STUB_CALLS="$CALLS" STUB_ROOT="$ROOT" STUB_AILAB_TREE="$tree" STUB_NOISE="$NOISE"
  export RELAY_AGENT_BUILD_ROOT="$ROOT" RELAY_AGENT_BUILD_AILAB_URL=https://mirror.invalid/ailab.git
  export RELAY_AGENT_BUILD_AILAB_COMMIT="$COMMIT" RELAY_AGENT_BUILD_LINGER_SECONDS=0 RELAY_AGENT_BUILD_ACK_SECONDS=20
  export RELAY_AGENT_BUILD_APT_SECONDS=0
  unset STUB_GIT_HEAD STUB_ROLE_RC STUB_IMAGE_FAILED STUB_PARITY_LINE STUB_SEALED_RC STUB_BLKID_RC STUB_ROLE_SAYS STUB_NAMES STUB_PARITY_ROWS
  unset STUB_APT_SNAPSHOT STUB_APT_SILENT
}
# What the driver of the Job says of result.json, when the site asks for this state of Ubuntu's archives: ok, or its code and its detail.
job_says() { # <state>
  python3 - "$ROOT/run/relay-agent-vm-build/result.json" "$COMMIT" "$1" "$HERE/../../kubernetes/apps/relay-agent-jobs" << 'PY'
import json, sys
sys.path.insert(0, sys.argv[4])
import relay_agent_vm_job as job
try:
    job.check_build_result(json.load(open(sys.argv[1])), sys.argv[2], sys.argv[3]); print("ok")
except job.Failure as failure:
    print(failure.code, json.dumps(failure.detail, sort_keys=True))
PY
}
manifest_says() { # <member of the image's manifest>
  python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], "<absent>"))' \
    "$ROOT/usr/local/share/relay-agent-vm-image/manifest.json" "$1"
}
field() { # <member of result.json>
  python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], "<absent>"))' \
    "$ROOT/run/relay-agent-vm-build/result.json" "$1"
}
called() { grep -c "^$1" "$CALLS" || true; }
line_of() { grep -n "^$1" "$CALLS" | head -1 | cut -d: -f1; }
machine_id() { cat "$ROOT/etc/machine-id"; }
run() { bash "$WRAPPER" > "$T/out.log" 2>&1; }
# Runs the wrapper, waits for its verdict, then writes the ack the function named in $1 prints.
run_with_ack() {
  bash "$WRAPPER" > "$T/out.log" 2>&1 &
  local pid=$! tries=0
  until [ "$(field step 2> /dev/null)" = wait-ack ] || ! kill -0 "$pid" 2> /dev/null; do
    sleep 0.2
    tries=$((tries + 1))
    [ "$tries" -lt 150 ] || break
  done
  BEFORE_ACK_STATE="$(field state)"
  BEFORE_ACK_MACHINE_ID="$(machine_id)"
  BEFORE_ACK_POWEROFF="$(called poweroff)"
  BEFORE_ACK_SEALED_CHECK="$(called 'image-check .*--sealed')"
  : > "$ROOT/run/relay-agent-vm-build/ack" # the guest agent makes the file, and writes into it after that
  sleep 1.5 # the wrapper polls every second: it must still be waiting
  STILL_MACHINE_ID="$(machine_id)"
  "$1" > "$ROOT/run/relay-agent-vm-build/ack"
  wait "$pid"
}
good_ack() {
  printf '{"ack": true, "manifest_sha256": "%s", "source_commit": "%s", "version": 1}\n' "$(field manifest_sha256)" "$COMMIT"
}
other_ack() {
  printf '{"ack": true, "manifest_sha256": "%s", "source_commit": "%s", "version": 1}\n' "$(printf x | sha256sum | cut -d' ' -f1)" "$COMMIT"
}
failed_before_the_role() { # <case> <step>
  eq "$1: exit status" 1 "$RC"
  eq "$1: state" failed "$(field state)"
  eq "$1: step" "$2" "$(field step)"
  eq "$1: the role never ran" 0 "$(called ansible-playbook)"
  eq "$1: powered off" 1 "$(called poweroff)"
  eq "$1: not sealed" 0123456789abcdef0123456789abcdef "$(machine_id)"
}

# ---- the happy path ----
setup happy
run_with_ack good_ack
RC=$?
eq "happy: exit status" 0 "$RC"
eq "happy: the verdict before the ack is done" done "$BEFORE_ACK_STATE"
eq "happy: not sealed before the ack" 0123456789abcdef0123456789abcdef "$BEFORE_ACK_MACHINE_ID"
eq "happy: still not sealed while it waits" 0123456789abcdef0123456789abcdef "$STILL_MACHINE_ID"
eq "happy: not powered off before the ack" 0 "$BEFORE_ACK_POWEROFF"
eq "happy: no sealed check before the ack" 0 "$BEFORE_ACK_SEALED_CHECK"
eq "happy: sealed after the ack" uninitialized "$(machine_id)"
eq "happy: powered off once" 1 "$(called poweroff)"
eq "happy: final state" done "$(field state)"
eq "happy: final step" sealed "$(field step)"
eq "happy: the sealed verdict was there to be read before the power-off" '"state":"done","step":"sealed"' \
  "$(grep -o '"state":"done","step":"sealed"' "$ROOT/verdict-at-poweroff.json")"
eq "happy: no cache disk attached" absent "$(field cache_disk)"
eq "happy: nothing formatted" 0 "$(called mkfs.ext4)"
eq "happy: logs emptied" 0 "$(wc -c < "$ROOT/var/log/syslog" | tr -d ' ')"
eq "happy: history removed" absent "$([ -e "$ROOT/root/.bash_history" ] && echo present || echo absent)"
eq "happy: apt lists removed" absent "$([ -e "$ROOT/var/lib/apt/lists/archive_list" ] && echo present || echo absent)"
eq "happy: the build's work directory removed" absent "$([ -e "$ROOT/var/lib/relay-agent-vm-build" ] && echo present || echo absent)"
order="$(line_of 'git -C .*/ailab fetch') $(line_of ansible-playbook) $(line_of 'image-check $') $(line_of tools-parity) $(line_of 'systemctl start qemu-guest-agent.service') $(line_of 'systemctl disable') $(line_of 'image-check .*--sealed') $(line_of poweroff)"
sorted="$(echo "$order" | tr ' ' '\n' | sort -n | tr '\n' ' ' | sed 's/ $//')"
eq "happy: checkout, role, checks, guest agent, seal, sealed check, power off, in that order" "$sorted" "$order"
eq "happy: eight ordered steps were all seen" 8 "$(echo "$order" | wc -w | tr -d ' ')"
grep -q -- "fetch -q --depth 1 https://mirror.invalid/ailab.git $COMMIT" "$CALLS" && ok "happy: this repository fetched at the exact commit" || bad "ailab not fetched at the commit"
eq "happy: nothing else is fetched or downloaded" "1 0" "$(called 'git -C .* fetch') $(called curl)"
grep -q -- "relay-agent-vm-image.yml -e relay_agent_vm_release_dir=[^ ]*/relay -e relay_agent_vm_apt_snapshot=none\$" "$CALLS" \
  && ok "happy: the role ran with the release's directory, the state of the archives and nothing else" || bad "ansible-playbook arguments"
eq "happy: without a state of the archives nothing is asked of apt" "0 0 none none" \
  "$(called apt-config) $(called apt-get) $(field apt_snapshot) $(manifest_says apt_snapshot)"
eq "happy: the role was given every file of the release, its list and nothing else" "$(
  python3 -B - "$HERE" << 'PY' | tr -d '\r'
import sys
sys.path.insert(0, sys.argv[1])
import relay_guest_release as made
print("\n".join(sorted(["release.json"] + ["files" + path for path in made.content()])), end="")
PY
)" "$(LC_ALL=C sort "$CALLS.given")"
eq "happy: the image's manifest names the release" "$RELAY_COMMIT v1.2.3 $ARTIFACT" \
  "$(python3 -c 'import json, sys; m = json.load(open(sys.argv[1])); print(m["relay_commit"], m["relay_release"], m["relay_artifact"])' "$ROOT/usr/local/share/relay-agent-vm-image/manifest.json")"
schema="$(
  python3 - "$ROOT/run/relay-agent-vm-build/result.json" "$COMMIT" "$RELAY_COMMIT" << 'PY'
import json, re, sys
r = json.load(open(sys.argv[1]))
keys = {"version", "state", "step", "source_commit", "relay_commit", "inputs_sha256", "manifest_sha256", "role_rc",
        "image_check_rc", "image_check_summary", "tools_parity_rc", "tools_parity_summary", "cache_disk",
        "started_at", "finished_at", "apt_snapshot"}
problems = []
if set(r) != keys: problems.append("keys %s" % sorted(set(r) ^ keys))
if r["version"] != 1 or r["source_commit"] != sys.argv[2] or r["relay_commit"] != sys.argv[3]: problems.append("pins")
if (r["role_rc"], r["image_check_rc"], r["tools_parity_rc"]) != (0, 0, 0): problems.append("rc")
if r["image_check_summary"] != "relay-agent-vm-image-check: 3 checks, 0 failed": problems.append("image summary")
if r["tools_parity_summary"] != "tools-parity: 2 tools, 0 failed": problems.append("parity summary")
for key in ("inputs_sha256", "manifest_sha256"):
    if not re.fullmatch(r"[0-9a-f]{64}", r[key]): problems.append(key)
print("; ".join(problems) or "ok")
PY
)"
eq "happy: result.json has exactly the agreed members" ok "$schema"
if grep -q "$NOISE" "$ROOT/run/relay-agent-vm-build/result.json"; then bad "command output reached result.json"; else ok "happy: no command output in result.json"; fi

# The driver of the Job accepts exactly this document.
eq "happy: kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py accepts the wrapper's result" ok "$(job_says none)"

# ---- the state of Ubuntu's archives ----
setup stamp
echo "$STAMP" > "$GIVEN"
export STUB_APT_SNAPSHOT=$STAMP STUB_APT_SILENT=2
run_with_ack good_ack
RC=$?
eq "a state of the archives: exit status" 0 "$RC"
eq "a state of the archives: asked until the archive answers" 3 "$(called 'apt-get update$')"
eq "a state of the archives: the result and the manifest name it" "$STAMP $STAMP" "$(field apt_snapshot) $(manifest_says apt_snapshot)"
grep -q -- " -e relay_agent_vm_apt_snapshot=$STAMP\$" "$CALLS" && ok "a state of the archives: the role gets it" || bad "the role did not get the state of the archives"
[ "$(line_of 'apt-get update$')" -lt "$(line_of git)" ] && ok "a state of the archives: asked before anything is fetched" || bad "git before the archive was asked"
if grep -q "$NOISE" "$ROOT/run/relay-agent-vm-build/result.json"; then bad "apt's output reached result.json"; else ok "a state of the archives: no command output in result.json"; fi
eq "a state of the archives: the driver of the Job accepts that one" ok "$(job_says "$STAMP")"
eq "a state of the archives: and no other one" "apt_snapshot_differs {\"used\": \"$STAMP\", \"wanted\": \"20261225T000000Z\"}" "$(job_says 20261225T000000Z)"
eq "a state of the archives: nor none" "apt_snapshot_differs {\"used\": \"$STAMP\", \"wanted\": \"none\"}" "$(job_says none)"

# The archive does not answer, or does not know that time. The build does not go on with the archives of today.
setup silent
echo "$STAMP" > "$GIVEN"
export STUB_APT_SNAPSHOT=$STAMP STUB_APT_SILENT=99
run
RC=$?
failed_before_the_role "an archive that does not answer" apt-snapshot
eq "an archive that does not answer: asked five times" 5 "$(called 'apt-get update$')"
eq "an archive that does not answer: nothing is fetched, no commit is claimed" "0 <absent>" "$(called git) $(field source_commit)"
eq "an archive that does not answer: a code of its own" "apt_snapshot_failed {\"apt_snapshot\": \"$STAMP\"}" "$(job_says "$STAMP")"

# What the seed left is taken in its exact form only: none of these is asked for, and none reaches the result.
for given in 20261224 2026-12-24T00:00:00Z 20261224T000000 "$STAMP " "$STAMP\"" 'none","state":"done' NONE "" 20260230T000000Z 20261224T250000Z 29991231T235959Z; do
  setup "given-$(printf %s "$given" | sha256sum | cut -c1-8)"
  printf '%s\n' "$given" > "$GIVEN"
  export STUB_APT_SNAPSHOT=$given
  run
  RC=$?
  eq "'$given' is no state of the archives" "1 failed apt-snapshot 0 0" "$RC $(field state) $(field step) $(called apt-get) $(called ansible-playbook)"
done
setup not-given
rm -f "$GIVEN"
run
RC=$?
failed_before_the_role "a seed that left no word" apt-snapshot
setup not-set
echo "$STAMP" > "$GIVEN"
export STUB_APT_SNAPSHOT=""
run
RC=$?
failed_before_the_role "apt does not go by it" apt-snapshot
eq "apt does not go by it: the archive is not asked" 0 "$(called apt-get)"

# Before QEMU's machine version 10.0 a disk with a serial has the serial for a name.
setup named-by-serial
echo "$STAMP" > "$GIVEN"
export STUB_APT_SNAPSHOT=$STAMP
mv "$DISK" "${DISK%drive-scsi3}$STAMP"
run_with_ack good_ack
eq "the disk with the release under the name of its serial" "0 sealed" "$? $(field step)"
setup named-by-another
echo "$STAMP" > "$GIVEN"
export STUB_APT_SNAPSHOT=$STAMP
mv "$DISK" "${DISK%drive-scsi3}20261225T000000Z"
run
RC=$?
failed_before_the_role "a disk under another serial" relay

# ---- the disk does not hold the pinned release ----
setup sha256
printf 'x' | dd of="$DISK" bs=1 seek=700 conv=notrunc status=none
run
RC=$?
failed_before_the_role "another release on the disk" relay
eq "another release on the disk: no relay commit is claimed" "<absent>" "$(field relay_commit)"
setup no-disk
rm -f "$DISK"
run
RC=$?
failed_before_the_role "no disk with a release" relay

# ---- the fetched commit is not the pinned one ----
setup commit
export STUB_GIT_HEAD=cccccccccccccccccccccccccccccccccccccccc
run
RC=$?
failed_before_the_role "another commit" checkout
eq "another commit: no relay commit is claimed" "<absent>" "$(field relay_commit)"
eq "another commit: no commit is claimed" "<absent>" "$(field source_commit)"

# ---- an input that is still null ----
setup null-input
sed -i 's/^  relay_artifact: .*/  relay_artifact: null/' "$INPUTS_FILE"
run
RC=$?
failed_before_the_role "null input" inputs
eq "null input: no relay commit is claimed" "<absent>" "$(field relay_commit)"
setup nothing-decided
python3 -B - "$INPUTS_FILE" "$HERE" << 'PY'
import pathlib, sys
sys.path.insert(0, sys.argv[2] + "/..")
import relay_agent_guest_units as tool
pathlib.Path(sys.argv[1]).write_text("relay_agent_vm_build:\n  relay_artifact: null\n\n" + tool.block(tool.NO_RELEASE), encoding="utf-8", newline="\n")
PY
run
RC=$?
failed_before_the_role "nothing decided" inputs

# ---- a digest without its block: typed over the pinned one, or with a null left in the block ----
setup other-release
sed -i "s/^  relay_artifact: .*/  relay_artifact: sha256:$(printf 'd%.0s' $(seq 64))/" "$INPUTS_FILE"
run
RC=$?
failed_before_the_role "another release than the block is for" inputs
setup half-decided
sed -i -e 's/^  commit: .*/  commit: null/' "$INPUTS_FILE"
run
RC=$?
failed_before_the_role "a block with a null" inputs

# ---- the role fails ----
setup role
export STUB_ROLE_RC=3
run
RC=$?
eq "role failed: exit status" 1 "$RC"
eq "role failed: state" failed "$(field state)"
eq "role failed: step" role "$(field step)"
eq "role failed: rc recorded" 3 "$(field role_rc)"
eq "role failed: no verdict of a check" 0 "$(called 'image-check $')"
eq "role failed: powered off" 1 "$(called poweroff)"
eq "role failed: not sealed" 0123456789abcdef0123456789abcdef "$(machine_id)"
eq "role failed: a log without a task names none" "<absent> <absent>" "$(field failed_task) $(field failed_checks)"

# ---- why it failed: names of our files, and nothing that a command said ----
no_noise() { # <case>
  if grep -qE "NOISE|hunter2" "$ROOT/run/relay-agent-vm-build/result.json"; then bad "$1: command output reached result.json"; else ok "$1: no command output in result.json"; fi
  python3 -c 'import json, sys; json.load(open(sys.argv[1]))' "$ROOT/run/relay-agent-vm-build/result.json" && ok "$1: result.json is JSON" || bad "$1: result.json is no JSON"
}
setup role-names
cat > "$T/role.says" << 'EOF'

PLAY [Build the Relay agent VM image] ******************************************

TASK [relay_agent_vm : Add the apt repository docker] **************************
changed: [localhost]

TASK [relay_agent_vm : Stop on a failed image check] ***************************
fatal: [localhost]: FAILED! =>
    msg: |-
        password hunter2
        TASK [relay_agent_vm : Read the release's own list] ***
TASK [relay_agent_vm : Read the password hunter2] ******************************

PLAY RECAP *********************************************************************
EOF
sed '/^TASK .*hunter2/d' "$T/role.says" > "$T/role.says.own"
printf '%s\n' "no user key or credential file" "the release's units have the image's drop-ins and no other" 'zram swap of `"\ (MiB)' > "$T/names"
export STUB_ROLE_RC=2 STUB_ROLE_SAYS="$T/role.says.own" STUB_NAMES="$T/names"
run
eq "a failed check in the role: the task" "Stop on a failed image check" "$(field failed_task)"
eq "a failed check in the role: the checks, without a character that JSON or a log would trip over" \
  "['no user key or credential file', 'the release_s units have the image_s drop-ins and no other', 'zram swap of ___ (MiB)']" "$(field failed_checks)"
no_noise "a failed check in the role"
says="$(python3 - "$ROOT/run/relay-agent-vm-build/result.json" "$COMMIT" "$HERE/../../kubernetes/apps/relay-agent-jobs" << 'PY'
import json, sys
sys.path.insert(0, sys.argv[3])
import relay_agent_vm_job as job
try:
    job.check_build_result(json.load(open(sys.argv[1])), sys.argv[2], "none")
except job.Failure as failure:
    print(failure.code, failure.detail["step"], failure.detail["task"], len(failure.detail["checks"]), sep=";")
PY
)"
eq "a failed check in the role: the driver of the Job says the same" "build_failed;role;Stop on a failed image check;3" "$says"
setup role-foreign
export STUB_ROLE_RC=2 STUB_ROLE_SAYS="$T/role.says"
run
eq "a task that is in none of our files is not named" "<absent>" "$(field failed_task)"
no_noise "a task that is in none of our files"
for task in "Add the apt repository docker" "Add the apt repository docker hunter2"; do
  setup "role-template-${#task}"
  echo "TASK [relay_agent_vm : $task] ***" > "$T/role.says"
  export STUB_ROLE_RC=2 STUB_ROLE_SAYS="$T/role.says"
  run
  case "$task" in *hunter2) want="<absent>" ;; *) want=$task ;; esac
  eq "a name with a value in it, '$want'" "$want" "$(field failed_task)"
done
setup role-many
seq -f "check %g" 11 > "$T/names"
export STUB_ROLE_RC=2 STUB_NAMES="$T/names"
run
eq "eight names, and how many more" "['check 1', 'check 2', 'check 3', 'check 4', 'check 5', 'check 6', 'check 7', 'check 8', 'and 3 more']" "$(field failed_checks)"
printf '%-22s %-7s %-14s %-16s %s\n' fd present 10.2.0 ">=10.1" ok codex present 0.1.0 ">=0.2 <0.3" "fail  (hunter2)" "$NOISE" absent - any fail > "$T/rows"
for at in role image-check; do
  setup "parity-$at"
  export STUB_PARITY_ROWS="$T/rows" STUB_PARITY_LINE="tools-parity: 3 tools checked, 2 failed"
  [ "$at" = image-check ] || export STUB_ROLE_RC=2
  run
  eq "a tool that failed, at $at" "$at ['tool codex']" "$(field step) $(field failed_checks)"
  no_noise "a tool that failed, at $at"
done

# ---- a check that does not say "0 failed" ----
setup image-check
export STUB_IMAGE_FAILED=1
run
RC=$?
eq "image check failed: state" failed "$(field state)"
eq "image check failed: step" image-check "$(field step)"
eq "image check failed: not sealed" 0123456789abcdef0123456789abcdef "$(machine_id)"
setup parity
export STUB_PARITY_LINE="tools-parity: 2 tools, 1 failed"
run
RC=$?
eq "parity line without 0 failed: state" failed "$(field state)"
eq "parity line without 0 failed: exit status" 1 "$RC"
setup parity-shape
export STUB_PARITY_LINE='{"some": "structured output", 0 failed'
run
RC=$?
eq "a summary line of another shape is dropped" "" "$(field tools_parity_summary)"
eq "a summary line of another shape fails the build" failed "$(field state)"

# ---- the cache disk ----
setup cache
mkdir -p "$ROOT/dev/disk/by-id"
: > "$ROOT/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi2"
run_with_ack good_ack
RC=$?
eq "blank cache disk: exit status" 0 "$RC"
eq "blank cache disk: formatted" formatted "$(field cache_disk)"
grep -q "^mkfs.ext4 -q -L relay-cache -m 0 $ROOT/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi2$" "$CALLS" && ok "blank cache disk: labelled relay-cache" || bad "mkfs.ext4 arguments"
[ "$(line_of mkfs.ext4)" -lt "$(line_of ansible-playbook)" ] && ok "blank cache disk: formatted before the role" || bad "mkfs after the role"
setup cache-foreign
mkdir -p "$ROOT/dev/disk/by-id"
: > "$ROOT/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi2"
export STUB_BLKID_RC=0
run
RC=$?
failed_before_the_role "cache disk with a signature" cache-disk
eq "cache disk with a signature: never formatted" 0 "$(called mkfs.ext4)"
setup cache-labelled
mkdir -p "$ROOT/dev/disk/by-label"
: > "$ROOT/dev/disk/by-label/relay-cache"
run_with_ack good_ack
eq "labelled cache disk: left alone" "present 0" "$(field cache_disk) $(called mkfs.ext4)"

# ---- an ack of another build ----
setup other-ack
run_with_ack other_ack
RC=$?
eq "ack of another digest: exit status" 1 "$RC"
eq "ack of another digest: state" failed "$(field state)"
eq "ack of another digest: not sealed" 0123456789abcdef0123456789abcdef "$(machine_id)"
eq "ack of another digest: powered off unsealed" 1 "$(called poweroff)"

# ---- no ack at all ----
setup no-ack
export RELAY_AGENT_BUILD_ACK_SECONDS=1
run
RC=$?
eq "no ack: exit status" 1 "$RC"
eq "no ack: state" failed "$(field state)"
eq "no ack: not sealed" 0123456789abcdef0123456789abcdef "$(machine_id)"

# ---- the sealed image is not sound ----
setup sealed-check
echo "sealed: /etc/machine-id absent or \`uninitialized\`" > "$T/names"
export STUB_SEALED_RC=1 STUB_NAMES="$T/names"
run_with_ack good_ack
RC=$?
eq "sealed check failed: which one" "<absent> ['sealed: /etc/machine-id absent or _uninitialized_']" "$(field failed_task) $(field failed_checks)"
eq "sealed check failed: asked of the sealed image" 1 "$(called 'image-check --names --sealed')"
eq "sealed check failed: exit status" 1 "$RC"
eq "sealed check failed: state" failed "$(field state)"
eq "sealed check failed: step" sealed-check "$(field step)"
eq "sealed check failed: the VM stays up, so it never becomes a template" 0 "$(called poweroff)"

# ---- the running script is not the file of the commit ----
setup self
echo "# changed" >> "$STUB_AILAB_TREE/scripts/relay-agent-vm-build-guest.sh"
run
RC=$?
failed_before_the_role "a wrapper that is not the commit's" checkout

bash -n "$WRAPPER" && ok "bash -n" || bad "bash -n"
[ "$fail" -eq 0 ] && echo "ALL PASSED" || echo "SOME FAILED"
exit "$fail"
