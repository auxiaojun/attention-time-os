#!/usr/bin/env python3
"""Deploy the Attention Time OS parent panel (static index.html + config.js)
to Vercel via the REST API, using the stored custom.vercel credential.

Usage (from this directory):
    python3 deploy-panel.py

After the Worker is deployed, edit config.js (fill in workerUrl) and
re-run this script to update the live panel. No secrets are read or
printed here; the credential stays in authd as a surrogate (hsurr:...).
"""
import hashlib
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import add_surrogate_to_request, read_json_response

API = "https://api.vercel.com"
PROJECT_ID = "prj_HIIOKojFIsoQCfsXVdMjw5eOiv1C"
PROJECT_NAME = "attention-time-os-panel"


def api_request(method, path, body=None):
    req = urllib.request.Request(API + path, data=body, method=method)
    if body:
        req.add_header("Content-Type", "application/json")
    add_surrogate_to_request(req, "custom.vercel", allowed_hosts=["api.vercel.com"])
    with urllib.request.urlopen(req, timeout=120) as resp:
        ctype = resp.headers.get("Content-Type", "")
        if "application/json" in ctype:
            return read_json_response(resp)
        return resp.read()


def sha1_file(path):
    h = hashlib.sha1()
    size = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    files = []
    for fn in ("index.html", "config.js"):
        abs_p = os.path.join(here, fn)
        sha, size = sha1_file(abs_p)
        with open(abs_p, "rb") as f:
            data = f.read()
        req = urllib.request.Request(API + "/v2/files", data=data, method="POST")
        req.add_header("Content-Type", "application/octet-stream")
        req.add_header("x-vercel-digest", sha)
        add_surrogate_to_request(req, "custom.vercel", allowed_hosts=["api.vercel.com"])
        with urllib.request.urlopen(req, timeout=120):
            pass
        files.append({"file": fn, "sha": sha, "size": size})
        print(f"uploaded {fn} ({size} bytes)")

    payload = {"name": PROJECT_NAME, "project": PROJECT_ID,
               "target": "production",
               "files": files}
    dep = api_request("POST", "/v13/deployments", body=json.dumps(payload).encode())
    dep_id = dep["id"]
    print(f"deployment {dep_id} ({dep.get('url')}) — waiting…")
    for _ in range(60):
        time.sleep(10)
        cur = api_request("GET", f"/v13/deployments/{dep_id}")
        state = cur.get("readyState")
        if state == "READY":
            print(f"READY: https://{cur.get('url')}")
            return 0
        if state in ("ERROR", "CANCELED"):
            print(f"deployment {state}: {json.dumps(cur)[:2000]}", file=sys.stderr)
            return 1
    print("timed out waiting for READY", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
