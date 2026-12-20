"""hubscope (https://flightspoke.kyleboas.com): pick an airport and see every airport its airlines fly to, as a hub and
spokes; click a spoke for the airlines, flights and aircraft types on it.

    python3 server.py [--scope ../scope] [--port 8809] [--host 127.0.0.1] [--state DIR]

It uses scope (https://github.com/kyleboas/scope) as a library: its airports (OurAirports), aircraft types and map
lines. Standard library only. It also keeps the static copy of the site (export.py) fresh and pushes it to
the repo's `site` branch, which Cloudflare Pages serves as the public site.
"""
import argparse
import gzip
import json
import os
import signal
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = {}
R = S = P = AIRPORTS = None
SITE = LINES = None
EXPORT_EVERY_S = 6 * 3600
TYPES = {".json": "application/json", ".html": "text/html; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png"}
# web/ files the page needs: served here and copied into the static site (export.WEB_FILES)
HEAVY = threading.Lock()           # one memory-hungry job at a time: an export or reading a day of adsb.lol
WEB_FILES = ("index.html", "logo.svg", "icon.svg", "apple-touch-icon.png")


def setup(scope_dir, state_dir):
    global R, S, P, AIRPORTS, SITE, LINES
    scope_dir = os.path.abspath(scope_dir)
    if not os.path.isfile(os.path.join(scope_dir, "scope", "core.py")):
        raise SystemExit(f"no scope checkout at {scope_dir} (use --scope)")
    sys.path[:0] = [scope_dir, HERE]
    from scope import core
    import routes
    import sightings
    import parking
    os.makedirs(state_dir, exist_ok=True)
    AIRPORTS = core.Airports()
    for a in AIRPORTS.all:          # runways and frequencies aren't used here: keep memory small
        del a[9:]
    AIRPORTS.major = []
    holder = {}
    P = parking.Parking(AIRPORTS, state_dir)
    S = sightings.Sightings(AIRPORTS, state_dir, known=lambda cs: holder["r"].known(cs) if "r" in holder and holder["r"].loaded else {},
                            ready=lambda: "r" in holder and holder["r"].loaded, heavy=HEAVY, routes_db=os.path.join(state_dir, "routes.sqlite"),
                            parking=P)
    R = holder["r"] = routes.Routes(AIRPORTS, S, state_dir)
    R.parking = P
    page = open(os.path.join(HERE, "web", "index.html"), "rb").read()
    LINES = os.path.join(scope_dir, "web", "geo", "lines.json")
    SITE = os.path.join(state_dir, "site")
    lines = open(LINES, "rb").read()
    for path, body, ctype in (("/", page, "text/html; charset=utf-8"), ("/lines.json", lines, "application/json")):
        STATIC[path] = (body, gzip.compress(body, 9), ctype)
    for name in WEB_FILES[1:]:
        body = open(os.path.join(HERE, "web", name), "rb").read()
        STATIC["/" + name] = (body, gzip.compress(body, 9), TYPES[os.path.splitext(name)[1]])


def publish():
    """keep the static site (export.py) fresh and on the repo's `site` branch, which Cloudflare Pages serves: all of it
    every EXPORT_EVERY_S or when the routes are new; just the page and map when a deploy changed them"""
    import subprocess
    import export
    mark = os.path.join(SITE, ".built")
    remote = subprocess.run(["git", "-C", HERE, "remote", "get-url", "origin"], capture_output=True, text=True).stdout.strip()
    pushed = None
    started = time.time()
    while True:
        time.sleep(60)
        if not R.loaded:
            continue
        if not S.days and os.environ.get("HUBSCOPE_NO_SAMPLE") != "1" and time.time() - started < 7200:
            continue                     # a fresh start: wait for the first day of adsb.lol, don't publish empty counts
        try:
            built, version = (open(mark).read().split() + ["0", ""])[:2] if os.path.exists(mark) else ("0", "")
            if (time.time() - float(built) >= EXPORT_EVERY_S or version != R.version
                    or float(built) < S.stops_changed and time.time() - float(built) >= 3600):
                with HEAVY:                  # not while sightings reads a day: the service has 400 MB
                    export.export(R, S, P, os.path.join(HERE, "web"), LINES, SITE, WEB_FILES)
                with open(mark, "w") as f:
                    f.write(f"{time.time():.0f} {R.version}")
            else:
                for src, name in [(os.path.join(HERE, "web", n), n) for n in WEB_FILES] + [(LINES, "lines.json")]:
                    dst = os.path.join(SITE, name)
                    if not os.path.exists(dst) or open(src, "rb").read() != open(dst, "rb").read():
                        with open(dst + ".tmp", "wb") as f:
                            f.write(open(src, "rb").read())
                        os.replace(dst + ".tmp", dst)
            stamp = (os.path.getmtime(mark),) + tuple(os.path.getmtime(os.path.join(SITE, n)) for n in WEB_FILES + ("lines.json",))
            if remote and os.environ.get("HUBSCOPE_PUSH", "1") != "0" and stamp != pushed:
                export.push(SITE, os.path.join(os.path.dirname(SITE), "site.git"), remote)
                pushed = stamp
        except Exception:
            traceback.print_exc()
            time.sleep(600)


