# What the test of scripts/relay_agent_host_run.py needs: an sshd to log in to, and git.
FROM debian:13@sha256:db311a288aef4e4e0a3c2c1de9a948150774c7a16ac449fc117c899faff8902c
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  openssh-server openssh-client git python3 python3-yaml procps && rm -f /etc/ssh/ssh_host_*
# Debian brings an empty one. The test writes there, and does not start where root has a directory of that name already.
RUN rmdir /root/.ssh
