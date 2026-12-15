#!/usr/bin/env bash
# Relay archive restore drill (docs/runbooks/relay.md, "Archive restore drill").
#
# Proves that one matched archive set, as Velero holds it, restores into a working hub:
#   capture   a Job from relay-postgres-dump, then a relay-scoped Velero Backup with the daily's template
#             (cluster writes: one Job in relay, one Backup in velero; skipped with --from-backup);
#   restore   Docker only, on this host: Kopia connects READ-ONLY to the relay repository and restores the
#             archive-backup snapshot to a private tmpfs volume, then its network is removed; sha256sum -c; the
#             archive files' owner, mode and mtime; PostgreSQL 17.12 with the bootstrap roles; pg_restore as
#             relay_migrator; counts, grants, RLS; the archive files go to store/ready (uid 1000, 0600, mtime
#             kept); migrate and bootstrap; recovery:fence with a fresh generation; the hub starts networkless
#             with RELAY_AUTH_MODE=local.
#   proven    every archives.json row is still ready after startup recovery and one retention sweep; each
#             Saved work download matches SHA256SUMS and its gunzip SHA-256 equals stream_sha256; a start
#             with a wrong generation stops with the hub's own refusal ("Recovery generation unavailable or
#             unfenced"). Every archive is tried, and a failed download is explained, predicate by predicate of
#             the hub's download route, from the restored copy.
#
# Each step below is its own container. Docker's local driver unmounts a tmpfs volume, dropping its contents,
# when the last container using it exits. So a networkless keeper container holds every tmpfs volume from its
# creation until cleanup (the credentials' keeper goes as soon as Kopia is done).
#
# --self-test runs the restore's container sequence on a tiny local fixture, with no cluster access and no
# network: the keepers and the credential handoff, Kopia's restore (from a local repository holding a fixture set
# volume), the set checks, PostgreSQL with the repository's bootstrap roles, pg_restore and the counts, and the
# store/ready copy. It stops before the hub, which needs a real Relay database. CI runs it
# (scripts/tests/test-relay-rollout-backup.py).
#
# Production is only read, apart from the capture's Job and Backup. Nothing restored leaves this host's tmpfs
# volumes, and every local container, volume and network is removed on exit.
#
# Exit: 0 PROVEN (or the self-test passed), 1 FAILED, 2 INCONCLUSIVE (the hub could not start without the network,
# or stopped without its refusal, or the set is empty), 3 refused before any change (preflight or usage).
set -euo pipefail
export MSYS_NO_PATHCONV=1

usage() {
  cat <<'EOF'
Usage: scripts/relay-archive-restore-drill.sh [--execute] [--from-backup NAME] [--tenant UUID]
       scripts/relay-archive-restore-drill.sh --self-test

  (default)           dry run: read-only preflight, then print the plan; changes nothing
  --execute           run the capture (one Job, one Backup) and the local restore
  --from-backup NAME  skip the capture; restore from an existing Completed Velero Backup
                      (for example last night's velero-daily-<timestamp>); no cluster writes
  --tenant UUID       the tenant whose archives are downloaded (default: the only tenant in the set)
  --self-test         the restore's container sequence on a local fixture; no cluster access, no network

Environment: KUBECTL (default "kubectl --context admin@ai"), DRILL_SUBNET (default 10.251.149.0/24, the
Kopia network; 10.251.x only), DRILL_TMPFS_SIZE (default 16g, the private restore volume). For --self-test,
DRILL_NODE_IMAGE and DRILL_PG_IMAGE (default: the CronJob's pins in kubernetes/apps/apps/relay/backup.yaml).
EOF
}

EXECUTE=0 SELF_TEST=0 FROM_BACKUP="" TENANT=""
while (($#)); do
  case "$1" in
    --execute) EXECUTE=1 ;;
    --self-test) SELF_TEST=1 ;;
    --from-backup) FROM_BACKUP=${2:?--from-backup needs a name}; shift ;;
    --tenant) TENANT=${2:?--tenant needs a UUID}; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 3 ;;
  esac
  shift
done

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
KUBECTL=${KUBECTL:-"kubectl --context admin@ai"}
SUBNET=${DRILL_SUBNET:-10.251.149.0/24}
TMPFS_SIZE=${DRILL_TMPFS_SIZE:-16g}
KOPIA_IMAGE=docker.io/kopia/kopia:0.21.1@sha256:24884f5e9e5f9c19746eddb51fb3449ceb4b6bb0ad6681e145bed53eb2d50125
ID=$(date -u +%Y%m%d%H%M%S)-$((RANDOM % 9000 + 1000))
P=relay-archive-drill-$ID
((SELF_TEST)) && P=relay-archive-drill-selftest-$ID
WORK=$P-work CRED=$P-cred INITDB=$P-initdb NET=$P-net PG=$P-pg HUB=$P-hub FIXTURE_PG=$P-fixture-pg
SET_NAME='^20[0-9]{6}T[0-9]{6}Z-[a-zA-Z0-9-]+$'
UUID_RE='^[0-9a-f]{8}-([0-9a-f]{4}-){3}[0-9a-f]{12}$'
GENERATION=""

say() { printf '%s %s\n' "$(date -u +%H:%M:%SZ)" "$*" >&2; }
fail() { say "FAILED: $*"; exit 1; }
inconclusive() { say "INCONCLUSIVE: $*"; exit 2; }
refuse() { say "REFUSED: $*"; exit 3; }
# Every Velero resource is named with its group: the cluster also serves backups.postgresql.cnpg.io, and a bare
# "backup" resolves to CloudNativePG's (test-relay-backup.py pins this).
# shellcheck disable=SC2086 # KUBECTL is a command with its arguments, split on purpose
k() { $KUBECTL "$@" | tr -d '\r'; }

