"""Which aircraft types fly each callsign, learned by watching: the route data has no aircraft, so hubscope reads
adsb.lol's daily history (https://github.com/adsblol/globe_history_2026, ODbL 1.0): one release per day with the trace
of every aircraft adsb.lol saw worldwide, about 3 GB. Each day is streamed straight through (coding has little disk
or memory: nothing is saved but the counts) and every airline callsign is counted with the type flying it, once per
6-hour block of the day. Aircraft standing still on the ground go to parking.py, which works out the terminal and gate.
A day's counts are merged only once the whole day has been read, so a failed download is simply tried again.

Kept in <state dir>/sightings.json.gz: {callsign: {type: [times counted, last seen]}}, days merged in sightings-days.json.
Types not seen for 60 days are dropped, so a route's types follow the airline's fleet changes.
"""
import gzip
import json
import multiprocessing
import os
import re
import sqlite3
import tarfile
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone

SOURCE = "adsb.lol"
RELEASES = "https://api.github.com/repos/adsblol/globe_history_{year}/releases?per_page=100"
TAG = re.compile(r"^v(\d{4})\.(\d\d)\.(\d\d)-planes-readsb-prod-\d+$")
UA = {"User-Agent": "hubscope/1 (+https://github.com/kyleboas/flightspoke)"}
BACK_DAYS = 14                     # read every day this far back (the page's "flying lately" window)
CHECK_S = 3600                     # look for a new day this often
BLOCK_S = 6 * 3600                 # a callsign + type counts once per block (about one flight)
RECOUNT_S = BLOCK_S
KEEP_S = 60 * 86400


class Stream:
    """the release's parts (.tar.aa, .tar.ab, ...) read one after another as one file"""
    def __init__(self, urls):
        self.urls, self.r = list(urls), None

    def read(self, n=-1):
        while True:
            if self.r is None:
                if not self.urls:
                    return b""
                self.r = urllib.request.urlopen(urllib.request.Request(self.urls.pop(0), headers=UA), timeout=120)
            b = self.r.read(n)
            if b or n == 0:
                return b
            self.r.close()
            self.r = None


