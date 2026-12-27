#!/bin/sh
# Is there a complete offline set of hosted SpecPulse that was captured less than 24 hours before the window begins?
# The evidence is the bucket `specpulse-backups` itself: a set is a directory named by the time its capture began, and its
# marker COMPLETE is uploaded last (docs/runbooks/specpulse-hosted.md, "Offline backup"). A set that is not uploaded is not
# seen. It reads with the read-only key of rclone-specpulse-cronjob.yaml, and writes nowhere.
# The last line, also the termination message: OFFLINE_SET_OK .. or OFFLINE_SET_FAILED <why>.
set -eu
umask 077
TMP="${TMP:-/tmp}"
SRC="${SP_SRC:-spsrc:specpulse-backups}"
READER="${SP_READER:-/etc/specpulse-reader}"
CA="${SP_CA:-/etc/ssl/versitygw/ca.pem}"
MAX_AGE=86400 # before the window's start
WINDOW=10800  # its length: a start that is longer ago is an old one, left in the file

end() { # end <exit code> <line>
  echo "$2"
  echo "$2" > "${SP_TERMINATION:-/dev/termination-log}" 2> /dev/null || true
  exit "$1"
}
no() { end 1 "OFFLINE_SET_FAILED $1"; }

seconds() { # seconds <YYYYMMDDTHHMMSSZ>: since 1970, and nothing for what is no time
  echo "$1" | awk '
    !/^[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z$/ { exit }
    { y = substr($0, 1, 4) + 0; m = substr($0, 5, 2) + 0; d = substr($0, 7, 2) + 0
      H = substr($0, 10, 2) + 0; M = substr($0, 12, 2) + 0; S = substr($0, 14, 2) + 0
      if (m < 1 || m > 12 || d < 1 || d > 31 || H > 23 || M > 59 || S > 59) exit
      if (m <= 2) { y--; m += 12 }
      days = 365 * y + int(y / 4) - int(y / 100) + int(y / 400) + int((153 * (m - 3) + 2) / 5) + d - 1 - 719468
      printf "%d\n", days * 86400 + H * 3600 + M * 60 + S }'
}

start="$(seconds "${WINDOW_START:-}")"
[ -n "$start" ] || no "WINDOW_START is not a time as 20260101T200000Z"
now="$(date -u +%s)"
[ $((now - start)) -le "$WINDOW" ] || no "the window of $WINDOW_START is over"

: > "$TMP/rclone.conf"
if [ -f "$READER/access_key_id" ]; then # the key comes from files and goes into a file in memory, never into an argument
  {
    printf '[spsrc]\ntype = s3\nprovider = Other\nregion = us-east-1\nforce_path_style = true\n'
    printf 'endpoint = https://192.168.1.225:7070\n' # as rclone-specpulse-cronjob.yaml; its certificate is checked
    printf 'access_key_id = %s\n' "$(cat "$READER/access_key_id")"
    printf 'secret_access_key = %s\n' "$(cat "$READER/secret_access_key")"
  } >> "$TMP/rclone.conf"
  export RCLONE_CA_CERT="$CA"
fi
export RCLONE_CONFIG="$TMP/rclone.conf"
rclone lsf "$SRC" --files-only -R --format ps --separator ';' > "$TMP/list" || no "the bucket cannot be listed"

# The newest directory that holds the marker and the four parts, each of them once and none of them empty.
newest="$(awk -F'[/;]' '
  NF == 3 && $1 ~ /^[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z$/ {
    if ($2 == "COMPLETE") marker[$1] = 1
    else if ($2 ~ /^(control|customers|manifest|pg)\.age$/ && $3 + 0 > 0) parts[$1]++ }
  END { for (s in marker) if (parts[s] == 4 && s > best) best = s; print best }' "$TMP/list")"
[ -n "$newest" ] || no "there is no complete offline set"
taken="$(seconds "$newest")"
[ -n "$taken" ] || no "the newest set, $newest, is named by no time"
[ "$taken" -le $((now + 300)) ] || no "the newest set, $newest, is in the future"
age=$((start - taken))
[ "$age" -le "$MAX_AGE" ] || no "the newest set, $newest, was captured $((age / 3600)) h before the window of $WINDOW_START, over 24 h"
end 0 "OFFLINE_SET_OK set=$newest window=$WINDOW_START"
