"""Where each flight parks: sightings.py hands over aircraft standing still (from adsb.lol's daily history) on the ground, and this matches the spot to
the airport's terminals, gates and stands from OpenStreetMap (aeroway=terminal / gate / parking_position, fetched
from the Overpass API once per airport, then every 60 days, gently: one airport every 20 s).

A flight counts once per 6 hours at each airport (one turnaround), so a callsign's spots add up over the days into
"usually Terminal 3, gates F12 and F14". Kept in <state dir>/parked.json.gz: {callsign: {airport: {"terminal|gate":
[times, last seen]}}}; spots not seen for 60 days are dropped. OSM data: <state dir>/osm/<airport>.json.

Every stop also counts at the airport it was at, on the flight's route or not, in <state dir>/stops.json.gz:
{callsign: {airport: [times, last seen]}}. That checks the route data: a flight that stood at every airport of its route
is confirmed, and one seen standing only at other airports is flying something else now (check()).
"""
import gzip
import json
import math
import os
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter, OrderedDict

OVERPASS = "https://overpass-api.de/api/interpreter"
UA = {"User-Agent": "hubscope/1 (+https://github.com/kyleboas/flightspoke)"}
QUERY = ('[out:json][timeout:150][bbox:{s:.4f},{w:.4f},{n:.4f},{e:.4f}];'      # a box: much cheaper than around: on nwr
         '(nwr["aeroway"="terminal"];node["aeroway"~"^(gate|parking_position)$"];);out geom;')
RADIUS_M = 6000              # half the box's side
REFRESH_S = 60 * 86400
FETCH_EVERY_S = 20
NEAR_AIRPORT_NM = 4          # a parked aircraft this close to one of its route's airports is parked there
GATE_M, STAND_M = 90, 60     # the antenna sits well back from the gate node; stands are where the aircraft stops
TERMINAL_M = 350             # farther from every terminal than this, and with no gate near: not parked at a terminal
RECOUNT_S = 6 * 3600
KEEP_S = 60 * 86400
LOADED = 128                 # airports' OSM data kept in memory
CHECK_S = 14 * 86400         # stops this recent check a route
WRONG_STOPS = 2              # at least this many stops in CHECK_S, none on the route: the route is wrong


def metres(lat0):
    """(m per degree of latitude, m per degree of longitude) near lat0"""
    return 111320.0, 111320.0 * math.cos(math.radians(lat0))


def seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy))) if dx or dy else 0.0
    return math.hypot(px - ax - t * dx, py - ay - t * dy)


def shape_dist(px, py, parts):
    """metres from a point to a building outline (0 inside), all in local metres. parts are the outline's pieces:
    one closed way, or a relation's outer ways, which only close up together (so count crossings over all of them)"""
    inside, d = False, float("inf")
    for part in parts:
        if len(part) == 1:
            d = min(d, math.hypot(px - part[0][0], py - part[0][1]))
        for (ax, ay), (bx, by) in zip(part, part[1:]):
            if (ay > py) != (by > py) and px < ax + (py - ay) * (bx - ax) / (by - ay):
                inside = not inside
            d = min(d, seg_dist(px, py, ax, ay, bx, by))
    return 0.0 if inside else d


class Airport:
    """one airport's terminals and gates in local metres around its reference point"""
    def __init__(self, lat, lon, raw):
        self.lat, self.lon = lat, lon
        self.my, self.mx = metres(lat)
        self.terms = [(name, [[self.xy(*p) for p in part] for part in parts]) for name, parts in raw["terms"] if name]
        self.gates = [(label, *self.xy(la, lo), kind) for label, la, lo, kind in raw["gates"]]

    def xy(self, lat, lon):
        return ((lon - self.lon) * self.mx, (lat - self.lat) * self.my)

    def terminal(self, x, y, within):
        """(metres, name) of the nearest named terminal, or (within, "")"""
        best = (within, "")
        for name, parts in self.terms:
            d = shape_dist(x, y, parts)
            if d < best[0]:
                best = (d, name)
        return best

    def spot(self, lat, lon):
        """(terminal name or "", "gate F12" / "stand 301" / "") or None when not at a terminal"""
        x, y = self.xy(lat, lon)
        gate, gd = None, float("inf")
        for label, gx, gy, kind in self.gates:
            d = math.hypot(x - gx, y - gy)
            if d < (STAND_M if kind == "stand" else GATE_M) and d < gd:
                gate, gd = (label, gx, gy, kind), d
        if gate:            # gate nodes sit on the building: its terminal is the one it touches, not the nearest to the tail
            term = self.terminal(gate[1], gate[2], TERMINAL_M)[1]
        else:
            d, term = self.terminal(x, y, TERMINAL_M)
            if not term:
                return None
        return term, (f"{gate[3]} {gate[0]}" if gate else "")


