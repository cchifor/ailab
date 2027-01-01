#!/bin/sh
# cert-reloader: the edge-proxy sidecar that keeps Caddy serving the certificates cert-manager issues. Caddy does
# not watch certificate files, so without this it keeps serving the old one until the pod restarts.
#
# CERT_PAIRS lists the pairs as space-separated <certificate>=<directory> (default edge-wildcard=/certs): one per
# registry zone (kubernetes/edge/hostnames.yaml `zones`), each a directory mount of a cert-manager Secret, so a
# renewal swaps tls.crt and tls.key at once through the volume's ..data symlink.
#
# Two kinds of pair (ADR 0040, amendment 2026-12-14; docs/standards/edge-ingress.md, section 6):
#   - the BASE pair (BASE_CERTIFICATE, edge-wildcard: *.chifor.me). The Caddyfile reads it from its mount, as it
#     always has; its Secret is required, and what Caddy has loaded is its last known good copy. A new base pair is
#     loaded only if it loads, pairs, and covers every name of the base site (the Caddyfile's `# base-names:` line,
#     every default-zone host): a valid pair for another domain is refused, and Caddy keeps the pair it has. (A pod
#     that STARTS on such a pair serves it from the start, as before: Caddy reads the mount itself; cert-probe's
#     per-name check is what catches that.)
#   - every OTHER pair (specpulse-ai, sandbox-c1). Caddy never reads its mount, which is optional (the Secret may not exist
#     yet). Its site is a file of its own, $SITES_SRC/site-<certificate>.caddy, that reads
#     $STAGED_DIR/<certificate>.pem; the Caddyfile imports $STAGED_DIR/sites/*.caddy. This loop validates such a
#     pair ON ITS OWN: it loads and pairs, and it covers EVERY name the zone's site serves (a valid pair for the
#     wrong names is refused like a broken one). It stages exactly the bytes it validated (one file, renamed into
#     place: never half a pair), and only then activates the site, by writing a one-line pointer into
#     $STAGED_DIR/sites. A pair that is missing or does not validate is never staged: the last staged copy stays
#     served, or, before the first good one, the site stays inactive and the catch-all site answers its names with
#     the base pair and a 404.
# So a missing, stuck or broken pair in one zone never holds back the base pair: each pair is judged alone, and
# the config Caddy reloads reads only the base mount and copies that have already validated. (A broken base pair
# does hold back every reload, since the reload would read it; Caddy keeps what it has, as before.)
#
# Each pass (every RELOAD_INTERVAL seconds, 300 by default; every 2 s until the first success):
#   1. snapshot every mounted pair (the certificate, then the key, into one file) and hash the snapshot;
#   2. validate alone each pair whose hash is not the one Caddy loaded (base) or the one staged (other), with a
#      minimal config that loads and pairs only that certificate and key; for the other pairs, also check that the
#      certificate covers every name of the zone's site (names_ok); stage the other pairs that pass;
#   3. if what Caddy would now load differs from what it is known to have loaded - including on the FIRST pass,
#      so a renewal that landed before this sidecar (re)started is never taken as already loaded - validate the
#      whole config (with the import of any site about to be activated appended), activate those sites, and
#      reload through the localhost admin API. The hashes are recorded as loaded ONLY after the reload succeeded,
#      so a failure is retried on the next pass.
#
# Metrics, /config/reloader/metrics (Prometheus text; Caddy serves it on :9180 /reloader-metrics):
#   edge_cert_reloads_total, edge_cert_reload_failures_total, edge_cert_invalid_total (passes that found a
#   mounted pair that does not load; an absent optional Secret is not counted), edge_cert_reload_last_success_seconds,
#   edge_cert_reloader_heartbeat_seconds (every pass), edge_cert_files_not_loaded{certificate} (1 while that
#   mounted pair, an absent one included, is not the one Caddy loaded).
# With cert-manager's own expiry metric these say what Caddy SERVES: the issued certificate is fresh
# (EdgeCertExpiringSoon), the files are what Caddy loaded (EdgeCertNotLoaded), and this loop is alive
# (EdgeCertReloaderStale). Rules: infrastructure/monitoring/edge-proxy-rules.yaml.
set -u
umask 077 # the snapshots and staged copies hold private keys: this uid only (Caddy runs as the same uid)
CONFIG="${CADDY_CONFIG:-/etc/caddy/Caddyfile}"
SITES_SRC="${SITES_SRC:-/etc/caddy}"
INTERVAL="${RELOAD_INTERVAL:-300}"
PAIRS="${CERT_PAIRS:-edge-wildcard=/certs}"
BASE="${BASE_CERTIFICATE:-edge-wildcard}"
STAGED="${STAGED_DIR:-/certs-staged}"
WORK="$STAGED/.work" # outside sites/: Caddy imports nothing from here
VET_TLS="${VET_TLS_ADDRESS:-127.0.0.1:2443}"   # names_ok's throwaway Caddy, localhost only: no port the pod's
VET_HTTP="${VET_HTTP_ADDRESS:-127.0.0.1:2080}" # Caddy listens on (8443, 8444, 8080-8082, 9180, 2019)
OUT_DIR=/config/reloader
mkdir -p "$OUT_DIR" "$STAGED/sites" "$WORK"

