#!/bin/sh
# reloader: Caddy does not watch the files it was given, so without this a renewed certificate or a new password
# would count only after the pod restarts. kubernetes/apps/relay-internal-tls/cert-reloader.sh plus the users file.
#
# Each pass (RELOAD_INTERVAL seconds, 60 by default; every 5 s until the first success): hash the mounted files; if the
# hash is new, validate the whole configuration; only a valid one is loaded, and the hash is remembered only then.
# --force: the Caddyfile text is unchanged, only the files are new.
set -u
CONFIG=/etc/caddy/Caddyfile
INTERVAL="${RELOAD_INTERVAL:-60}"
loaded=""
while true; do
	hash=$(cat /certs/tls.crt /certs/tls.key /auth/users 2>/dev/null | sha256sum | cut -d' ' -f1)
	if [ "$hash" != "$loaded" ]; then
		if ! caddy validate --config "$CONFIG" --adapter caddyfile >/dev/null 2>&1; then
			echo '{"reloader":"invalid","detail":"the mounted files do not validate; Caddy keeps what it has"}'
		elif caddy reload --force --config "$CONFIG" --adapter caddyfile --address localhost:2019 >/dev/null 2>&1; then
			loaded="$hash"
			echo '{"reloader":"loaded"}'
		else
			echo '{"reloader":"reload-failed","detail":"admin API not up yet or Caddy refused; retrying"}'
		fi
	fi
	if [ -n "$loaded" ]; then sleep "$INTERVAL"; else sleep 5; fi
done
