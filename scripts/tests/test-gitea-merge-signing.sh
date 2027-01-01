#!/usr/bin/env bash
# What the forge signs: what it writes for an approved pull request into a protected branch (docs/runbooks/gitea-merge-signing.md).
#
#   bash scripts/tests/test-gitea-merge-signing.sh
#
# Runs what the cluster runs, under the forge's own pinned image, as its user and without a network: the Job's script
# (kubernetes/apps/apps/gitea/merge-key/make-key.sh) against a stand-in for the API server, then `initPreScript` and the
# [repository.signing] and [git] settings of gitea.yaml, then merges over the forge's API. After an upgrade of Gitea it says
# whether the forge still signs, and still the same things, before the upgrade is merged. Every key in it is made in the
# container and dies with it.
#
#   0. before the container, with the registry: the digest that the Job's image is pinned to is the one of the forge's tag. The
#      container then runs by that digest, so by the image of the Job and of the forge.
#   1. the Job: a key is made once, a second run changes nothing, a higher number makes another key, a lower one changes
#      nothing and is no error, a Secret that somebody else changed meanwhile is not overwritten, and neither the key nor the
#      login is printed or an argument.
#   2. a start without a key: the forge merges, unsigned.
#   3. a start with the key: an approved pull request, merged by a second account's token as merge, squash, rebase and
#      rebase-merge, has a good signature. The key is in memory only, and the public half is served to a login.
#   4. NOT signed: a fast-forward, a rebase of a branch that is on top of main already (it makes no commit), a merge by force
#      without an approval, a push, an edit over the API, a page of the wiki, the first commit of a new repository, and an
#      approved merge into a branch that is not protected. Not signed either, in each commit that it writes: an update by
#      rebase, a rebase and a rebase-merge, without an approval or into a branch that is not protected. Nor what an account
#      without an approval gets that is no member: an update by rebase of its pull request to a repository that it can only
#      read, and a rebase and a rebase-merge in its own fork. SIGNED, though the branch's rule refuses the merge: one by force
#      that has one approval.
#   5. a push mirror has the same commits, with the same signatures.
#   9. what a rebase writes for an approved pull request into a protected branch is signed too, merged or not: the commits of a
#      branch that is updated by rebase, and those in the middle of a rebased merge. With the settings of
#      scripts/owner-ops/ailab-merge-styles.json the forge refuses every rebase and every fast-forward, for an administrator
#      too; an update by merge goes on and is not signed, and merge and squash are signed as before. The parts after it run
#      with these settings.
#   6. the next starts: the forge's process again, and a new pod, sign with the same key.
#   7. another key: its merges are signed, and the first public half does not vouch for them. The init script run again in the
#      same pod takes the new key and drops the old one.
#   8. a key that cannot be read, or that is gone after a start that had one, in a new pod and in the same pod on a node that
#      went down hard, and all of this taken out again: the forge merges, unsigned. This is what keeps the signature from
#      stopping the forge. A key that breaks AFTER the start does refuse merges, until the next one.
#
# `--prepare DIR` only writes the files for the container into DIR. Exit non-zero on the first broken expectation.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
if [ "${1:-}" = "--prepare" ]; then
  WORK="$2"
  mkdir -p "$WORK"
else
  WORK="$(mktemp -d)"
  trap 'rm -rf "$WORK"' EXIT
fi

IMAGE="$(python3 - "$ROOT/kubernetes/apps/apps/gitea" "$WORK" <<'PY'
import pathlib, sys, yaml
here, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
release, = [d for d in yaml.safe_load_all((here / "gitea.yaml").read_text(encoding="utf-8")) if d and d["kind"] == "HelmRelease"]
values = release["spec"]["values"]
(out / "init.sh").write_bytes(("set -euo pipefail\n" + values["initPreScript"]).encode())
(out / "make-key.sh").write_bytes((here / "merge-key/make-key.sh").read_bytes())
(out / "merge-styles.json").write_bytes((here.parents[3] / "scripts/owner-ops/ailab-merge-styles.json").read_bytes())
sections = {name: values["gitea"]["config"][name] for name in ("repository.signing", "git")}
(out / "signing.ini").write_bytes("".join(f"[{name}]\n" + "".join(f"{k} = {v}\n" for k, v in section.items())
                                          for name, section in sections.items()).encode())
