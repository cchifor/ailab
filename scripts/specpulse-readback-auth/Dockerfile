# The read-back authorization helper (scripts/specpulse-readback-auth.sh) and the read-back's verified download (built by both,
# at run time). This image holds the Drive refresh token and the crypt keys while it runs, so both bases are pinned by digest
# and no package manager runs: the pinned rclone binary (the same rclone/rclone:1.76.1 as the cluster's jobs) on the pinned
# python, which runs authorize.py (with its callback forwarder), build_conf.py and verify_conf.py. A Renovate digest bump
# changes it like any other pin.
FROM rclone/rclone:1.76.1@sha256:62dae32d3bf7a5d665b6bdb184ae8a154f94a4ef3481de0172d9f25768166134 AS rclone
FROM python:3.15-alpine@sha256:8cec9d3b3500a37c019f8688183b2416eef3b243d5b2ca2c080a58db15762f20
COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone
COPY authorize.py build_conf.py verify_conf.py /opt/sp/