def releases(day_from):
    """{"YYYY-MM-DD": [[part urls], ...]} for adsb.lol's main (prod) releases since day_from"""
    out = {}
    for year in sorted({day_from.year, datetime.now(timezone.utc).year}):
        req = urllib.request.Request(RELEASES.format(year=year), headers={**UA, "Accept": "application/vnd.github+json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                rels = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:          # next year's repo doesn't exist yet
                continue
            raise
        for rel in rels:
            m = TAG.match(rel.get("tag_name") or "")
            if not m or rel.get("draft"):
                continue
            day = "-".join(m.groups())
            parts = sorted((a["name"], a["browser_download_url"]) for a in rel.get("assets") or []
                           if re.search(r"\.tar(\.[a-z]{2})?$", a["name"]))
            if parts and day >= day_from.isoformat():
                out.setdefault(day, []).append([u for _, u in parts])
    return out


def read_day(pods, wanted=None):
    """({(callsign, type): (blocks seen, last seen)}, {(callsign, block): (lat, lon, t)}) for one day's traces;
    wanted(callsign) -> bool skips the rest as they come (asked once per callsign), keeping memory small"""
    seen, parked, ask = {}, {}, {}
    for urls in pods:
        with tarfile.open(fileobj=Stream(urls), mode="r|") as tar:
            for m in tar:
                tar.members = []                            # tarfile keeps every entry it passed: ~100k a day
                if not m.isfile() or "/traces/" not in "/" + m.name.lstrip("./"):
                    continue
                raw = tar.extractfile(m).read()
                try:
                    j = json.loads(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)
                except (OSError, ValueError):
                    continue
                t = (j.get("t") or "").strip().upper()
                base = j.get("timestamp") or 0
                if not t or not base:
                    continue
                cs, ok = "", False
                for p in j.get("trace") or ():
                    flags = p[6] if len(p) > 6 and isinstance(p[6], int) else 0
                    if flags & 2:                           # a new leg: the callsign comes again with it
                        cs, ok = "", False
                    if len(p) > 8 and isinstance(p[8], dict) and "flight" in p[8]:
                        cs = (p[8]["flight"] or "").strip().upper()
                        ok = ask.get(cs)
                        if ok is None:
                            if len(ask) > 50000:            # a lookup is cheap: don't keep every callsign of the day
                                ask.clear()
                            ok = ask[cs] = bool(cs) and (wanted is None or wanted(cs))
                    if not ok or flags & 1:                 # not a flight with a route, or a stale position
                        continue
                    when = base + p[0]
                    block = int(when // BLOCK_S)
                    k = (cs, t)
                    v = seen.get(k)
                    seen[k] = ((v[0] if v else 0) | 1 << (block % 60), max(when, v[1]) if v else when)
                    if p[3] == "ground" and (p[4] or 0) < 1 and (cs, block) not in parked:
                        parked[(cs, block)] = (p[1], p[2], when)
    return {k: (bin(b).count("1"), last) for k, (b, last) in seen.items()}, parked


def read_day_with_routes(pods, db):
    """read_day keeping only callsigns in the routes index (its own read-only connection: this runs in a child)"""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return read_day(pods, lambda cs: con.execute("SELECT 1 FROM flights WHERE cs = ?", (cs,)).fetchone() is not None)
    finally:
        con.close()


def _child(conn, pods, db):
    try:
        conn.send(("ok", read_day_with_routes(pods, db)))
    except BaseException as e:      # noqa: BLE001
        conn.send(("err", f"{type(e).__name__}: {e}"))
    conn.close()


def read_day_apart(pods, db):
    """read_day_with_routes in a child process, so the memory it takes is given back when it's done
    (the service has 400 MB, and Python keeps what it once used)"""
    ctx = multiprocessing.get_context("spawn")
    r, w = ctx.Pipe(duplex=False)
    p = ctx.Process(target=_child, args=(w, pods, db), daemon=True)
    p.start()
    w.close()
    try:
        kind, val = r.recv()
    except EOFError:
        kind, val = "err", f"the reader stopped (exit code {p.exitcode}; out of memory?)"
    finally:
        r.close()
        p.join()
    if kind != "ok":
        raise RuntimeError(val)
    return val


class Sightings:
    def __init__(self, airports, state_dir, known=None, parking=None, ready=None, heavy=None, routes_db=None):
        self.path = os.path.join(state_dir, "sightings.json.gz")
        self.days_path = os.path.join(state_dir, "sightings-days.json")
        self.known = known             # callsigns -> {callsign: route} for the ones worth keeping (those with routes)
        self.parking = parking         # parking.Parking: where flights stand still on the ground
        self.ready = ready             # true once the routes are loaded (known() needs them)
        self.routes_db = routes_db     # the routes index file: the day reader skips callsigns not in it
        self.heavy = heavy or threading.Lock()   # held while reading a day: not at the same time as an export
        self.lock = threading.Lock()
        self.data = {}
        self.types = {}
        self.days = {}                 # day -> when it was merged
        self.stop_days = {}            # day -> when its stops went to parking (days merged before stops were kept: again)
        self.stops_changed = 0         # when a day was read again just for its stops (the site export follows)
        try:
            meta = json.load(open(self.days_path))
            if meta.get("source") == SOURCE:
                self.days = meta.get("days") or {}
                self.stop_days = meta.get("stop_days") or {}
        except (OSError, ValueError):
            meta = {}
        if meta.get("source") == SOURCE:
            try:
                self.data = json.loads(gzip.decompress(open(self.path, "rb").read()))
            except (OSError, ValueError):
                pass
        else:
            # counts from before adsb.lol (adsb.fi's personal-use-only API) are not kept: start again from adsb.lol
            for f in (self.path, parking.path if parking else None):
                if f and os.path.exists(f):
                    os.replace(f, f + ".old")
            if parking:
                with parking.lock:
                    parking.data = {}
        try:
            from scope import aircraft
            self.lookup = aircraft.Lookup()
        except Exception:      # noqa: BLE001
            self.lookup = None
        self.errors, self.last_error, self.reading = 0, "", ""
        if os.environ.get("HUBSCOPE_NO_SAMPLE") != "1":
            threading.Thread(target=self.worker, daemon=True).start()

    def type_name(self, code):
        t = self.lookup.type(code) if self.lookup else None
        return t["desc"] if t else ""

    def type_class(self, code):
        """ICAO class + wake, e.g. "L2J" + "M" -> "L2JM" (Doc 8643), or "" """
        t = self.lookup.types.get((code or "").upper()) if self.lookup else None
        return (t[1] or "") + (t[2] or "") if t else ""

    def seen(self, cs):
        """(last seen, Counter of types) for a callsign, or None"""
        d = self.data.get(cs)
        if not d:
            return None
        return max(v[1] for v in d.values()), Counter({t: v[0] for t, v in d.items()})

    def recent(self, since):
        """callsigns seen since then"""
        with self.lock:
            return [cs for cs, d in self.data.items() if max(v[1] for v in d.values()) >= since]

    def merge(self, day, seen, parked):
        """add one day's counts (read_day) for the callsigns that have routes"""
        keep = self.known({cs: t for cs, t in seen}) if self.known else {cs: "" for cs, _ in seen}
        with self.lock:
            for (cs, t), (n, last) in seen.items():
                if cs in keep:
                    v = self.data.setdefault(cs, {}).setdefault(t, [0, 0])
                    v[0] += n
                    v[1] = max(v[1], int(last))
        if self.parking:
            for (cs, _), (lat, lon, when) in parked.items():
                if keep.get(cs):
                    self.parking.saw(cs, keep[cs], lat, lon, int(when))
        self.days[day] = self.stop_days[day] = int(time.time())

    def merge_stops(self, day, parked):
        """a day merged before stops were kept, read again: only its stops (the counts are in already)"""
        keep = self.known({cs for cs, _ in parked}) if self.known else {}
        for (cs, _), (lat, lon, when) in parked.items():
            if keep.get(cs):
                self.parking.stopped(cs, keep[cs], lat, lon, int(when))
        self.stop_days[day] = self.stops_changed = int(time.time())

    def prune(self):
        cut = time.time() - KEEP_S
        with self.lock:
            for cs in list(self.data):
                d = {t: v for t, v in self.data[cs].items() if v[1] >= cut}
                if d:
                    self.data[cs] = d
                else:
                    del self.data[cs]
        old = (datetime.now(timezone.utc) - timedelta(days=BACK_DAYS + 7)).date().isoformat()
        self.days = {d: v for d, v in self.days.items() if d >= old}
        self.stop_days = {d: v for d, v in self.stop_days.items() if d >= old}

    def save(self):
        with self.lock:
            raw = gzip.compress(json.dumps(self.data, separators=(",", ":")).encode(), 6)
        tmp = self.path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, self.path)
        with open(self.days_path + ".tmp", "w") as f:
            json.dump({"source": SOURCE, "days": self.days, "stop_days": self.stop_days}, f)
        os.replace(self.days_path + ".tmp", self.days_path)

    def worker(self):
        while self.ready and not self.ready():
            time.sleep(30)
        while True:
            try:
                since = (datetime.now(timezone.utc) - timedelta(days=BACK_DAYS)).date()
                todo = {d: pods for d, pods in releases(since).items() if d not in self.days}
                for day in sorted(todo, reverse=True):          # newest first: the page wants the last days most
                    self.reading = day
                    t0 = time.time()
                    with self.heavy:
                        if self.routes_db:
                            seen, parked = read_day_apart(todo[day], self.routes_db)
                        else:
                            seen, parked = read_day(todo[day])
                    self.merge(day, seen, parked)
                    self.prune()
                    self.save()
                    if self.parking:
                        self.parking.prune()
                        self.parking.save()
                    print(f"hubscope: adsb.lol {day}: {len(seen)} callsign/types, {len(parked)} parked, "
                          f"{time.time() - t0:.0f} s", flush=True)
                    del seen, parked
                if self.parking:            # then one day merged before stops were kept, newest first, and look again
                    again = sorted((d for d in self.days if d not in self.stop_days and d >= since.isoformat()), reverse=True)
                    listed = releases(since) if again else {}
                    for day in again:
                        pods = listed.get(day)
                        if not pods:
                            self.stop_days[day] = 0              # no longer listed: nothing to read
                            continue
                        self.reading = day + " (stops)"
                        t0 = time.time()
                        with self.heavy:
                            if self.routes_db:
                                _, parked = read_day_apart(pods, self.routes_db)
                            else:
                                _, parked = read_day(pods)
                        self.merge_stops(day, parked)
                        self.parking.prune()
                        self.parking.save()
                        self.save()
                        print(f"hubscope: adsb.lol {day} again for stops: {len(parked)} parked, {time.time() - t0:.0f} s", flush=True)
                        del parked
                        break
                    else:
                        again = []
                    if again:
                        self.reading = ""
                        continue                                 # a new day, if one came out meanwhile, goes first
                self.reading = ""
                time.sleep(CHECK_S)
            except Exception as e:     # noqa: BLE001 (a failed download: try again later)
                self.errors += 1
                self.last_error = f"{type(e).__name__}: {e}"[:200]
                self.reading = ""
                print(f"hubscope: adsb.lol: {self.last_error}", flush=True)
                time.sleep(CHECK_S / 2)

    def status(self):
        return {"source": SOURCE, "callsigns": len(self.data), "days": sorted(self.days), "reading": self.reading,
                "errors": self.errors, "last_error": self.last_error}
