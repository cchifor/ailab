#!/bin/sh
# The throwaway PKI of test_gitea_internal_tls_runtime.py, made in the pinned openssl image: a CA, and the pairs the test
# mounts in turn. a, b and e are valid pairs for the door's name. c and d are two more, and the test mounts c's
# certificate with d's key, a pair that does not match. Usage: pki.sh NAME, with /o the output directory and /t this one.
set -eu
name=$1
export SAN="DNS:$name" # openssl.cnf's v3_leaf; openssl reads it when it loads the file, for every command
cd /o
openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out ca.key 2>/dev/null
openssl req -x509 -new -key ca.key -days 2 -config /t/openssl.cnf -extensions v3_ca -subj /CN=gitea-internal-tls-test-ca \
	-out ca.crt
serial=1000
for p in a b c d e; do
	mkdir -p "$p"
	openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$p/tls.key" 2>/dev/null
	openssl req -new -key "$p/tls.key" -config /t/openssl.cnf -subj "/CN=$name" -out "$p/tls.csr"
	serial=$((serial + 1))
	openssl x509 -req -in "$p/tls.csr" -CA ca.crt -CAkey ca.key -set_serial "$serial" -days 2 \
		-extfile /t/openssl.cnf -extensions v3_leaf -out "$p/tls.crt" 2>/dev/null
	rm "$p/tls.csr"
done
rm ca.key
chmod -R a+rX /o
