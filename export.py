"""The static site for Cloudflare Pages: every answer the server gives, written out as files, so the public site needs
no server. The running server calls export() every few hours (it already has the routes and sightings loaded; coding
has no memory for a second copy) and then push() puts it on the repo's `site` branch, which Cloudflare Pages builds.

    site/index.html, lines.json             the page and the map
    site/data/airports.json                 every airport with routes, busiest first (also the search list)
    site/data/a/<ID>.json                   one airport: {"lately": hub, "all": hub}, as /api/hub gave them
    site/data/l/<ID>.json                   the flights on each of its lines, compact (see LEG_FIELDS)

Flights in l/ files are arrays, not objects, to keep ~1.3 million of them small:
    [callsign, flight number, airline code, 1 if from <ID> else 0, "A-B-C", last seen (unix s, 0 = never), [[type, n], ...],
     [where it parks at <ID>, where it parks at the other end]]
with the airline and aircraft type names once per file in "airlines" and "types". Where it parks (parking.py) is
[[terminal, gate, times seen], ...], most usual first, [] if never seen parked. a/<ID>.json also gets "parking":
{airline code: [[terminal, flights], ...]}, the terminals each airline's flights park at here.
"""
import gc
import json
import os
import shutil
import time
from collections import defaultdict

from scope.core import gc_nm

LEG_FIELDS = ["cs", "flight", "airline", "out", "route", "seen", "types", "park", "ok"]
PARK_SHOWN = 4               # spots per flight per end


def dump(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, separators=(",", ":"))


def export(R, S, P, web_dir, lines_path, out_dir, web_files=("index.html",)):
    """write the whole site into out_dir (built beside it, then swapped in)"""
    t0 = time.time()
    tmp = out_dir + ".new"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(os.path.join(tmp, "data", "a"))
    os.makedirs(os.path.join(tmp, "data", "l"))
    for name in web_files:
        shutil.copy(os.path.join(web_dir, name), os.path.join(tmp, name))
    shutil.copy(lines_path, os.path.join(tmp, "lines.json"))
    with open(os.path.join(tmp, "_headers"), "w") as f:
        f.write("/data/*\n  Cache-Control: public, max-age=900\n/lines.json\n  Cache-Control: public, max-age=86400\n"
                "/\n  Cache-Control: no-cache\n")
    write_worker_config(tmp)

    R._index = (0, None)                      # count "flying lately" afresh
    idx = R.index()
    for row in idx["airports"]:              # the country, for the search list
        row.append(R.airports.by_id[row[0]][4] if row[0] in R.airports.by_id else "")
    dump(os.path.join(tmp, "data", "airports.json"),
         {"version": idx["version"], "built": int(time.time()), "recent_s": 14 * 86400,
          "fields": ["id", "iata", "name", "city", "lat", "lon", "dests", "dests_lately", "country"], "airports": idx["airports"]})

    c = R.con()
    n = hidden = confirmed = 0
    for row in idx["airports"]:
        ident = row[0]
        rows = c.execute("SELECT l.b, l.cs, l.out, f.airline, f.num, f.route FROM legs l JOIN flights f ON f.cs = l.cs "
                         "WHERE l.a = ?", (ident,)).fetchall()
        names = R.airline_names({r[3] for r in rows})
        legs, types, cls, terms = defaultdict(list), {}, {}, defaultdict(lambda: defaultdict(set))
        a = R.airports.by_id[ident]
        for b, cs, o, code, num, route in rows:
            iata = names.get(code, (code, ""))[1]
            s = S.seen(cs)
            p = R.airports.by_id[b]
            if R.hide(cs, route, s, gc_nm(a[5], a[6], p[5], p[6])):
                hidden += o                      # each leg is listed from both ends: count it once
                continue
            ok = R.confirmed(cs, route)
            confirmed += ok and o
            tl = s[1].most_common() if s else []
            for t, _ in tl:
                if t not in types:
                    types[t] = S.type_name(t)
                    k = S.type_class(t)          # not c: that's the database connection
                    if k:
                        cls[t] = k
            here, there = P.at(cs, ident), P.at(cs, b)
            for term, _, _ in here:
                if term:
                    terms[code][term].add(cs)
            legs[b].append([cs, (iata + " " + num) if iata and num else "", code, 1 if o else 0, route,
                            int(s[0]) if s else 0, [[t, k] for t, k in tl], [here[:PARK_SHOWN], there[:PARK_SHOWN]], int(ok)])
        dump(os.path.join(tmp, "data", "a", ident + ".json"), {
            "lately": R.hub(ident, False), "all": R.hub(ident, True),
            "parking": {code: sorted(([t, len(v)] for t, v in ts.items()), key=lambda r: -r[1]) for code, ts in terms.items()}})
        out = {}
        for b, fl in legs.items():
            p = R.airports.by_id.get(b)
            if not p:
                continue
            fl.sort(key=lambda f: (not f[5], not f[3], names.get(f[2], (f[2],))[0], len(f[0]), f[0]))
            out[b] = {"nm": round(gc_nm(a[5], a[6], p[5], p[6])), "flights": fl}
        dump(os.path.join(tmp, "data", "l", ident + ".json"),
             {"fields": LEG_FIELDS, "airlines": {k: v[0] for k, v in names.items()}, "types": types, "cls": cls, "legs": out})
        n += 1
        if n % 200 == 0:
            gc.collect()

    old = out_dir + ".old"
    shutil.rmtree(old, ignore_errors=True)
    if os.path.exists(out_dir):
        os.rename(out_dir, old)
    os.rename(tmp, out_dir)
    shutil.rmtree(old, ignore_errors=True)
    print(f"hubscope: exported {n} airports to {out_dir} in {time.time() - t0:.0f} s; legs hidden as wrong: {hidden}, "
          f"confirmed by stops at both ends: {confirmed}", flush=True)
    return n


