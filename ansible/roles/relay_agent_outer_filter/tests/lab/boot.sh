# The entry of the container: boot a virtual machine from the container's own root (mkinit.sh), and run gateway.sh in it as root.
# Its last line says how it ended; this script ends the same way.
set -eu
mkdir -p /lab/run /etc/systemd/system/multi-user.target.wants
cp /usr/local/lab/gateway.sh /lab/relay-agent-outer.nft /lab/run/
cat > /etc/systemd/system/lab.service <<'U'
[Unit]
After=multi-user.target
[Service]
Type=oneshot
WorkingDirectory=/lab/run
ExecStart=/bin/bash /lab/run/gateway.sh
ExecStopPost=/bin/sh -c 'echo LAB END $EXIT_STATUS; sync; systemctl poweroff -ff'
StandardOutput=tty
StandardError=tty
TTYPath=/dev/ttyS1
TimeoutStartSec=0
U
ln -sf ../lab.service /etc/systemd/system/multi-user.target.wants/lab.service
timeout "${LAB_S:-900}" qemu-system-x86_64 -enable-kvm -cpu host -m 2048 -smp 1 -nographic -no-reboot \
  -kernel /usr/local/lab/vmlinuz -initrd /usr/local/lab/initrd \
  -append "console=ttyS0 quiet systemd.show_status=0 systemd.hostname=ai-node3 net.ifnames=0" \
  -virtfs local,path=/,mount_tag=root,security_model=none,readonly=on,multidevs=remap \
  -nic none -serial file:/tmp/console.log -serial stdio -monitor none </dev/null | tee /tmp/lab.log
tr -d '\r' </tmp/lab.log | grep -qx "LAB END 0"
