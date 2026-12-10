# Deploying Forage on Fly.io

> **Self-hosting?** The app name (`prowl-api`) and the `tools.onlinejourno.com`
> domain below are the **project's** own deploy. Substitute your own Fly app name
> and domain throughout. Nothing here uses the project's accounts or resources.

## What runs

Forage's live service is one small FastAPI app: the `webapp/` folder, built by
the `Dockerfile` and configured by `fly.toml` at the top of this repository.
The `forage/` folder is the separate command-line library for server logs and
Search Console; it is not part of the deployed app.

```
browser ── tools.onlinejourno.com/forage ──► /forage/api/*  ──►  prowl-api.fly.dev  (this app)
newsroom hub ── signed /stringer/forage/* ─────────────────────►        │
                                                                         ├─► the site analysed (sitemap, robots.txt, spider)
                                                                         ├─► Common Crawl (the newest crawl, read from collinfo.json)
                                                                         └─► SQLite at /data/forage.db on the forage_data volume
```

The page at `tools.onlinejourno.com/forage` is a separate front end that
forwards `/forage/api/*` to this app. It is not in this repository.

- **One machine.** Job progress is held in memory, so a second machine would
  answer `404 job not found` to polls it did not start.
- **One volume.** Finished results are kept in SQLite on the `forage_data`
  volume (`FORAGE_DB_PATH=/data/forage.db` in `fly.toml`). `/api/health`
  reports `"db": "ok"` only when that folder exists.
- **Sleeps when idle.** `auto_stop_machines = 'stop'`; the first request wakes it.

---

## First deploy

From the top of this repository:

```bash
fly apps create prowl-api
fly volumes create forage_data --size 1 --region sin --app prowl-api
fly deploy --remote-only
curl -s https://prowl-api.fly.dev/api/health    # expect {"ok":true,"db":"ok"}
```

## Updating

```bash
fly deploy --remote-only
curl -s https://prowl-api.fly.dev/api/health
```

Then run one analysis from the tools page and check the "AI coverage" tab names
a recent Common Crawl.

---

## Settings

All optional for the public analysis. Set secrets with `fly secrets set`:

| Variable | What it enables |
|---|---|
| `FORAGE_DB_PATH` | Where finished analyses are stored; `fly.toml` sets `/data/forage.db` on the `forage_data` volume |
| `FORAGE_STRINGER_KEY` | Site key the Newsroom hub signs with; unset = the hub capability refuses everyone |
| `FORAGE_STRINGER_KEY_ID` | Optional. When set (empty included), a `stringer-v2` signature must name exactly this keyid. Unset accepts any keyid |
| `STRINGER_REQUIRE_SIGNED_CREATED` | `1` refuses hub requests without the `stringer-v2` member, whose signed `created` stops replays. Unset while hubs still send only `stringer` |
| `FETCH_HOST_HEADERS` | JSON mapping a host to extra request headers, e.g. a secret that lets Forage past a site's block. Sent **only** by an operator run (below), never by the public analyse route, and only to that host and its subdomains, re-checked on every redirect |

### Operator run (a site behind a door)

For a site that blocks crawlers but lets Forage in on a `FETCH_HOST_HEADERS`
secret, run it on the Forage machine, where the secret lives:

```bash
curl -s https://prowl-api.fly.dev/api/health   # wakes the machine; it sleeps when idle
fly ssh console -a prowl-api -C "sh -c 'cd /app && python -m webapp.operator_run https://<SITE>'"
```

It prints how many sections it found and stores the run as that site's
latest, which the hub's signed `mismatch` endpoint reads. Exit 1 or 2 prints
why. The machine auto-stops when no HTTP traffic arrives and an SSH session
does not count, so keep `/api/health` polled while a long run works. Without the secret set, the site's block answers and the counts are 0.

The hub can start the same run with a signed
`POST /stringer/forage/operator-run` (`{"url": "..."}`) and follow it at
`GET /stringer/forage/operator-run/<id>` (polling keeps the machine awake). Both
need a `stringer-v2` signature under `FORAGE_STRINGER_KEY`; the host must be one
`FETCH_HOST_HEADERS` names; one run goes at a time, and a new one waits
`OPERATOR_RUN_COOLDOWN_MINUTES` (default 10) after the last start.
