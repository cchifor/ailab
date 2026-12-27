#!/bin/bash
# Is the restored volume what was backed up, and can the product read it? docs/runbooks/specpulse-hosted-postgresql-cutover.md,
# "The rehearsal". $1: the volume, /restored. It is mounted read-only, and nothing here writes to it.
#
# The verdict is about off-the-volume.db, the copy that the backup's hook made and checked: that is the file to restore. It is
# found by its name and by the SHA-256 that the hook took before the upload, so this needs to know no workspace's id. The hook's
# record lies beside the copy and was restored with it; the runbook compares it with the same digest in Velero's log.
# app.db beside it was copied while the site wrote to it and can be torn, so it has to be there and is looked at, and what is
# found in it decides nothing.
# No path is printed: the names of the directories are workspaces' ids. Of a digest, the first 12 characters.
set -uo pipefail
export LC_ALL=C
root=${1:-/restored} name=off-the-volume.db

ended() { printf '%s\n' "$1"; case "$1" in RESTORE_OK*) exit 0 ;; *) exit 1 ;; esac; }
failed() { ended "RESTORE_FAILED $1"; }
bytes() { stat -c %s -- "$1" 2> /dev/null; }
sum() { { sha256sum < "$1"; } 2> /dev/null | cut -d' ' -f1; } # the braces: a file that cannot be opened is the shell's to say

cd -- "$root/workspaces" 2> /dev/null || failed "the volume holds no workspaces: nothing was restored"
found=$(mktemp) || failed "no room in /tmp"
find . -type f -name "$name" -print0 > "$found" 2> /dev/null || failed "a directory of the volume cannot be read"
mapfile -d '' -t copies < "$found"
[ "${#copies[@]}" -gt 0 ] || failed "no checked copy on the volume"

declare -A recorded=()
for one in "${copies[@]}"; do
  if [ -f "$one.sha256" ]; then
    digest=''
    { read -r digest _ < "$one.sha256"; } 2> /dev/null
    [[ "$digest" =~ ^[0-9a-f]{64}$ ]] || failed "a record beside a checked copy holds no digest, or cannot be read"
    recorded[$digest]=1
  fi
done
[ "${#recorded[@]}" -eq 1 ] || failed "${#recorded[@]} digests were recorded before the upload, and not one"
wanted=${!recorded[*]}

same=()
for one in "${copies[@]}"; do if [ "$(sum "$one")" = "$wanted" ]; then same+=("$one"); fi; done
printf 'files with the name of the checked copy: %s, with the recorded digest: %s\n' "${#copies[@]}" "${#same[@]}"
[ "${#same[@]}" -eq 1 ] || failed "${#same[@]} files have the digest ${wanted:0:12} that was taken before the upload, and not one"

cd -- "$(dirname -- "${same[0]}")/.." 2> /dev/null || failed "the directory of the checked copy cannot be read"
copy=before-postgresql/$name
[ -f "$copy" ] && [ "$copy" -ef "$root/workspaces/${same[0]}" ] || failed "the checked copy is not where the hook makes it"
copy_bytes=$(bytes "$copy")
printf 'checked copy: %s bytes, SHA-256 %s\n' "$copy_bytes" "${wanted:0:12}"

[ -s app.db ] || failed "app.db is not beside it"
app_bytes=$(bytes app.db) app_sum=$(sum app.db)
[ -n "$app_bytes" ] && [ -n "$app_sum" ] || failed "app.db cannot be read"
printf 'app.db: %s bytes, SHA-256 %s\n' "$app_bytes" "${app_sum:0:12}"
for one in -wal -shm -journal; do if [ -e "app.db$one" ]; then printf 'app.db%s: %s bytes\n' "$one" "$(bytes "app.db$one")"; fi; done

audit() { specpulse db audit --db "$1" 2>&1 | sed -E 's/([0-9a-f]{12})[0-9a-f]{52}/\1/g'; } # pipefail: its own exit code
echo "--- the product reads the checked copy (its own integrity check included)"
audit "$copy" || failed "the product does not accept the checked copy, see above"
[ "$(sum "$copy")" = "$wanted" ] || failed "the checked copy changed while it was read"

echo "--- the product looks at app.db, which may be torn: for information"
if audit app.db; then app=clean; else app=findings; fi

ended "RESTORE_OK backup=${BACKUP:?} image=${IMAGE:?} copy_bytes=$copy_bytes copy_sha256=${wanted:0:12} audit=clean app_bytes=$app_bytes app_sha256=${app_sum:0:12} app=$app"