def parse(elements):
    """Overpass elements -> {"terms": [[name, [outline piece, ...]]], "gates": [[ref, lat, lon, "gate"/"stand"]]}"""
    terms, gates = [], []
    for e in elements:
        tags = e.get("tags") or {}
        kind = tags.get("aeroway")
        if kind == "terminal":
            name = tags.get("name:en") or tags.get("name") or tags.get("ref") or ""
            if not name:
                continue                           # an unnamed terminal can't be shown, and would hide a named one
            if e["type"] == "node":
                parts = [[[e["lat"], e["lon"]]]]
            elif e["type"] == "way":
                parts = [[[p["lat"], p["lon"]] for p in e.get("geometry") or [] if p]]
            else:
                parts = [[[p["lat"], p["lon"]] for p in m.get("geometry") or [] if p]
                         for m in e.get("members") or [] if m.get("role", "outer") in ("outer", "") and m.get("geometry")]
            parts = [[[round(a, 6), round(b, 6)] for a, b in r] for r in parts if r]
            if parts:
                terms.append([name, parts])
        elif kind in ("gate", "parking_position") and e["type"] == "node":
            ref = (tags.get("ref") or tags.get("name") or "").strip()
            if ref:
                gates.append([ref, round(e["lat"], 6), round(e["lon"], 6), "gate" if kind == "gate" else "stand"])
    return {"terms": terms, "gates": gates}


