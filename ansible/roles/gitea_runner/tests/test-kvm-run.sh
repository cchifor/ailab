#!/usr/bin/env bash
# Behavioural test for gitea-runner-kvm-run.sh (plain bash, like test-reclaim.sh): a recording mock for
# docker and a mock `stat`, so nothing reaches a real device or a real daemon. The device is a character
# device every machine has (/dev/null), named through GITEA_KVM_DEVICE.
#
# Usage: bash ansible/roles/gitea_runner/tests/test-kvm-run.sh   (exit 0 = pass)
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../files/gitea-runner-kvm-run.sh"
[ -r "$SCRIPT" ] || { echo "FATAL: cannot read $SCRIPT"; exit 2; }

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
BIN="$WORK/bin"; mkdir -p "$BIN"
CALLS="$WORK/calls.log"

# docker: record the argv, one argument per line, and exit MOCK_DOCKER_RC.
cat >"$BIN/docker-mock" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$@" > "$CALLS"
exit "\${MOCK_DOCKER_RC:-0}"
EOF
# stat -c %g <device> -> MOCK_GID (the real gid of /dev/null differs per machine).
cat >"$BIN/stat" <<'EOF'
#!/usr/bin/env bash
echo "${MOCK_GID-993}"
EOF
chmod +x "$BIN"/*

FAILS=0
ok()   { echo "ok   $1"; }
fail() { echo "FAIL $1"; FAILS=$((FAILS + 1)); }

# The job's workspace and temp directory, as act_runner sets them; a directory of another job beside them.
WS="$(realpath "$WORK")/ws"; TMPD="$(realpath "$WORK")/tmp"; OTHER="$(realpath "$WORK")/other-job"
mkdir -p "$WS/src" "$TMPD" "$OTHER"

# run <device> <args...>: sets RC and OUT (stdout+stderr); CALLS holds docker's argv if it was reached.
# MOCK_WS / MOCK_TMP replace the two directories (set to "-" for unset).
run() {
  local dev="$1"; shift
  local ws="${MOCK_WS-$WS}" tmp="${MOCK_TMP-$TMPD}"
  [ "$ws" = "-" ] && ws=""
  [ "$tmp" = "-" ] && tmp=""
  rm -f "$CALLS"
  OUT="$(PATH="$BIN:$PATH" GITEA_KVM_DEVICE="$dev" GITEA_KVM_DOCKER="$BIN/docker-mock" \
    GITHUB_WORKSPACE="$ws" RUNNER_TEMP="$tmp" bash "$SCRIPT" "$@" 2>&1)"
  RC=$?
}
argv() { tr '\n' ' ' < "$CALLS" | sed 's/ $//'; }

# [A] probe: unprivileged user, no network, the device and its group, and the open as the command.
run /dev/null --probe img:1
want='run --rm --network none --user 65534:65534 --device /dev/null --group-add 993 img:1 sh -c : <>"$1" && echo kvm-ok sh /dev/null'
if [ "$RC" -eq 0 ] && [ -f "$CALLS" ] && [ "$(argv)" = "$want" ]; then ok "[A] probe argv"; else fail "[A] probe argv: rc=$RC got: $(argv 2>/dev/null)"; fi

# [B] run form: the device and group come first, the caller's arguments follow unchanged.
run /dev/null -v "$WS:/w" --network none img:2 qemu-img --version
want="run --rm --device /dev/null --group-add 993 -v $WS:/w --network none img:2 qemu-img --version"
if [ "$RC" -eq 0 ] && [ "$(argv)" = "$want" ]; then ok "[B] run argv"; else fail "[B] run argv: rc=$RC got: $(argv 2>/dev/null)"; fi

# [C] docker's exit status is the script's.
MOCK_DOCKER_RC=17 run /dev/null --probe img:1
if [ "$RC" -eq 17 ]; then ok "[C] docker exit status passed on"; else fail "[C] rc=$RC, want 17"; fi

# [D] no device: exit 3, docker never reached.
run "$WORK/absent" --probe img:1
if [ "$RC" -eq 3 ] && [ ! -f "$CALLS" ]; then ok "[D] missing device refused"; else fail "[D] rc=$RC, docker reached=$([ -f "$CALLS" ] && echo yes || echo no)"; fi

# [E] a regular file is not a device: exit 3.
: > "$WORK/regular"
run "$WORK/regular" --probe img:1
if [ "$RC" -eq 3 ] && [ ! -f "$CALLS" ]; then ok "[E] regular file refused"; else fail "[E] rc=$RC"; fi

# [F] each widening option is refused (exit 4) before docker is reached, in both spellings. The list is
# what docker offers for reaching the host; the script refuses them because they are not on its allow list,
# so an option docker adds later is refused too (the last three are made up).
for opt in --privileged --privileged=true --cap-add --cap-add=SYS_ADMIN --device --device=/dev/sda --pid --pid=host \
  --security-opt --security-opt=seccomp=unconfined --mount --mount=type=bind,src=/,dst=/host \
  --device-cgroup-rule "--device-cgroup-rule=b 8:* rwm" --volumes-from --volumes-from=other \
  --userns --userns=host --ipc --ipc=host --uts --uts=host --cgroupns --cgroupns=host --runtime --runtime=runc \
  --network=host --net=host --net --entrypoint --entrypoint=/bin/sh --add-host=a:1.2.3.4 --dns=1.1.1.1 \
  --group-add=0 --cgroup-parent=/ --oom-kill-disable --init --rm -d -it -P -p --publish=80:80 --tmpfs=/x \
  --volume-driver=local --link=a --label=ci.keep=1 --restart=always --pull=always --gpus=all -eFOO=bar -vx:/y \
  --some-future-option --some-future-option=1 -Z; do
  run /dev/null "$opt" img:1 true
  if [ "$RC" -eq 4 ] && [ ! -f "$CALLS" ]; then ok "[F] refused $opt"; else fail "[F] $opt: rc=$RC"; fi
done

# [F2] --network takes none or bridge and nothing else, in both spellings.
for net in host container:abc mynet ""; do
  run /dev/null --network "$net" img:1 true
  if [ "$RC" -eq 4 ] && [ ! -f "$CALLS" ]; then ok "[F2] refused --network '$net'"; else fail "[F2] --network '$net': rc=$RC"; fi
done
run /dev/null --network=bridge img:1 true
if [ "$RC" -eq 0 ] && [ "$(argv)" = "run --rm --device /dev/null --group-add 993 --network=bridge img:1 true" ]; then ok "[F2] --network=bridge passes"; else fail "[F2] --network=bridge: rc=$RC got: $(argv 2>/dev/null)"; fi

# [I] every allowed option passes, in both spellings, unchanged and in order.
run /dev/null -e A=1 --env B --env=C=3 --env-file "$WS/env" -w /w --workdir=/w --name n -u 1000:1000 --user=0 \
  --cpus 2 --cpus=1.5 -m 2g --memory=512m --network none -v "$WS/src:/src:ro" --volume="$TMPD:/t:rw" --volume "$TMPD/new:/n" img:3 sh -c 'echo hi'
want="run --rm --device /dev/null --group-add 993 -e A=1 --env B --env=C=3 --env-file $WS/env -w /w --workdir=/w --name n -u 1000:1000 --user=0 --cpus 2 --cpus=1.5 -m 2g --memory=512m --network none -v $WS/src:/src:ro --volume=$TMPD:/t:rw --volume $TMPD/new:/n img:3 sh -c echo hi"
if [ "$RC" -eq 0 ] && [ "$(argv)" = "$want" ]; then ok "[I] allowed options pass unchanged"; else fail "[I] rc=$RC out=$OUT got: $(argv 2>/dev/null)"; fi

# [J] a volume source outside the job's two directories is refused: the host root, /dev, the docker socket,
# another job's directory, a named volume, a relative path, a path that climbs out, and a bad mode.
# The link points at the other job's (empty) directory, never at `/`: where `ln -s` falls back to copying
# (Git Bash on Windows) it must have nothing to copy.
ln -s "$OTHER" "$WS/outlink" 2>/dev/null || true
for vol in "/:/host" "/dev:/dev" "/dev/kvm:/dev/kvm" "/var/run/docker.sock:/var/run/docker.sock" "/run/docker.sock:/d.sock" \
  "/etc:/etc:ro" "$OTHER:/o" "$WS/../other-job:/o" "$WS/src/../../other-job:/o" "myvolume:/data" "src:/src" "./src:/src" \
  "$WS" "$WS:relative" "$WS:/w:z" "$WS:/w:ro,shared" "$WS:/w:rw:extra" ":/w" "$WS/docker.sock:/var/run/docker.sock"; do
  for form in short long; do
    if [ "$form" = short ]; then run /dev/null -v "$vol" img:1 true; else run /dev/null "--volume=$vol" img:1 true; fi
    if [ "$RC" -eq 4 ] && [ ! -f "$CALLS" ]; then ok "[J] refused volume ($form) $vol"; else fail "[J] volume ($form) $vol: rc=$RC out=$OUT"; fi
  done
done
# A symbolic link inside the workspace that points out of it is resolved first, and refused. Where the test
# machine cannot make a link (Windows without the privilege) this case is NOT RUN, and says so; CI sets
# REQUIRE_SYMLINK=1, which turns "not run" into a failure.
if [ -L "$WS/outlink" ]; then
  run /dev/null -v "$WS/outlink:/o" img:1 true
  if [ "$RC" -eq 4 ] && [ ! -f "$CALLS" ]; then ok "[J] refused a workspace symlink that leaves the workspace"; else fail "[J] symlink out: rc=$RC out=$OUT"; fi
  run /dev/null -v "$WS/outlink/sub:/o" img:1 true
  if [ "$RC" -eq 4 ] && [ ! -f "$CALLS" ]; then ok "[J] refused a path through such a symlink"; else fail "[J] through symlink: rc=$RC out=$OUT"; fi
else
  echo "NOT RUN [J] workspace symlink out of the workspace (this machine cannot create a symbolic link)"
  if [ -n "${REQUIRE_SYMLINK:-}" ]; then fail "[J] REQUIRE_SYMLINK is set and the symlink case did not run"; fi
fi

# [K] with neither directory set, or set to `/` or a relative path, no volume is accepted at all.
MOCK_WS=- MOCK_TMP=- run /dev/null -v "$WS:/w" img:1 true
if [ "$RC" -eq 4 ] && [ ! -f "$CALLS" ]; then ok "[K] no volume without the two directories"; else fail "[K] unset: rc=$RC"; fi
MOCK_WS=/ MOCK_TMP=- run /dev/null -v "/etc:/etc" img:1 true
if [ "$RC" -eq 4 ] && [ ! -f "$CALLS" ]; then ok "[K] a workspace of / admits nothing"; else fail "[K] /: rc=$RC"; fi
MOCK_WS=relative MOCK_TMP=- run /dev/null -v "$PWD/relative/x:/x" img:1 true
if [ "$RC" -eq 4 ] && [ ! -f "$CALLS" ]; then ok "[K] a relative workspace admits nothing"; else fail "[K] relative: rc=$RC"; fi
MOCK_WS=- run /dev/null -v "$TMPD/x:/x" img:1 true
if [ "$RC" -eq 0 ]; then ok "[K] RUNNER_TEMP alone is enough for a path under it"; else fail "[K] temp only: rc=$RC out=$OUT"; fi

# [L] parsing stops at the image: a refused string after it is part of the command and is passed on.
run /dev/null --network none img:4 sh -c 'qemu-system-x86_64 --device virtio-net' --privileged --pid=host -v /:/host --cap-add ALL
want='run --rm --device /dev/null --group-add 993 --network none img:4 sh -c qemu-system-x86_64 --device virtio-net --privileged --pid=host -v /:/host --cap-add ALL'
if [ "$RC" -eq 0 ] && [ "$(argv)" = "$want" ]; then ok "[L] refused strings after the image are accepted"; else fail "[L] rc=$RC out=$OUT got: $(argv 2>/dev/null)"; fi
# ... and an option's VALUE that looks like a refused option is a value, not an option.
run /dev/null -e --privileged --name --pid=host img:4 true
if [ "$RC" -eq 0 ] && [ "$(argv)" = "run --rm --device /dev/null --group-add 993 -e --privileged --name --pid=host img:4 true" ]; then ok "[L] a value is not read as an option"; else fail "[L] value: rc=$RC got: $(argv 2>/dev/null)"; fi

# [M] usage: an option with no value, and options with no image. Exit 2, docker never reached.
run /dev/null --name
if [ "$RC" -eq 2 ] && [ ! -f "$CALLS" ]; then ok "[M] option without a value"; else fail "[M] no value: rc=$RC"; fi
run /dev/null --network none
if [ "$RC" -eq 2 ] && [ ! -f "$CALLS" ]; then ok "[M] options without an image"; else fail "[M] no image: rc=$RC"; fi
run /dev/null --name= img:1
if [ "$RC" -eq 4 ] && [ ! -f "$CALLS" ]; then ok "[M] empty value refused"; else fail "[M] empty value: rc=$RC"; fi

# [G] usage errors: no argument, and --probe with a wrong argument count. Exit 2, docker never reached.
run /dev/null
if [ "$RC" -eq 2 ] && [ ! -f "$CALLS" ]; then ok "[G] no argument"; else fail "[G] no argument: rc=$RC"; fi
run /dev/null --probe
if [ "$RC" -eq 2 ] && [ ! -f "$CALLS" ]; then ok "[G] --probe without image"; else fail "[G] --probe without image: rc=$RC"; fi
run /dev/null --probe img:1 extra
if [ "$RC" -eq 2 ] && [ ! -f "$CALLS" ]; then ok "[G] --probe with extra argument"; else fail "[G] --probe extra: rc=$RC"; fi

# [H] an unreadable group (stat prints nothing, or a name) is refused: exit 3.
MOCK_GID="" run /dev/null --probe img:1
if [ "$RC" -eq 3 ] && [ ! -f "$CALLS" ]; then ok "[H] empty gid refused"; else fail "[H] empty gid: rc=$RC"; fi
MOCK_GID="kvm" run /dev/null --probe img:1
if [ "$RC" -eq 3 ] && [ ! -f "$CALLS" ]; then ok "[H] non-numeric gid refused"; else fail "[H] non-numeric gid: rc=$RC"; fi

if [ "$FAILS" -eq 0 ]; then echo "PASS test-kvm-run.sh"; exit 0; fi
echo "FAILED: $FAILS"; exit 1
