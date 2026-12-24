#!/bin/sh
# Throwaway credentials for the test control plane (compose.yaml): a CA and the kube-apiserver's serving
# certificate, the service-account signing key, and one static token per identity. Static tokens let the
# test act as the REAL ServiceAccount names, so the repo's own RBAC and admission policies decide:
#   admin             system:masters (setup, and the "cluster admin" the PV guard must also stop)
#   kcm               system:masters (kube-controller-manager)
#   lpp               the local-path provisioner's ServiceAccount
#   reaper            the relay-workspace reaper's ServiceAccount
# Nothing here is an estate credential; the volume is removed by `docker compose down -v`.
set -eu
cd /state
[ -f done ] && exit 0
# Python 3.13+ verifies strictly (X509_STRICT): the CA needs key usage, the leaf its key identifiers.
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 2 -subj /CN=relay-workspace-test-ca \
  -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null
openssl req -newkey rsa:2048 -nodes -keyout server.key -out server.csr -subj /CN=kube-apiserver 2>/dev/null
printf '%s\n' "subjectAltName=DNS:localhost,IP:127.0.0.1,IP:10.251.27.10" "basicConstraints=critical,CA:FALSE" \
  "keyUsage=critical,digitalSignature,keyEncipherment" "extendedKeyUsage=serverAuth" \
  "subjectKeyIdentifier=hash" "authorityKeyIdentifier=keyid" > san.ext
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out server.crt -days 2 -extfile san.ext 2>/dev/null
openssl genrsa -out sa.key 2048 2>/dev/null
openssl rsa -in sa.key -pubout -out sa.pub 2>/dev/null
ADMIN=$(openssl rand -hex 24); KCM=$(openssl rand -hex 24); LPP=$(openssl rand -hex 24); REAPER=$(openssl rand -hex 24)
{
  echo "$ADMIN,admin,u-admin,\"system:masters\""
  echo "$KCM,system:kube-controller-manager,u-kcm,\"system:masters\""
  echo "$LPP,system:serviceaccount:local-path-storage:local-path-provisioner-service-account,u-lpp,\"system:serviceaccounts,system:serviceaccounts:local-path-storage\""
  echo "$REAPER,system:serviceaccount:relay-workspace-reaper:relay-workspace-reaper,u-reaper,\"system:serviceaccounts,system:serviceaccounts:relay-workspace-reaper\""
} > tokens.csv
kubeconfig() {
  printf '%s\n' "apiVersion: v1" "kind: Config" \
    "clusters: [{name: t, cluster: {server: 'https://127.0.0.1:6443', certificate-authority: /state/ca.crt}}]" \
    "users: [{name: u, user: {token: '$2'}}]" \
    "contexts: [{name: c, context: {cluster: t, user: u}}]" \
    "current-context: c" > "$1.kubeconfig"
}
kubeconfig kcm "$KCM"
kubeconfig lpp "$LPP"
printf '%s' "$ADMIN" > admin.token
printf '%s' "$LPP" > lpp.token
printf '%s' "$REAPER" > reaper.token
mkdir -p lpp
touch done
