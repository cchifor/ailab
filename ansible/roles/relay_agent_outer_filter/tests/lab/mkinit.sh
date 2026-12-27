# In the image: an initramfs that mounts the container's own root as the virtual machine's, with a layer in memory on top.
set -eu
K=$(ls /lib/modules | sort -V | tail -1); T=$(mktemp -d); mkdir -p $T/bin $T/m $T/proc $T/sys $T/dev $T/lower $T/rw $T/new
cp /bin/busybox $T/bin/busybox; : > $T/order
for m in virtio_pci 9pnet_virtio 9p overlay virtio_net; do
  modprobe -S $K --show-depends $m | sed -n 's/^insmod //p' | while read -r f _; do
    n=$(basename "$f" | sed 's/\.ko.*//'); grep -qx "$n" $T/order || { echo "$n" >> $T/order; case "$f" in *.xz) xz -dc "$f";; *.zst) zstd -qdc "$f";; *) cat "$f";; esac > $T/m/$n.ko; }
  done
done
cat > $T/init <<'I'
#!/bin/busybox sh
/bin/busybox --install -s /bin; export PATH=/bin
mount -t proc p /proc; mount -t sysfs s /sys; mount -t devtmpfs d /dev
while read m; do insmod /m/$m.ko || echo "no $m"; done < /order
mount -t 9p -o trans=virtio,version=9p2000.L,ro,msize=262144,cache=loose root /lower || exec sh
mount -t tmpfs -o size=900m t /rw; mkdir /rw/u /rw/w
mount -t overlay -o lowerdir=/lower,upperdir=/rw/u,workdir=/rw/w o /new || exec sh
mount --move /dev /new/dev; umount /proc /sys
exec switch_root /new /lib/systemd/systemd
I
chmod +x $T/init; (cd $T && find . | cpio -o -H newc --quiet | zstd -q -o /usr/local/lab/initrd); cp /boot/vmlinuz-$K /usr/local/lab/vmlinuz; echo "$K"