assert values["image"]["rootless"] is True and "repository" not in values["image"] and "registry" not in values["image"]
print(f"docker.gitea.com/gitea:{values['image']['tag']}-rootless")
PY
)"

# The API server, as far as make-key.sh uses it: GET and PATCH of one Secret, answered with its metadata only.
cat >"$WORK/curl" <<'CURL'
#!/usr/bin/env bash
set -euo pipefail
A=/tmp/api
echo "$*" >>"$A/arguments"
method=GET body="" out="" login="" metadata=no limit="" url="${*: -1}"
while [ $# -gt 0 ]; do
  case "$1" in
  -X) method="$2"; shift ;;
  --max-time) limit="$2"; shift ;;
  -o) out="$2"; shift ;;
  --data-binary) body="${2#@}"; shift ;;
  -H)
    case "$2" in
    @*) login="$(cat "${2#@}")" ;;
    *PartialObjectMetadata*) metadata=yes ;;
    esac
    shift
    ;;
  esac
  shift
done
[ "$limit" = 30 ] || { echo "a call without --max-time 30: an API server that hangs would hold the Job" >&2; exit 22; }
[ "$login" = "Authorization: Bearer throwaway-login" ] && [ "$metadata" = yes ] || exit 22
[ "${url%%\?*}" = https://kubernetes.default.svc/api/v1/namespaces/gitea/secrets/gitea-merge-key ] || exit 22
version="$(cat "$A/version")"
if [ "$method" = PATCH ]; then
  [ -z "${SOMEBODY_ELSE:-}" ] || version=$((version + 1))
  grep -q "\"resourceVersion\":\"$version\"" "$body" || { echo "curl: (22) 409" >&2; exit 22; }
  echo $((version + 1)) >"$A/version"
  sed 's/.*"annotations":{\([^}]*\)}.*/\1/' "$body" >"$A/annotations"
  for key in fingerprint private.asc; do sed "s/.*\"$key\":\"\([^\"]*\)\".*/\1/" "$body" | base64 -d >"$A/$key"; done
fi
printf '{"kind":"PartialObjectMetadata","metadata":{"name":"gitea-merge-key","resourceVersion":"%s","annotations":{%s},"managedFields":[{"f:annotations":{"f:ailab.io/merge-key-number":{}}}]}}' \
  "$(cat "$A/version")" "$(cat "$A/annotations")" >"$out"
CURL

cat >"$WORK/driver.sh" <<'DRIVER'
set -euo pipefail
W="$(cd "$(dirname "$0")" && pwd)"
fail() { echo "FAIL: $*" >&2; tail -n 15 /tmp/init.log /tmp/forge.log >&2 2>/dev/null || true; exit 1; }
ok() { echo "PASS $*"; }

# ---- 1. the Job
A=/tmp/api
mkdir -p "$A" /tmp/shim && cp "$W/curl" /tmp/shim/curl && chmod 755 /tmp/shim/curl
echo 7 >"$A/version" && : >"$A/annotations"
echo throwaway-login >/var/run/secrets/kubernetes.io/serviceaccount/token
job() { # <number> ; what the Job prints goes to /tmp/job.log, and what all its runs printed to /tmp/jobs.log
  local end=0
  rm -rf /work/*
  PATH="/tmp/shim:$PATH" TMPDIR=/work KEY_NUMBER="$1" bash "$W/make-key.sh" >/tmp/job.log 2>&1 || end=$?
  cat /tmp/job.log >>/tmp/jobs.log
  return "$end"
}
nothing_shown() { # no run printed the login or the key, as gpg writes it or as the Secret holds it, or gave one to curl as an argument
  grep -qF -e PRIVATE -e throwaway-login -e "$(sed -n 3p "$A/private.asc")" -e "$(base64 -w 0 "$A/private.asc" | head -c 48)" \
    /tmp/jobs.log "$A/arguments" && fail "a secret is printed or an argument"
  return 0
}
SOMEBODY_ELSE=1 job 1 && fail "a Secret that somebody else changed is overwritten"
[ ! -e "$A/private.asc" ] || fail "the refused run left a key"
job 1 || fail "no key: $(cat /tmp/job.log)"
KEY="$(sed -n 's/^merge key 1 made: \([0-9A-F]\{40\}\)$/\1/p' /tmp/job.log)"
[ -n "$KEY" ] && [ "$(cat "$A/fingerprint")" = "$KEY" ] || fail "the Secret has another fingerprint: $(cat /tmp/job.log)"
grep -q "BEGIN PGP PRIVATE KEY BLOCK" "$A/private.asc" || fail "the Secret has no key"
cp "$A/private.asc" /tmp/first.asc
job 1 || fail "the second run fails: $(cat /tmp/job.log)"
[ "$(cat /tmp/job.log)" = "merge key 1 stays: $KEY" ] && cmp -s "$A/private.asc" /tmp/first.asc || fail "the second run made another key"
job 0 && fail "0 is no number of a key"
nothing_shown
ok "1 the Job makes the key once, and shows neither the key nor its login"

# ---- the forge
export GITEA_APP_INI=/data/gitea/conf/app.ini GITEA_CUSTOM=/data/gitea GITEA_WORK_DIR=/data GITEA_TEMP=/tmp/gitea
export HOME=/data/gitea/git GNUPGHOME=/merge-key-home/gnupg
URL=http://127.0.0.1:3000 PASS=Sample-pass-1
GIT_HOME="$(sed -n 's/^HOME_PATH = //p' "$W/signing.ini")"
mkdir -p /data/gitea/conf "$HOME" /tmp/check /tmp/clone "$GITEA_TEMP"
chmod 700 /tmp/check
cat >"$GITEA_APP_INI" <<INI
[server]
APP_DATA_PATH = /data
HTTP_PORT = 3000
ROOT_URL = $URL/
DISABLE_SSH = true
[database]
DB_TYPE = sqlite3
PATH = /tmp/forge.db
[security]
INSTALL_LOCK = true
PASSWORD_HASH_ALGO = pbkdf2\$1000\$50
[service]
REQUIRE_SIGNIN_VIEW = true
[migrations]
ALLOWED_HOST_LIST = 127.0.0.1
[actions]
ENABLED = false
INI
cat "$W/signing.ini" >>"$GITEA_APP_INI"

init() { # [file with the key] ; the Secret as it is now, then initPreScript
  rm -rf /merge-key/*
  if [ -n "${1:-}" ]; then cp "$1" /merge-key/private.asc; fi
  bash "$W/init.sh" >/tmp/init.log 2>&1 || fail "the init script must never fail: $(cat /tmp/init.log)"
}
again() { # [file with the key] ; the same pod on a node that went down hard: what was in memory is gone, /tmp is not
  rm -rf /merge-key-home/*
  init "$@"
}
pod() { # [file with the key] ; a new pod: every volume is empty
  rm -rf "$GIT_HOME"
  again "$@"
}
pod_key() { sed -n 's/^merge key: \([0-9A-F]\{40\}\)$/\1/p' /tmp/init.log; }
start() {
  gitea web >/tmp/forge.log 2>&1 &
  FORGE=$!
  for _ in $(seq 150); do curl -fs "$URL/api/healthz" >/dev/null 2>&1 && return; sleep 0.2; done
  fail "the forge did not start"
}
stop() { # the forge's container ends, and the agent of gpg with it: one that lives on takes the socket of the next one away
  kill "$FORGE"
  wait "$FORGE" 2>/dev/null || true
  gpgconf --kill all 2>/dev/null || true
}
call() { # <user, or `token`> <method> <path> [json] ; the answer on stdout, exit 1 on a refusal
  local who=(-u "$1:$PASS")
  if [ "$1" = token ]; then who=(-H "@/tmp/token"); fi
  curl -sS --fail-with-body "${who[@]}" -X "$2" -H 'Content-Type: application/json' ${4:+-d "$4"} "$URL/api/v1$3"
}
quiet() { call "$@" >/tmp/answer || fail "$2 $3: $(cat /tmp/answer)"; }

pod
[ "$(tail -1 /tmp/init.log)" = "merge key: NOT READY, merges stay unsigned" ] || fail "a pod without a key does not say so"
gitea migrate >/dev/null 2>&1
gitea admin user create --admin --username owner --password "$PASS" --email owner@example.invalid --must-change-password=false >/dev/null
start
for user in author reviewer outsider; do
  quiet owner POST /admin/users "{\"username\":\"$user\",\"password\":\"$PASS\",\"email\":\"$user@example.invalid\",\"must_change_password\":false}"
done
{ printf 'Authorization: token '; gitea admin user generate-access-token --username reviewer --token-name merge --scopes write:repository --raw 2>/dev/null; } >/tmp/token
quiet owner POST /user/repos '{"name":"estate","private":true}'
quiet owner POST /user/repos '{"name":"mirror","private":true}'
for user in author reviewer; do quiet owner PUT "/repos/owner/estate/collaborators/$user" '{"permission":"write"}'; done

cd /tmp/clone
git init -q -b main
git config user.name t && git config user.email t@example.invalid && git config commit.gpgsign false
git remote add origin "http://owner:$PASS@127.0.0.1:3000/owner/estate.git"
commit() { echo "$1" >"$1" && git add --all && git commit -q -m "$1"; }
commit first && commit second
git push -q origin main main:open
for _ in $(seq 100); do call owner GET /repos/owner/estate | grep -q '"empty":false' && break; sleep 0.2; done # seen by a queue
quiet owner POST /repos/owner/estate/branch_protections '{"rule_name":"main","required_approvals":1,"enable_push":true,"enable_push_whitelist":true,"push_whitelist_usernames":["owner"]}'

signed() { # is REF signed by $KEY, with the public half in /tmp/check?
  git fetch -q "${2:-origin}" "${1:-main}" && GNUPGHOME=/tmp/check git verify-commit FETCH_HEAD 2>/tmp/verify && grep -q "using EDDSA key $KEY" /tmp/verify
}
unsigned() { git fetch -q origin "${1:-main}" && [ "$(git log -1 --format=%G? FETCH_HEAD)" = N ]; }
N=0
ask() { # <base> <approved: yes|no> [where it starts from the base] [one more commit before its own] ; a pull request, open
  N=$((N + 1))
  git fetch -q origin "$1" && git checkout -q -B "work-$N" "FETCH_HEAD${3:-}"
  if [ -n "${4:-}" ]; then commit "$4"; fi
  commit "change-$N" && git push -q origin "work-$N" 2>/dev/null
  quiet author POST /repos/owner/estate/pulls "{\"base\":\"$1\",\"head\":\"work-$N\",\"title\":\"change $N\"}"
  number="$(grep -o '"number":[0-9]*' /tmp/answer | head -1 | cut -d: -f2)"
  if [ "$2" = yes ]; then quiet reviewer POST "/repos/owner/estate/pulls/$number/reviews" '{"event":"APPROVED","body":"fine"}'; fi
  for _ in $(seq 100); do call owner GET "/repos/owner/estate/pulls/$number" | grep -q '"mergeable":true' && break; sleep 0.2; done
}
merge_as() { # <user, or `token`> <repository> <json> ; the open pull request. After a push or an update the forge checks it anew, and
  # says "Please try again later" before it looks at the rule or the style. Only then it is asked again, for 20 seconds.
  for _ in $(seq 100); do
    call "$1" POST "/repos/$2/pulls/$number/merge" "$3" >/tmp/answer 2>/tmp/refusal && return
    grep -q '"message":"Please try again later"' /tmp/answer || return 1
    sleep 0.2
  done
  fail "for 20 seconds the forge says \"try again later\" to the merge of pull request $number of $2"
}
merge() { # <how> [force] ; the pull request that is open, as the second account's token, or by force as the administrator
  who=token
  if [ "${2:-false}" = true ]; then who=owner; fi
  merge_as "$who" owner/estate "{\"Do\":\"$1\",\"force_merge\":${2:-false}}"
}
pull() { # <base> <approved> <how it is merged> [force] [where it starts from the base] [one more commit] ; one pull request, merged
  ask "$1" "$2" "${5:-}" "${6:-}"
  merge "$3" "${4:-false}" || fail "the merge of pull request $number as $3: $(cat /tmp/answer)"
}
update() { # <merge|rebase> [as whom] ; the branch of the open pull request takes what main has, by the forge
  call "${2:-author}" POST "/repos/owner/estate/pulls/$number/update?style=$1" >/tmp/answer 2>/tmp/refusal
}
refused() { grep -q "error: $1" /tmp/refusal; } # <HTTP status> ; the last merge or update
trust() { # take the public half that the forge serves into /tmp/check
  call owner GET /repos/owner/estate/signing-key.gpg >/tmp/public.asc || fail "the public half is not served"
  gpg --homedir /tmp/check --batch --quiet --import /tmp/public.asc 2>/dev/null
}

# ---- 2. no key yet
pull main yes merge
unsigned || fail "a merge is signed without a key"
call owner GET /repos/owner/estate/signing-key.gpg >/dev/null 2>&1 && fail "a public half is served without a key"
stop
ok "2 without a key the forge starts and merges, unsigned"

# ---- 3. the key, and what is signed
pod "$A/private.asc"
[ "$(pod_key)" = "$KEY" ] || fail "the pod has another key: $(cat /tmp/init.log)"
grep -q PRIVATE /tmp/init.log && fail "the init container prints the key"
start
trust
[ "$(gpg --homedir /tmp/check --batch --with-colons --list-keys | awk -F: '$1 == "fpr" { print $10 }')" = "$KEY" ] || fail "another key is served"
[ "$(gpg --homedir /tmp/check --batch --with-colons --list-keys | awk -F: '$1 == "pub" || $1 == "sub" { print $1 $7 $12 }')" = "pubscSC" ] || fail "the key expires, has a subkey, or does more than sign"
if curl -fs "$URL/api/v1/repos/owner/estate/signing-key.gpg" >/dev/null; then fail "the public half is served to everybody"; fi
for style in merge squash rebase rebase-merge; do
  pull main yes "$style" false "~1" # main has moved on: a rebase has something to do
  signed || fail "an approved $style is not signed: $(cat /tmp/verify)"
done
[ "$(git log -1 --format='%an, %cn' FETCH_HEAD)" = "reviewer, reviewer" ] || fail "the committer is another one: $(git log -1 --format='%an, %cn' FETCH_HEAD)"
call owner GET /repos/owner/estate/branches/main | grep -q '"verification":{"verified":true' || fail "the forge does not show its own signature as good"
[ -z "$(find /data -name '.gnupg' -o -name 'private-keys*')" ] || fail "a home of gpg is on the data volume"
grep -rlF -e "PGP PRIVATE KEY" -e "$(sed -n 3p "$A/private.asc")" /data >/dev/null 2>&1 && fail "the key is on the data volume"
ok "3 an approved pull request, merged by a token, is signed as merge, squash, rebase and rebase-merge; the key is in memory only"

# ---- 5. the mirror, while the head is a signed merge
quiet owner POST /repos/owner/estate/push_mirrors "{\"remote_address\":\"$URL/owner/mirror.git\",\"remote_username\":\"owner\",\"remote_password\":\"$PASS\",\"interval\":\"8h0m0s\",\"sync_on_commit\":true}"
quiet owner POST /repos/owner/estate/push_mirrors-sync
head="$(git ls-remote origin main | cut -f1)"
for _ in $(seq 100); do [ "$(git ls-remote "http://owner:$PASS@127.0.0.1:3000/owner/mirror.git" main | cut -f1)" = "$head" ] && break; sleep 0.2; done
signed main "http://owner:$PASS@127.0.0.1:3000/owner/mirror.git" || fail "the mirror's head is not signed"
[ "$(git rev-parse FETCH_HEAD)" = "$head" ] || fail "the mirror has another commit"
ok "5 the mirror has the same commit with the same signature"

# ---- 4. what is not signed
for style in fast-forward-only rebase; do
  pull main yes "$style"
  unsigned || fail "a $style of a branch that is on top of main makes a commit"
done
pull main no merge true
unsigned || fail "a merge without an approval is signed"
git checkout -q -B pushed FETCH_HEAD && commit pushed && git push -q origin pushed:main
unsigned || fail "a push is signed"
pull open yes merge
unsigned open || fail "a merge into a branch without protection is signed"
quiet owner POST /repos/owner/estate/contents/edited '{"branch":"open","content":"eA==","message":"edit"}'
unsigned open || fail "an edit over the API is signed"
quiet author POST /repos/owner/estate/wiki/new '{"title":"page","content_base64":"eA==","message":"page"}'
git fetch -q "http://owner:$PASS@127.0.0.1:3000/owner/estate.wiki.git" main && [ "$(git log -1 --format=%G? FETCH_HEAD)" = N ] || fail "a page of the wiki is signed"
quiet owner POST /user/repos '{"name":"new","private":true,"auto_init":true,"default_branch":"main"}'
git fetch -q "http://owner:$PASS@127.0.0.1:3000/owner/new.git" main && [ "$(git log -1 --format=%G? FETCH_HEAD)" = N ] || fail "a new repository begins signed"
# A rebase writes its commits with another command of git than a merge, so it is asked by itself. Every branch starts below its base.
rebased_unsigned() { # <base> <tip> ; the commits up to TIP are on top of BASE, none is a merge, and nothing after BASE is signed
  git merge-base --is-ancestor "$1" "$2" && [ -z "$(git rev-list --merges "$1..$2")" ] &&
    [ "$(git log --format=%G? "$1..FETCH_HEAD" | sort -u)" = N ]
}
for way in "main no true" "open yes false"; do # no approval, so merged by force; an approval, and a branch without protection
  read -r base approved force <<<"$way"
  for style in update rebase rebase-merge; do
    git fetch -q origin "$base" || fail "the base $base cannot be fetched"
    before="$(git rev-parse FETCH_HEAD)" written="$base" tip=FETCH_HEAD
    if [ "$style" = update ]; then
      ask "$base" "$approved" "~1" "between-$N"
      update rebase || fail "the forge updates no branch by rebase ($way): $(cat /tmp/answer)"
      written="work-$N"
    else
      pull "$base" "$approved" "$style" "$force" "~1" "between-$N"
    fi
    if [ "$style" = rebase-merge ]; then tip="FETCH_HEAD^2"; fi
    git fetch -q origin "$written" && rebased_unsigned "$before" "$tip" || fail "$style, approved: $approved, into $base: a commit of the rebase is signed, or nothing was rebased"
  done
done
# an account that is no member, without an approval: it updates its pull request to a repository that it can only read, and merges
# in its own fork, where no branch is protected
FORK="http://outsider:$PASS@127.0.0.1:3000/outsider/readable.git"
quiet owner POST /user/repos '{"name":"readable","private":false}'
git push -q "http://owner:$PASS@127.0.0.1:3000/owner/readable.git" main
for _ in $(seq 100); do call owner GET /repos/owner/readable | grep -q '"empty":false' && break; sleep 0.2; done
quiet owner POST /repos/owner/readable/branch_protections '{"rule_name":"main","required_approvals":1}'
quiet outsider POST /repos/owner/readable/forks '{}'
for _ in $(seq 100); do git ls-remote "$FORK" main 2>/dev/null | grep -q main && break; sleep 0.2; done
for style in update rebase rebase-merge; do
  where=outsider written=main tip=FETCH_HEAD
  if [ "$style" = update ]; then where=owner written="theirs-$style"; fi
  if [ "$style" = rebase-merge ]; then tip="FETCH_HEAD^2"; fi
  git checkout -q -B "theirs-$style" main~1 && commit "theirs-$style" && git push -q "$FORK" "theirs-$style" 2>/dev/null
  quiet outsider POST "/repos/$where/readable/pulls" "{\"base\":\"main\",\"head\":\"outsider:theirs-$style\",\"title\":\"theirs\"}"
  number="$(grep -o '"number":[0-9]*' /tmp/answer | head -1 | cut -d: -f2)"
  for _ in $(seq 100); do call outsider GET "/repos/$where/readable/pulls/$number" | grep -q '"mergeable":true' && break; sleep 0.2; done
  if [ "$style" = update ]; then
    quiet outsider POST "/repos/$where/readable/pulls/$number/update?style=rebase"
  else
    merge_as outsider "$where/readable" "{\"Do\":\"$style\"}" || fail "the merge in the fork as $style: $(cat /tmp/answer)"
  fi
  git fetch -q "$FORK" "$written" && rebased_unsigned main "$tip" || fail "$style, by the account outsider in $where/readable: a commit of the rebase is signed, or nothing was rebased"
done
pull main yes merge
signed || fail "the next approved merge is not signed"
quiet owner PATCH /repos/owner/estate/branch_protections/main '{"required_approvals":2,"block_on_rejected_reviews":true}'
ask main yes
quiet owner POST "/repos/owner/estate/pulls/$number/reviews" '{"event":"REQUEST_CHANGES","body":"no"}'
merge merge && fail "one approval of two, and a rejection: the forge merges it"
refused 405 || fail "the merge that the rule forbids ends in another way: $(cat /tmp/refusal)"
merge merge true || fail "the administrator cannot force it: $(cat /tmp/answer)"
signed || fail "a forced merge with one approval is not signed any more: say so in the runbook"
quiet owner PATCH /repos/owner/estate/branch_protections/main '{"required_approvals":1,"block_on_rejected_reviews":false}'
ok "4 a fast-forward, a rebase with nothing to do, a forced merge without an approval, a push, an edit, a wiki page, a new repository and a merge elsewhere are not signed, nor what a rebase writes without an approval or without protection, nor an update by rebase by an account that can only read the repository, nor its rebases in its own fork; a forced merge with one approval is"

# ---- 9. a rebase, and the settings that forbid it
ask main yes "~1"
before="$(git ls-remote origin main)"
update rebase || fail "the forge updates no branch by rebase any more: $(cat /tmp/answer)"
signed "work-$N" || fail "an update by rebase is not signed any more: say so in the runbook"
[ "$(git ls-remote origin main)" = "$before" ] || fail "an update of a branch moved main"
pull main yes rebase-merge false "~1" "between-$N"
signed || fail "a rebase-merge is not signed"
GNUPGHOME=/tmp/check git verify-commit FETCH_HEAD^2~1 2>/dev/null && git cat-file -e "FETCH_HEAD^2~1:between-$((N - 1))" &&
  ! git cat-file -e "FETCH_HEAD^2~1:change-$N" 2>/dev/null || fail "the commits in the middle of a rebase are not signed any more: say so in the runbook"
quiet owner PATCH /repos/owner/estate "$(cat "$W/merge-styles.json")"
ask main yes "~1"
for who in author owner; do
  update rebase "$who" && fail "$who updates a branch by rebase"
  refused 403 || fail "the update by rebase ends in another way: $(cat /tmp/refusal)"
done
unsigned "work-$N" || fail "the refused update changed the branch"
before="$(git ls-remote origin main)"
update merge || fail "the forge updates no branch by merge: $(cat /tmp/answer)"
unsigned "work-$N" || fail "an update by merge is signed"
[ "$(git ls-remote origin main)" = "$before" ] || fail "an update of a branch moved main"
for _ in $(seq 100); do call owner GET "/repos/owner/estate/pulls/$number" | grep -q '"mergeable":true' && break; sleep 0.2; done
for style in rebase rebase-merge fast-forward-only; do # the branch is on top of main now, so each of them could be done
  for force in false true; do
    merge "$style" "$force" && fail "the forge merges by $style, force $force"
    refused 405 && grep -q "merge style" /tmp/answer || fail "a merge by $style ends in another way: $(cat /tmp/refusal /tmp/answer)"
  done
done
merge merge || fail "the merge after an update by merge: $(cat /tmp/answer)"
signed || fail "the merge after an update by merge is not signed"
pull main yes squash false "~1"
signed || fail "a squash is not signed"
ok "9 what a rebase writes for an approved pull request into a protected branch is signed, merged or not; with the settings of ailab-merge-styles.json there is no rebase and no fast-forward, and merge and squash are signed as before"

# ---- 6. the next starts
stop && start
pull main yes merge
signed || fail "the forge's process, started again in the same pod, does not sign"
stop
pod "$A/private.asc"
start
pull main yes merge
signed || fail "the next pod does not sign with the same key"
FIRST="$(git rev-parse FETCH_HEAD)"
stop
ok "6 a second start of the process and a new pod sign with the same key"

# ---- 7. another key
OLD="$KEY"
job 2 || fail "no second key: $(cat /tmp/job.log)"
KEY="$(cat "$A/fingerprint")"
[ "$KEY" != "$OLD" ] && grep -qx "merge key 2 made: $KEY" /tmp/job.log || fail "a higher number makes no other key: $(cat /tmp/job.log)"
job 1 || fail "a number that went down again is an error, every hour: $(cat /tmp/job.log)"
[ "$(cat "$A/fingerprint")" = "$KEY" ] && grep -q "^merge key 2 stays: $KEY" /tmp/job.log || fail "a lower number changed the Secret: $(cat /tmp/job.log)"
nothing_shown
init "$A/private.asc" # in the pod that had the first key
[ "$(pod_key)" = "$KEY" ] || fail "the init script, run again in the same pod, does not take the new key: $(cat /tmp/init.log)"
pod "$A/private.asc"
start
pull main yes merge
signed && fail "the first public half vouches for the second key"
trust
signed || fail "the merge is not signed by the second key: $(cat /tmp/verify)"
GNUPGHOME=/tmp/check git verify-commit "$FIRST" 2>/dev/null || fail "a merge of the first key is not good any more"
stop
ok "7 a higher number makes another key, a lower one nothing; the first public half does not vouch for the new key, and its own merges stay good"

# ---- 8. a key that does not work, and the forge goes on
echo "no key" >/tmp/garbage
for bad in "again" "again /tmp/garbage" "pod" "pod /tmp/garbage" reverted; do
  pod "$A/private.asc" # the start before had a key
  case "$bad" in
  reverted) rm -rf /merge-key-home/* /merge-key/* "$GIT_HOME" ;; # no script and no volumes, but app.ini keeps its settings
  *) $bad ;;
  esac
  [ "$bad" = reverted ] || grep -q "NOT READY" /tmp/init.log || fail "a key that cannot be read is not reported"
  start
  ask main yes
  merge merge || fail "without a key ($bad) the forge refuses an approved merge: $(cat /tmp/answer)"
  unsigned || fail "the merge is signed without a key"
  stop
done
pod "$A/private.asc"
mkdir -p /tmp/broken && printf '#!/bin/sh\nexit 2\n' >/tmp/broken/gpg && chmod 755 /tmp/broken/gpg
PATH="/tmp/broken:$PATH" start
(pull main yes merge) >/dev/null 2>&1 && fail "a key that breaks after the start no longer refuses merges: say so in the runbook"
stop
ok "8 with a key that cannot be read, or none, in a new pod or in the same one, or with all of this taken out, the forge merges, unsigned; one that breaks after the start refuses merges until the next one"
echo "ALL PASS"
DRIVER

if [ "${1:-}" = "--prepare" ]; then
  echo "$IMAGE"
  exit 0
fi

# The Job names this image by digest too, and nothing else asks for that digest before the cluster does. It has to be the one that
# the registry gives for the tag now. Red also when upstream published the tag again: then the Job's digest has to move.
digest="$(sed -n 's|^ *image: docker\.gitea\.com/gitea:[^@ ]*@\(sha256:[0-9a-f]*\)$|\1|p' "$ROOT/kubernetes/apps/apps/gitea/merge-key/merge-key.yaml")"
docker pull --quiet "$IMAGE" >/dev/null
pulled="$(docker image inspect --format '{{join .RepoDigests " "}}' "$IMAGE")"
case " $pulled " in
*" docker.gitea.com/gitea@${digest:-none} "*) echo "PASS 0 the Job's digest is the one of $IMAGE" ;;
*) echo "FAIL: the Job's image names ${digest:-no digest}, and $IMAGE is $pulled" >&2; exit 1 ;;
esac

chmod -R a+rX "$WORK"
memory="uid=1000,gid=1000,mode=2777"
docker run --rm --network none --user 1000:1000 --memory 2g --tmpfs /data:uid=1000,gid=1000,mode=2770,exec \
  --tmpfs "/merge-key:$memory" --tmpfs "/merge-key-home:$memory" --tmpfs "/work:$memory" \
  --tmpfs "/var/run/secrets/kubernetes.io/serviceaccount:$memory" \
  -v "$WORK:/w:ro" --entrypoint bash "$IMAGE@$digest" /w/driver.sh
