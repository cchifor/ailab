# Tooling container for the SpecPulse hosted backup and drill (phase 2.5, D8): python, age, kubectl, a PostgreSQL client,
# GNU tar. No kubeconfig and no checkout are baked in. The DECRYPTOR role runs this same image with --network none and
# neither mounted. Build: `docker build -t sp-backup-tools:local scripts/specpulse_backup`.
FROM registry.k8s.io/kubectl@sha256:ffa73f706fa1bd37dee6b5300670334b0275a8754ac263f7623b1ff51e219c21 AS kubectl

FROM mirror.gcr.io/library/python:3.14-slim@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76
RUN apt-get update \
 && apt-get install -y --no-install-recommends age tar postgresql-client \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir pyyaml==6.0.3
COPY --from=kubectl /bin/kubectl /usr/local/bin/kubectl
# Installed INTO site-packages (root-owned, read-only to the sp user), so `python -I`, which ignores PYTHONPATH and the
# script directory, imports it. There is deliberately no PYTHONPATH.
COPY . /usr/local/lib/python3.14/site-packages/specpulse_backup/
RUN python -I -c "import specpulse_backup.cli, specpulse_backup.keygen, specpulse_backup.podjob, specpulse_backup.verify" \
 && python -I -m specpulse_backup.cli --help >/dev/null
ENV PYTHONDONTWRITEBYTECODE=1
RUN useradd --uid 10001 --create-home sp
USER 10001
WORKDIR /home/sp
