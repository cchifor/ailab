#!/bin/sh
# cert-probe: the edge-proxy sidecar that reads the certificates THIS pod's Caddy actually serves.
# The other certificate alerts see the issued Secret (cert-manager) and the reloader's view of the
# mounted files; neither can see a node whose Secret projection went stale, where Caddy and the
# reloader agree on old files. This probe asks Caddy itself, over TLS on localhost, every
# PROBE_INTERVAL seconds (default 60), once per name in PROBE_SNIS (space-separated registry
# hostnames, one per certificate the listener serves; default PROBE_SNI, else edge-canary.chifor.me).
# A name is probed on the direct listener (8443), or on the port it carries as `<name>:<port>`: an App
# host's name on the apps listener (8444). The metrics' sni label is the name alone.
# A probe succeeds only when the served certificate covers the name it was asked for, so a name
# answered with another zone's certificate (an SNI selection gone wrong) fails too.
#
# Metrics, /config/reloader/probe (Prometheus text; Caddy serves it on :9180 /probe-metrics):
#   edge_cert_served_not_after_seconds{sni}  expiry of the certificate served for sni (absent while it fails)
#   edge_cert_probe_success{sni}             1 when the last probe read a certificate covering sni, else 0
#   edge_cert_probe_heartbeat_seconds        Unix time of the last round of probes
# Alerts EdgeCertServedExpiringSoon and EdgeCertProbeFailing (monitoring/edge-proxy-rules.yaml).
set -u
INTERVAL="${PROBE_INTERVAL:-60}"
SNIS="${PROBE_SNIS:-${PROBE_SNI:-edge-canary.chifor.me}}"
OUT_DIR=/config/reloader
mkdir -p "$OUT_DIR"
NL='
'

while true; do
	success=""
	expiry=""
	for entry in $SNIS; do
		sni=${entry%%:*}
		port=8443
		[ "$sni" = "$entry" ] || port=${entry#*:}
		pem=$(echo | openssl s_client -connect "127.0.0.1:$port" -servername "$sni" 2>/dev/null | openssl x509 2>/dev/null)
		ts=""
		if [ -n "$pem" ] && echo "$pem" | openssl x509 -noout -checkhost "$sni" 2>/dev/null | grep -q " does match "; then
			end=$(echo "$pem" | openssl x509 -noout -enddate -dateopt iso_8601 2>/dev/null | sed -n 's/^notAfter=//p')
			[ -n "$end" ] && ts=$(date -u -d "$(echo "$end" | sed 's/Z$//')" +%s 2>/dev/null)
		fi
		if [ -n "$ts" ]; then
			success="$success${NL}edge_cert_probe_success{sni=\"$sni\"} 1"
			expiry="$expiry${NL}edge_cert_served_not_after_seconds{sni=\"$sni\"} $ts"
		else
			success="$success${NL}edge_cert_probe_success{sni=\"$sni\"} 0"
		fi
	done
	tmp="$OUT_DIR/probe.tmp"
	{
		# each metric family's samples together, after its HELP and TYPE (the exposition format)
		echo "# HELP edge_cert_probe_success 1 when the last probe read a certificate Caddy serves that covers the name."
		echo "# TYPE edge_cert_probe_success gauge"
		echo "${success#"$NL"}"
		if [ -n "$expiry" ]; then
			echo "# HELP edge_cert_served_not_after_seconds Expiry (Unix time) of the certificate Caddy serves for the name."
			echo "# TYPE edge_cert_served_not_after_seconds gauge"
			echo "${expiry#"$NL"}"
		fi
		echo "# HELP edge_cert_probe_heartbeat_seconds Unix time of the last probe."
		echo "# TYPE edge_cert_probe_heartbeat_seconds gauge"
		echo "edge_cert_probe_heartbeat_seconds $(date +%s)"
	} >"$tmp" && mv "$tmp" "$OUT_DIR/probe"
	sleep "$INTERVAL"
done