_names = (0, [])


def search(q):
    """airports with routes matching a code, name or city: exact codes first, then code prefixes, then names; big first"""
    global _names
    q = q.strip().upper()
    if not q:
        return []
    if _names[0] != R.loaded:           # rebuilt with the routes: only the ~4,000 airports that have any
        rows = [AIRPORTS.by_id[k] for k in R.dests if k in AIRPORTS.by_id]
        _names = (R.loaded, [(a[0].upper(), (a[1] or "").upper(), f"{a[2]} {a[3] or ''}".upper(), a) for a in rows])
    rank = []
    for ident, iata, text, a in _names[1]:
        r = 0 if q in (ident, iata) else 1 if ident.startswith(q) or iata.startswith(q) else 2 if q in text else None
        if r is not None:
            rank.append((r, -R.dests[a[0].upper()], a))
    rank.sort(key=lambda t: t[:2])
    return [[a[0], a[1], a[2], a[3], a[4], -n] for _, n, a in rank[:10]]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json", gz=None, cache="no-store"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, separators=(",", ":")).encode()
        zipped = "gzip" in (self.headers.get("Accept-Encoding") or "") and len(body) > 2048
        if zipped:
            body = gz or gzip.compress(body, 5)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if zipped:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            self.get()
        except (ValueError, KeyError):
            self.send(400, {"error": "bad request"})

    def get(self):
        path, _, qs = self.path.partition("?")
        q = parse_qs(qs)
        s = lambda k, n=12: (q.get(k) or [""])[0][:n]          # noqa: E731
        if path in ("/index.html",):
            path = "/"
        if path in STATIC:
            body, gz, ctype = STATIC[path]
            return self.send(200, body, ctype, gz=gz, cache="no-cache" if path == "/" else "max-age=86400")
        if path.startswith("/data/") and SITE and ".." not in path:
            f = os.path.join(SITE, path.lstrip("/"))
            if os.path.isfile(f):
                return self.send(200, open(f, "rb").read(), TYPES.get(os.path.splitext(f)[1], "application/octet-stream"),
                                 cache="max-age=900")
            return self.send(404 if R.loaded and os.path.isdir(SITE) else 503, {"error": "not found"})
        if not R.loaded and path.startswith("/api/") and path != "/api/status":
            return self.send(503, {"error": "loading routes, try again in a minute"})
        if path == "/api/airports":
            return self.send(200, R.index(), cache="max-age=600")
        if path == "/api/search":
            return self.send(200, search(s("q", 40)))
        if path == "/api/hub":
            return self.send(200, R.hub(s("id"), s("all") == "1"))
        if path == "/api/leg":
            return self.send(200, R.leg(s("a"), s("b")))
        if path == "/api/status":
            return self.send(200, {"routes": R.count, "version": R.version, "sightings": S.status(), "parking": P.status()})
        self.send(404, {"error": "not found"})


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scope", default=os.path.join(os.path.dirname(HERE), "scope"), help="scope checkout (default ../scope)")
    ap.add_argument("--state", default=os.environ.get("HUBSCOPE_STATE") or os.path.join(HERE, "state"),
                    help="where routes and sightings are kept (default ./state, or $HUBSCOPE_STATE)")
    ap.add_argument("--port", type=int, default=8809)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    setup(args.scope, args.state)
    def stop(*_):
        try:
            S.save()               # keep what's been sampled since the last save (a deploy restarts the service)
            P.save()
        finally:
            os._exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    threading.Thread(target=publish, daemon=True, name="publish").start()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"hubscope: http://localhost:{args.port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
