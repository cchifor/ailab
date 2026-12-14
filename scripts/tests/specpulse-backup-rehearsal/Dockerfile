# Rehearsal driver image: the tooling image plus the docker CLI, run as root with the Docker socket. Local only.
FROM docker:29-cli AS docker
FROM sp-backup-tools:local
USER 0
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
