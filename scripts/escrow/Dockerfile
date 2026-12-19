# Owner-escrow tools (docs/runbooks/owner-escrow.md). Two targets:
#   base: python + pyrage, for mk-escrow.py, try-pass.py, verify-bundle.py and selftest.py (run with no network)
#   k:    base + kubectl, for mk-bundle.py and upload.sh (they talk to the cluster)
# Every input is pinned by digest or hash: the k image sees tier-0 secrets in plaintext.
FROM registry.k8s.io/kubectl:v1.35.0@sha256:0bb95b2a450875fc8ceaea2f9987a99fe27c228846e2e00b93b65ebb0d59034e AS kubectl

FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS base
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.txt \
 && python -c "import importlib.metadata as m; print('pyrage', m.version('pyrage'))"
RUN useradd -u 10001 -m escrow
USER escrow
WORKDIR /tools

FROM base AS k
COPY --from=kubectl /bin/kubectl /usr/local/bin/kubectl
