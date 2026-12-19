# Owner-escrow tools (docs/runbooks/owner-escrow.md). Two targets:
#   base: python + pyrage, for mk-escrow.py and try-pass.py (run with no network)
#   k:    base + kubectl, for mk-bundle.py and upload.sh (they talk to the cluster)
FROM registry.k8s.io/kubectl:v1.35.0 AS kubectl

FROM python:3.12-slim AS base
RUN pip install --no-cache-dir "pyrage==1.4.0" \
 && python -c "import importlib.metadata as m; print('pyrage', m.version('pyrage'))"
RUN useradd -u 10001 -m escrow
USER escrow
WORKDIR /tools

FROM base AS k
COPY --from=kubectl /bin/kubectl /usr/local/bin/kubectl
