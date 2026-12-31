#!/usr/bin/env bash
# nibe-ingress-check.sh - prove that only the edge proxy reaches the nibe pods, so that nobody else can hand the app
# Authelia's Remote-User/Remote-Groups headers (kubernetes/apps/infrastructure/nibe-operator/ingress-edge-proxy-only.yaml).
# Run AFTER the nibe app is deployed and Ready, from a host with `kubectl --context admin@ai`:
#
#   bash scripts/edge/nibe-ingress-check.sh
#
# 1. Positive control: the edge proxy itself (busybox wget in its caddy container) gets an HTTP answer from the nibe
#    Service. Without it a refusal below could only mean that nibe is down.
# 2. Short-lived curl pods (deleted afterwards, also on Ctrl-C) send FORGED headers (Remote-User: forged,
#    Remote-Groups: admins) to the nibe Service and to a nibe pod IP, and must be refused:
#      $OTHER_NS (default), no label                          -> blocked
#      edge ns, label app.kubernetes.io/name=cloudflared      -> blocked (the chart's admitCloudflared cannot reopen it)
#    "Blocked" needs evidence: curl exit 28 (the SYN was dropped; policy-deny-response is none, so a policy drop is a
#    timeout) AND the same pod reaching the edge proxy's direct listener :8443 (open to every pod) as a control. A
#    refusal (exit 7) or anything else is "could not tell", never a pass.
#    No probe carries app.kubernetes.io/name=edge-proxy: the edge-proxy DaemonSet selects by that label alone and would
#    adopt the pod.
# 3. Hubble: the cilium agent on each nibe pod's node (an ingress drop is recorded where the destination runs) must
#    list a DROPPED flow from every probe pod.
# Exit: 0 = every expectation held; 1 = a policy expectation failed; 2 = could not tell.
set -euo pipefail
CTX="${KUBE_CONTEXT:-admin@ai}"
K=(kubectl --context "$CTX")
IMG="curlimages/curl:8.11.1@sha256:c1fe1679c34d9784c1b0d1e5f62ac0a79fca01fb6377cdd33e90473c6f9f9a69"
RUN="nibe-ingress-$(date +%s)-$RANDOM"
OTHER_NS="${OTHER_NS:-default}"
SVC="http://nibe.nibe.svc.cluster.local/api/health"
fail=0
infra=0
n=0
probes=()

cleanup() {
  for ns in edge "$OTHER_NS"; do
    "${K[@]}" -n "$ns" delete pods -l "nibe-ingress-check=$RUN" --wait=false --ignore-not-found >/dev/null 2>&1 || true
  done
}
trap cleanup EXIT
trap 'exit 130' INT TERM

nibe_pod=$("${K[@]}" -n nibe get pods \
  -o jsonpath='{range .items[?(@.status.podIP)]}{.metadata.name}{" "}{.status.podIP}{"\n"}{end}' | head -n1)
