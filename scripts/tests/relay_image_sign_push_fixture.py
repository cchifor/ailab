"""Push one minimal OCI image (an empty layer and a config) to a plain-HTTP test registry under every signed Relay
repository name, given as arguments (test-relay-image-sign-e2e.sh reads them from the planner's SIGNED_REPOS_BY_LINE),
and print one `<repo> <manifest digest>` line each. relay/vm-guest is no image: it gets a manifest of the release
artifact's shape (an artifactType, a config that is no image config, a second layer that is no tar). Used only by test-relay-image-sign-e2e.sh, inside the signer
container on the test network, so the test needs no docker push and no image from outside the pinned set."""
import hashlib
import io
import json
import sys
import tarfile
import urllib.request

registry = sys.argv[1]
repos = sys.argv[2:]
assert repos and all(r.startswith("relay/") for r in repos), repos


def call(method, url, data=b"", headers=None):
    req = urllib.request.Request(url, data=data if method in ("POST", "PUT") else None, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r


def blob(repo, data):
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    r = call("POST", f"http://{registry}/v2/{repo}/blobs/uploads/")
    loc = r.headers["Location"]
    loc = loc if loc.startswith("http") else f"http://{registry}{loc}"
    sep = "&" if "?" in loc else "?"
    call("PUT", f"{loc}{sep}digest={digest}", data, {"Content-Type": "application/octet-stream"})
    return {"mediaType": "", "digest": digest, "size": len(data)}


buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w") as tar:
    info = tarfile.TarInfo("relay-image-sign-test")
    payload = b"relay image signing end-to-end fixture\n"
    info.size = len(payload)
    tar.addfile(info, io.BytesIO(payload))
layer = buf.getvalue()
config = json.dumps({"architecture": "amd64", "os": "linux",
                     "rootfs": {"type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(layer).hexdigest()]}},
                    separators=(",", ":")).encode()
GUEST = "application/vnd.relay.vm-guest"
for repo in repos:
    c = blob(repo, config)
    c["mediaType"] = "application/vnd.oci.image.config.v1+json"
    l = blob(repo, layer)
    l["mediaType"] = "application/vnd.oci.image.layer.v1.tar"
    doc = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json", "config": c, "layers": [l]}
    if repo == "relay/vm-guest":
        c = blob(repo, b'{"version":1,"component":"vm-guest-artifact"}')
        c["mediaType"] = f"{GUEST}.manifest.v1+json"
        program = blob(repo, b"print('fixture')\n")
        program["mediaType"] = f"{GUEST}.unpack.v1+python"
        doc.update(artifactType=f"{GUEST}.v1", config=c, layers=[l, program])
    manifest = json.dumps(doc, separators=(",", ":")).encode()
    call("PUT", f"http://{registry}/v2/{repo}/manifests/t", manifest,
         {"Content-Type": "application/vnd.oci.image.manifest.v1+json"})
    print(repo, "sha256:" + hashlib.sha256(manifest).hexdigest())
