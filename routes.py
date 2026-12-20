"""Airline routes from Virtual Radar Server's standing data (CC0, https://github.com/vradarserver/standing-data):
every known airline callsign with the airports it flies through, e.g. BAW1 = EGLL-KJFK. Downloaded at start and
then once a day (the repository is rebuilt daily) into an SQLite index in the state dir, so the routes take disk,
not memory, and a restart without internet still has them.

A callsign flying A-B-C gives two legs, A-B and B-C. The data also lists routes airlines stopped flying long ago,
so a leg counts as flown lately only when sightings.py has seen one of its callsigns in the last 14 days.
hub(X) returns every airport X has a leg to, with the airlines, flight counts and aircraft types seen on it;
leg(X, Y) lists the flights on one line.
"""
import csv
import io
import os
import sqlite3
import tarfile
import threading
import time
import urllib.request
from collections import Counter, defaultdict

from scope.core import gc_nm

URL = "https://codeload.github.com/vradarserver/standing-data/tar.gz/refs/heads/main"
UA = {"User-Agent": "hubscope/1 (+https://github.com/kyleboas/flightspoke)"}
EVERY_S = 24 * 3600
RECENT_S = 14 * 86400        # a flight seen this recently is flying now; older routes show only with all=1
STRAY_X = 2                  # a leg over twice an airline's usual longest (99th percentile) to an airport it uses once
STRAY_MIN = 50               # is a mistyped airport code in the data (RYR93VK "RPMW-EDDB" is Podgorica, not Tandag);
                             # airlines with fewer legs than this aren't checked
# single-aisle and regional airliners: none flies much over 4,700nm (A321XLR, filed as A21N), so a leg longer than
# SHORT_NM flown only by these types is the route data's mistake, not the airline's (EZY94PL "EDDB-LGE" is 7,231nm)
SHORT = set("A318 A319 A320 A321 A19N A20N A21N B712 B732 B733 B734 B735 B736 B737 B738 B739 B37M B38M B39M B3XM "
            "BCS1 BCS3 E170 E175 E190 E195 E290 E295 CRJ2 CRJ7 CRJ9 CRJX AT43 AT45 AT72 AT75 AT76 DH8A DH8B DH8C DH8D "
            "SU95 A148 C919 ARJ21 F100 RJ85 RJ1H MD82 MD83 MD87 MD88 MD90".split())
SHORT_NM = 5000
FORMAT = "2"                 # bump when build() changes, so an index built the old way is rebuilt at start
SCHEMA = """
CREATE TABLE flights (cs TEXT PRIMARY KEY, airline TEXT, num TEXT, route TEXT) WITHOUT ROWID;
CREATE TABLE legs (a TEXT, b TEXT, cs TEXT, out INTEGER);
CREATE TABLE airlines (icao TEXT PRIMARY KEY, name TEXT, iata TEXT) WITHOUT ROWID;
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT) WITHOUT ROWID;
"""


def chunks(xs, n=500):
    xs = list(xs)
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