WRANGLER = """{
  // Cloudflare Workers Builds deploys this branch (`npx wrangler deploy`): static files only, no Worker code
  "name": "flightspoke",
  "compatibility_date": "2026-12-01",
  "workers_dev": true,
  "assets": { "directory": "." }
}
"""


def write_worker_config(site_dir):
    with open(os.path.join(site_dir, "wrangler.jsonc"), "w") as f:
        f.write(WRANGLER)


def push(site_dir, git_dir, remote, branch="site"):
    """publish site_dir as the only commit on `branch` (force-pushed, so the repo doesn't grow by 100 MB a day);
    Cloudflare Pages builds that branch. The last one is kept locally so only changed files are sent."""
    import subprocess
    site_dir, git_dir = os.path.abspath(site_dir), os.path.abspath(git_dir)
    env = {**os.environ, "GIT_DIR": git_dir, "GIT_WORK_TREE": site_dir, "GIT_INDEX_FILE": os.path.join(git_dir, "index"),
           "GIT_AUTHOR_NAME": "hubscope", "GIT_AUTHOR_EMAIL": "hubscope@localhost",
           "GIT_COMMITTER_NAME": "hubscope", "GIT_COMMITTER_EMAIL": "hubscope@localhost"}
    git = lambda *a: subprocess.run(["git", *a], env=env, cwd=site_dir, check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
    if not os.path.exists(os.path.join(git_dir, "HEAD")):
        subprocess.run(["git", "init", "-q", "--bare", git_dir], check=True)
        git("config", "core.logAllRefUpdates", "false")
        with open(os.path.join(git_dir, "info", "exclude"), "a") as f:
            f.write(".*\n")
    t0 = time.time()
    # Workers Builds checks the branch out with its .git and uploads the whole folder as assets: once the pack passed
    # 25 MiB every build failed ("Asset too large"). .assetsignore keeps .git out; force-added because of the ".*" exclude
    with open(os.path.join(site_dir, ".assetsignore"), "w") as f:
        f.write(".git\n.assetsignore\n")
    git("add", "-A", ".")
    git("add", "-f", ".assetsignore")
    tree = git("write-tree")
    try:
        if git("rev-parse", f"refs/heads/{branch}^{{tree}}") == tree:
            return False                                   # nothing changed
    except subprocess.CalledProcessError:
        pass
    commit = git("commit-tree", tree, "-m", "site " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()))
    git("push", "-q", "-f", remote, f"{commit}:refs/heads/{branch}")
    git("update-ref", f"refs/heads/{branch}", commit)
    git("gc", "-q", "--prune=now")
    print(f"hubscope: pushed the site to {branch} in {time.time() - t0:.0f} s", flush=True)
    return True
