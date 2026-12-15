# specpulse.ai (the apex) TXT "google-site-verification=...": Google Search Console's proof that the owner controls
# the domain property specpulse.ai. The owner verified the property and added this record in the Cloudflare dashboard
# by hand (2026-12-15T15:38:45Z); this file declares it, and specpulse-site-verification-import.tf adopts it, so it is
# in the module's state and under review like every other record here.
#
# Google re-checks the record periodically. REMOVING OR CHANGING IT UN-VERIFIES THE PROPERTY: the next check fails
# and the owner loses verified ownership of specpulse.ai in Search Console. Remove it only on the owner's decision.
#
# Not an edge record: the edge registry (dns.tf) holds the hosts the edge serves, here the two proxied tunnel CNAMEs
# specpulse.ai and auth.specpulse.ai. This record serves no host, so it is declared on its own, as registry-dns.tf
# and relay-probe-dns.tf are. Its values are the live record's (read from the API on 2026-12-15), so the import
# plans no update:
# - content as the API returns it, the quotes included, as the dashboard stored it;
# - TTL 3600, DNS-only (a TXT record is never proxied), no comment.
# The no-op was planned with provider 5.30.0. A 5.x release that reads a TXT record's content differently (with or
# without the quotes) would plan an in-place update of `content` here. That is a STOP, not an apply: read the record
# from the API again and match it.
resource "cloudflare_dns_record" "specpulse_google_site_verification" {
  zone_id = local.specpulse_zone_id
  name    = "specpulse.ai"
  type    = "TXT"
  content = "\"google-site-verification=EoslFtDwCSTZ0LNREQtZ7VL8JEateV_npKu1C7E3YTc\""
  ttl     = 3600
  proxied = false
}
