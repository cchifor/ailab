"""Fetch the pinned reviewer wheel without exporting the host's PAT to Ansible."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from urllib.parse import urljoin
from urllib.request import HTTPErrorProcessor, Request, build_opener

RELEASES = "https://git.chifor.me/cchifor/reviewer/releases/download/"
# Gitea may answer a release download with one redirect to the attachment it stores. Only that exact
# same-origin target is followed, once, with the header re-sent; anything else fails closed.
ATTACHMENT = re.compile(r"https://git[.]chifor[.]me/attachments/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class FetchError(Exception):
    """Only fixed, non-secret messages may reach the controller."""


class Redirected(Exception):
    """A 3xx answer; fetch() decides whether its target is the one allowed hop."""

    def __init__(self, location):
        super().__init__("redirected")
        self.location = location


class DirectDownload(HTTPErrorProcessor):
    # Stop every redirect before urllib can process Location or issue a request of its own.
    def https_response(self, request, response):
        if response.status != 200:
            location = (response.headers.get("Location") or "") if 300 <= response.status < 400 else None
            response.close()
            if location is not None:
                raise Redirected(location)
            raise FetchError(f"Release download failed (HTTP {response.status}).")
        return response


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch(pat_file, url, expected, dest):
    if not url.startswith(RELEASES):
        raise FetchError("Expected the HTTPS reviewer release endpoint.")
    if dest.is_file() and not dest.is_symlink() and digest(dest) == expected:
        return False

    if pat_file.is_symlink() or not pat_file.is_file():
        raise FetchError("No verified cached wheel and no regular gitea_pat. Pre-seed the wheel cache "
                         "(runbook: Pre-seed the wheel cache) or verify the OpenBao render.")
    token = pat_file.read_text(encoding="ascii").strip()
    if not token or not token.isprintable():
        raise FetchError("Empty or invalid gitea_pat. Verify the OpenBao render.")
    opener = build_opener(DirectDownload())

    def get(target):
        request = Request(target, headers={"User-Agent": "ailab-reviewer-installer/1.0"})
        request.add_unredirected_header("Authorization", "token " + token)
        return opener.open(request, timeout=60)

    try:
        response = get(url)
    except Redirected as hop:
        target = urljoin(url, hop.location)
        if not ATTACHMENT.fullmatch(target):
            raise FetchError("Release endpoint redirected outside git.chifor.me/attachments/. "
                             "A direct HTTPS download is required.") from None
        try:
            response = get(target)
        except Redirected:
            raise FetchError("Release endpoint redirected more than once.") from None
    with response:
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
