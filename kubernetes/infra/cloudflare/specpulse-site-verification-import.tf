# Adopt the specpulse.ai Google site-verification TXT (specpulse-site-verification.tf): the owner made it in the
# dashboard on 2026-12-15, so it is imported, not created. The id is the record's, read from the API on 2026-12-15.
# It stays after the adoption (README.md, DNS): once the record is in state this block is a no-op, and a state
# rebuilt from scratch adopts the live record again instead of planning a second one. In its own *-import.tf file:
# the guard test (scripts/tests/cloudflare_dns_guards.py) plans the module with a mocked provider, which cannot
# import, and leaves these files out.
import {
  to = cloudflare_dns_record.specpulse_google_site_verification
  id = "${local.specpulse_zone_id}/4b3e2ca777be700354fc95ac1b10325f"
}
