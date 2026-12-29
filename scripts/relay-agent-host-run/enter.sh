#!/bin/sh
# How scripts/relay_agent_host_run.py starts in its container (compose.yaml in this directory). What this makes is in the container's
# home directory, which is in memory and is gone with the container.
set -eu
umask 077
# What fails here is a refusal: 1 would be the bootstrap script's word for a difference. The program has its own end, and this one no more.
trap 'echo "REFUSED: the container could not be made ready, for the reason above. Nothing was sent to a host" >&2; exit 2' EXIT

# The checkout is read-only, and the program fetches main. So it gets a repository of its own, empty until then. The program and the
# files of this directory are copied beside it, and the program compares each of them with the commit before it connects to a host.
own=$HOME/ailab
git init --quiet --initial-branch=main "$own"
mkdir "$own/scripts"
cp -R /checkout/scripts/relay_agent_host_run.py /checkout/scripts/relay_agent_host_run.known_hosts \
  /checkout/scripts/relay-agent-host-run "$own/scripts/"

# A file that Windows lends to a container is open to everybody there. ssh refuses a key like that when it belongs to the user who runs
# ssh, and whose it is depends on how the file is lent. The copy is right in every case. `archive` has no key.
if [ -e /login/id_ed25519 ]; then
  mkdir "$HOME/.ssh"
  install -m 0600 /login/id_ed25519 "$HOME/.ssh/id_ed25519"
fi

exec python3 "$own/scripts/relay_agent_host_run.py" "$@"
