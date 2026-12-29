# QEMU for ../test-build-vm.sh. Nothing is installed on the machine that runs it. The script removes the image at its end, and when it
# was killed the next run does.
FROM debian:13@sha256:db311a288aef4e4e0a3c2c1de9a948150774c7a16ac449fc117c899faff8902c
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  qemu-system-x86 qemu-utils genisoimage git python3 python3-yaml python3-jinja2 ca-certificates \
  && rm -rf /var/lib/apt/lists/* && mkdir -p /in /trial
COPY trial.py /usr/local/lib/trial.py
# The hard end, whatever hangs.
ENTRYPOINT ["timeout", "--kill-after=30", "3000", "python3", "-B", "/usr/local/lib/trial.py"]