class Routes:
    def __init__(self, airports, sightings, state_dir):
        self.airports, self.sightings = airports, sightings
        self.db = os.path.join(state_dir, "routes.sqlite")
        self.local = threading.local()
        self.loaded, self.version, self.count, self.format = 0, "", 0, ""
        self.dests = {}              # airport -> number of airports it has legs to (all known routes)
        self.parking = None          # parking.Parking, set by the server: where flights have stood still (check())
        self._index = (0, None)
        if os.path.exists(self.db):
            try:
                self.opened()
            except sqlite3.Error as e:
                print(f"hubscope: routes index unreadable: {e}", flush=True)
        threading.Thread(target=self.worker, daemon=True).start()

    def con(self):
        """this thread's connection, reopened when the index has been rebuilt"""
        c = getattr(self.local, "c", None)
        if c is None or self.local.loaded != self.loaded:
            if c is not None:
                c.close()
            c = self.local.c = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, check_same_thread=False)
            self.local.loaded = self.loaded
        return c

    def opened(self):
        c = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        try:
            meta = dict(c.execute("SELECT k, v FROM meta"))
            dests = dict(c.execute("SELECT a, COUNT(DISTINCT b) FROM legs GROUP BY a"))
        finally:
            c.close()
        self.version, self.count, self.dests = meta.get("version", ""), int(meta.get("flights", 0)), dests
        self.format = meta.get("format", "1")
        self._index = (0, None)
        self.loaded = time.time()

    def worker(self):
        while True:
            age = time.time() - (os.path.getmtime(self.db) if os.path.exists(self.db) else 0)
            if age >= EVERY_S or not self.loaded or self.format != FORMAT:
                try:
                    with urllib.request.urlopen(urllib.request.Request(URL, headers=UA), timeout=120) as r:
                        raw = r.read()
                    self.build(raw)
                    self.opened()
                    print(f"hubscope: routes updated, {self.count} callsigns", flush=True)
                except Exception as e:      # noqa: BLE001 (keep the old index; try again in an hour)
                    print(f"hubscope: routes update failed: {e}", flush=True)
                    time.sleep(3600)
                    continue
                age = 0
            time.sleep(min(3600, EVERY_S - age + 5))

    def build(self, raw):
        known = self.airports.by_id
        tmp = self.db + ".tmp"
        if os.path.exists(tmp):
            os.remove(tmp)
        c = sqlite3.connect(tmp)
        c.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;" + SCHEMA)
        n = 0
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            for m in tar:
                if not m.isfile() or not m.name.endswith(".csv"):
                    continue
                part = m.name.split("/")
                rows = csv.DictReader(io.TextIOWrapper(tar.extractfile(m), "utf-8-sig"))
                if "routes" in part:
                    fl, legs = [], []
                    for r in rows:
                        cs, aps = r.get("Callsign"), [a for a in (r.get("AirportCodes") or "").split("-") if a]
                        pairs = [(a, b) for a, b in zip(aps, aps[1:]) if a != b and a in known and b in known]
                        if not cs or not pairs:
                            continue
                        fl.append((cs, r.get("AirlineCode") or r.get("Code") or "", r.get("Number") or "", "-".join(aps)))
                        for a, b in pairs:
                            legs += [(a, b, cs, 1), (b, a, cs, 0)]
                    c.executemany("INSERT OR REPLACE INTO flights VALUES (?,?,?,?)", fl)
                    c.executemany("INSERT INTO legs VALUES (?,?,?,?)", legs)
                    n += len(fl)
                elif "airlines" in part:
                    c.executemany("INSERT OR REPLACE INTO airlines VALUES (?,?,?)",
                                  [(r["ICAO"], r.get("Name") or r["ICAO"], r.get("IATA") or "") for r in rows if r.get("ICAO")])
        if not n:
            c.close()
            raise ValueError("no routes in the download")
        c.executescript("CREATE INDEX legs_ab ON legs (a, b); CREATE INDEX legs_cs ON legs (cs);")
        self.drop_strays(c)
        c.executemany("INSERT INTO meta VALUES (?,?)", [("version", time.strftime("%Y-%m-%d", time.gmtime())), ("flights", str(n)), ("format", FORMAT)])
        c.commit()
        c.execute("VACUUM")
        c.close()
        os.replace(tmp, self.db)

    def drop_strays(self, c):
        """remove legs far beyond the airline's usual range to an airport only one of its callsigns uses
        (one airline's legs in memory at a time)"""
        by, bad = self.airports.by_id, []

        def check(legs):
            if len(legs) < STRAY_MIN:
                return
            ds = sorted(d for d, *_ in legs)
            cut = ds[int(0.99 * (len(ds) - 1))] * STRAY_X
            use = defaultdict(set)
            for _, cs, a, b in legs:
                use[a].add(cs)
                use[b].add(cs)
            bad.extend((cs, a, b) for d, cs, a, b in legs if d > cut and (len(use[a]) == 1 or len(use[b]) == 1))

        cur, legs = None, []
        for al, cs, a, b in c.execute("SELECT f.airline, l.cs, l.a, l.b FROM legs l JOIN flights f ON f.cs = l.cs "
                                      "WHERE l.out = 1 ORDER BY f.airline"):
            if al != cur:
                check(legs)
                cur, legs = al, []
            x, y = by[a], by[b]
            legs.append((gc_nm(x[5], x[6], y[5], y[6]), cs, a, b))
        check(legs)
        c.executemany("DELETE FROM legs WHERE cs = ? AND ((a = ? AND b = ?) OR (b = ? AND a = ?))",
                      [(cs, a, b, a, b) for cs, a, b in bad])
        c.execute("DELETE FROM flights WHERE cs NOT IN (SELECT cs FROM legs)")
        if bad:
            print(f"hubscope: routes: dropped {len(bad)} stray legs", flush=True)

    # ---- for sightings.py ----
    def known(self, callsigns):
        """{callsign: route "A-B-C"} for the callsigns that have routes"""
        out, c = {}, self.con()
        for ch in chunks(callsigns):
            out.update(c.execute(f"SELECT cs, route FROM flights WHERE cs IN ({','.join('?' * len(ch))})", ch))
        return out

    @staticmethod
    def too_far(s, nm):
        """True when every type seen flying the callsign (s = sightings.seen) is a short-range airliner and the leg is
        longer than any of them can fly"""
        return bool(s) and nm > SHORT_NM and all(t in SHORT for t in s[1])

    def hide(self, cs, route, s, nm):
        """True when what's been seen of the flight says this leg of its route isn't real: too long for its aircraft,
        or the flight keeps standing at other airports (parking.check)"""
        return self.too_far(s, nm) or bool(self.parking and self.parking.check(cs, route) < 0)

    def confirmed(self, cs, route):
        """the flight has stood at every airport of its route lately"""
        return bool(self.parking and self.parking.check(cs, route) > 0)

    # ---- answers for the page ----
    def place(self, ident):
        a = self.airports.by_id[ident]
        return {"id": a[0], "iata": a[1], "name": a[2], "city": a[3], "country": a[4], "lat": a[5], "lon": a[6], "kind": a[8]}

    def airline_names(self, codes):
        out, c = {}, self.con()
        for ch in chunks(codes):
            for code, name, iata in c.execute(f"SELECT icao, name, iata FROM airlines WHERE icao IN ({','.join('?' * len(ch))})", ch):
                out[code] = (name, iata)
        return out

    def index(self):
        """every airport with routes: [ident, iata, name, city, lat, lon, destinations, destinations flown lately],
        busiest first (recounted at most every 10 minutes)"""
        if time.time() - self._index[0] < 600 and self._index[1]:
            return self._index[1]
        recent = self.sightings.recent(time.time() - RECENT_S)
        lately, c, by = defaultdict(set), self.con(), self.airports.by_id
        for ch in chunks(recent):
            for a, b, cs, route in c.execute("SELECT l.a, l.b, l.cs, f.route FROM legs l JOIN flights f ON f.cs = l.cs "
                                             f"WHERE l.cs IN ({','.join('?' * len(ch))})", ch):
                x, y = by[a], by[b]
                if not self.hide(cs, route, self.sightings.seen(cs), gc_nm(x[5], x[6], y[5], y[6])):
                    lately[a].add(b)
        out = []
        for ident, n in self.dests.items():
            a = self.airports.by_id.get(ident)
            if a:
                out.append([a[0], a[1], a[2], a[3], a[5], a[6], n, len(lately.get(ident, ()))])
        out.sort(key=lambda r: (-r[7], -r[6]))
        self._index = (time.time(), {"version": self.version, "airports": out})
        return self._index[1]

    def hub(self, ident, everything=False):
        a = self.airports.one(ident)
        if not a:
            return {"error": "unknown airport"}
        ident = a[0].upper()
        rows = self.con().execute("SELECT l.b, l.cs, l.out, f.airline, f.route FROM legs l JOIN flights f ON f.cs = l.cs "
                                  "WHERE l.a = ?", (ident,)).fetchall()
        seen, cut = self.sightings.seen, time.time() - RECENT_S
        by = defaultdict(list)
        for b, cs, out, al, route in rows:
            by[b].append((cs, out, al, route))
        spokes, all_airlines, hidden = [], Counter(), 0
        for other, fl in by.items():
            al, types, last, out, n = Counter(), Counter(), 0, 0, 0
            b = self.airports.by_id[other]
            nm = gc_nm(a[5], a[6], b[5], b[6])
            for cs, o, code, route in fl:
                s = seen(cs)
                if self.hide(cs, route, s, nm):
                    continue
                if s and s[0] >= cut:
                    last = max(last, s[0])
                    types.update(s[1])
                elif not everything:
                    continue
                al[code] += 1
                out += o
                n += 1
            if not n:
                hidden += 1
                continue
            all_airlines.update(al.keys())
            spokes.append({"id": b[0], "iata": b[1], "name": b[2], "city": b[3], "country": b[4], "lat": b[5], "lon": b[6],
                           "nm": round(nm), "out": out, "in": n - out,
                           "airlines": al.most_common(), "types": types.most_common(6), "seen": int(last)})
        names = self.airline_names(all_airlines)
        for s in spokes:
            s["airlines"] = [[code, names.get(code, (code,))[0], k] for code, k in s["airlines"]]
        spokes.sort(key=lambda s: -(s["out"] + s["in"]))
        return {"hub": self.place(ident), "version": self.version, "spokes": spokes, "hidden": hidden, "all": everything,
                "airlines": [[code, *names.get(code, (code, "")), k] for code, k in all_airlines.most_common()]}

    def leg(self, x, y):
        """every flight on the line, seen lately or not (the page dims the rest)"""
        x, y = x.strip().upper(), y.strip().upper()
        if x not in self.airports.by_id or y not in self.airports.by_id:
            return {"error": "unknown airport"}
        rows = self.con().execute("SELECT l.cs, l.out, f.airline, f.num, f.route FROM legs l JOIN flights f ON f.cs = l.cs "
                                  "WHERE l.a = ? AND l.b = ?", (x, y)).fetchall()
        a, b = self.airports.by_id[x], self.airports.by_id[y]
        nm = gc_nm(a[5], a[6], b[5], b[6])
        names = self.airline_names({r[2] for r in rows})
        out = []
        for cs, o, code, num, route in rows:
            name, iata = names.get(code, (code, ""))
            s = self.sightings.seen(cs)
            if self.hide(cs, route, s, nm):
                continue
            out.append({"cs": cs, "flight": (iata + " " + num) if iata and num else "", "airline": code, "name": name,
                        "dir": "out" if o else "in", "route": route.split("-"), "seen": int(s[0]) if s else 0,
                        "ok": self.confirmed(cs, route),
                        "types": [[t, n, self.sightings.type_name(t)] for t, n in (s[1].most_common() if s else [])]})
        out.sort(key=lambda f: (not f["seen"], f["dir"] != "out", f["name"], len(f["cs"]), f["cs"]))
        return {"a": self.place(x), "b": self.place(y), "recent_s": RECENT_S, "nm": round(nm), "flights": out}
