<img src="web/icon.svg" width="72" alt="flightspoke logo">

# flightspoke

Pick an airport and see every airport its airlines fly to, as a hub with spokes. Click a spoke for the airlines,
flight numbers and aircraft types on that route. Live at https://flightspoke.kyleboas.com.

- **The map** is an azimuthal equidistant projection centred on the airport, so every route is a straight line
  (its great circle) and the rings are true distances.
- **Routes** come from [Virtual Radar Server's standing data](https://github.com/vradarserver/standing-data)
  (CC0): about 600,000 airline callsigns with the airports each flies through. It's downloaded once a day into
  an SQLite index in the state dir.
- **Flying lately:** that list also keeps routes airlines dropped years ago, so hubscope watches live traffic
  through [adsb.lol's daily history](https://github.com/adsblol/globe_history_2026) (ODbL): one release a day
  with every aircraft adsb.lol saw worldwide, about 3 GB, streamed straight through without saving it (about
  5 minutes a day), and records which callsigns flew and on which aircraft type. The last 14 days are read on
  first start, newest first.
  By default only flights seen in the last 14 days are shown; "All known routes" shows the rest, dashed. The
  aircraft types come from the same days, so a new install fills in over its first hour or so.
- **Where they park:** aircraft in those days standing still on the ground near one of their route's airports
  are matched to that airport's terminals, gates and stands from [OpenStreetMap](https://www.openstreetmap.org/copyright)
  (fetched once per airport through the Overpass API, refreshed every 60 days). Each flight counts once per 6 hours
  per airport, so over a few days a flight's usual terminal and gates show on its line, and each airline's
  terminals on the airport.
- **Checking the routes:** the route list has mistakes and stale entries, so hubscope checks it against what it sees.
  A leg far longer than the airline's usual flights, to an airport only one of its flights uses, is a mistyped code
  and is dropped. A leg over 5,000nm flown only by single-aisle or regional types is hidden. Every stop on the ground
  also counts at the nearest airport, on the route or not: a flight that stood at every airport of its route in the
  last 14 days shows "Seen on the ground at both ends", and one that stood only at other airports (twice or more)
  is flying something else now, so its listed route is hidden.

## Run

It uses [scope](https://github.com/kyleboas/scope) as a library (airports, aircraft type names, map lines).
Check both out side by side:

```
git clone https://github.com/kyleboas/scope
git clone https://github.com/kyleboas/flightspoke hubscope
python3 hubscope/server.py --port 8809     # Python 3.10+, standard library only
```

Then open http://localhost:8809. The first start downloads the routes (about 30 s). Data goes in
`hubscope/state/` (or `--state DIR`, or `$HUBSCOPE_STATE`). `HUBSCOPE_NO_SAMPLE=1` turns the adsb.lol reading off.

On a server, `deploy/install-service.sh` installs the service and `hubscope-update.timer`, which pulls `scope` and
`hubscope` every minute and restarts the site when either changed. Run it with sudo for a locked-down system service,
or without for systemd user units.

## Static site (Cloudflare Pages)

The public site needs no server: every 6 hours (and when the routes are new) the server writes every answer out as
files (`export.py`: `data/airports.json`, `data/a/<ICAO>.json` per airport, `data/l/<ICAO>.json` with the flights on
its lines; about 7,500 files, 120 MB) into `state/site/` and force-pushes them as the only commit on this repo's
`site` branch. Cloudflare Pages is connected to the repo with `site` as its production branch, no build command and
`/` as the output folder. A change to the page alone reaches `site` within a minute of the deploy. The page reads
only those files, so `localhost:8809` serves them too. `HUBSCOPE_PUSH=0` turns the push off (it uses the checkout's
own `origin` and git credentials).

## API

The page no longer uses these, but they're still served:


- `/api/airports`: every airport with routes, `[icao, iata, name, city, lat, lon, destinations, destinations flown lately]`
- `/api/search?q=`: airports with routes matching a code, name or city
- `/api/hub?id=KPHL[&all=1]`: the airport's spokes with airlines, counts and aircraft types
- `/api/leg?a=KPHL&b=EGLL`: every flight on that line, with when it was last seen and on what
- `/api/status`