# " <certificate>=<hash>" per pair: as Caddy last loaded them (loaded), as this pass would load them (want), and
# as mounted this pass (mounted; "absent" when either file is missing)
loaded=""
want=""
mounted=""
reloads=0
failures=0
invalid=0
last_success=0

entry() { # entry <list> <certificate>: that certificate's hash in the list, or nothing
	for e in $1; do
		if [ "${e%%=*}" = "$2" ]; then
			echo "${e#*=}"
			return
		fi
	done
}

# snapshot <certificate> <directory>: the mounted pair as ONE file, $WORK/<certificate>.pem (a newline between, so
# a certificate file without a final newline still parses); fails when either file cannot be read
snapshot() {
	{ cat "$2/tls.crt" && echo && cat "$2/tls.key"; } >"$WORK/$1.pem" 2>/dev/null
}

# pair_ok <pem>: does Caddy load and pair this certificate and key, alone? (the loader the real config uses)
pair_ok() {
	printf '{\n\tadmin off\n\tauto_https off\n}\nhttps://:8443 {\n\ttls %s %s\n}\n' "$1" "$1" >"$WORK/pair.caddyfile"
	caddy validate --config "$WORK/pair.caddyfile" --adapter caddyfile >/dev/null 2>&1
}

# base_names: the names the base pair must cover, the Caddyfile's `# base-names:` line (render.py writes it: every
# default-zone host; scripts/tests/test_edge_render.py holds it to the registry)
base_names() {
	sed -n 's/^# base-names: //p' "$CONFIG" | head -1
}

# site_names <certificate>: the names the zone's site serves, from its address line, which render.py writes as
# `https://<name>:8443, https://<name>:8443 {`, or :8444 for an App zone's site (the apps listener;
# scripts/tests/test_edge_render.py holds it to that); nothing when
# the site file is missing. A wildcard site's name is the wildcard itself (*.c1.sandbox.chifor.me), so names_ok asks
# for exactly that name: only a certificate carrying that wildcard covers it, not one for a single label under it.
site_names() {
	[ -f "$SITES_SRC/site-$1.caddy" ] || return 0
	sed -n '/^https:\/\/.* {$/{s/ {$//;s/,/ /g;p;q;}' "$SITES_SRC/site-$1.caddy" | tr ' ' '\n' |
		sed -n 's#^https://\([^:/]*\):844[34]$#\1#p'
}

# names_ok <pem> <names>: does the pair's certificate cover EVERY one of the names? Checked the way a
# client checks it, by Go's own TLS verification: a throwaway Caddy (no admin API, localhost only) serves the pair,
# and a reverse proxy beside it fetches one route per name with that name as the server name, trusting only the
# pair's own certificates. Go accepts a leaf that is itself in the trust pool, and still checks the name and the
# validity period; Caddy's server side also refuses a name the certificate does not cover. Sets `uncovered`.
names_ok() {
	uncovered=""
	names=$2
	if [ -z "$names" ]; then
		uncovered=" (no names to check: the site file, or the Caddyfile's base-names line, is missing)"
		return 1
	fi
	vet="$WORK/vet"
	rm -rf "$vet" && mkdir -p "$vet" || return 1
	# no pathname expansion while $names is split below: a site may name a wildcard (*.c1.sandbox.chifor.me), which
	# must stay that literal name, never a file list; restored before returning
	set -f
	sed -n '/-----BEGIN CERTIFICATE-----/,/-----END CERTIFICATE-----/p' "$1" >"$vet/trust.pem"
	{
		printf '{\n\tadmin off\n\tauto_https off\n\tpersist_config off\n\tstorage file_system %s/data\n}\n' "$vet"
		printf 'https://%s {\n\ttls %s %s\n\trespond "covered" 200\n}\n' "$VET_TLS" "$1" "$1"
		printf 'http://%s {\n\trespond /ready "ready" 200\n' "$VET_HTTP"
		i=0
		for n in $names; do
			printf '\thandle /%s {\n\t\treverse_proxy https://%s {\n\t\t\ttransport http {\n' "$i" "$VET_TLS"
			printf '\t\t\t\ttls_server_name %s\n\t\t\t\ttls_trust_pool file %s/trust.pem\n\t\t\t}\n\t\t}\n\t}\n' "$n" "$vet"
			i=$((i + 1))
		done
		printf '}\n'
	} >"$vet/Caddyfile"
	XDG_DATA_HOME="$vet" XDG_CONFIG_HOME="$vet" caddy run --config "$vet/Caddyfile" --adapter caddyfile >/dev/null 2>&1 &
	pid=$!
	t=0
	until wget -q -O /dev/null "http://$VET_HTTP/ready" 2>/dev/null; do
		t=$((t + 1))
		if [ "$t" -gt 100 ] || ! kill -0 "$pid" 2>/dev/null; then
			uncovered=" (the check's own Caddy did not start)"
			break
		fi
		sleep 0.1
	done
	if [ -z "$uncovered" ]; then
		i=0
		for n in $names; do
			[ "$(wget -q -O - "http://$VET_HTTP/$i" 2>/dev/null)" = covered ] || uncovered="$uncovered $n"
			i=$((i + 1))
		done
	fi
	kill "$pid" 2>/dev/null
	wait "$pid" 2>/dev/null
	rm -rf "$vet"
	set +f
	[ -z "$uncovered" ]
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
		for e in $mounted; do
			not_loaded=1
			[ "${e#*=}" = "$(entry "$loaded" "${e%%=*}")" ] && not_loaded=0
			echo "edge_cert_files_not_loaded{certificate=\"${e%%=*}\"} $not_loaded"
		done
	} >"$tmp" && mv "$tmp" "$OUT_DIR/metrics"
}

