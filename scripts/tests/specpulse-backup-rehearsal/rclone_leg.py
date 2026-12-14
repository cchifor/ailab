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
        sh(src, "mkdir -p /v/%s && for o in pg control customers manifest; do head -c %d /dev/urandom > /v/%s/$o.age; done"
           % (name, size, name))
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
    check("rclone leg: an interrupted generation (no marker) never reaches Drive, not even its data files",
          not any("T111500Z" in x for x in got))
    sh(src, "rm -rf /v/20261214T101500Z")
    leg()
    check("rclone leg: source loss above the floor deletes nothing at the destination",
          "./20261214T101500Z/COMPLETE" in listing(dst))
    gen("20261214T121500Z")
    check("rclone leg: a failed destination write is refused and no marker lands", leg(dst_ro=True) != 0
          and "./20261214T121500Z/COMPLETE" not in listing(dst))
    # a generation whose object set is not exactly the four ciphertexts plus the marker is never copied
    gen("20261214T131500Z")
    sh(src, "rm /v/20261214T131500Z/customers.age")
    gen("20261214T141500Z")
    sh(src, "head -c 0 /dev/null > /v/20261214T141500Z/pg.age; echo x > /v/20261214T141500Z/extra")
    sh(src, "rm -rf /v/20261214T121500Z")
    check("rclone leg: a marked generation with a missing, empty or extra object is skipped whole",
          leg() != 0 and not any(g in "".join(listing(dst)) for g in ("T131500Z", "T141500Z")))
    sh(src, "rm -rf /v/20261214T131500Z /v/20261214T141500Z")
    # the interrupted generation (no marker) is NOT copied at all any more
    check("rclone leg: an unmarked generation is not copied at all",
          not any("T111500Z" in x for x in listing(dst)))
    gen("20261214T151500Z")
    sh(dst, "mkdir -p /v/20261214T151500Z && head -c 1 /dev/urandom > /v/20261214T151500Z/pg.age")
    check("rclone leg: a different object already at the destination is refused (immutable) and no marker lands",
          leg() != 0 and "./20261214T151500Z/COMPLETE" not in listing(dst))
    # a concurrent change of a frozen generation while the leg copies: the source object grows mid-run
    sh(dst, "rm -rf /v/20261214T151500Z")
    d("rm", "-f", "sp25r-leg", check_rc=False)
    script = script.replace('rclone copy "$SRC" "$DST" $FLAGS --files-from /tmp/data.lst',
                            'rclone copy "$SRC" "$DST" $FLAGS --files-from /tmp/data.lst; echo more >> /src/20261214T151500Z/pg.age')
    rc = d("run", "--rm", "--network", "none", "--entrypoint", "sh", "-e", "SP_SRC=/src", "-e", "SP_DST=/dst", "-e", "SP_FLOOR=1000",
           "-v", "%s:/src" % src, "-v", "%s:/dst" % dst, RCLONE, "-c", script, check_rc=False).returncode
    check("rclone leg: a frozen generation that changes during the run gets no marker",
          rc != 0 and "./20261214T151500Z/COMPLETE" not in listing(dst))
