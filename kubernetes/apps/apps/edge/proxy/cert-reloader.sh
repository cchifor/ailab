#!/bin/sh
# cert-reloader: the edge-proxy sidecar that reloads Caddy when cert-manager renews one of the
# certificates it serves. Caddy does not watch certificate files, so without this it keeps serving
# the old one until the pod restarts.
#
# CERT_PAIRS lists the pairs as space-separated <certificate>=<directory> (default
# edge-wildcard=/certs): one per registry zone (kubernetes/edge/hostnames.yaml `zones`), each a
# directory mount of a cert-manager Secret, so a renewal swaps tls.crt and tls.key at once through
# the volume's ..data symlink.
#
# Each pass (every RELOAD_INTERVAL seconds, 300 by default; every 10 s until the first success):
#   1. hash every mounted pair;
#   2. if any hash is not the one Caddy is known to have loaded - including on the FIRST pass, so a
#      renewal that landed before this sidecar (re)started is never taken as already loaded -
#      validate the whole config, which loads and pairs every cert and key (a malformed or
#      mismatched pair fails here and is never loaded: Caddy keeps serving what it has, the other
#      pairs included, until the bad one is repaired);
#   3. reload through the localhost admin API, and record the hashes as loaded ONLY after the reload
#      succeeded, so a failure is retried on the next pass.
#
# Metrics, /config/reloader/metrics (Prometheus text; Caddy serves it on :9180 /reloader-metrics):
#   edge_cert_reloads_total, edge_cert_reload_failures_total, edge_cert_invalid_total,
#   edge_cert_reload_last_success_seconds, edge_cert_reloader_heartbeat_seconds (every pass),
#   edge_cert_files_not_loaded{certificate} (1 while that mounted pair differs from what Caddy loaded).
# With cert-manager's own expiry metric these say what Caddy SERVES: the issued certificate is fresh
# (EdgeCertExpiringSoon), the files are what Caddy loaded (EdgeCertNotLoaded), and this loop is alive
# (EdgeCertReloaderStale). Rules: infrastructure/monitoring/edge-proxy-rules.yaml.
set -u
CONFIG="${CADDY_CONFIG:-/etc/caddy/Caddyfile}"
INTERVAL="${RELOAD_INTERVAL:-300}"
PAIRS="${CERT_PAIRS:-edge-wildcard=/certs}"
OUT_DIR=/config/reloader
mkdir -p "$OUT_DIR"

# " <certificate>=<sha256 of its crt+key>" per pair: this pass's (current) and the last reloaded (loaded)
current=""
loaded=""
reloads=0
failures=0
invalid=0
last_success=0

hash_pairs() {
	out=""
	for pair in $PAIRS; do
		out="$out ${pair%%=*}=$(cat "${pair#*=}/tls.crt" "${pair#*=}/tls.key" 2>/dev/null | sha256sum | cut -d' ' -f1)"
	done
	echo "$out"
}

write_metrics() {
	tmp="$OUT_DIR/metrics.tmp"
	{
		echo "# HELP edge_cert_reloads_total Caddy reloads after a certificate change."
		echo "# TYPE edge_cert_reloads_total counter"
		echo "edge_cert_reloads_total $reloads"
		echo "# HELP edge_cert_reload_failures_total Reload attempts that failed (retried next pass)."
		echo "# TYPE edge_cert_reload_failures_total counter"
		echo "edge_cert_reload_failures_total $failures"
		echo "# HELP edge_cert_invalid_total Passes that found an unloadable certificate pair."
		echo "# TYPE edge_cert_invalid_total counter"
		echo "edge_cert_invalid_total $invalid"
		echo "# HELP edge_cert_reload_last_success_seconds Unix time of the last successful reload."
		echo "# TYPE edge_cert_reload_last_success_seconds gauge"
		echo "edge_cert_reload_last_success_seconds $last_success"
		echo "# HELP edge_cert_reloader_heartbeat_seconds Unix time of this loop's last pass."
		echo "# TYPE edge_cert_reloader_heartbeat_seconds gauge"
		echo "edge_cert_reloader_heartbeat_seconds $(date +%s)"
		echo "# HELP edge_cert_files_not_loaded 1 while a mounted certificate pair is not the one Caddy loaded."
		echo "# TYPE edge_cert_files_not_loaded gauge"
		for entry in $current; do
			not_loaded=1
			case " $loaded " in *" $entry "*) not_loaded=0 ;; esac
			echo "edge_cert_files_not_loaded{certificate=\"${entry%%=*}\"} $not_loaded"
		done
	} >"$tmp" && mv "$tmp" "$OUT_DIR/metrics"
}

echo "cert-reloader: watching $PAIRS"
while true; do
	current=$(hash_pairs)
	if [ "$current" != "$loaded" ]; then
		if ! caddy validate --config "$CONFIG" --adapter caddyfile >/dev/null 2>&1; then
			invalid=$((invalid + 1))
			echo "cert-reloader: the mounted pair does not validate; Caddy keeps the certificate it has"
		elif caddy reload --force --config "$CONFIG" --adapter caddyfile --address localhost:2019 >/dev/null 2>&1; then
			loaded="$current"
			reloads=$((reloads + 1))
			last_success=$(date +%s)
			echo "cert-reloader: Caddy loaded$current"
		else
			failures=$((failures + 1))
			echo "cert-reloader: reload failed (admin API not up yet, or Caddy refused); retrying"
		fi
	fi
	write_metrics
	if [ -n "$loaded" ]; then sleep "$INTERVAL"; else sleep 10; fi
done
