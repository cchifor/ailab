# Owner-escrow tools (docs/runbooks/owner-escrow.md). Two targets:
#   base: python + pyrage, for mk-escrow.py, try-pass.py, verify-bundle.py and selftest.py (run with no network)
#   k:    base + kubectl, for mk-bundle.py and upload.sh (they talk to the cluster)
# Every input is pinned by digest or hash: the k image sees tier-0 secrets in plaintext.
FROM registry.k8s.io/kubectl:v1.35.0@sha256:0bb95b2a450875fc8ceaea2f9987a99fe27c228846e2e00b93b65ebb0d59034e AS kubectl

FROM python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f AS base
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.txt \
 && python -c "import importlib.metadata as m; print('pyrage', m.version('pyrage'))"
RUN useradd -u 10001 -m escrow
USER escrow
WORKDIR /tools

FROM base AS k
COPY --from=kubectl /bin/kubectl /usr/local/bin/kubectl
