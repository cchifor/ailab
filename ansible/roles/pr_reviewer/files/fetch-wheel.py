"""Fetch the pinned reviewer wheel without exporting the host's PAT to Ansible."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from urllib.request import HTTPErrorProcessor, Request, build_opener


class FetchError(Exception):
    """Only fixed, non-secret messages may reach the controller."""


class DirectDownload(HTTPErrorProcessor):
    # Reject redirects before urllib can process Location or issue a second request.
    def https_response(self, request, response):
        if response.status != 200:
            response.close()
            if 300 <= response.status < 400:
                raise FetchError("Release endpoint redirected. A direct HTTPS download is required.")
            raise FetchError(f"Release download failed (HTTP {response.status}).")
        return response


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch(pat_file, url, expected, dest):
    if not url.startswith("https://git.chifor.me/cchifor/reviewer/releases/download/"):
        raise FetchError("Expected the HTTPS reviewer release endpoint.")
    if dest.is_file() and not dest.is_symlink() and digest(dest) == expected:
        return False

    if pat_file.is_symlink() or not pat_file.is_file():
        raise FetchError("Missing or non-regular gitea_pat. Verify the OpenBao render.")
    token = pat_file.read_text(encoding="ascii").strip()
    if not token or not token.isprintable():
        raise FetchError("Empty or invalid gitea_pat. Verify the OpenBao render.")
    request = Request(url, headers={"User-Agent": "ailab-reviewer-installer/1.0"})
    request.add_unredirected_header("Authorization", "token " + token)
    with build_opener(DirectDownload()).open(request, timeout=60) as response:
        with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as stream:
            wheel = Path(stream.name)
            try:
                shutil.copyfileobj(response, stream)
                stream.flush()
                if digest(wheel) != expected:
                    raise FetchError("Release wheel SHA-256 mismatch.")
                os.chown(wheel, 0, 0)
                wheel.chmod(0o644)
                wheel.replace(dest)
            finally:
                wheel.unlink(missing_ok=True)
    return True


def main(args):
    try:
        pat_file, url, expected, dest = args
        changed = fetch(Path(pat_file), url, expected, Path(dest))
    except FetchError as error:
        print(json.dumps({"changed": False, "error": str(error)}))
        return 1
    except Exception:
        # Even exception text (e.g. invalid headers) can contain the token.
        print(json.dumps({"changed": False, "error": "Wheel download or local file operation failed."}))
        return 1
    print(json.dumps({"changed": changed}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
