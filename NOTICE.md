# Notices

hubscope's code is MIT-licensed (see LICENSE). Its data:

- **Routes and airline names** are from Virtual Radar Server's standing data
  (<https://github.com/vradarserver/standing-data>), CC0 1.0. They're crowd-sourced, and some are out of date.
<<<<<<< Updated upstream
- **Aircraft types per flight** are counted from adsb.lol's API (<https://adsb.lol>), whose data is under
  the Open Database License (<https://opendatacommons.org/licenses/odbl/>).
=======
- **Aircraft types per flight, and where flights park,** are counted from adsb.lol's daily history
  (<https://github.com/adsblol/globe_history_2026>), made available under the Open Database License (ODbL 1.0,
  <https://opendatacommons.org/licenses/odbl/1.0/>).
>>>>>>> Stashed changes
- **Terminals and gates** (where flights park) are from OpenStreetMap, © OpenStreetMap contributors, under the
  Open Database License (<https://www.openstreetmap.org/copyright>), fetched through the Overpass API.
- **Airports, map lines and aircraft type names** come through scope (<https://github.com/kyleboas/scope>): OurAirports
  (public domain), Natural Earth (public domain) and ICAO Doc 8643 designators as compiled by tar1090-db. See scope's NOTICE.

The site's published data files (`data/` on the `site` branch and flightspoke.kyleboas.com) are built from the
adsb.lol and OpenStreetMap data above, so they are available under the Open Database License (ODbL 1.0) too.

Not for navigation.
