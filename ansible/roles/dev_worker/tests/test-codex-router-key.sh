#!/usr/bin/env bash
# Drives the real codex-router-key template (rendered with sed: its only Jinja is plain variables)
# against a fake `cred`: the key comes from the vault, the last good value is cached 0600 and used
# when the vault cannot be read, nothing but the key ever reaches stdout, and with neither the
# helper fails with a message on stderr. Then the file variant (codex-router-key-file.j2, the operator
# VM's): the key comes from a rendered file, uncached. CI: .gitea/workflows/dev-worker-scripts.yaml.
set -euo pipefail
ROLE="$(cd "$(dirname "$0")/.." && pwd)"
work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
fails=0
bad() { echo "FAIL: $*" >&2; fails=$((fails + 1)); }

sed -e 's/{{ dev_worker_codex_router_key_field }}/llm_router_codex_key/g' \
    -e 's/{{ dev_worker_codex_router_provider }}/llm-router/g' \
    -e 's#{{ dev_worker_codex_router_base_url }}#https://router.example/v1#g' \
    "$ROLE/templates/codex-router-key.j2" > "$work/codex-router-key"
chmod +x "$work/codex-router-key"
if grep -q '{{' "$work/codex-router-key"; then bad "template has Jinja this test does not render"; fi

# The fake cred: prints $FAKE_VALUE for exactly `get <this host> llm_router_codex_key`, else fails.
cat > "$work/cred" <<'SH'
#!/bin/sh
[ "$1" = get ] && [ "$2" = "$(hostname -s)" ] && [ "$3" = llm_router_codex_key ] && [ -n "${FAKE_VALUE:-}" ] || exit 1
printf '%s' "$FAKE_VALUE"
SH
chmod +x "$work/cred"
export HOME="$work/home" CODEX_ROUTER_CRED="$work/cred"
mkdir -p "$HOME"
cache="$HOME/.config/llm-router/codex.key"
run() { "$work/codex-router-key" 2>"$work/err"; }

out="$(FAKE_VALUE=lrk_first run)" || bad "vault read failed"
[ "$out" = lrk_first ] || bad "stdout is not exactly the key: '$out'"
[ "$(cat "$cache")" = lrk_first ] || bad "the key was not cached"
[ "$(stat -c %a "$cache")" = 600 ] || bad "cache mode is $(stat -c %a "$cache"), not 600"
[ "$(stat -c %a "${cache%/*}")" = 700 ] || bad "cache dir mode is $(stat -c %a "${cache%/*}"), not 700"

out="$(FAKE_VALUE=lrk_rotated run)" || bad "vault read failed after rotation"
[ "$out" = lrk_rotated ] && [ "$(cat "$cache")" = lrk_rotated ] || bad "a rotated key did not replace the cache"

out="$(FAKE_VALUE= run)" || bad "vault down with a cache: exit $?"
[ "$out" = lrk_rotated ] || bad "vault down: the cached key was not used ('$out')"
grep -q "using the cached key" "$work/err" || bad "the cached fallback must say so on stderr"

# CODEX_ROUTER_NO_CACHE=1 (the validator): a live read or nothing, even with a cache present.
if out="$(CODEX_ROUTER_NO_CACHE=1 FAKE_VALUE= run)"; then bad "NO_CACHE with the vault down must fail"; fi
[ -z "$out" ] || bad "NO_CACHE failure printed to stdout: '$out'"
out="$(CODEX_ROUTER_NO_CACHE=1 FAKE_VALUE=lrk_rotated run)" || bad "NO_CACHE with the vault up must succeed"
[ "$out" = lrk_rotated ] || bad "NO_CACHE live read printed '$out'"

rm -f "$cache"
if out="$(FAKE_VALUE= run)"; then bad "vault down without a cache must fail"; fi
[ -z "$out" ] || bad "a failure printed to stdout: '$out'"
grep -q "no router key" "$work/err" || bad "a failure must say why on stderr"
ls "${cache%/*}" | grep -q tmp && bad "a temp file was left behind"

# The file helper (codex-router-key-file.j2, dev_worker_codex_router_key_file set: the operator VM): the key comes
# from the file the host's bao agent renders (one trailing newline, as admin-token.ctmpl.j2 writes it), exactly the
# key reaches stdout, nothing is cached, and a missing, empty or unreadable file fails with a message on stderr.
sed -e 's/{{ dev_worker_codex_router_provider }}/llm-router/g' \
    -e 's#{{ dev_worker_codex_router_base_url }}#https://router.example/v1#g' \
    -e 's#{{ dev_worker_codex_router_key_file }}#/var/lib/ailab-admin/llm-router-key#g' \
    "$ROLE/templates/codex-router-key-file.j2" > "$work/codex-router-key-file"
chmod +x "$work/codex-router-key-file"
if grep -q '{{' "$work/codex-router-key-file"; then bad "the file template has Jinja this test does not render"; fi
grep -q 'file="${CODEX_ROUTER_KEY_FILE:-/var/lib/ailab-admin/llm-router-key}"' "$work/codex-router-key-file" ||
  bad "the file helper does not default to the rendered key file"
grep -qw cred "$ROLE/templates/codex-router-key-file.j2" && bad "the file helper must not call cred (the operator VM has none)"
# HOME was redirected to $work/home above. Refuse to delete anything if that ever stops being so.
case "$HOME" in "$work"/*) ;; *) echo "FAIL: HOME is not under the temp dir, not deleting: '$HOME'" >&2; exit 1 ;; esac
rm -rf "$HOME/.config/llm-router"
keyfile="$work/llm-router-key"
runf() { CODEX_ROUTER_KEY_FILE="$keyfile" "$work/codex-router-key-file" 2>"$work/err"; }
printf 'lrk_fromfile\n' > "$keyfile"
out="$(runf)" || bad "file helper: a rendered key file failed"
[ "$out" = lrk_fromfile ] || bad "file helper: stdout is not exactly the key: '$out'"
[ "$(runf | od -An -c | tr -d ' \n')" = lrk_fromfile ] || bad "file helper: stdout carries more than the key (a newline?)"
[ -s "$work/err" ] && bad "file helper: a good read wrote to stderr"
[ -e "$HOME/.config/llm-router" ] && bad "file helper: it cached the key"
printf 'lrk_rotated2\n' > "$keyfile"
[ "$(runf)" = lrk_rotated2 ] || bad "file helper: a re-rendered key was not picked up"
: > "$keyfile"
if out="$(runf)"; then bad "file helper: an empty file must fail"; fi
[ -z "$out" ] || bad "file helper: an empty-file failure printed to stdout: '$out'"
grep -q "no router key" "$work/err" || bad "file helper: a failure must say why on stderr"
rm -f "$keyfile"
if out="$(runf)"; then bad "file helper: a missing file must fail"; fi
[ -z "$out" ] || bad "file helper: a missing-file failure printed to stdout: '$out'"
grep -q "llm-router-key' is missing" "$work/err" || bad "file helper: the failure must name the file"

if [ "$fails" -gt 0 ]; then echo "$fails failure(s)" >&2; exit 1; fi
echo "codex-router-key: all checks passed"
