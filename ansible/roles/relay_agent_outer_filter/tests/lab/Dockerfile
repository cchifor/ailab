FROM debian:13@sha256:db311a288aef4e4e0a3c2c1de9a948150774c7a16ac449fc117c899faff8902c
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  qemu-system-x86 linux-image-amd64 busybox-static cpio kmod zstd xz-utils systemd systemd-sysv dbus udev \
  nftables iproute2 python3 procps && rm -f /etc/machine-id
COPY mkinit.sh /usr/local/lab/
RUN bash /usr/local/lab/mkinit.sh
COPY boot.sh gateway.sh /usr/local/lab/
ENTRYPOINT ["bash", "/usr/local/lab/boot.sh"]
