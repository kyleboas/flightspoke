"""Upload a folder to Cloudflare Pages (Direct Upload), standard library only, so coding needs no Node or wrangler.

    python3 pages.py DIR            # with ~/.config/hubscope/pages.env (or $HUBSCOPE_PAGES_ENV) holding:
                                    #   CF_API_TOKEN=...      a token with Account > Cloudflare Pages > Edit
                                    #   CF_ACCOUNT_ID=...     (optional: found from the token if it sees one account)
                                    #   PAGES_PROJECT=flightspoke

The same steps wrangler takes: get an upload token for the project, ask which files Pages doesn't have yet, upload
only those, then create a deployment from a manifest of path -> hash. Unchanged files aren't sent again.
"""
import base64
import hashlib
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

API = "https://api.cloudflare.com/client/v4"
UA = "hubscope-pages/1 (+https://github.com/kyleboas/realworldhubs)"
BUCKET_BYTES = 40 * 1024 * 1024
BUCKET_FILES = 2000
SPECIAL = {"_headers", "_redirects", "_routes.json", "_worker.js"}


def env_file():
    return os.environ.get("HUBSCOPE_PAGES_ENV") or os.path.expanduser("~/.config/hubscope/pages.env")


def config():
    """the settings from pages.env, or None when it isn't there (no upload then)"""
    path = env_file()
    if not os.path.exists(path):
        return None
    out = {}
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out if out.get("CF_API_TOKEN") else None


def call(method, url, token, body=None, ctype="application/json", tries=4):
    data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
    for i in range(tries):
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Authorization": "Bearer " + token, "User-Agent": UA, **({"Content-Type": ctype} if data else {})})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")[:500]
            if e.code < 500 and e.code != 429:
                raise RuntimeError(f"{method} {url.replace(API, '')}: HTTP {e.code} {msg}") from None
            err = f"HTTP {e.code} {msg}"
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            err = str(e)
        time.sleep(3 * (i + 1))
    raise RuntimeError(f"{method} {url.replace(API, '')}: {err}")


def account_id(cfg):
    if cfg.get("CF_ACCOUNT_ID"):
        return cfg["CF_ACCOUNT_ID"]
    accts = call("GET", API + "/accounts", cfg["CF_API_TOKEN"])
    if len(accts) != 1:
        raise RuntimeError("set CF_ACCOUNT_ID in " + env_file())
    return accts[0]["id"]


def ensure_project(cfg, acct, name):
    tok = cfg["CF_API_TOKEN"]
    try:
        return call("GET", f"{API}/accounts/{acct}/pages/projects/{name}", tok)
    except RuntimeError as e:
        if "HTTP 404" not in str(e):
            raise
    print(f"pages: creating project {name}", flush=True)
    return call("POST", f"{API}/accounts/{acct}/pages/projects", tok, {"name": name, "production_branch": "main"})


def file_hash(data, path):
    # wrangler's key is blake3(base64(file) + extension)[:32]; Pages only uses it as a content key
    ext = os.path.splitext(path)[1].lstrip(".")
    return hashlib.blake2b(base64.b64encode(data) + ext.encode(), digest_size=16).hexdigest()


def multipart(fields):
    """fields: [(name, value bytes, filename or None)]"""
    b = "----hubscope" + uuid.uuid4().hex
    out = []
    for name, value, filename in fields:
        disp = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
        out.append(f"--{b}\r\nContent-Disposition: {disp}\r\n\r\n".encode() + value + b"\r\n")
    out.append(f"--{b}--\r\n".encode())
    return b"".join(out), "multipart/form-data; boundary=" + b


def deploy(folder, cfg=None):
    cfg = cfg or config()
    if not cfg:
        raise RuntimeError("no " + env_file())
    tok, name = cfg["CF_API_TOKEN"], cfg.get("PAGES_PROJECT", "flightspoke")
    acct = account_id(cfg)
    ensure_project(cfg, acct, name)
    t0 = time.time()

    files, special = {}, []                      # "/path" -> (hash, abs path, content type)
    for root, _, names in os.walk(folder):
        for n in names:
            if n.startswith("."):                 # .built, .uploaded: the server's own marks
                continue
            full = os.path.join(root, n)
            rel = "/" + os.path.relpath(full, folder).replace(os.sep, "/")
            if rel.lstrip("/") in SPECIAL:
                special.append((rel.lstrip("/"), full))
                continue
            data = open(full, "rb").read()
            files[rel] = (file_hash(data, n), full, mimetypes.guess_type(n)[0] or "application/octet-stream", len(data))

    jwt = call("GET", f"{API}/accounts/{acct}/pages/projects/{name}/upload-token", tok)["jwt"]
    hashes = sorted({h for h, *_ in files.values()})
    missing = set()
    for i in range(0, len(hashes), 5000):
        missing.update(call("POST", API + "/pages/assets/check-missing", jwt, {"hashes": hashes[i:i + 5000]}))
    todo, seen = [], set()
    for h, full, ctype, size in files.values():
        if h in missing and h not in seen:
            seen.add(h)
            todo.append((h, full, ctype, size))
    sent = 0
    bucket, size = [], 0

    def flush():
        nonlocal bucket, size, sent, jwt
        if not bucket:
            return
        body = [{"key": h, "value": base64.b64encode(open(full, "rb").read()).decode(), "metadata": {"contentType": ctype},
                 "base64": True} for h, full, ctype, _ in bucket]
        try:
            call("POST", API + "/pages/assets/upload", jwt, body)
        except RuntimeError as e:                 # the upload token lasts minutes: get a new one once
            if "HTTP 401" not in str(e):
                raise
            jwt = call("GET", f"{API}/accounts/{acct}/pages/projects/{name}/upload-token", tok)["jwt"]
            call("POST", API + "/pages/assets/upload", jwt, body)
        sent += len(bucket)
        bucket, size = [], 0

    for item in todo:
        if bucket and (size + item[3] * 4 // 3 > BUCKET_BYTES or len(bucket) >= BUCKET_FILES):
            flush()
        bucket.append(item)
        size += item[3] * 4 // 3
    flush()
    for i in range(0, len(hashes), 5000):
        call("POST", API + "/pages/assets/upsert-hashes", jwt, {"hashes": hashes[i:i + 5000]})

    manifest = {path: h for path, (h, *_rest) in files.items()}
    fields = [("manifest", json.dumps(manifest).encode(), None), ("branch", b"main", None)]
    for n, full in special:
        fields.append((n, open(full, "rb").read(), n))
    body, ctype = multipart(fields)
    dep = call("POST", f"{API}/accounts/{acct}/pages/projects/{name}/deployments", tok, body, ctype)
    print(f"pages: deployed {len(files)} files ({sent} new) to {name} in {time.time() - t0:.0f} s: {dep.get('url')}", flush=True)
    return dep


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    deploy(sys.argv[1])
