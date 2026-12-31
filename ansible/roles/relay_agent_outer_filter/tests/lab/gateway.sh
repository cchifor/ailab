# In the virtual machine: an agent VM's port as Proxmox plugs it with its firewall on (tap, firewall bridge, veth pair, the VNet's
# bridge), the committed tables, and first connections with an empty ARP cache. Then the same without the rule in `input`.
# And what such a VM, as root, sends to the host itself in frames that no bridge forwards, with the tables and without @agent_tap.
set -eu
modprobe -a br_netfilter bridge veth nf_tables nf_conntrack nf_conntrack_bridge
sysctl -qw net.ipv4.ip_forward=1
ip link add vmbr0v2 type bridge; ip addr add 192.168.2.4/24 dev vmbr0v2; ip link set vmbr0v2 up
ip netns add lan; ip link add lan0 type veth peer name eth0 netns lan; ip link set lan0 master vmbr0v2 up
ip -n lan link set lo up; ip -n lan link set eth0 up; ip -n lan addr add 192.168.2.1/24 dev eth0; ip -n lan addr add 1.1.1.1/32 dev lo
ip route replace default via 192.168.2.1 dev vmbr0v2
nft -f relay-agent-outer.nft; echo "the committed tables load on $(uname -r), $(nft --version)"
ip link add agentv3 type bridge; ip addr add 10.66.1.1/24 dev agentv3; ip link set agentv3 up; sysctl -qw net.ipv4.conf.agentv3.forwarding=1
v=9180; ip netns add vm; ip link add tap${v}i0 type veth peer name eth0 netns vm
ip link add fwbr${v}i0 type bridge; ip link add fwln${v}i0 type veth peer name fwpr${v}p0
ip link set tap${v}i0 master fwbr${v}i0 up; ip link set fwln${v}i0 master fwbr${v}i0 up; ip link set fwbr${v}i0 up
ip link set fwpr${v}p0 master agentv3 up; bridge link set dev fwpr${v}p0 isolated on
ip -n vm link set lo up; ip -n vm link set eth0 up; ip -n vm addr add 10.66.1.180/24 dev eth0; ip -n vm route add default via 10.66.1.1
ip netns exec lan python3 -c '
import socket
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("1.1.1.1", 443)); s.listen(50)
while True: c, _ = s.accept(); c.send(b"x"); c.close()' &
sleep 3
cat >first.py <<'P'
import socket, subprocess, sys, time
bridge, count, lost, wrong, longest = sys.argv[1], int(sys.argv[2]), 0, 0, 0
for _ in range(count):
    subprocess.run(["ip", "neigh", "flush", "all"], stderr=subprocess.DEVNULL)
    s = socket.socket(); s.settimeout(8); begun = time.monotonic()
    try: s.connect(("1.1.1.1", 443)); s.recv(1); longest = max(longest, time.monotonic() - begun)
    except OSError: lost += 1
    s.close()
    wrong += bridge not in subprocess.run(["ip", "neigh", "show", "10.66.1.1"], capture_output=True, text=True).stdout.split()
print(f"{count} first connections, {lost} lost, {wrong} with another answer for the gateway, the longest {longest:.1f} s")
sys.exit(1 if lost or wrong else 0)
P
cat >group.py <<'P'
# Frames of a VM that is root. The host's stack may take none: nothing at its socket, no answer, no neighbour, and nothing out on the LAN.
import os, select, socket, struct, subprocess, sys, time
def ns(path): f = os.open(path, os.O_RDONLY); os.setns(f, os.CLONE_NEWNET); os.close(f)
def raw(dev): s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3)); s.bind((dev, 3)); return s
def mac(dev): return bytes.fromhex(open(f"/sys/class/net/{dev}/address").read().strip().replace(":", ""))
def out(*argv): return subprocess.run(argv, capture_output=True, text=True).stdout
def add(b): s = sum(struct.unpack(f"!{len(b) // 2}H", b)); s = (s >> 16) + (s & 65535); return struct.pack("!H", ~(s + (s >> 16)) & 65535)
def ip(src, dst, proto, body, part=0):
    h = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(body), 7, part, 64, proto, 0, socket.inet_aton(src), socket.inet_aton(dst)); return h[:10] + add(h) + h[12:] + body
