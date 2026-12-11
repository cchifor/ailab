# ADR 0045: A dedicated SearXNG for Relay agents, queried only by the Relay hub

**Status:** ACCEPTED (2026-12-11), owner-directed. The owner asked for open-web search for Relay's Kubernetes
agents, "taking into account that there is a search service available in ailab". They chose a dedicated instance
for Relay, queried by the hub on the agent's behalf, with the query text kept in Relay's Activity. Design and review
trail: dev-worker-4's `design-agent-web-access.md` (v4, cross-reviewed by Codex and Opus), D5 and R4.

**Related:** ADR 0023 (dsh's SearXNG, shared with the strive platform). It named a separate instance as the answer
once a consumer needs its own accounting, and this is that case. ADR 0006 (Cilium enforces NetworkPolicy here).

## Context

- Relay agents on ailab-k8s-* had no search at all. Their egress proxy allows CONNECT to listed `host:443` names
  only, and dsh's SearXNG (`searxng.dsh.svc:8080`, plain HTTP, a ClusterIP) is neither.
- SearXNG has no authentication. Callers are admitted by pod identity in a NetworkPolicy, and both instances run with
  the limiter off.
- An agent runs model-authored code, so a rate cap inside the agent's own tool protects nothing: the agent can call
  the service directly. Budgets must be enforced by a trusted party that knows which agent is asking.
- The Relay hub is that party. Every agent harness holds a grant-scoped bus key and `RELAY_URL`. The hub runs in the
  same cluster (Deployment `relay`, namespace `relay`, pod label `app=relay`, the only pod there with it).
- Every SearXNG instance here searches from the estate's one residential IP. An engine CAPTCHA or ban is per IP
  upstream, and per instance in SearXNG's own suspension state.

## Decision

1. **A second SearXNG**, `searxng.relay-search.svc.cluster.local:8080`, in namespace `relay-search`
   (`kubernetes/apps/apps/relay-search/`). It uses the same pinned image and settings style as dsh's.
2. **Its only client is the hub.** `searxng-allow` admits ONE peer: namespace `relay` AND `app=relay`, on 8080. No
   agent slot, egress proxy or other namespace reaches it. The hub's half is the separate policy
   `relay-hub-search-egress` in namespace `relay`, one more egress destination, because NetworkPolicies are
   additive. The hub's own policy (`apps/relay/network-policy.yaml`) and `relay.yaml` are unchanged.
3. **The hub enforces the budgets.** Its search route accepts only worker bus keys and derives the agent, slot and
   environment server-side. It checks the slot's search switch and the per-agent, per-slot, per-environment and
   global budgets before it calls SearXNG, counting durably from its query log, and records each query in Activity.
   That is Relay's side (design W1). This instance only answers.
4. **Engine fan-out: brave, duckduckgo, bing only** (`use_default_settings.engines.keep_only`). The reasons:
   - google is left to dsh and strive, which rely on it from the same IP;
   - wikipedia and wikidata need a `contact_url` sent to Wikimedia on every request, and this instance identifies
     nothing about the estate;
   - mojeek is inactive upstream (a proof-of-work CAPTCHA);
   - startpage is behind Anubis.
   Measured on 2026-12-11 with this image from this IP: exactly those three engines load, and JSON queries return
   44–46 results in under a second.
5. **Egress:** DNS, then 443 to public addresses only. RFC1918, link-local, loopback, CGNAT (100.64.0.0/10, overlays
   such as NetBird) and multicast are excluded; dsh's instance excludes the first three. No limiter, no page-fetch
   surface (`image_proxy: false`), and `json` is the only output format: an HTML search answers 403.
6. **Settings** live in `relay-search/settings.yml`, and a `configMapGenerator` builds the hash-suffixed ConfigMap
   from it. The init container copies the settings only at pod start, so the renamed ConfigMap is what rolls the pod
   on an edit. dsh's instance uses a fixed-name ConfigMap, so a settings edit there needs a manual rollout.

## Consequences

- A burst of agent searches cannot suspend dsh's or strive's engines in their SearXNG, or queue their requests. It CAN
  still earn the shared IP a CAPTCHA upstream. **The hub's global budget is the real protection**: keep its default
  conservative and alert near the cap.
- Search queries leave the estate to brave, duckduckgo and bing. This instance logs no queries (`debug: false`).
  Relay's Activity keeps the query text with the agent's identity (owner decision); its retention is Relay's.
- Capacity is 4 concurrent requests (uwsgi 2 workers x 2 threads). Raise it only together with the hub's global
  budget.
- **Until the hub's search route ships**, the instance is inert: nothing calls it.
- **Remove** by deleting `apps/relay-search` (both policies go with it) once the hub no longer calls it.
- **Verification:** `scripts/tests/test_relay_search_searxng.py` pins both policies, the engine list, the JSON-only
  format, the generated settings and the restricted pod. Live:
  - `kubectl -n relay-search get pods` shows `searxng` 1/1;
  - from the hub pod, `GET http://searxng.relay-search.svc.cluster.local:8080/healthz` answers 200;
  - from any other pod the same request times out.