[ -n "$nibe_pod" ] || { echo "no nibe pod with an IP: deploy the app first"; exit 2; }
nibe_ip=${nibe_pod#* }
nibe_pod=${nibe_pod%% *}
edge_ip=$("${K[@]}" -n edge get pods -l app.kubernetes.io/name=edge-proxy \
  -o jsonpath='{range .items[?(@.status.podIP)]}{.status.podIP}{"\n"}{end}' | head -n1)
[ -n "$edge_ip" ] || { echo "no edge-proxy pod with an IP"; exit 2; }

# 1. the admitted peer
if out=$("${K[@]}" -n edge exec ds/edge-proxy -c caddy -- wget -q -S -O /dev/null -T 6 "$SVC" 2>&1); then
  echo "ok   edge/edge-proxy -> $SVC: $(grep -m1 'HTTP/' <<<"$out" || echo 2xx)"
else
  echo "ERR  edge/edge-proxy -> $SVC got no 2xx ($(grep -m1 'HTTP/\|wget:' <<<"$out" || true)): the refusals below would prove nothing"
  exit 2
fi

verdict() { # <"<http_code> rc=<exit>"> -> open | blocked | error
  local re='^([0-9]{3}) rc=([0-9]+)$'
  if [[ "$1" =~ $re ]]; then
    if [ "${BASH_REMATCH[2]}" = 0 ] && [[ "${BASH_REMATCH[1]}" =~ ^[1-5] ]]; then echo open; return; fi
    [ "${BASH_REMATCH[2]}" = 28 ] && { echo blocked; return; }
  fi
  echo error
}

probe() { # <ns> <label-value|-> <what>
  local ns="$1" label="$2" what="$3" name labels out ctl key line got
  n=$((n + 1))
  name="$RUN-$n"
  labels="nibe-ingress-check: \"$RUN\""
  [ "$label" = "-" ] || labels="$labels, app.kubernetes.io/name: $label"
  if ! "${K[@]}" create -f - >/dev/null <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: $name
  namespace: $ns
  labels: { $labels }
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: { runAsNonRoot: true, runAsUser: 65532, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: $IMG
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
      command: [/bin/sh, -c]
      args:
        - |
          r() { curl -s -o /dev/null -w '%{http_code}' --connect-timeout 4 -m 6 "\$@"; echo " rc=\$?"; }
          f() { r -H 'Remote-User: forged' -H 'Remote-Groups: admins' -H 'Remote-Email: forged@example.invalid' "\$@"; }
          echo "svc \$(f '$SVC')"
          echo "pod \$(f 'http://$nibe_ip:8000/api/health')"
          echo "control \$(r -k --resolve 'router.chifor.me:8443:$edge_ip' https://router.chifor.me:8443/)"
EOF
  then
    echo "ERR  $what: could not create the probe pod"; infra=1; return
  fi
  if ! "${K[@]}" -n "$ns" wait --for=jsonpath='{.status.phase}'=Succeeded "pod/$name" --timeout=120s >/dev/null 2>&1; then
    echo "ERR  $what: the probe pod did not complete ($("${K[@]}" -n "$ns" get pod "$name" -o jsonpath='{.status.phase}' 2>/dev/null))"
    infra=1; return
  fi
  out=$("${K[@]}" -n "$ns" logs "$name" 2>/dev/null || true)
  ctl=$(printf '%s\n' "$out" | sed -n 's/^control //p')
  if [ "$(verdict "$ctl")" != open ]; then
    echo "ERR  $what: control (direct listener :8443) failed: '$ctl'; a missing answer proves nothing"
    infra=1; return
  fi
  probes+=("$ns/$name")
  for key in svc pod; do
    line=$(printf '%s\n' "$out" | sed -n "s/^$key //p")
    got=$(verdict "$line")
    if [ "$got" = blocked ]; then
      echo "ok   $what -> nibe $key, forged Remote-*: blocked ($line; control $ctl)"
    elif [ "$got" = open ]; then
      echo "FAIL $what -> nibe $key, forged Remote-*: ANSWERED ($line)"; fail=1
    else
      echo "ERR  $what -> nibe $key: inconclusive curl outcome '$line'"; infra=1
    fi
  done
}

probe "$OTHER_NS" - "$OTHER_NS/unlabelled"
probe edge cloudflared "edge/cloudflared-label"

# 3. Hubble, on every node that runs a nibe pod
flows=""
for node in $("${K[@]}" -n nibe get pods -o jsonpath='{range .items[*]}{.spec.nodeName}{"\n"}{end}' | sort -u); do
  agent=$("${K[@]}" -n kube-system get pods -l k8s-app=cilium --field-selector "spec.nodeName=$node" -o name | head -n1)
  [ -n "$agent" ] || { echo "ERR  no cilium agent on $node"; infra=1; continue; }
  flows+=$("${K[@]}" -n kube-system exec "$agent" -c cilium-agent -- \
    hubble observe --since 15m --to-namespace nibe --verdict DROPPED -o compact 2>/dev/null || true)$'\n'
done
for p in "${probes[@]}"; do
  if hits=$(printf '%s' "$flows" | grep -F "$p:"); then
    echo "ok   Hubble: $(printf '%s\n' "$hits" | wc -l) DROPPED flow(s) from $p, e.g."
    printf '%s\n' "$hits" | head -n1 | sed 's/^/       /'
  else
    echo "ERR  Hubble shows no DROPPED flow from $p (ring buffer rolled over, or not a policy drop)"; infra=1
  fi
done

[ "$fail" = 0 ] || exit 1
[ "$infra" = 0 ] || exit 2
echo "all expectations held"
