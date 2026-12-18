# Deploying

GitHub `main` is the source of truth for this repo, even though the coding server serves it.
To deploy, push to `main`. Coding pulls it within a minute and restarts the site (hubscope-update timer, set up by deploy/install-service.sh).
Don't rsync or scp code to coding, edit files there, or pull and restart by hand.
A checkout on coding with local edits is skipped, not overwritten, so leave those checkouts clean.

# Memory

Coding has about 2 GB of RAM and little free. Keep the routes on disk (routes.sqlite), not in Python objects.

# Public site

flightspoke.kyleboas.com is served by Cloudflare Pages from the repo's `site` branch, which the server on coding
force-pushes (export.py) every 6 hours. Don't commit to `site` by hand or merge it into main. The page must work from those static files alone: no /api calls.
