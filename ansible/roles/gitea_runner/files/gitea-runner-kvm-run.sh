#!/usr/bin/env bash
# MANAGED BY ANSIBLE (role: gitea_runner; installed only where gitea_runner_kvm_enabled is true).
# DRAFT: relay VM-per-agent provider plan, stage S18c. Never run on a runner yet.
#
# Start ONE job container with the host's KVM device passed in and the device's group added, so the
# process in it can open the device whatever user the image runs as. This is "the job container" of the
# plan: the pool's labels are host-mode (the job's steps run on the VM as `runner`), so a job that needs
# KVM starts its own container, and this is the one reviewed place where the device and the group are
# set. Nothing here changes the host: `runner` is NOT added to the device's group.
#
# NOT A SECURITY BOUNDARY. `runner` is in the docker group, which is root on this VM, so a job on any
# label can pass the device to a container without this script. What the script gives is a fixed, narrow
# form for the image build (S18a) and a probe for the stage's success measure.
# docs/runbooks/relay-agent-vm-kvm-runner.md says what that leaves open.
#
# Usage:
#   gitea-runner-kvm-run --probe IMAGE
#       Open the device read-write as an unprivileged user (65534) inside IMAGE, with no network. Prints
#       `kvm-ok` and exits 0, or exits non-zero. The unprivileged user is the point: root in a container
#       would open the node whatever its group is, and would prove nothing about the group.
#   gitea-runner-kvm-run [options] IMAGE [command...]
#       docker run --rm --device <device> --group-add <gid of the device> [options] IMAGE [command...]
#
# THE OPTIONS ARE AN ALLOW LIST. Anything not listed here is refused with exit 4, so a new docker option
# is refused until somebody adds it on purpose:
#   -e, --env VAR[=VALUE]     --env-file FILE     -w, --workdir DIR     --name NAME     -u, --user USER
#   --cpus N                  -m, --memory SIZE   --network none|bridge
#   -v, --volume SRC:DST[:ro|:rw]
#       SRC must be an existing-or-new path under $GITHUB_WORKSPACE or $RUNNER_TEMP, after symbolic links
#       are resolved. So never /, /dev, the docker socket, a named volume or another job's directory.
# Each is written as `--opt VALUE` or `--opt=VALUE` (`-e VALUE` for the short ones); `-eVALUE` and bundled
# short options are refused. Options are read up to the first argument that is not one, which is the
# image. Everything after the image is the command and is passed on unread: a build command may contain
# any string, `--privileged` included.
#
# Exit codes: 2 usage; 3 the device is missing or not a character device; 4 a refused option or value;
# otherwise docker's own.
set -euo pipefail

DEVICE="${GITEA_KVM_DEVICE:-/dev/kvm}"
DOCKER="${GITEA_KVM_DOCKER:-docker}"

die() { echo "gitea-runner-kvm-run: $2" >&2; exit "$1"; }

[ "$#" -ge 1 ] || die 2 "usage: gitea-runner-kvm-run --probe IMAGE | [docker-run options] IMAGE [command...]"

[ -c "$DEVICE" ] || die 3 "$DEVICE is missing or is not a character device (this runner has no KVM)"
gid="$(stat -c %g "$DEVICE")"
case "$gid" in ''|*[!0-9]*) die 3 "cannot read the group of $DEVICE" ;; esac

if [ "$1" = "--probe" ]; then
  [ "$#" -eq 2 ] || die 2 "--probe takes exactly one argument, the image"
  # `: <>FILE` opens FILE read-write and does nothing else; dash, bash and busybox sh all have it.
  exec "$DOCKER" run --rm --network none --user 65534:65534 \
    --device "$DEVICE" --group-add "$gid" \
    "$2" sh -c ': <>"$1" && echo kvm-ok' sh "$DEVICE"
fi

# The narrow form is the reason this script exists. A caller that wants more writes `docker run` itself
# (nothing stops it, see the header), and then the workflow's review shows it.

# The directories a volume source may be under, with symbolic links resolved. An unset, relative or `/`
# root is not one.
roots=()
for root in "${GITHUB_WORKSPACE:-}" "${RUNNER_TEMP:-}"; do
  case "$root" in /?*) ;; *) continue ;; esac
  resolved="$(realpath -m -- "$root" 2>/dev/null)" || continue
  [ -n "$resolved" ] && [ "$resolved" != "/" ] && roots+=("$resolved")
done

check_volume() {
  local spec="$1" src dst mode rest resolved root
  src="${spec%%:*}"
  rest="${spec#*:}"
  [ "$rest" != "$spec" ] || die 4 "refused volume (needs SRC:DST): $spec"
  dst="${rest%%:*}"
  mode=""
  [ "$dst" = "$rest" ] || mode="${rest#*:}"
  case "$src" in /?*) ;; *) die 4 "refused volume (the source must be an absolute path, not a named volume): $spec" ;; esac
  case "$dst" in /?*) ;; *) die 4 "refused volume (the target must be an absolute path): $spec" ;; esac
  case "$mode" in ''|ro|rw) ;; *) die 4 "refused volume (only :ro or :rw): $spec" ;; esac
  resolved="$(realpath -m -- "$src" 2>/dev/null)" || die 4 "refused volume (cannot resolve the source): $spec"
  case "$resolved" in
    /|/dev|/dev/*|*/docker.sock|/proc|/proc/*|/sys|/sys/*) die 4 "refused volume (source $resolved): $spec" ;;
  esac
  [ "${#roots[@]}" -gt 0 ] || die 4 "refused volume (neither GITHUB_WORKSPACE nor RUNNER_TEMP is set): $spec"
  for root in "${roots[@]}"; do
    case "$resolved" in "$root"|"$root"/*) return 0 ;; esac
  done
  die 4 "refused volume (source $resolved is not under GITHUB_WORKSPACE or RUNNER_TEMP): $spec"
}

check_option() { # NAME VALUE
  [ -n "$2" ] || die 4 "refused option (empty value): $1"
  case "$1" in
    -e|--env|--env-file|-w|--workdir|--name|-u|--user|--cpus|-m|--memory) ;;
    --network)
      case "$2" in none|bridge) ;; *) die 4 "refused option: --network $2 (only none or bridge)" ;; esac ;;
    -v|--volume) check_volume "$2" ;;
    *) die 4 "refused option: $1" ;;
  esac
}

opts=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    --env=*|--env-file=*|--workdir=*|--name=*|--user=*|--cpus=*|--memory=*|--network=*|--volume=*)
      check_option "${1%%=*}" "${1#*=}"
      opts+=("$1")
      shift
      ;;
    -e|--env|--env-file|-w|--workdir|--name|-u|--user|--cpus|-m|--memory|--network|-v|--volume)
      [ "$#" -ge 2 ] || die 2 "option $1 needs a value"
      check_option "$1" "$2"
      opts+=("$1" "$2")
      shift 2
      ;;
    -*) die 4 "refused option: $1" ;;
    *) break ;;
  esac
done
[ "$#" -ge 1 ] || die 2 "no image given"

exec "$DOCKER" run --rm --device "$DEVICE" --group-add "$gid" ${opts[@]+"${opts[@]}"} "$@"