one_pass() {
	want=""
	mounted=""
	activate=""
	base_ok=1
	for pair in $PAIRS; do
		cert=${pair%%=*}
		dir=${pair#*=}
		m=absent
		snapshot "$cert" "$dir" && m=$(sha256sum "$WORK/$cert.pem" | cut -d' ' -f1)
		mounted="$mounted $cert=$m"
		if [ "$cert" = "$BASE" ]; then
			why=""
			if [ "$m" = "$(entry "$loaded" "$cert")" ]; then
				:
			elif [ "$m" = absent ]; then
				why="is missing"
			elif ! pair_ok "$WORK/$cert.pem"; then
				why="does not load"
			elif ! names_ok "$WORK/$cert.pem" "$(base_names)"; then
				why="does not cover every name of the base site:$uncovered"
			fi
			if [ -z "$why" ]; then
				want="$want $cert=$m"
			else
				invalid=$((invalid + 1))
				base_ok=0
				echo "cert-reloader: the base pair $cert ($dir) $why; nothing is reloaded until it is fixed, and Caddy keeps what it has"
			fi
			rm -f "$WORK/$cert.pem"
			continue
		fi
		s=""
		[ -f "$STAGED/$cert.pem" ] && s=$(sha256sum "$STAGED/$cert.pem" | cut -d' ' -f1)
		if [ "$m" != "$s" ]; then
			kept="its site stays inactive"
			[ -n "$s" ] && kept="the staged copy stays served"
			if [ "$m" = absent ]; then
				echo "cert-reloader: $cert is not mounted (its Secret does not exist yet?); $kept"
			elif ! pair_ok "$WORK/$cert.pem"; then
				invalid=$((invalid + 1))
				echo "cert-reloader: $cert ($dir) does not load; $kept"
			elif ! names_ok "$WORK/$cert.pem" "$(site_names "$cert")"; then
				invalid=$((invalid + 1))
				echo "cert-reloader: $cert ($dir) does not cover every name of its site:$uncovered; $kept"
			elif mv -f "$WORK/$cert.pem" "$STAGED/$cert.pem"; then
				s=$m
				echo "cert-reloader: staged $cert"
			else
				invalid=$((invalid + 1))
				echo "cert-reloader: $cert ($dir) could not be staged; $kept"
			fi
		fi
		rm -f "$WORK/$cert.pem"
		[ -n "$s" ] || continue
		want="$want $cert=$s"
		if [ ! -f "$STAGED/sites/$cert.caddy" ]; then
			if [ -f "$SITES_SRC/site-$cert.caddy" ]; then
				activate="$activate $cert"
			else
				echo "cert-reloader: $cert is staged but $SITES_SRC/site-$cert.caddy does not exist; nothing serves it"
			fi
		fi
	done
	[ "$base_ok" = 1 ] || return 0
	[ "$want" != "$loaded" ] || [ -n "$activate" ] || return 0
	{
		cat "$CONFIG"
		for cert in $activate; do echo "import $SITES_SRC/site-$cert.caddy"; done
	} >"$WORK/candidate.caddyfile"
	if ! caddy validate --config "$WORK/candidate.caddyfile" --adapter caddyfile >/dev/null 2>&1; then
		failures=$((failures + 1))
		echo "cert-reloader: the config${activate:+ with the site of$activate} does not validate; nothing is activated or reloaded"
		return 0
	fi
	for cert in $activate; do
		echo "import $SITES_SRC/site-$cert.caddy" >"$WORK/$cert.pointer" && mv -f "$WORK/$cert.pointer" "$STAGED/sites/$cert.caddy"
		echo "cert-reloader: activated the site of $cert"
	done
	if caddy reload --force --config "$CONFIG" --adapter caddyfile --address localhost:2019 >/dev/null 2>&1; then
		loaded="$want"
		reloads=$((reloads + 1))
		last_success=$(date +%s)
		echo "cert-reloader: Caddy loaded$want"
	else
		failures=$((failures + 1))
		echo "cert-reloader: reload failed (admin API not up yet, or Caddy refused); retrying"
	fi
}

echo "cert-reloader: watching $PAIRS (base $BASE)"
while true; do
	one_pass
	write_metrics
	if [ -n "$loaded" ]; then sleep "$INTERVAL"; else sleep 2; fi
done
