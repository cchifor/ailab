"""HTTP helpers for the operator workstation. Never follow redirects with credentials."""
import json
import os
import urllib.request

HOSTS = {"reviewer-1": 18478, "reviewer-2": 28478}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(url, env, *, scheme="Bearer", data=None):
    token = os.environ[env].strip()
    if not token:
        raise ValueError(f"empty {env}")
    headers = {"User-Agent": "reviewer-window/1.0 (dev-worker-3)",
               "Authorization": f"{scheme} {token}", "Cache-Control": "no-cache"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(urllib.request.Request(url, data=data, headers=headers), timeout=10) as response:
        return json.load(response), response.headers


def reviewer(host, tool=None):
    path = f"tools/{tool}" if tool else "status"
    body, _ = request(f"http://127.0.0.1:{HOSTS[host]}/api/v1/{path}", "REVIEWER_READ_TOKEN",
                      data=b"{}" if tool else None)
    if not tool and body["instance"] != host:
        raise ValueError("wrong reviewer tunnel")
    return body
