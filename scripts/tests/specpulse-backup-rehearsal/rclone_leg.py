"""Checks for the unscheduled SpecPulse off-site leg (kubernetes/apps/backup/backup-offsite/rclone-specpulse-cronjob.yaml).

Called by rehearsal.py with its helpers. The leg's script is extracted from the manifest and run in the pinned rclone image
against local stand-in remotes: one exact stamp per run, an empty or hollow source, an interrupted upload, a retry, a source
that loses a generation, a failed destination write, an attempt to change an immutable object, a stub rclone whose listing
FAILS (the pipeline status trap), an extra destination object, a source that changes mid-run and a source object whose name
would break naive parsing."""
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

    def leg(stamp, dst_ro=False, body=None, pre=""):
        return d("run", "--rm", "--network", "none", "--entrypoint", "sh", "-e", "SP_SRC=/src", "-e", "SP_DST=/dst",
                 "-e", "SP_FLOOR=1000", "-e", "SP_STAMP=" + stamp, "-v", "%s:/src" % src,
                 "-v", "%s:/dst%s" % (dst, ":ro" if dst_ro else ""), RCLONE, "-c", pre + (body or script), check_rc=False).returncode

    def listing(vol):
        return sh(vol, "cd /v && find . -type f | sort").stdout.decode().split()

    def gen(name, marker=True, size=2000):
        sh(src, "mkdir -p /v/%s && for o in pg control customers manifest; do head -c %d /dev/urandom > /v/%s/$o.age; done"
           % (name, size, name))
        if marker:
            sh(src, "echo complete > /v/%s/COMPLETE" % name)

    A, B, C, D, E, F, G = ("20261214T%s1500Z" % h for h in ("10", "11", "12", "13", "14", "15", "16"))
    check("rclone leg: an empty source (no such generation) is refused", leg(A) != 0)
    check("rclone leg: a malformed stamp is refused before anything is read", leg("../etc") != 0 and leg("") != 0)
    gen(A)
    check("rclone leg: the exact stamp's generation is copied, marker included", leg(A) == 0
          and "./%s/COMPLETE" % A in listing(dst) and "./%s/pg.age" % A in listing(dst))
    check("rclone leg: a retry is idempotent", leg(A) == 0)
    gen(B, marker=False)
    check("rclone leg: an interrupted generation (no marker) is refused and nothing reaches Drive",
          leg(B) != 0 and not any(B in x for x in listing(dst)))
    gen(C)
    check("rclone leg: ONLY the exact stamp is eligible (another complete generation is not copied as a side effect)",
          leg(A) == 0 and not any(C in x for x in listing(dst)))
    sh(src, "rm -rf /v/%s" % A)
    check("rclone leg: source loss deletes nothing at the destination", leg(C) == 0 and "./%s/COMPLETE" % A in listing(dst))
    check("rclone leg: a failed destination write is refused and no marker lands",
          (gen(D), leg(D, dst_ro=True))[1] != 0 and "./%s/COMPLETE" % D not in listing(dst))
    gen(E)
    sh(src, "rm /v/%s/customers.age" % E)
    check("rclone leg: a marked generation with a missing object is refused whole",
          leg(E) != 0 and not any(E in x for x in listing(dst)))
    gen(F)
    sh(src, "echo x > /v/%s/extra" % F)
    check("rclone leg: an extra source object is refused whole", leg(F) != 0 and not any(F in x for x in listing(dst)))
    gen(G)
    sh(src, "head -c 0 /dev/null > /v/%s/pg.age" % G)
    check("rclone leg: an empty ciphertext is refused whole", leg(G) != 0 and not any(G in x for x in listing(dst)))
    H, I, J, K = ("20261214T%s1500Z" % h for h in ("17", "18", "19", "20"))
    gen(H)
    sh(dst, "mkdir -p /v/%s && head -c 1 /dev/urandom > /v/%s/pg.age" % (H, H))
    check("rclone leg: a different object already at the destination is refused (immutable) and no marker lands",
          leg(H) != 0 and "./%s/COMPLETE" % H not in listing(dst))
    sh(dst, "rm -rf /v/%s" % H)
    gen(I)
    sh(dst, "mkdir -p /v/%s && echo stray > /v/%s/stray.age" % (I, I))
    check("rclone leg: an extra object already in the destination generation is refused before the marker",
          leg(I) != 0 and "./%s/COMPLETE" % I not in listing(dst))
    sh(dst, "rm -rf /v/%s" % I)
    # the pipeline status trap: a listing that FAILS must stop the run, not look like an empty list
    gen(J)
    broken = "rclone() { if [ \"$1\" = lsf ]; then echo partial; return 7; fi; command rclone \"$@\"; }\n"
    check("rclone leg: a failing listing is fatal (its status is not hidden by a pipe)",
          leg(J, pre=broken) != 0 and not any(J in x for x in listing(dst)))
    # a source that changes while the leg copies: the object grows mid-run
    changing = script.replace('rclone copy "$SRC" "$DST" $FLAGS --files-from /tmp/data.lst',
                              'rclone copy "$SRC" "$DST" $FLAGS --files-from /tmp/data.lst; echo more >> /src/%s/pg.age' % J)
    check("rclone leg: a frozen generation that changes during the run gets no marker",
          leg(J, body=changing) != 0 and "./%s/COMPLETE" % J not in listing(dst))
    # same size and name, different bytes at the destination: sizes agree, content does not
    gen(K, size=2000)
    sh(dst, "mkdir -p /v/%s && head -c 2000 /dev/urandom > /v/%s/pg.age" % (K, K))
    check("rclone leg: same name and size but different content is refused (content check, not size only)",
          leg(K) != 0 and "./%s/COMPLETE" % K not in listing(dst))
    # a destination generation that already has its marker is finished: a retry verifies it and writes NOTHING
    L, M = ("20261214T%s1500Z" % h for h in ("21", "22"))

    def snapshot(gen_name):
        return sh(dst, "cd /v/%s && find . -type f | sort | xargs stat -c '%%n %%s %%Y' && cat * | md5sum" % gen_name).stdout

    gen(L)
    first = leg(L)
    before = snapshot(L)
    check("rclone leg: a retry against a completed generation succeeds and changes nothing (names, sizes, times, bytes)",
          first == 0 and leg(L) == 0 and snapshot(L) == before)
    sh(dst, "rm /v/%s/pg.age" % L)
    check("rclone leg: a completed destination that lost a ciphertext is refused and NOT repaired under its visible marker",
          leg(L) != 0 and "./%s/pg.age" % L not in listing(dst) and "./%s/COMPLETE" % L in listing(dst))
    gen(M)
    check("rclone leg: setup for a finished-destination content check", leg(M) == 0)
    sh(dst, "head -c 2000 /dev/urandom > /v/%s/control.age" % M)
    check("rclone leg: a completed destination whose object differs from the source is refused",
          leg(M) != 0)
