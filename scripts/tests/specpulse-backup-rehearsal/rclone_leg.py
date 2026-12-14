"""Checks for the unscheduled SpecPulse off-site leg (kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml).

Called by rehearsal.py with its helpers. The leg's script is extracted from the manifest and run in the pinned rclone image
against local stand-in remotes: empty source, interrupted upload, retry, source loss above the floor, a failed destination
write, and an attempt to change an immutable object."""
RCLONE = "rclone/rclone:1.76.1"


def rclone_leg_checks(check, volume, d, REPO):
    """The unscheduled SpecPulse off-site leg's script, extracted from its manifest, against local stand-in remotes."""
    import yaml
    doc = yaml.safe_load((REPO / "kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml").read_text())
    script = doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["args"][0]
    src, dst = volume("rsrc"), volume("rdst")

    def sh(vol, cmd, ro=False):
        return d("run", "--rm", "--entrypoint", "sh", "-v", "%s:/v%s" % (vol, ":ro" if ro else ""), RCLONE, "-c", cmd,
                 check_rc=False)

    def leg(dst_ro=False):
        return d("run", "--rm", "--network", "none", "--entrypoint", "sh", "-e", "SP_SRC=/src", "-e", "SP_DST=/dst",
                 "-e", "SP_FLOOR=1000", "-v", "%s:/src" % src, "-v", "%s:/dst%s" % (dst, ":ro" if dst_ro else ""), RCLONE,
                 "-c", script, check_rc=False).returncode

    def listing(vol):
        return sh(vol, "cd /v && find . -type f | sort").stdout.decode().split()

    def gen(name, marker=True, size=2000):
        sh(src, "mkdir -p /v/%s && head -c %d /dev/urandom > /v/%s/pg.age && head -c %d /dev/urandom > /v/%s/control.age"
           % (name, size, name, size, name))
        if marker:
            sh(src, "echo complete > /v/%s/COMPLETE" % name)

    check("rclone leg: an empty source is refused (floor)", leg() != 0)
    gen("20261214T101500Z")
    check("rclone leg: a complete generation is copied, marker included", leg() == 0
          and "./20261214T101500Z/COMPLETE" in listing(dst) and "./20261214T101500Z/pg.age" in listing(dst))
    check("rclone leg: a retry is idempotent", leg() == 0)
    gen("20261214T111500Z", marker=False)
    leg()
    got = listing(dst)
    check("rclone leg: an interrupted generation reaches Drive WITHOUT its marker",
          "./20261214T111500Z/pg.age" in got and "./20261214T111500Z/COMPLETE" not in got)
    sh(src, "rm -rf /v/20261214T101500Z")
    leg()
    check("rclone leg: source loss above the floor deletes nothing at the destination",
          "./20261214T101500Z/COMPLETE" in listing(dst))
    gen("20261214T121500Z")
    check("rclone leg: a failed destination write is refused and no marker lands", leg(dst_ro=True) != 0
          and "./20261214T121500Z/COMPLETE" not in listing(dst))
    sh(src, "head -c 3000 /dev/urandom > /v/20261214T111500Z/pg.age")
    before = sh(dst, "sha256sum /v/20261214T111500Z/pg.age").stdout
    check("rclone leg: a changed object in an existing generation is refused (immutable)",
          leg() != 0 and sh(dst, "sha256sum /v/20261214T111500Z/pg.age").stdout == before)
