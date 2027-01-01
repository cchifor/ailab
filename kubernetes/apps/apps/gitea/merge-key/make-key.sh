#!/usr/bin/env bash
# Makes the key that signs the forge's merges and puts it into Secret gitea-merge-key (docs/runbooks/gitea-merge-signing.md).
#
# The key is made in memory, and this script writes it to that Secret and nowhere else. Printed: its fingerprint, which is public.
# A SECOND RUN CHANGES NOTHING. The Secret says which number its key has, and only a higher KEY_NUMBER makes another key. A lower
# one (a revert of the pull request that raised it) is said, and is no error: the Job runs every hour, and would fail every
# hour. The API server is asked for metadata only, so a later run does not see the key it leaves alone.
set -euo pipefail
umask 077
account=/var/run/secrets/kubernetes.io/serviceaccount
secret="https://kubernetes.default.svc/api/v1/namespaces/gitea/secrets/gitea-merge-key?pretty=false&fieldManager=gitea-merge-key"
work="$(mktemp -d)" # in memory: merge-key.yaml
export GNUPGHOME="$work/gnupg"

stop() { echo "merge key: $*" >&2; exit 1; }
[[ "$KEY_NUMBER" =~ ^[1-9][0-9]{0,8}$ ]] || stop "KEY_NUMBER is not a number"

{ printf 'Authorization: Bearer '; cat "$account/token"; } >"$work/login" # never an argument
api() { # [more arguments of curl] ; the Secret's metadata goes to $work/answer
  curl -sS --fail --max-time 30 --cacert "$account/ca.crt" -H "@$work/login" -o "$work/answer" \
    -H 'Accept: application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1' "$@" "$secret"
}
value() { sed -n "s|.*\"$1\": *\"\([^\"]*\)\".*|\1|p" "$work/answer"; }

api
have="$(value ailab.io/merge-key-number)"
[[ "${have:-0}" =~ ^[0-9]{1,9}$ ]] || stop "the number in the Secret is not a number"
if [ "${have:-0}" -ge "$KEY_NUMBER" ]; then
  echo "merge key $have stays: $(value ailab.io/merge-key-fingerprint)"
  [ "$have" -eq "$KEY_NUMBER" ] || echo "Git says key $KEY_NUMBER, and the number never goes down: raise KEY_NUMBER above $have for another key"
  exit 0
fi

# No expiry: every merge on the forge would fail with an expired key. No subkey: a reader that pins the key pins one.
mkdir "$GNUPGHOME"
gpg --batch --quiet --pinentry-mode loopback --passphrase '' --quick-generate-key \
  "git.chifor.me merges, key $KEY_NUMBER <merges-$KEY_NUMBER@git.chifor.me>" ed25519 sign never
fingerprint="$(gpg --batch --with-colons --list-secret-keys | awk -F: '$1 == "fpr" { print $10; exit }')"
[[ "$fingerprint" =~ ^[0-9A-F]{40}$ ]] || stop "gpg made no key"
gpg --batch --quiet --pinentry-mode loopback --passphrase '' --armor --export-secret-keys "$fingerprint" >"$work/private.asc"
grep -q 'BEGIN PGP PRIVATE KEY BLOCK' "$work/private.asc" || stop "gpg gave no private half"

# resourceVersion: the API server refuses this when somebody else changed the Secret in between.
{
  printf '{"metadata":{"resourceVersion":"%s","annotations":{"ailab.io/merge-key-number":"%s","ailab.io/merge-key-fingerprint":"%s"}},' \
    "$(value resourceVersion)" "$KEY_NUMBER" "$fingerprint"
  printf '"data":{"fingerprint":"%s","private.asc":"' "$(printf %s "$fingerprint" | base64 -w 0)"
  base64 -w 0 "$work/private.asc"
  printf '"}}'
} >"$work/patch"
api -X PATCH -H 'Content-Type: application/merge-patch+json' --data-binary "@$work/patch"
[ "$(value ailab.io/merge-key-fingerprint)" = "$fingerprint" ] || stop "the Secret does not have the new key"
echo "merge key $KEY_NUMBER made: $fingerprint"