v, home = sys.argv[1], "/proc/self/ns/net"
gateway, wall = mac("agentv3"), mac(f"fwbr{v}i0")
host = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); host.bind(("0.0.0.0", 5405))
keep = os.open(home, os.O_RDONLY); ns("/run/netns/vm"); vm = raw("eth0"); me = vm.getsockname()[4]
os.setns(os.open("/proc/1/ns/net", os.O_RDONLY), os.CLONE_NEWNET); lan = raw("lan0")
udp, ping = struct.pack("!HHHH", 9, 5405, 24, 0) + b"x" * 16, struct.pack("!BBHHH", 8, 0, 0, 7, 1); ping = ping[:2] + add(ping) + ping[4:]
arp = struct.pack("!HHBBH6s4s6s4s", 1, 0x800, 6, 4, 1, me, socket.inet_aton("10.9.8.7"), bytes(6), socket.inet_aton("192.168.2.4"))
own, false, target = "10.66.1.180", "192.168.2.77", "192.168.2.4"
kinds = {"udp": (b"\x08\0", [ip(own, target, 17, udp)]), "udp from a false source": (b"\x08\0", [ip(false, target, 17, udp)]),
         "udp to the gateway": (b"\x08\0", [ip(own, "10.66.1.1", 17, udp)]), "udp to the LAN": (b"\x08\0", [ip(own, "192.168.2.36", 17, udp)]),
         "udp in two fragments": (b"\x08\0", [ip(own, target, 17, udp[:16], 0x2000), ip(own, target, 17, udp[16:], 2)]),
         "udp with VLAN tag 0": (b"\x81\0\0\0\x08\0", [ip(own, target, 17, udp)]), "udp with VLAN tag 5": (b"\x81\0\0\5\x08\0", [ip(own, target, 17, udp)]),
         "ping": (b"\x08\0", [ip(own, target, 1, ping)]), "arp from a false address": (b"\x08\6", [arp])}
group = {f"01:80:c2:00:00:{n:02x}": bytes.fromhex("0180c20000") + bytes([n]) for n in (0, 2, 3, 13, 14, 15)}
passed = 0
for name, to in {"the gateway's": gateway, "the firewall bridge's": wall, "every device's": b"\xff" * 6, **group}.items():
    for kind, (head, bodies) in kinds.items():
        while select.select([vm, lan, host], [], [], 0)[0]: [s.recv(4096) for s in select.select([vm, lan, host], [], [], 0)[0]]
        for body in bodies: vm.send((to + me + head + body).ljust(60, b"\0"))
        end, got = time.monotonic() + 0.15, set()
        while (left := end - time.monotonic()) > 0:
            for s in select.select([vm, lan, host], [], [], left)[0]:
                frame, sender = s.recvfrom(4096)
                if s is host: got.add("AT THE HOST'S SOCKET")
                elif sender[2] == 4 and s is vm: continue
                elif s is vm and (frame[12:14] == b"\x08\0" or frame[12:14] == b"\x08\6" and frame[20:22] == b"\0\2"): got.add("ANSWERED")
                elif s is lan and udp[8:] in frame and socket.inet_aton("192.168.2.36") in frame: got.add("ON THE LAN")
        if got: passed += 1; print(f"  {kind}, to {name} MAC address: {', '.join(sorted(got))}")
for n in range(3000): vm.send((group["01:80:c2:00:00:0e"] + me + b"\x08\6" + arp[:14] + struct.pack("!I", 0x0A090000 + n) + arp[18:]).ljust(60, b"\0"))
known = len(out("ip", "-4", "neigh", "show", "dev", f"tap{v}i0", "nud", "all").splitlines())
print(f"{passed} of {len(kinds) * (3 + len(group))} kinds of frames got through; {known} made-up neighbours in the host's table"); sys.exit(1 if passed or known else 0)
P
mac=$(cat /sys/class/net/agentv3/address); bad=0; lost=0; through=0; open=0
frames() { # frames: what gets to the host, in both settings that decide it. rp_filter 0 alone: another value drops some of it by itself
  for d in all default fwbr${v}i0 tap${v}i0; do sysctl -qw net.ipv4.conf.$d.rp_filter=0; done
  for nf in 0 1; do sysctl -qw net.bridge.bridge-nf-call-iptables=$nf; echo "bridge-nf-call-iptables $nf"; python3 group.py $v || through=$((through + 1)); done; }
all() { # all <count>: every setting a host may have of the two that decide who answers
  for nf in 0 1; do for rp in 0 1 2; do
    sysctl -qw net.bridge.bridge-nf-call-iptables=$nf; for d in all default fwbr${v}i0; do sysctl -qw net.ipv4.conf.$d.rp_filter=$rp; done
    printf 'bridge-nf-call-iptables %s, rp_filter %s: ' $nf $rp; ip netns exec vm python3 first.py "$mac" "$1" || lost=$((lost + 1))
  done; done; }
echo "== with the committed tables"; all 40; bad=$lost; lost=0
echo "== frames to the host itself, with the committed tables"; frames; open=$through; through=0
nft list table inet relay_agent_outer | grep 'iifname @agent_tap counter'; nft list table arp relay_agent_arp | grep counter
nft flush set inet relay_agent_outer agent_tap; nft flush set arp relay_agent_arp agent_tap
echo "== the same with no device in @agent_tap"; frames
nft flush chain bridge relay_agent_ports input
echo "== without the rule in the chain input"; all 8
[ $bad = 0 ] && [ $lost != 0 ] && echo "OK: the rule is needed in $lost of 6 settings, and with it nothing is lost" || { echo "FAILED: $bad settings lose with the rule, $lost without it"; exit 1; }
[ $open = 0 ] && [ $through = 2 ] && echo "OK: no frame of the VM gets to the host itself, and without @agent_tap some do" || { echo "FAILED: frames get through in $open of 2 settings with the tables, in $through without @agent_tap"; exit 1; }
