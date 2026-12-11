# relay-private-probe.chifor.me -> 10.255.255.254: a public name that resolves to a PRIVATE, unrouted address, on
# purpose. The Relay egress proxy must refuse any listed host whose answer is a private, metadata or cluster address
# (the DNS-rebinding guard). Relay's pod contract (v6, renderer 6) lists this name and asserts the proxy REFUSES it,
# so the guard is tested against the real resolver path: pod -> CoreDNS -> the node's resolver (UniFi) -> Cloudflare.
#
# - 10.255.255.254 is unrouted here: it is outside the LAN, the pod CIDR (10.244.0.0/16) and the service CIDR, so
#   even a broken guard reaches nothing.
# - The name has no LAN override on UniFi, so every resolver gives the same answer.
# - DNS-only (proxied=false): Cloudflare cannot proxy a private address.
# - Remove it only together with the contract check that uses it.
resource "cloudflare_dns_record" "relay_private_probe" {
  zone_id = var.zone_id
  name    = "relay-private-probe.chifor.me"
  type    = "A"
  content = "10.255.255.254"
  ttl     = 300
  proxied = false
}