((SELF_TEST && (EXECUTE || ${#FROM_BACKUP} || ${#TENANT}))) && refuse "--self-test takes no other option"
[[ $SUBNET =~ ^10\.251\.[0-9]{1,3}\.0/24$ ]] || refuse "DRILL_SUBNET must be a 10.251.x.0/24 network"
[[ -z $TENANT || $TENANT =~ $UUID_RE ]] || refuse "--tenant must be a lowercase UUID"
[[ $TMPFS_SIZE =~ ^[1-9][0-9]*[mg]$ ]] || refuse "DRILL_TMPFS_SIZE must look like 16g or 8192m"
tmpfs_bytes=${TMPFS_SIZE%?}
if [[ $TMPFS_SIZE == *g ]]; then tmpfs_bytes=$((tmpfs_bytes * 1024 ** 3)); else tmpfs_bytes=$((tmpfs_bytes * 1024 ** 2)); fi

if ((SELF_TEST)); then
  # ---------------------------------------------------------------- self-test: local only
  pins=$REPO/kubernetes/apps/apps/relay/backup.yaml
  NODE_IMAGE=${DRILL_NODE_IMAGE:-$(grep -m 1 -oE 'docker\.io/library/node:[^ @]+@sha256:[0-9a-f]{64}' "$pins" || true)}
  PG_IMAGE=${DRILL_PG_IMAGE:-$(grep -m 1 -oE 'docker\.io/library/postgres:[^ @]+@sha256:[0-9a-f]{64}' "$pins" || true)}
  for image in "$NODE_IMAGE" "$PG_IMAGE"; do [[ $image == *@sha256:* ]] || refuse "image is not digest-pinned: ${image:-none}"; done
  docker info --format '{{.ServerVersion}}' >/dev/null 2>&1 || refuse "docker is not reachable"
  say "Self-test: node $NODE_IMAGE, postgres $PG_IMAGE, kopia $KOPIA_IMAGE; no cluster access, no network"
else
  # ---------------------------------------------------------------- preflight (read-only)
  say "Preflight (read-only)"
  docker info --format '{{.ServerVersion}}' >/dev/null 2>&1 || refuse "docker is not reachable"
  docker network ls --format '{{.Name}}' | grep -q "^relay-archive-drill-" && refuse "another drill's network exists; remove it first"
  containers=$(k -n relay get cronjob relay-postgres-dump -o jsonpath='{.spec.jobTemplate.spec.template.spec.containers[*].name}')
  [[ $containers == archives ]] || refuse "relay-postgres-dump has no archives container: the matched set is not deployed"
  NODE_IMAGE=$(k -n relay get cronjob relay-postgres-dump -o jsonpath='{.spec.jobTemplate.spec.template.spec.containers[?(@.name=="archives")].image}')
  PG_IMAGE=$(k -n relay get cronjob relay-postgres-dump -o jsonpath='{.spec.jobTemplate.spec.template.spec.initContainers[?(@.name=="database")].image}')
  HUB_IMAGE=$(k -n relay get deploy relay -o jsonpath='{.spec.template.spec.containers[?(@.name=="relay")].image}')
  for image in "$NODE_IMAGE" "$PG_IMAGE" "$HUB_IMAGE"; do [[ $image == *@sha256:* ]] || refuse "image is not digest-pinned: $image"; done
  [[ $(k -n relay get pvc relay-archive-backup -o jsonpath='{.metadata.labels.ailab\.io/velero-skip}') == weekly ]] ||
    refuse "relay-archive-backup is missing or lacks ailab.io/velero-skip=weekly"
  [[ $(k -n relay get pvc relay-agent-archives -o jsonpath='{.metadata.labels.ailab\.io/velero-skip}') == always ]] ||
    refuse "relay-agent-archives lacks ailab.io/velero-skip=always"
  k -n velero get configmap velero-volume-policy -o jsonpath='{.data.volume-policy\.yaml}' | grep -q 'ailab.io/velero-skip: always' ||
    refuse "velero-volume-policy does not skip ailab.io/velero-skip=always"
  bsl_url=$(k -n velero get backupstoragelocations.velero.io default -o jsonpath='{.spec.config.s3Url}')
  BUCKET=$(k -n velero get backupstoragelocations.velero.io default -o jsonpath='{.spec.objectStorage.bucket}')
  REGION=$(k -n velero get backupstoragelocations.velero.io default -o jsonpath='{.spec.config.region}')
  bsl_prefix=$(k -n velero get backupstoragelocations.velero.io default -o jsonpath='{.spec.objectStorage.prefix}')
  ENDPOINT=${bsl_url#*://}
  ENDPOINT=${ENDPOINT%/}
  PREFIX=${bsl_prefix:+${bsl_prefix%/}/}kopia/relay/
  [[ -n $BUCKET && -n $ENDPOINT ]] || refuse "the default BackupStorageLocation has no bucket or s3Url"
  if [[ -n $FROM_BACKUP ]]; then
    [[ $(k -n velero get backups.velero.io "$FROM_BACKUP" -o jsonpath='{.status.phase}') == Completed ]] ||
      refuse "backup $FROM_BACKUP is not Completed"
  else
    active=$(k -n relay get jobs -o jsonpath='{range .items[?(@.status.active)]}{.metadata.name}{" "}{end}')
    [[ -z $active ]] || refuse "a relay Job is running: $active"
    now=$((10#$(date -u +%H%M)))
    ((now >= 2345 || now < 230)) && refuse "inside the 23:45-02:30 UTC window of the scheduled dump and Velero's daily; run later"
  fi
  say "hub $HUB_IMAGE"
  say "postgres $PG_IMAGE, node $NODE_IMAGE, kopia $KOPIA_IMAGE"
  say "repository s3://$BUCKET/$PREFIX at $ENDPOINT; restore tmpfs $TMPFS_SIZE; Kopia network $SUBNET"

  if ((!EXECUTE)); then
    cat <<EOF
DRY RUN: nothing was changed. With --execute this drill would:
  1. ${FROM_BACKUP:+(skipped: --from-backup $FROM_BACKUP) }create Job relay/$P from cronjob/relay-postgres-dump, wait for it (up to 65 min)
     and read the published set's generation from its archives container;
  2. ${FROM_BACKUP:+(skipped) }create Backup velero/$P (includedNamespaces relay, fs-backup, policy velero-volume-policy, ttl 168h)
     and wait for Completed (up to 3 h);
  3. find the archive-backup PodVolumeBackup (Completed) and check agent-archives and agent-git were skipped;
  4. read the S3 and repository credentials into a private tmpfs volume, connect Kopia --readonly on
     network $SUBNET, restore the snapshot, then remove the network and the credentials;
  5. sha256sum -c the set and check its archive files' owner, mode and mtime; PostgreSQL 17.12 with the bootstrap
     roles; pg_restore as relay_migrator; per-table counts against the dump, ownership, grants and forced RLS;
  6. copy the archives to store/ready, migrate and bootstrap, fence with a fresh generation.json;
  7. start the hub networkless (local auth; the live hub's RELAY_INFRASTRUCTURE_INSTALLATIONS and archive
     quotas), wait for one retention sweep, check every row is still ready, download EVERY archive and
     compare SHA256SUMS and stream_sha256; explain each failed download, predicate by predicate;
  8. check a start with a wrong generation stops with the hub's refusal; remove every local container, volume
     and network.
EOF
    exit 0
  fi
fi

# ---------------------------------------------------------------- local helpers and cleanup
cleanup() {
  local status=$?
  docker rm -f "$P-kopia" "$HUB" "$HUB-wrong" "$PG" "$FIXTURE_PG" >/dev/null 2>&1 || true
  # The keepers go last: each one's exit unmounts its tmpfs volume and drops what it holds.
  docker rm -f "$WORK-keeper" "$CRED-keeper" "$INITDB-keeper" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  docker volume rm -f "$CRED" "$INITDB" "$WORK" >/dev/null 2>&1 || true
  say "Local drill objects removed (exit $status)"
}
trap cleanup EXIT
restricted=(--read-only --cap-drop ALL --security-opt no-new-privileges)
# A private tmpfs volume, held mounted by a networkless keeper that can read nothing in it.
tmpfs_volume() {
  docker volume create --driver local --opt type=tmpfs --opt device=tmpfs --opt "o=$2" "$1" >/dev/null
  docker run -d --name "$1-keeper" --network none --user 65534:65534 "${restricted[@]}" -v "$1:/keep:ro" \
    "$NODE_IMAGE" sleep infinity >/dev/null
}
drop_volume() { docker rm -f "$1-keeper" >/dev/null; docker volume rm "$1" >/dev/null; }
# A credential-free uid-1000 container on the work volume, without a network.
work() { docker run --rm -i --network none --user 1000:1000 "${restricted[@]}" --tmpfs /tmp -v "$WORK:/work" "$NODE_IMAGE" "$@"; }
# A uid-1000 container in a disposable PostgreSQL's network namespace (loopback only).
local_net_to() {
  local target=$1
  shift
  docker run --rm -i --network "container:$target" --user 1000:1000 "${restricted[@]}" --tmpfs /tmp -v "$WORK:/work" "$@"
}
local_net() { local_net_to "$PG" "$@"; }
sql() { docker exec -i "$PG" psql -XAtq -v ON_ERROR_STOP=1 -U postgres -d relay; }
secret() { work node -e "process.stdout.write(require('crypto').randomBytes(24).toString('base64url'))"; }
# Base64 on stdin, decoded into /cred/NAME (0600) on the credentials volume.
write_cred() { docker run --rm -i --network none "${restricted[@]}" -v "$CRED:/cred" "$NODE_IMAGE" sh -c "umask 077; base64 -d > /cred/$1"; }
# The bootstrap roles script, from stdin, for PostgreSQL's initdb (uid 70).
write_initdb() {
  docker run --rm -i --network none --user 70:70 "${restricted[@]}" -v "$INITDB:/initdb" "$PG_IMAGE" \
    sh -c 'cat > /initdb/010-relay-roles.sh && test -s /initdb/010-relay-roles.sh'
}
# A disposable PostgreSQL 17.12 with the bootstrap roles, without a network.
start_pg() {
  docker run -d --name "$1" --network none --user 70:70 "${restricted[@]}" \
    --tmpfs /var/lib/postgresql/data:uid=70,gid=70,mode=0700 --tmpfs /var/run/postgresql:uid=70,gid=70,mode=0770 --tmpfs /tmp \
    -v "$INITDB:/docker-entrypoint-initdb.d:ro" -e POSTGRES_DB=relay -e POSTGRES_PASSWORD="$SUPER_PW" \
    -e RELAY_OWNER_PASSWORD="$OWNER_PW" -e RELAY_APP_PASSWORD="$APP_PW" -e RELAY_MIGRATOR_PASSWORD="$MIGRATOR_PW" \
    -e RELAY_BACKUP_PASSWORD="$BACKUP_PW" "$PG_IMAGE" >/dev/null
  for _ in $(seq 120); do
    docker exec "$1" pg_isready -q -h 127.0.0.1 -d relay 2>/dev/null && return 0
    sleep 1
  done
  fail "the disposable PostgreSQL $1 did not start"
}
# Each archive of a set keeps uid 1000, mode 0600 and its recorded mtime: in the set, or (DIRECTORY) copied into it.
check_attrs() {
  work node -e '
    const fs = require("fs"), path = require("path"), [manifest, flat] = process.argv.slice(1);
    const m = JSON.parse(fs.readFileSync(manifest, "utf8"));
    for (const a of m.archives) {
      const file = flat ? path.join(flat, path.basename(a.file)) : path.join(path.dirname(manifest), a.file);
      const s = fs.lstatSync(file), mode = (s.mode & 0o777).toString(8);
      if (!s.isFile() || s.uid !== 1000 || mode !== "600" || Math.floor(s.mtimeMs / 1000) !== Math.floor(Date.parse(a.mtime) / 1000))
        throw Error(file + ": uid " + s.uid + ", mode " + mode + ", mtime " + s.mtime.toISOString() + "; expected uid 1000, 600, " + a.mtime);
    }
    if (flat && fs.readdirSync(flat).length !== m.archives.length) throw Error(flat + " does not hold exactly the set archives");' "$@"
}
# The restore: credentials from /cred, then the snapshot into /work/restore, with owners, modes and mtimes kept.
# MODE s3 connects READ-ONLY to Velero's repository; MODE fixture (the self-test) snapshots /work/fixture into a
# local repository first and connects to that read-only.
# shellcheck disable=SC2016 # the Kopia container's shell expands these
KOPIA_SCRIPT='
  set -eu
  # The keys live only in this process and in its own /tmp (the connection config), both gone on exit.
  field() { sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" /cred/cloud | head -n 1 | tr -d "\r"; }
  AWS_ACCESS_KEY_ID=$(field aws_access_key_id) AWS_SECRET_ACCESS_KEY=$(field aws_secret_access_key)
  KOPIA_PASSWORD=$(cat /cred/repo-password)
  if [ -z "$AWS_ACCESS_KEY_ID" ] || [ -z "$AWS_SECRET_ACCESS_KEY" ] || [ -z "$KOPIA_PASSWORD" ]; then
    echo "The credentials did not reach the Kopia container" >&2
    exit 1
  fi
  export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY KOPIA_PASSWORD
  if [ "$MODE" = s3 ]; then
    kopia repository connect s3 --readonly --no-persist-credentials --bucket="$BUCKET" --prefix="$PREFIX" \
      --endpoint="$ENDPOINT" --region="$REGION" --disable-tls-verification \
      --content-cache-size-limit-mb=512 --metadata-cache-size-limit-mb=512 >/dev/null
  else
    kopia repository create filesystem --path=/tmp/repo >/dev/null
    kopia snapshot create /work/fixture >/dev/null
    SNAPSHOT=$(kopia snapshot list /work/fixture --json | sed -n "s/^[^{]*{\"id\":\"\([0-9a-f]*\)\".*/\1/p" | head -n 1)
    kopia repository disconnect >/dev/null
    kopia repository connect filesystem --path=/tmp/repo --readonly >/dev/null
  fi
  # Kopia runs as root to keep the owners (uid 1000), modes and mtimes the hub requires.
  mkdir -m 0700 /work/restore
  kopia snapshot restore "$SNAPSHOT" /work/restore >/dev/null
  chown 1000:1000 /work/restore
  chmod 0700 /work/restore
  kopia repository disconnect >/dev/null'
run_kopia() {
  docker run --rm --name "$P-kopia" --network "$2" "${restricted[@]}" --cap-add CHOWN --cap-add FOWNER --cap-add DAC_OVERRIDE \
    --tmpfs /tmp:size=2g,mode=0700 -v "$CRED:/cred:ro" -v "$WORK:/work" -e HOME=/tmp -e MODE="$1" \
    -e BUCKET="${BUCKET:-}" -e PREFIX="${PREFIX:-}" -e ENDPOINT="${ENDPOINT:-}" -e REGION="${REGION:-}" -e SNAPSHOT="${SNAPSHOT:-}" \
    -e KOPIA_CHECK_FOR_UPDATES=false -e KOPIA_CONFIG_PATH=/tmp/kopia/repository.config \
    -e KOPIA_CACHE_DIRECTORY=/tmp/kopia/cache -e KOPIA_LOG_DIR=/tmp/kopia/log \
    --entrypoint sh "$KOPIA_IMAGE" -c "$KOPIA_SCRIPT"
}
# The bootstrap roles script as Git holds it (relay-postgres-bootstrap, 010-relay-roles.sh), for the self-test.
bootstrap_from_repo() {
  awk '/^  010-relay-roles\.sh: \|$/ { inside = 1; next }
       inside && /^    / { print substr($0, 5); next }
       inside && /^ *$/ { print ""; next }
       inside { exit }' "$REPO/kubernetes/apps/apps/relay/postgres-bootstrap.yaml"
}

# ---------------------------------------------------------------- self-test fixture: a set volume from a real dump
self_test_fixture() {
  local gen
  gen=$(date -u +%Y%m%dT%H%M%SZ)-selftest
  say "Self-test fixture: set $gen (two ready archives, one deleted row) from a real pg_dump"
  work sh -c 'mkdir -p /work/fixture-in && cat > /work/fixture-in/build.mjs' <<'EOF'
// The set volume as relay-postgres-dump leaves it (lost+found, the lock file, one set), built in two steps around a
// real pg_dump of the fixture rows.
import { createHash, randomBytes, randomUUID } from 'node:crypto';
import { gzipSync } from 'node:zlib';
import { mkdirSync, readFileSync, utimesSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
const [step, generation] = process.argv.slice(2);
const root = '/work/fixture', top = join(root, generation), input = '/work/fixture-in';
const sha = data => createHash('sha256').update(data).digest('hex');
if (step === 'archives') {
  for (const dir of [join(top, 'archives'), join(top, 'db'), join(root, 'lost+found')]) mkdirSync(dir, { recursive: true, mode: 0o700 });
  writeFileSync(join(root, '.publish.lock'), '');
  const tenant = randomUUID(), mtime = new Date(Math.floor(Date.now() / 1000 - 7200) * 1000), archives = [], values = [];
  for (let i = 0; i < 2; i++) {
    const stream = Buffer.concat([randomBytes(4096), Buffer.alloc(4096)]), body = gzipSync(stream);
    const row = { tenant_id: tenant, id: randomUUID(), worker_id: randomUUID(), storage_id: randomUUID(),
      stored_bytes: String(body.length), stream_bytes: String(stream.length), stream_sha256: sha(stream) };
    const file = 'archives/' + row.storage_id + '.tar.gz';
    writeFileSync(join(top, file), body, { mode: 0o600 });
    utimesSync(join(top, file), mtime, mtime);
    archives.push({ ...row, file, sha256: sha(body), source: 'ready', mtime: mtime.toISOString() });
    values.push(`('${tenant}','${row.id}','${row.worker_id}','${row.storage_id}','ready',${body.length},${stream.length},'${row.stream_sha256}')`);
  }
  values.push(`('${tenant}','${randomUUID()}','${randomUUID()}','${randomUUID()}','deleted',0,NULL,NULL)`);
  writeFileSync(join(input, 'rows.sql'), [
    'CREATE TABLE agent_archives(tenant_id uuid NOT NULL, id uuid PRIMARY KEY, worker_id uuid NOT NULL,',
    '  storage_id uuid UNIQUE, state text NOT NULL, stored_bytes bigint, stream_bytes bigint, stream_sha256 text);',
    'CREATE TABLE preserved(id integer PRIMARY KEY, body text);',
    "INSERT INTO preserved VALUES (1, 'before the backup'), (2, 'tab\there');",
    'INSERT INTO agent_archives VALUES ' + values.join(',') + ';',
    'ALTER TABLE agent_archives ENABLE ROW LEVEL SECURITY;',
    'ALTER TABLE agent_archives FORCE ROW LEVEL SECURITY;', ''].join('\n'));
  writeFileSync(join(input, 'archives.json'), JSON.stringify({ archives, rows: values.length }));
} else {
  const { archives, rows } = JSON.parse(readFileSync(join(input, 'archives.json'), 'utf8'));
  const dump = readFileSync(join(top, 'db', 'relay.dump')), createdAt = new Date().toISOString();
  writeFileSync(join(top, 'db', 'SHA256SUMS'), sha(dump) + '  relay.dump\n', { mode: 0o600 });
  writeFileSync(join(top, 'db', 'COMPLETE'), createdAt + '\n', { mode: 0o600 });
  const manifest = { formatVersion: 1, createdAt, generation, dumpSha256: sha(dump), rows, readyRows: archives.length,
    storedBytes: archives.reduce((sum, a) => sum + Number(a.stored_bytes), 0), sources: { ready: archives.length, trash: 0 }, archives };
  writeFileSync(join(top, 'archives.json'), JSON.stringify(manifest, null, 2) + '\n', { mode: 0o600 });
  const files = ['archives.json', 'db/COMPLETE', 'db/SHA256SUMS', 'db/relay.dump', ...archives.map(a => a.file)].sort();
  writeFileSync(join(top, 'SHA256SUMS'), files.map(f => sha(readFileSync(join(top, f))) + '  ' + f).join('\n') + '\n', { mode: 0o600 });
  writeFileSync(join(top, 'COMPLETE'), createdAt + '\n', { mode: 0o600 });
}
EOF
  work node /work/fixture-in/build.mjs archives "$gen"
  bootstrap_from_repo | write_initdb || fail "the bootstrap roles script from Git did not reach the initdb volume"
  start_pg "$FIXTURE_PG"
  work cat /work/fixture-in/rows.sql | docker exec -i "$FIXTURE_PG" psql -XAtq -v ON_ERROR_STOP=1 -U relay_migrator -d relay >/dev/null
  # As production dumps: relay_backup (BYPASSRLS, read-only), custom format, over loopback.
  local_net_to "$FIXTURE_PG" -e PGPASSWORD="$BACKUP_PW" "$PG_IMAGE" pg_dump -h 127.0.0.1 -U relay_backup -d relay -Fc \
    -f "/work/fixture/$gen/db/relay.dump"
  docker rm -f "$FIXTURE_PG" >/dev/null
  work node /work/fixture-in/build.mjs seal "$gen"
  printf '[default]\naws_access_key_id = selftest-key\naws_secret_access_key = selftest-secret\n' | base64 | write_cred cloud
  secret | base64 | write_cred repo-password
  say "Kopia: snapshot the fixture volume into a local repository, then restore it read-only, without a network"
  run_kopia fixture none
  work rm -rf /work/fixture /work/fixture-in
  GENERATION=$gen
}

# ---------------------------------------------------------------- capture (cluster writes)
if ((!SELF_TEST)); then
  if [[ -z $FROM_BACKUP ]]; then
    say "Capture: Job relay/$P from cronjob/relay-postgres-dump"
    k -n relay create job --from=cronjob/relay-postgres-dump "$P" >/dev/null
    deadline=$((SECONDS + 3900))
    until [[ $(k -n relay get job "$P" -o jsonpath='{.status.succeeded}') == 1 ]]; do
      [[ $(k -n relay get job "$P" -o jsonpath='{.status.conditions[?(@.type=="Failed")].status}') == True ]] &&
        fail "Job $P failed: kubectl -n relay logs job/$P --all-containers"
      ((SECONDS < deadline)) || fail "Job $P did not finish in 65 minutes"
      sleep 15
    done
    GENERATION=$(k -n relay logs "job/$P" -c archives | sed -n 's/^Published matched archive set \([^:]*\):.*/\1/p' | tail -n 1)
    [[ $GENERATION =~ $SET_NAME ]] || fail "Job $P did not report a published set"
    say "Published set $GENERATION"
    say "Capture: Backup velero/$P (relay only, the daily's template)"
    k create -f - >/dev/null <<EOF
apiVersion: velero.io/v1
kind: Backup
metadata:
  name: $P
  namespace: velero
  labels:
    ailab.io/drill: relay-archive-restore
spec:
  includedNamespaces: [relay]
  defaultVolumesToFsBackup: true
  snapshotVolumes: false
  ttl: 168h0m0s
  storageLocation: default
  resourcePolicy: {kind: configmap, name: velero-volume-policy}
EOF
    deadline=$((SECONDS + 3 * 3600))
    while :; do
      phase=$(k -n velero get backups.velero.io "$P" -o jsonpath='{.status.phase}')
      case "$phase" in
        Completed) break ;;
        Failed|FailedValidation|PartiallyFailed) fail "Backup $P is $phase" ;;
      esac
      ((SECONDS < deadline)) || fail "Backup $P did not complete in 3 hours (phase ${phase:-none})"
      sleep 30
    done
    BACKUP=$P
  else
    BACKUP=$FROM_BACKUP
  fi

  # -------------------------------------------------------------- the archive-backup snapshot
  volumes=$(k -n velero get podvolumebackups.velero.io -l "velero.io/backup-name=$BACKUP" \
    -o jsonpath='{range .items[*]}{.spec.pod.namespace}{" "}{.spec.volume}{" "}{.status.phase}{" "}{.status.snapshotID}{" "}{.status.progress.totalBytes}{"\n"}{end}' | awk '$1 == "relay"')
  say "relay volumes in $BACKUP: $(awk '{printf "%s(%s) ", $2, $3}' <<<"$volumes")"
  awk '$2 == "agent-archives" || $2 == "agent-git"' <<<"$volumes" | grep -q . && fail "the live archive or git volume was copied: the skip rule is not in effect"
  read -r _ _ snap_phase SNAPSHOT TOTAL_BYTES < <(awk '$2 == "archive-backup"' <<<"$volumes") || true
  [[ ${snap_phase:-} == Completed && -n ${SNAPSHOT:-} ]] || fail "no Completed archive-backup PodVolumeBackup in $BACKUP"
  TOTAL_BYTES=${TOTAL_BYTES:-0}
  ((TOTAL_BYTES * 2 + 2 * 1024 ** 3 <= tmpfs_bytes)) ||
    refuse "the snapshot holds $TOTAL_BYTES bytes; raise DRILL_TMPFS_SIZE to at least twice that plus 2 GiB"
fi

# ---------------------------------------------------------------- private volumes, then Kopia
tmpfs_volume "$WORK" "size=$TMPFS_SIZE,uid=1000,gid=1000,mode=0700"
tmpfs_volume "$CRED" "size=16m,uid=0,gid=0,mode=0700"
tmpfs_volume "$INITDB" "size=1m,uid=70,gid=70,mode=0700"
OWNER_PW=$(secret) APP_PW=$(secret) MIGRATOR_PW=$(secret) BACKUP_PW=$(secret) SUPER_PW=$(secret) ADMIN_TOKEN=$(secret)
if ((SELF_TEST)); then
  self_test_fixture
else
  say "Reading the S3 and repository credentials into a private tmpfs volume (never printed)"
  k -n velero get secret velero-garage-credentials -o jsonpath='{.data.cloud}' | write_cred cloud
  k -n velero get secret velero-repo-credentials -o jsonpath='{.data.repository-password}' | write_cred repo-password
  docker network create --driver bridge --subnet "$SUBNET" "$NET" >/dev/null
  say "Kopia: connect --readonly to s3://$BUCKET/$PREFIX and restore snapshot $SNAPSHOT"
  run_kopia s3 "$NET"
  docker network rm "$NET" >/dev/null
fi
drop_volume "$CRED"
say "Restored; the credentials and any Kopia network are gone. Everything below runs without a network."

# ---------------------------------------------------------------- the set
# shellcheck disable=SC2016 # the container's shell expands $d
GENERATION=$(work sh -c 'cd /work/restore && for d in 20*; do [ -f "$d/COMPLETE" ] && echo "$d"; done | sort' | grep -E "$SET_NAME" |
  { if [[ -n $GENERATION ]]; then grep -Fx "$GENERATION"; else sort | tail -n 1; fi; }) || fail "the snapshot holds no completed set"
[[ $GENERATION =~ $SET_NAME ]] || fail "the snapshot holds no completed set"
say "Set $GENERATION (a restore uses only this one directory)"
work sh -c "cd '/work/restore/$GENERATION' && sha256sum -c --quiet SHA256SUMS && cd db && sha256sum -c --quiet SHA256SUMS" ||
  fail "sha256sum -c failed for $GENERATION"
check_attrs "/work/restore/$GENERATION/archives.json" || fail "an archive file lost its owner, mode or mtime in the restore"
read -r ROWS READY TENANTS < <(work node -e '
  const m = JSON.parse(require("fs").readFileSync(process.argv[1], "utf8"));
  const tenants = [...new Set(m.archives.map(a => a.tenant_id))];
  if (m.archives.length !== m.readyRows) process.exit(1);
  console.log(m.rows, m.readyRows, tenants.join(",") || "-");' "/work/restore/$GENERATION/archives.json") ||
  fail "archives.json is inconsistent"
((READY > 0)) || inconclusive "the set holds no ready archives; nothing to prove"
if [[ -z $TENANT ]]; then
  [[ $TENANTS != *,* ]] || refuse "the set spans tenants $TENANTS; pass --tenant"
  TENANT=$TENANTS
fi
[[ $TENANT =~ $UUID_RE ]] || fail "invalid tenant $TENANT"
say "archives.json: $ROWS rows, $READY ready archives (uid 1000, 0600, mtime kept), tenants $TENANTS; downloads as tenant $TENANT"

# ---------------------------------------------------------------- PostgreSQL 17.12 with the bootstrap roles
if ((!SELF_TEST)); then
  k -n relay get configmap relay-postgres-bootstrap -o go-template='{{index .data "010-relay-roles.sh"}}' | write_initdb ||
    fail "the bootstrap roles script did not reach the initdb volume"
fi
start_pg "$PG"
say "pg_restore as relay_migrator (--no-owner --no-acl --exit-on-error)"
local_net -e PGPASSWORD="$MIGRATOR_PW" "$PG_IMAGE" pg_restore -h 127.0.0.1 -U relay_migrator -d relay \
  --no-owner --no-acl --exit-on-error "/work/restore/$GENERATION/db/relay.dump" || fail "pg_restore failed"

# Every table's rows in the dump arrived: count the dump's COPY rows and the restored rows, then compare.
work sh -c 'mkdir -p /work/check && cat > /work/check/count.awk' <<'EOF'
/^COPY / { table = $2; inside = 1; rows[table] = 0; next }
inside && $0 == "\\." { inside = 0; next }
inside { rows[table]++ }
END { for (table in rows) printf "%s\t%d\n", table, rows[table] }
EOF
local_net "$PG_IMAGE" sh -c "pg_restore --data-only -f - '/work/restore/$GENERATION/db/relay.dump' |
  awk -f /work/check/count.awk > /work/check/dump-counts.raw"
work sh -c 'LC_ALL=C sort /work/check/dump-counts.raw > /work/check/dump-counts.tsv'
work node -e '
  for (const line of require("fs").readFileSync("/work/check/dump-counts.tsv", "utf8").split("\n")) {
    const table = line.split("\t")[0];
    if (table) console.log("SELECT \x27" + table.replace(/\x27/g, "\x27\x27") + "\x27 || chr(9) || count(*) FROM " + table + ";");
  }' | sql | work sh -c 'LC_ALL=C sort > /work/check/restored-counts.tsv'
work sh -c 'cd /work/check && test -s dump-counts.tsv && diff dump-counts.tsv restored-counts.tsv' ||
  fail "restored row counts differ from the dump"
say "Row counts match the dump for $(work sh -c 'wc -l < /work/check/dump-counts.tsv') tables"
checks=$(sql <<'SQL'
SELECT (SELECT count(*) FROM pg_tables WHERE schemaname = 'public' AND tableowner <> 'relay_migrator') || ' ' ||
       (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relrowsecurity AND c.relforcerowsecurity) || ' ' ||
       (SELECT count(*) FROM agent_archives);
SQL
)
read -r foreign_owned forced_rls archive_rows <<<"$checks"
((foreign_owned == 0)) || fail "$foreign_owned public tables are not owned by relay_migrator"
((forced_rls > 0)) || fail "no forced-RLS tables after restore"
((archive_rows == ROWS)) || fail "agent_archives has $archive_rows rows; archives.json says $ROWS"
say "Ownership relay_migrator, $forced_rls forced-RLS tables, $archive_rows agent_archives rows"

# ---------------------------------------------------------------- hub files
work sh -c "
  set -eu
  umask 077
  H=/work/hub S=/work/restore/$GENERATION
  mkdir -p \$H/data/plugins \$H/agent-git \$H/run \$H/agent-archives/store/staging \$H/agent-archives/store/sealing \\
    \$H/agent-archives/store/ready \$H/agent-archives/store/trash
  chmod 0700 \$H/agent-archives \$H/agent-archives/store \$H/agent-archives/store/*
  for f in \$S/archives/*.tar.gz; do cp -p \"\$f\" \$H/agent-archives/store/ready/; done
  chmod 0600 \$H/agent-archives/store/ready/*
  for d in \$S/db/plugins/*/; do
    [ -f \$d/index.mjs ] || continue
    mkdir -p \$H/data/plugins/\$(basename \$d)
    cp -p \$d/index.mjs \$H/data/plugins/\$(basename \$d)/
  done
  # Two fresh generations outside the restored state: the fence's, and a wrong one for the refusal check.
  node -e 'for (const f of process.argv.slice(1)) require(\"fs\").writeFileSync(f,
    JSON.stringify({ version: 1, generation: require(\"crypto\").randomUUID() }) + \"\\n\", { mode: 0o600 })' \\
    \$H/run/generation.json \$H/run/wrong-generation.json"
check_attrs "/work/restore/$GENERATION/archives.json" /work/hub/agent-archives/store/ready ||
  fail "store/ready does not hold exactly the set's archives as uid 1000, 0600, mtime kept"
say "$READY archive files in store/ready (uid 1000, 0600, mtime kept)"

if ((SELF_TEST)); then
  trap - EXIT
  cleanup
  left=$(docker ps -aq --filter "name=$P"; docker volume ls -q --filter "name=$P"; docker network ls -q --filter "name=$P")
  [[ -z $left ]] || fail "the self-test left Docker objects behind: $(tr '\n' ' ' <<<"$left")"
  cat <<EOF
SELF-TEST PASSED: relay archive restore drill $ID
  keepers held the work, credentials and initdb tmpfs volumes across every container step
  Kopia restored set $GENERATION from a local repository: sha256sum -c, uid 1000, 0600 and mtimes kept
  PostgreSQL with the bootstrap roles from Git: pg_restore as relay_migrator, row counts, ownership, $forced_rls forced-RLS tables
  $READY archives in store/ready; every local container and volume removed
EOF
  exit 0
fi

# ---------------------------------------------------------------- migrate, fence
hub_env=(-e NODE_ENV=production -e RELAY_TENANT_ID="$TENANT" -e RELAY_DATA_DIR=/work/hub/data
  -e APP_DATABASE_URL="postgres://relay_app:$APP_PW@127.0.0.1:5432/relay")
say "migrate and bootstrap (the hub image, as relay_migrator)"
local_net -w /app "${hub_env[@]}" -e DATABASE_URL="postgres://relay_migrator:$MIGRATOR_PW@127.0.0.1:5432/relay" \
  -e RELAY_APP_DB_PASS="$APP_PW" --entrypoint sh "$HUB_IMAGE" -c 'node dist/scripts/migrate.js && node dist/scripts/bootstrap.js' >&2 ||
  fail "migrate or bootstrap failed"
grants=$(sql <<'SQL'
SELECT has_table_privilege('relay_app', 'public.agent_archives', 'SELECT')::text || ' ' ||
       has_table_privilege('relay_app', 'public.agent_archives', 'DELETE')::text || ' ' ||
       (SELECT rolbypassrls::text FROM pg_roles WHERE rolname = 'relay_app') || ' ' ||
       (SELECT (rolsuper OR rolbypassrls)::text FROM pg_roles WHERE rolname = 'relay_migrator');
SQL
)
[[ $grants == "true false false false" ]] || fail "runtime grants or RLS bypass are wrong after bootstrap: $grants"
say "Grants: relay_app reads archives, cannot delete them, has no RLS bypass; relay_migrator is not privileged"
say "recovery:fence with a fresh generation"
receipt=$(local_net -w /app "${hub_env[@]}" -e DATABASE_URL="postgres://relay_migrator:$MIGRATOR_PW@127.0.0.1:5432/relay" \
  -e RELAY_RECOVERY_GENERATION_FILE=/work/hub/run/generation.json --entrypoint node "$HUB_IMAGE" dist/scripts/fence-recovery.js relay) ||
  fail "recovery:fence refused"
say "Fence receipt: $receipt"

# ---------------------------------------------------------------- the hub, networkless
# The live hub's own values for what Saved work depends on. RELAY_INFRASTRUCTURE_INSTALLATIONS=1 is what registers the
# Saved work and archive download routes (Relay server/main.ts: workerRecovery, then agentArchiveAdminRoutes inside
# "if (workerRecovery)"). Without it every download is the not-found handler's 404 {"error":"Not found"}, as the first
# --execute run on 2026-12-15 found. The archive quotas keep retention's view of the store as in production.
live_env=() infrastructure=""
for name in RELAY_INFRASTRUCTURE_INSTALLATIONS RELAY_AGENT_ARCHIVE_ENVIRONMENT_MAX_BYTES RELAY_AGENT_ARCHIVE_TENANT_MAX_BYTES \
  RELAY_AGENT_ARCHIVE_FREE_FLOOR_BYTES; do
  value=$(k -n relay get deploy relay -o jsonpath="{.spec.template.spec.containers[?(@.name==\"relay\")].env[?(@.name==\"$name\")].value}")
  [[ -z $value ]] || live_env+=(-e "$name=$value")
  [[ $name != RELAY_INFRASTRUCTURE_INSTALLATIONS ]] || infrastructure=$value
done
say "The hub runs with the live hub's RELAY_INFRASTRUCTURE_INSTALLATIONS=${infrastructure:-unset} and archive quotas, local auth, no network"
start_hub() {
  docker run -d --name "$1" --network "container:$PG" --user 1000:1000 "${restricted[@]}" --tmpfs /tmp -v "$WORK:/work" -w /app \
    "${hub_env[@]}" ${live_env[@]+"${live_env[@]}"} -e DATABASE_URL="postgres://relay_owner:$OWNER_PW@127.0.0.1:5432/relay" \
    -e RELAY_AUTH_MODE=local -e RELAY_ADMIN_TOKEN="$ADMIN_TOKEN" -e RELAY_HOST=127.0.0.1 -e RELAY_PORT=8788 \
    -e RELAY_URL=http://127.0.0.1:8788 -e RELAY_AGENT_GIT_DIR=/work/hub/agent-git \
    -e RELAY_AGENT_ARCHIVE_DIR=/work/hub/agent-archives -e RELAY_RECOVERY_GENERATION_FILE="$2" \
    --entrypoint node "$HUB_IMAGE" dist/server/main.js >/dev/null
}
ready() {
  local_net "$NODE_IMAGE" node -e "fetch('http://127.0.0.1:8788/ready', { signal: AbortSignal.timeout(3000) })
    .then(r => process.exit(r.ok ? 0 : 1), () => process.exit(1))"
}
running() { [[ $(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null) == true ]]; }
start_hub "$HUB" /work/hub/run/generation.json
for _ in $(seq 90); do
  ready && break
  running "$HUB" || break
  sleep 2
done
if ! ready; then
  docker logs --tail 40 "$HUB" >&2 2>&1 || true
  inconclusive "the hub did not become ready without a network (log tail above)"
fi
say "Hub ready; waiting 75 s for startup recovery and one retention sweep (every 60 s)"
sleep 75
running "$HUB" || fail "the hub stopped during the retention sweep"
not_ready=$(work node -e '
  const m = JSON.parse(require("fs").readFileSync(process.argv[1], "utf8"));
  const ids = m.archives.map(a => "(" + "\x27" + a.id + "\x27" + "::uuid)").join(",");
  console.log("SELECT count(*) FROM (VALUES " + ids + ") v(id) LEFT JOIN agent_archives a USING (id) WHERE a.state IS DISTINCT FROM \x27ready\x27;");
  console.log("SELECT coalesce(string_agg(v.id || \x27=\x27 || coalesce(a.state, \x27missing\x27) || \x27/\x27 || coalesce(a.failure_code, \x27-\x27), \x27 \x27), \x27\x27) FROM (VALUES " + ids + ") v(id) LEFT JOIN agent_archives a USING (id) WHERE a.state IS DISTINCT FROM \x27ready\x27;");
' "/work/restore/$GENERATION/archives.json" | sql)
read -r not_ready_count not_ready_rows <<<"$(tr '\n' ' ' <<<"$not_ready")"
((not_ready_count == 0)) || fail "$not_ready_count archives are no longer ready after recovery and a sweep: $not_ready_rows"
say "All $READY archive rows are still ready after startup recovery and a retention sweep"
work sh -c "cat > /work/hub/run/download.mjs" <<'EOF'
// Sign in with the drill's local administrator token, as a restore's operator signs in as a tenant admin, then try
// EVERY archive of the tenant. One line each, fields separated by \x1f (not whitespace to bash's read, so an empty
// field stays in place): id, worker, environment, storage id, HTTP status (0 when no response arrived), bytes,
// verdict ("ok" or why not) and, for an error, the start of the response body or the error.
import { createHash } from 'node:crypto';
import { gunzipSync } from 'node:zlib';
import { readFileSync } from 'node:fs';
const [manifestPath, sumsPath, tenant] = process.argv.slice(2);
const base = process.env.DRILL_HUB_URL || 'http://127.0.0.1:8788';  // the URL is for test-relay-backup.py's fixture hub
const manifest = JSON.parse(readFileSync(manifestPath, 'utf8'));
const sums = new Map(readFileSync(sumsPath, 'utf8').trim().split('\n').map(l => l.split('  ').reverse()));
const flat = s => String(s ?? '').replace(/[\t\r\n\x1f]+/g, ' ').slice(0, 200);
const login = await fetch(base + '/api/auth/login', {
  method: 'POST', headers: { 'content-type': 'application/json', origin: base },
  body: JSON.stringify({ token: process.env.RELAY_ADMIN_TOKEN }),
});
if (!login.ok) throw Error('Sign-in failed: HTTP ' + login.status + ' ' + flat(await login.text()));
const cookie = login.headers.getSetCookie().map(c => c.split(';')[0]).find(c => c.startsWith('relay_session='));
if (!cookie) throw Error('Sign-in set no relay_session cookie');
for (const a of manifest.archives.filter(x => x.tenant_id === tenant)) {
  let status = 0, bytes = 0, verdict = 'ok', detail = '', stage = 'request';
  try {
    const r = await fetch(base + '/api/clusters/agents/' + a.worker_id + '/archives/' + a.id + '/download', { headers: { cookie } });
    // The status is the hub's answer as soon as its headers arrive: a transfer cut short still reports it.
    status = r.status;
    stage = 'transfer';
    const body = Buffer.from(await r.arrayBuffer());
    bytes = body.length;
    stage = 'verify';
    if (!r.ok) {
      verdict = 'not downloaded';
      detail = flat(body.toString('utf8', 0, 400));
    } else {
      const sha = createHash('sha256').update(body).digest('hex');
      if (sha !== sums.get(a.file) || sha !== a.sha256) verdict = 'differs from SHA256SUMS';
      else {
        const stream = gunzipSync(body);
        if (stream.length !== Number(a.stream_bytes) || createHash('sha256').update(stream).digest('hex') !== a.stream_sha256)
          verdict = 'the gunzip stream differs from stream_sha256';
      }
    }
  } catch (error) {
    verdict = stage + ' failed';
    detail = flat(error.cause?.message ? error.message + ': ' + error.cause.message : error.message);
  }
  console.log([a.id, a.worker_id, a.environment_id, a.storage_id, status, bytes, verdict, detail].map(flat).join('\x1f'));
}
EOF
# Why a download failed: each predicate of the hub's download route, in the order the route meets them, checked
# against the drill's hub and the restored copy, one row each. The route is Relay fedd4687 (the pinned image's
# org.opencontainers.image.revision):
#   server/main.ts 321/689/759     registered only when RELAY_INFRASTRUCTURE_INSTALLATIONS=1, else the not-found
#                                  handler answers 404 {"error":"Not found"}
#   server/auth.ts                 a signed-in caller (local mode: users.subject 'local:admin' in RELAY_TENANT_ID)
#   authorized-transaction.ts      actorTenant: an unexpired session and an admin membership, under owner locks
#   db.ts tenant()                 relay_app with relay.tenant_id = the caller's tenant (forced RLS)
#   agent-archives/admin.ts 31/306 the archive row JOIN agent_archive_sessions USING (tenant, worker, environment),
#                                  else 404 "Saved work not found"; deleted or expired 410; not ready 409
#   agent-archives/store.ts        store/ready/<storage id>.tar.gz, else 410
download_predicates() {
  local id=$1 worker=$2 environment=$3 storage=$4 body=$5 value route=pass rls
  for value in "$id" "$worker" "$environment" "$storage" "$TENANT"; do
    [[ $value =~ $UUID_RE ]] || { say "    predicates skipped: not a UUID: $value"; return 0; }
  done
  [[ $infrastructure == 1 && $body != *'"error":"Not found"'* ]] || route=FAIL
  say "    [$route] route registered (RELAY_INFRASTRUCTURE_INSTALLATIONS=${infrastructure:-unset}; the route's own 404 says Saved work not found)"
  # Each docker below has its own stdin: the caller's loop reads the download results from its stdin.
  { sql || say "    [FAIL] the predicate query failed (psql error above)"; } <<SQL |
SELECT CASE WHEN coalesce(ok, false) THEN 'pass' ELSE 'FAIL' END || '|' || name || '|' || coalesce(value, 'none') FROM (
  SELECT 1 AS n, 'caller local:admin has an admin membership in the tenant' AS name, count(*)::text AS value, count(*) = 1 AS ok
    FROM users u JOIN memberships m ON m.user_id = u.id
    WHERE u.subject = 'local:admin' AND m.tenant_id = '$TENANT' AND m.role = 'admin'
  UNION ALL SELECT 2, 'caller has an unexpired login session in the tenant', count(*)::text, count(*) > 0
    FROM sessions s JOIN users u ON u.id = s.user_id
    WHERE u.subject = 'local:admin' AND s.tenant_id = '$TENANT' AND s.expires_at > now()
  UNION ALL SELECT 3, 'archive row (tenant, worker, id)', count(*)::text, count(*) = 1
    FROM agent_archives WHERE tenant_id = '$TENANT' AND worker_id = '$worker' AND id = '$id'
  UNION ALL SELECT 4, 'agent_archive_sessions row on (tenant, worker, environment)', count(*)::text, count(*) = 1
    FROM agent_archive_sessions WHERE tenant_id = '$TENANT' AND worker_id = '$worker' AND environment_id = '$environment'
  UNION ALL SELECT 5, 'archive state ready', max(state::text), max(state::text) = 'ready'
    FROM agent_archives WHERE id = '$id'
  UNION ALL SELECT 6, 'session state not deleted', max(state::text), max(state::text) <> 'deleted'
    FROM agent_archive_sessions WHERE tenant_id = '$TENANT' AND worker_id = '$worker' AND environment_id = '$environment'
  UNION ALL SELECT 7, 'session unexpired', coalesce(max(expires_at)::text, 'no expiry'), max(expires_at) IS NULL OR max(expires_at) > now()
    FROM agent_archive_sessions WHERE tenant_id = '$TENANT' AND worker_id = '$worker' AND environment_id = '$environment'
) p ORDER BY n;
SQL
  while IFS='|' read -r verdict name value; do say "    [$verdict] $name: $value"; done
  rls=$(docker exec -i "$PG" psql -XAtq -v ON_ERROR_STOP=1 -U relay_app -d relay <<SQL | tail -n 1
BEGIN READ ONLY;
SELECT set_config('relay.tenant_id', '$TENANT', true);
SELECT count(*) FROM agent_archives a JOIN agent_archive_sessions s USING (tenant_id, worker_id, environment_id)
  LEFT JOIN workers w ON w.tenant_id = a.tenant_id AND w.id = a.worker_id WHERE a.worker_id = '$worker' AND a.id = '$id';
ROLLBACK;
SQL
  ) || rls=error
  say "    [$([[ $rls == 1 ]] && echo pass || echo FAIL)] the route's query as relay_app with relay.tenant_id set (forced RLS): $rls rows"
  if work test -f "/work/hub/agent-archives/store/ready/$storage.tar.gz" </dev/null; then
    say "    [pass] store/ready/$storage.tar.gz present"
  else
    say "    [FAIL] store/ready/$storage.tar.gz present: missing"
  fi
}
results=$(local_net -e RELAY_ADMIN_TOKEN="$ADMIN_TOKEN" "$NODE_IMAGE" node /work/hub/run/download.mjs \
  "/work/restore/$GENERATION/archives.json" "/work/restore/$GENERATION/SHA256SUMS" "$TENANT") ||
  fail "the download script stopped before trying the archives (sign-in or manifest; its error is above)"
download_total=0 download_failures=0
while IFS=$'\x1f' read -r id worker environment storage status bytes verdict body; do
  [[ -n $id ]] || continue
  download_total=$((download_total + 1))
  if [[ $verdict == ok ]]; then
    say "Download $id: HTTP $status, $bytes bytes; matches SHA256SUMS and stream_sha256"
    continue
  fi
  download_failures=$((download_failures + 1))
  say "Download $id: HTTP $status, $bytes bytes; $verdict${body:+; $body}"
  # Every failed download, an HTTP 200 that fails verification included, is checked against the route's predicates.
  download_predicates "$id" "$worker" "$environment" "$storage" "$body" || true
done <<<"$results"
((download_total > 0)) || fail "no archive of tenant $TENANT to download"
say "$((download_total - download_failures)) of $download_total downloads match SHA256SUMS and stream_sha256"

# ---------------------------------------------------------------- a wrong generation is refused
# Proof is the hub's own refusal (restore-fence assertRecoveryGeneration), not merely a nonzero exit: a crash, a
# database error or an OOM kill would also exit nonzero.
# A failed download no longer ends the drill: this check still runs, and the verdict comes at the end (FAILED
# outranks INCONCLUSIVE).
REFUSAL='Recovery generation unavailable or unfenced'
wrong_failed="" wrong_inconclusive=""
docker stop -t 30 "$HUB" >/dev/null
start_hub "$HUB-wrong" /work/hub/run/wrong-generation.json
for _ in $(seq 30); do
  running "$HUB-wrong" || break
  if ready; then
    wrong_failed="the hub started with a wrong generation"
    break
  fi
  sleep 2
done
if [[ -z $wrong_failed ]] && running "$HUB-wrong"; then
  wrong_failed="the hub with a wrong generation is still running after 60 s"
fi
if [[ -z $wrong_failed ]]; then
  wrong_exit=$(docker inspect -f '{{.State.ExitCode}}' "$HUB-wrong")
  if ((wrong_exit == 0)); then
    wrong_failed="the hub with a wrong generation exited 0"
  elif docker logs "$HUB-wrong" 2>&1 | grep -qF "$REFUSAL"; then
    say "A start with a wrong generation is refused (exit $wrong_exit): $REFUSAL"
  else
    docker logs --tail 20 "$HUB-wrong" >&2 2>&1 || true
    wrong_inconclusive="the hub with a wrong generation stopped (exit $wrong_exit) without its refusal ($REFUSAL); log tail above"
  fi
fi
[[ -z $wrong_failed ]] || say "Wrong generation: $wrong_failed"

problems=()
((download_failures == 0)) || problems+=("$download_failures of $download_total Saved work downloads failed (predicates above)")
[[ -z $wrong_failed ]] || problems+=("$wrong_failed")
if ((${#problems[@]})); then
  # A FAILED run still says when the wrong-generation check was inconclusive rather than passed.
  [[ -z $wrong_inconclusive ]] || problems+=("and the wrong-generation check was inconclusive: $wrong_inconclusive")
  joined=$(printf '%s; ' "${problems[@]}")
  fail "${joined%; }"
fi
[[ -z $wrong_inconclusive ]] || inconclusive "$wrong_inconclusive"

cat <<EOF
PROVEN: relay archive restore drill $ID
  backup $BACKUP, archive-backup snapshot $SNAPSHOT ($TOTAL_BYTES bytes)
  set $GENERATION: $ROWS rows, $READY ready archives, tenants $TENANTS
  restore: sha256sum -c, uid 1000, 0600 and mtimes kept, row counts, ownership, $forced_rls forced-RLS tables, grants
  fence: $receipt
  after startup recovery and a sweep: $READY of $READY ready; $download_total of $download_total downloads verified;
  wrong generation refused
EOF
