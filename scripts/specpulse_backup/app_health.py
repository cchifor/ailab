"""The drill's START gate for the app: build the hosted app exactly as `web` does, with scheduled=False, serve it on
loopback and fetch /healthz. No worker, installer or scheduler. Output is PASS/FAIL lines only. Run with `python -I`
inside the drill pod's `app` container, on the volumes the verifier checked, with the matched secrets in /run/secrets."""
import os
import sys
import threading
import time
import tomllib
from pathlib import Path


def verdict(word):
    """The drill reads this file with `exec` (the drill role has no pods/log), and it carries nothing but the verdict."""
    Path("/gate/app-health").write_text(word, encoding="ascii")
    print("%s app-health" % word, flush=True)


def secret(name):
    value = (Path("/run/secrets") / name).read_text(encoding="utf-8").strip()
    if not value:
        raise ValueError("empty")
    return value


def main():
    import httpx
    import uvicorn
    from specpulse.hosted.gateway import hosted_app
    from specpulse.hosted.registry import Config, Registry
    os.umask(0o077)
    policy = tomllib.loads(secret("policy"))
    config = Config(os.environ["SP_ORIGIN"], os.environ["SP_AUTHORITY"], secret("clients").encode(),
                    policy.get("domains", {}), policy.get("personal_limit", 0))
    registry = Registry(Path("/control/identity.db"))
    app = hosted_app(config, registry, secret("root").encode(), Path("/data/workspaces"), scheduled=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8001, access_log=False, log_config=None))
    threading.Thread(target=server.run, daemon=True).start()
    ok = False
    for _ in range(60):
        try:
            r = httpx.get("http://127.0.0.1:8001/healthz", headers={"Host": "specpulse.ai"}, trust_env=False, timeout=3)
            ok = r.status_code == 200
            break
        except Exception:  # noqa: BLE001 - only the verdict leaves
            time.sleep(1)
    verdict("PASS" if ok else "FAIL")
    server.should_exit = True
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        verdict("FAIL")
        sys.exit(1)
