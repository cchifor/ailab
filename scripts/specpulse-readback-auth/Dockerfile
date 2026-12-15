# The read-back authorization helper (scripts/specpulse-readback-auth.sh) and the read-back's verified download: the pinned
# rclone, plus socat to forward the published callback port to rclone's loopback-only listener, and python3 for
# authorize.py, build_conf.py and verify_conf.py.
FROM rclone/rclone:1.76.1
RUN apk add --no-cache socat python3
COPY authorize.py build_conf.py verify_conf.py /opt/sp/