class Parking:
    def __init__(self, airports, state_dir):
        self.airports = airports
        self.path = os.path.join(state_dir, "parked.json.gz")
        self.osm_dir = os.path.join(state_dir, "osm")
        os.makedirs(self.osm_dir, exist_ok=True)
        self.lock = threading.Lock()
        self.data = {}
        try:
            self.data = json.loads(gzip.decompress(open(self.path, "rb").read()))
        except (OSError, ValueError):
            pass
        self.stops_path = os.path.join(state_dir, "stops.json.gz")
        self.stops = {}
        try:
            self.stops = json.loads(gzip.decompress(open(self.stops_path, "rb").read()))
        except (OSError, ValueError):            # none yet: start from the stops already counted at route airports
            for cs, aps in self.data.items():
                self.stops[cs] = {ident: [sum(v[0] for v in spots.values()), max(v[1] for v in spots.values())]
                                  for ident, spots in aps.items() if spots}
        self.grid = None                      # (lat, lon) tenth-of-a-degree cell -> airports in it, built on first use
        self.olock = threading.Lock()         # loaded and wanted: the sampler and the fetcher both touch them
        self.loaded = OrderedDict()           # airport -> Airport (or None: no OSM data yet)
        self.wanted = OrderedDict()           # airports to fetch, first seen first
        self.fetched, self.errors, self.spots = 0, 0, 0
        if os.environ.get("HUBSCOPE_NO_SAMPLE") != "1":
            threading.Thread(target=self.worker, daemon=True, name="osm").start()

    # ---- OSM ----
    def osm_path(self, ident):
        return os.path.join(self.osm_dir, ident + ".json")

    def airport(self, ident):
        with self.olock:
            return self._airport(ident)

    def _airport(self, ident):
        if ident in self.loaded:
            self.loaded.move_to_end(ident)
            return self.loaded[ident]
        a, p, ap = None, self.osm_path(ident), self.airports.by_id.get(ident)
        try:
            raw = json.load(open(p))
            if time.time() - os.path.getmtime(p) > REFRESH_S:
                self.wanted.setdefault(ident, None)
            a = Airport(ap[5], ap[6], raw) if ap and (raw["terms"] or raw["gates"]) else None
        except (OSError, ValueError, KeyError):
            self.wanted.setdefault(ident, None)
            return None                         # not cached: don't remember the miss, it's coming
        self.loaded[ident] = a
        while len(self.loaded) > LOADED:
            self.loaded.popitem(last=False)
        return a

    def fetch(self, ident):
        ap = self.airports.by_id[ident]
        my, mx = metres(ap[5])
        dy, dx = RADIUS_M / my, RADIUS_M / max(mx, 1000)
        q = QUERY.format(s=ap[5] - dy, w=ap[6] - dx, n=ap[5] + dy, e=ap[6] + dx)
        req = urllib.request.Request(OVERPASS, data=urllib.parse.urlencode({"data": q}).encode(), headers=UA)
        with urllib.request.urlopen(req, timeout=180) as r:
            raw = parse(json.loads(r.read()).get("elements") or [])
        tmp = self.osm_path(ident) + ".tmp"
        with open(tmp, "w") as f:
            json.dump(raw, f, separators=(",", ":"))
        os.replace(tmp, self.osm_path(ident))
        with self.olock:
            self.loaded.pop(ident, None)
            self.wanted.pop(ident, None)

    def worker(self):
        while True:
            time.sleep(FETCH_EVERY_S)
            with self.olock:
                ident = next(iter(self.wanted), None)
            if ident is None:
                continue
            try:
                self.fetch(ident)
                self.fetched += 1
            except Exception as e:     # noqa: BLE001 (busy server: wait, then try the next one)
                self.errors += 1
                with self.olock:
                    self.wanted.pop(ident, None)
                    self.wanted[ident] = None      # to the back of the queue
                time.sleep(300 if "429" in str(e) or "504" in str(e) else 60)

    # ---- from sightings.py ----
    def nearest(self, lat, lon, route):
        """the airport an aircraft standing still at lat, lon is at: one of its route's within NEAR_AIRPORT_NM, else the
        biggest and then closest airport that near, else None"""
        if self.grid is None:
            grid = {}
            for a in self.airports.all:
                if a[8] in "LMS":
                    grid.setdefault((math.floor(a[5] * 10), math.floor(a[6] * 10) % 3600), []).append(a)
            self.grid = grid
        my, mx = metres(lat)
        best, cy, cx = None, math.floor(lat * 10), math.floor(lon * 10)
        wide = min(1800, int(NEAR_AIRPORT_NM * 1852 / max(mx / 10, 1)) + 1)     # cells across 4nm: more near the poles
        for dy in (-1, 0, 1):
            for dx in range(-wide, wide + 1):
                for a in self.grid.get((cy + dy, (cx + dx) % 3600), ()):
                    d = math.hypot((lat - a[5]) * my, (((lon - a[6] + 540) % 360) - 180) * mx)
                    if d <= NEAR_AIRPORT_NM * 1852:
                        k = (a[0] not in route, "LMS".index(a[8]), d)
                        if best is None or k < best[0]:
                            best = (k, a[0])
        return best[1] if best else None

    def stopped(self, cs, route, lat, lon, now):
        """count the stop at the airport it was at (stops.json.gz)"""
        at = self.nearest(lat, lon, set(route.split("-")))
        if at:
            with self.lock:
                v = self.stops.setdefault(cs, {}).setdefault(at, [0, 0])
                if abs(now - v[1]) >= RECOUNT_S:
                    v[0] += 1
                v[1] = max(v[1], now)

    def saw(self, cs, route, lat, lon, now):
        """an aircraft flying callsign cs (route "A-B-C") standing still at lat, lon"""
        self.stopped(cs, route, lat, lon, now)
        for ident in dict.fromkeys(route.split("-")):
            ap = self.airports.by_id.get(ident)
            if not ap:
                continue
            my, mx = metres(ap[5])
            if math.hypot((lat - ap[5]) * my, (lon - ap[6]) * mx) > NEAR_AIRPORT_NM * 1852:
                continue
            a = self.airport(ident)
            spot = a.spot(lat, lon) if a else None
            if spot and (spot[0] or spot[1]):
                with self.lock:
                    v = self.data.setdefault(cs, {}).setdefault(ident, {}).setdefault("|".join(spot), [0, 0])
                    if abs(now - v[1]) >= RECOUNT_S:     # days can be read out of order
                        v[0] += 1
                        self.spots += 1
                    v[1] = max(v[1], now)
            return

    # ---- for the page ----
    def at(self, cs, ident, cut=0):
        """[[terminal, gate, times], ...] for a flight at an airport, most usual first"""
        d = (self.data.get(cs) or {}).get(ident)
        if not d:
            return []
        rows = [k.split("|", 1) + [v[0]] for k, v in d.items() if v[1] >= cut]
        rows.sort(key=lambda r: -r[2])
        return rows

    def check(self, cs, route, now=None):
        """what this flight's stops in the last CHECK_S say about its route ("A-B-C" or a list):
        1 = stood at every airport of it, -1 = stood only elsewhere (WRONG_STOPS times or more), 0 = can't tell"""
        d = self.stops.get(cs)
        if not d:
            return 0
        cut = (now or time.time()) - CHECK_S
        aps = set(route.split("-") if isinstance(route, str) else route)
        at = {ident for ident, v in d.items() if v[1] >= cut}
        if aps <= at:
            return 1
        if not at & aps and sum(d[i][0] for i in at) >= WRONG_STOPS:
            return -1
        return 0

    def prune(self):
        cut = time.time() - KEEP_S
        with self.lock:
            for cs in list(self.stops):
                d = {k: v for k, v in self.stops[cs].items() if v[1] >= cut}
                if d:
                    self.stops[cs] = d
                else:
                    del self.stops[cs]
            for cs in list(self.data):
                for ident in list(self.data[cs]):
                    d = {k: v for k, v in self.data[cs][ident].items() if v[1] >= cut}
                    if d:
                        self.data[cs][ident] = d
                    else:
                        del self.data[cs][ident]
                if not self.data[cs]:
                    del self.data[cs]

    def save(self):
        for path, data in ((self.path, self.data), (self.stops_path, self.stops)):
            with self.lock:
                raw = gzip.compress(json.dumps(data, separators=(",", ":")).encode(), 6)
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(raw)
            os.replace(tmp, path)

    def status(self):
        return {"callsigns": len(self.data), "spots": self.spots, "stops": len(self.stops), "osm_cached": len(os.listdir(self.osm_dir)),
                "osm_waiting": len(self.wanted), "osm_fetched": self.fetched, "osm_errors": self.errors}


def counts(rows):
    """[[terminal, gate, n], ...] -> ([[terminal, n], ...], [[gate, n], ...]), most first"""
    t, g = Counter(), Counter()
    for term, gate, n in rows:
        t[term] += n
        if gate:
            g[gate] += n
    return t.most_common(), g.most_common()
