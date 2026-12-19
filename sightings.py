"""Which aircraft types fly each callsign, learned by watching: the route data has no aircraft, so hubscope samples
adsb.fi's open data API (https://github.com/adsbfi/opendata, free for personal, non-commercial use) around the world's
big airports, one 250 nm circle at a time, gently (one request every 30 s once the first sweep is done, so a full sweep
takes about 3 hours; adsb.fi allows one a second), and counts the type each airline callsign is flying. A flight is
counted once per 6 hours however many circles see it.
Aircraft standing still on the ground go to parking.py, which works out the terminal and gate.

Kept in <state dir>/sightings.json.gz: {callsign: {type: [times counted, last seen]}}. Types not seen for 60 days
are dropped, so a route's types follow the airline's fleet changes.
"""
import gzip
import json
import os
import threading
import time
import urllib.request
from collections import Counter

from scope.core import gc_nm

URL = "https://opendata.adsb.fi/api/v2/lat/{lat:.2f}/lon/{lon:.2f}/dist/250"
UA = {"User-Agent": "hubscope/1 (+https://github.com/kyleboas/flightspoke)"}
FIRST_S, EVERY_S = 2, 30           # between requests: the first sweep, then steady
SPACING_NM = 330                   # circle centres at least this far apart (circles are 250 nm)
RECOUNT_S = 6 * 3600
KEEP_S = 60 * 86400
SAVE_S = 300


def circles(airports):
    """centres covering every large airport (and medium ones far from those), busiest regions first"""
    pts = [a for a in airports.all if a[8] == "L"] + [a for a in airports.all if a[8] == "M"]
    out = []
    for a in pts:
        if all(gc_nm(a[5], a[6], c[0], c[1]) > SPACING_NM for c in out):
            out.append((a[5], a[6]))
    return out


class Sightings:
    def __init__(self, airports, state_dir, known=None, parking=None):
        self.path = os.path.join(state_dir, "sightings.json.gz")
        self.known = known             # callsigns -> {callsign: route} for the ones worth keeping (those with routes)
        self.parking = parking         # parking.Parking: where flights stand still on the ground
        self.lock = threading.Lock()
        self.data = {}
        self.types = {}
        try:
            self.data = json.loads(gzip.decompress(open(self.path, "rb").read()))
        except (OSError, ValueError):
            pass
        try:
            from scope import aircraft
            self.lookup = aircraft.Lookup()
        except Exception:      # noqa: BLE001
            self.lookup = None
        self.circles = circles(airports)
        self.sweeps, self.polls, self.errors = 0, 0, 0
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

    def poll(self, lat, lon):
        with urllib.request.urlopen(urllib.request.Request(URL.format(lat=lat, lon=lon), headers=UA), timeout=20) as r:
            d = json.loads(r.read())
        now = int(time.time())
        got, parked = {}, {}
        for ac in d.get("aircraft") or d.get("ac") or []:
            cs, t = (ac.get("flight") or "").strip().upper(), (ac.get("t") or "").strip().upper()
            if cs and t:
                got[cs] = t
                if (ac.get("alt_baro") == "ground" and (ac.get("gs") or 0) < 1 and ac.get("lat") is not None
                        and (ac.get("seen_pos") or 0) < 60):
                    parked[cs] = (ac["lat"], ac["lon"])
        keep = self.known(got) if self.known else got
        if self.parking:
            for cs, (lat, lon) in parked.items():
                if keep.get(cs):
                    self.parking.saw(cs, keep[cs], lat, lon, now)
        with self.lock:
            for cs in keep:
                t = got[cs]
                v = self.data.setdefault(cs, {}).setdefault(t, [0, 0])
                if now - v[1] >= RECOUNT_S:
                    v[0] += 1
                v[1] = now

    def prune(self):
        cut = time.time() - KEEP_S
        with self.lock:
            for cs in list(self.data):
                d = {t: v for t, v in self.data[cs].items() if v[1] >= cut}
                if d:
                    self.data[cs] = d
                else:
                    del self.data[cs]

    def save(self):
        with self.lock:
            raw = gzip.compress(json.dumps(self.data, separators=(",", ":")).encode(), 6)
        tmp = self.path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, self.path)

    def worker(self):
        saved = time.time()
        first = not self.data
        if first:
            print(f"hubscope: first sweep of {len(self.circles)} circles", flush=True)
        while True:
            # Start where the clock says the sweep is, not at the first circle: a sweep takes ~3 h and every deploy
            # restarts the service, so always starting at circle 0 would leave the later circles rarely sampled.
            n = len(self.circles)
            at = 0 if first else int(time.time() // EVERY_S) % n
            for lat, lon in self.circles[at:] + self.circles[:at]:
                try:
                    self.poll(lat, lon)
                    self.polls += 1
                except Exception:   # noqa: BLE001 (a busy or failed request: skip this circle)
                    self.errors += 1
                if time.time() - saved > SAVE_S:
                    self.prune()
                    try:
                        self.save()
                        if self.parking:
                            self.parking.prune()
                            self.parking.save()
                    except OSError as e:
                        print(f"hubscope: can't save sightings: {e}", flush=True)
                    saved = time.time()
                time.sleep(FIRST_S if first else EVERY_S)
            first = False
            self.sweeps += 1

    def status(self):
        return {"callsigns": len(self.data), "circles": len(self.circles), "sweeps": self.sweeps,
                "polls": self.polls, "errors": self.errors}
