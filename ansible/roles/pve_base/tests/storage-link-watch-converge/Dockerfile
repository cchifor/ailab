# Image for ../test-storage-link-watch-converge-docker.sh: Debian trixie (the Proxmox 9 base) with systemd as PID 1,
# iproute2 (a veth pair into a network namespace plays the Thunderbolt link and the NAS, and tc netem plays the
# wedge), iputils-ping (the detector's ping), python3-apt (the apt module in --check, as on the Proxmox hosts), and the
# ansible bundle the repo's converge tests pin (ansible 14.0.0).
FROM debian:trixie
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update -q \
 && apt-get install -y -q --no-install-recommends ca-certificates iproute2 iputils-ping procps kmod \
      python3 python3-apt python3-venv systemd systemd-sysv dbus \
 && python3 -m venv /opt/ansible && /opt/ansible/bin/pip install -q ansible==14.0.0
STOPSIGNAL SIGRTMIN+3
CMD ["/lib/systemd/systemd"]
