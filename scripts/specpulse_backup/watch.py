"""A bounded, synchronised watch for the capture window (phase 2.5, D1).

Started from a snapshot resourceVersion BEFORE the copy pod is created, so no event between the last list and the watch can
be missed. `start` proves liveness by waiting for a caller-supplied event (the copy pod's own ADDED), and `barrier` proves
the stream has delivered everything up to a write we made (an annotation on our own pod). `stop` reports whether the stream
stayed healthy: an ERROR event, a truncated line, a dead process or a reader failure all make it unhealthy. The caller must
run `stop` in a `finally`.
"""
import json
import subprocess
import threading
import time


class Watch:
    def __init__(self, argv):
        self.argv, self.events, self.cond = argv, [], threading.Condition()
        self.proc = self.thread = None
        self.error = None
        self.lines = 0

    def start(self):
        self.proc = subprocess.Popen(self.argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        try:
            for raw in iter(self.proc.stdout.readline, b""):
                if not raw.endswith(b"\n"):
                    self.error = "truncated-line"
                    break
                obj = json.loads(raw)
                if obj.get("type") == "ERROR":
                    self.error = "watch-error"
                    break
                with self.cond:
                    self.lines += 1
                    if obj.get("type") != "BOOKMARK":
                        self.events.append(obj)
                    self.cond.notify_all()
        except Exception as exc:  # noqa: BLE001 - a reader failure is an unhealthy stream, nothing more
            self.error = type(exc).__name__
        with self.cond:
            self.cond.notify_all()

    def wait_for(self, predicate, timeout):
        """True once some delivered event satisfies predicate(event); False on timeout or a dead stream."""
        end = time.time() + timeout
        with self.cond:
            while True:
                if any(predicate(e) for e in self.events):
                    return True
                if self.error or (self.proc.poll() is not None):
                    return False
                left = end - time.time()
                if left <= 0:
                    return False
                self.cond.wait(min(left, 1.0))

    def stop(self):
        """(events, healthy)."""
        alive = self.proc is not None and self.proc.poll() is None
        if self.proc is not None:
            if alive:
                self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            if self.proc.stdout:
                self.proc.stdout.close()
        if self.thread is not None:
            self.thread.join(timeout=5)
        return list(self.events), bool(alive and self.error is None and not self.thread.is_alive())


def pod_event(obj):
    """The fields lib.evaluate_watch reads, from a raw pod watch event."""
    md = obj.get("object", {}).get("metadata", {})
    return {"uid": md.get("uid"), "name": md.get("name", ""), "role": md.get("labels", {}).get("cnpg.io/instanceRole"),
            "owners": ["%s/%s" % (o.get("kind"), o.get("name")) for o in md.get("ownerReferences", [])],
            "barrier": md.get("annotations", {}).get("ailab.io/barrier"), "type": obj.get("type")}


def cluster_event(obj):
    """The CNPG Cluster fields lib.evaluate_cluster_watch reads, from a raw watch event."""
    o = obj.get("object", {})
    st = o.get("status", {})
    return {"uid": o.get("metadata", {}).get("uid"), "current": st.get("currentPrimary"), "target": st.get("targetPrimary"),
            "type": obj.get("type")}
