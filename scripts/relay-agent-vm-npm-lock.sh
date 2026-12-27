#!/usr/bin/env bash
# relay-agent-vm-npm-lock.sh <claude-code|codex|pi> <version>
#
# Makes the npm lock from which the agent VM image installs one version of a harness:
# ansible/roles/relay_agent_vm/files/npm/<tool>/<version>/package.json and package-lock.json. A pull request that pins a relay
# release with another Codex or Pi, or moves Claude Code in the tool manifest, needs one; the pin tool, the role and the
# offline test refuse a version without it (docs/runbooks/relay-agent-vm-image.md, "What is fixed, and how it moves").
#
# Needs Docker and the npm registry, no credential. npm only resolves here (--package-lock-only): no package is unpacked and
# no script of one runs. npm 11, because npm 10 leaves out which C library a platform package is for.
#
# Pi asks for the packages of its own family by range, so the lock would name the newest of today beside an older Pi. They
# are held at Pi's own version with `overrides`.
set -euo pipefail
IMAGE=docker.io/library/node:24@sha256:94e2ee3f505eff24c7ce2b866a6df9285f9652c42c9beefd1070ec3effc13e1f

tool=${1:-} version=${2:-}
case "$tool" in
  claude-code) package=@anthropic-ai/claude-code family= ;;
  codex) package=@openai/codex family= ;;
  pi) package=@earendil-works/pi-coding-agent family=@earendil-works/ ;;
  *) echo "usage: $0 <claude-code|codex|pi> <version>" >&2; exit 2 ;;
esac
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "an exact version, not '$version'" >&2; exit 2; }

root=$(cd "$(dirname "$0")/.." && pwd)
into="$root/ansible/roles/relay_agent_vm/files/npm/$tool/$version"
if [ -e "$into" ]; then
  echo "$into is there already: a lock is not written over" >&2
  exit 1
fi
made=$(mktemp) new=
trap 'rm -rf "$made" ${new:+"$new"}' EXIT  # what this run made, and nothing of another one
docker run --rm -i --user 1000:1000 -e HOME=/tmp -e npm_config_update_notifier=false \
  -e TOOL="$tool" -e PACKAGE="$package" -e VERSION="$version" -e FAMILY="$family" --entrypoint node "$IMAGE" - > "$made" <<'NODE'
const { execFileSync } = require("node:child_process");
const { mkdtempSync, readFileSync, rmSync, writeFileSync } = require("node:fs");
const { TOOL, PACKAGE, VERSION, FAMILY } = process.env;
process.chdir(mkdtempSync("/tmp/lock-"));
const write = (held) => writeFileSync("package.json", JSON.stringify({
  name: "relay-agent-vm-" + TOOL, private: true, dependencies: { [PACKAGE]: VERSION },
  ...(held.length ? { overrides: Object.fromEntries(held.map((name) => [name, VERSION])) } : {}),
}, null, 2) + "\n");
// `shallow`: the platform packages of a CLI stay below it, as `npm install -g` leaves them.
const lock = () => {
  rmSync("package-lock.json", { force: true });
  execFileSync("npm", ["install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund",
    ...(FAMILY ? [] : ["--install-strategy=shallow"])], { stdio: ["ignore", "ignore", "inherit"] });
  return JSON.parse(readFileSync("package-lock.json", "utf8")).packages;
};
const relatives = (packages) => [...new Set(Object.keys(packages).map((path) => path.split("node_modules/").pop())
  .filter((name) => FAMILY && name.startsWith(FAMILY) && name !== PACKAGE))].sort();
let held = [], packages;
for (let round = 0; ; round++) {
  if (round === 5) throw Error("the family of " + PACKAGE + " does not settle");
  write(held);
  packages = lock();
  const now = relatives(packages);
  if (JSON.stringify(now) === JSON.stringify(held)) break;
  held = now;
}
for (const [path, one] of Object.entries(packages))
  if (path && !(one.integrity?.startsWith("sha512-") && one.resolved?.startsWith("https://registry.npmjs.org/")))
    throw Error(path + " has no integrity, or is not from the registry");
process.stdout.write(JSON.stringify({ own: readFileSync("package.json", "utf8"), lock: readFileSync("package-lock.json", "utf8") }));
NODE
# Beside its place, and moved there when both files are whole: a directory of a version is a lock, or the next call would refuse.
# Each run has a directory of its own: of two for one version the second finds the lock of the first there, and the move fails.
mkdir -p "$(dirname "$into")"
new=$(mktemp -d "$into.XXXXXX")
chmod "$(umask -S)" "$new"  # as mkdir makes one; mktemp's own is closed to everybody else
python3 - "$made" "$new" <<'PY'
import json
import pathlib
import sys

made, into = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")), pathlib.Path(sys.argv[2])
for name, key in (("package.json", "own"), ("package-lock.json", "lock")):
    (into / name).write_bytes(made[key].encode())
PY
packages=$(grep -c '"integrity"' "$new/package-lock.json")
mv -T "$new" "$into"
echo "$into: $packages packages"
