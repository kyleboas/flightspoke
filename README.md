# hubscope

Pick an airport and see every airport its airlines fly to, as a hub with spokes. Click a spoke for the airlines,
flight numbers and aircraft types on that route. Live at https://flightspoke.kyleboas.com.

- **The map** is an azimuthal equidistant projection centred on the airport, so every route is a straight line
  (its great circle) and the rings are true distances.
- **Routes** come from [Virtual Radar Server's standing data](https://github.com/vradarserver/standing-data)
  (CC0): about 600,000 airline callsigns with the airports each flies through. It's downloaded once a day into
  an SQLite index in the state dir.
- **Flying lately:** that list also keeps routes airlines dropped years ago, so hubscope watches live traffic
  from [adsb.fi's open data API](https://github.com/adsbfi/opendata) around the world's big airports (338
  circles of 250 nm, one request every 10 s) and records which callsigns are flying and on which aircraft type.
  By default only flights seen in the last 14 days are shown; "All known routes" shows the rest, dashed. The
  aircraft types come from the same sightings, so a new install needs a day or two before they fill in.

## Run

It uses [scope](https://github.com/kyleboas/scope) as a library (airports, aircraft type names, map lines).
Check both out side by side:

```
git clone https://github.com/kyleboas/scope
git clone https://github.com/kyleboas/realworldhubs hubscope
python3 hubscope/server.py --port 8809     # Python 3.10+, standard library only
```

Then open http://localhost:8809. The first start downloads the routes (about 30 s). Data goes in
`hubscope/state/` (or `--state DIR`, or `$HUBSCOPE_STATE`). `HUBSCOPE_NO_SAMPLE=1` turns the adsb.fi sampling off.

On a server, `deploy/install-service.sh` installs the service and `hubscope-update.timer`, which pulls `scope` and
`hubscope` every minute and restarts the site when either changed. Run it with sudo for a locked-down system service,
or without for systemd user units.

## Static site (Cloudflare Pages)

The public site needs no server: every few hours (and when the routes are new) the server writes every answer out
as files (`export.py`: `data/airports.json`, `data/a/<ICAO>.json` per airport, `data/l/<ICAO>.json` with the flights
on its lines; about 7,500 files, 120 MB) into `state/site/`, and `pages.py` uploads what changed to Cloudflare
Pages with its Direct Upload API (standard library, no wrangler). A change to the page alone is uploaded within a
minute of the deploy. The page reads only those files, so `localhost:8809` serves them too.

Uploading needs `~/.config/hubscope/pages.env` (or `$HUBSCOPE_PAGES_ENV`), readable only by you:

```
CF_API_TOKEN=...        # a token with Account > Cloudflare Pages > Edit
CF_ACCOUNT_ID=...
PAGES_PROJECT=flightspoke
```

Without it the site is exported but not uploaded. `python3 pages.py state/site` uploads by hand.

## API

The page no longer uses these, but they're still served:


- `/api/airports`: every airport with routes, `[icao, iata, name, city, lat, lon, destinations, destinations flown lately]`
- `/api/search?q=`: airports with routes matching a code, name or city
- `/api/hub?id=KPHL[&all=1]`: the airport's spokes with airlines, counts and aircraft types
- `/api/leg?a=KPHL&b=EGLL`: every flight on that line, with when it was last seen and on what
- `/api/status`
