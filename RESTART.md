# Restarting APIx After a Reboot

The production site no longer depends on this machine being on at all — see
"Live deployment" below. This file is about the **local development**
copy: a system restart kills the local API server and local dashboard,
but nothing is lost (the local SQLite fallback DB and all code are on
disk) — you just need to relaunch the two processes. Run everything below
from the project root: `C:\Users\cecilia\Downloads\APIx-main\APIx-main`.

## Live deployment

The real, production-facing stack runs independently of this machine:

- **API**: https://apix-observatory-api.vercel.app (FastAPI, deployed as a
  Vercel Python function; redeploys automatically on every push to `main`)
- **Dashboard** (the one actually in use): https://apix-observatory-api.vercel.app/ui/
  — a static single-file UI served by the same deployed API. (The separate
  Next.js dashboard that used to run on local port 3000 is **not** deployed
  anywhere anymore — local dev only, see below.)
- **Database**: a shared Neon Postgres instance (`DATABASE_URL`, stored as a
  Vercel secret and a GitHub Actions repo secret) — both the deployed API
  and the scheduled collector read/write the same live data.

## How collection works

Two collectors write to the shared Postgres database. They share one job table,
so each only collects what the other has not.

| Collector | Role | Real sources it can reach |
|---|---|---|
| A home PC (`APIx Local Collection` scheduled task, hourly) | Main | Google Flights, Ixigo, sometimes Akasa |
| GitHub Actions (`_collect_core.yml`) | Backup | Google Flights through SerpApi, if `SERPAPI_KEY` is set |

GitHub cannot be the main one: since 2026-12-17 Google does not serve search
results to its servers (they get the Flights home page or a bot check), and
Akasa and Ixigo do not answer them either. SpiceJet and EaseMyTrip refuse
automated browsers from any address. Akasa answers a home PC at first, then
refuses its fare request after repeated visits; Google covers its flights too. Yatra, MakeMyTrip and Cleartrip have no live collector.

**Rules the collector follows**

- A day (UTC) has four 6-hour slots: 00, 06, 12 and 18. Each of the 50
  route/horizon pairs is collected once per slot, T+15 (the headline) first.
- A pair is done when Google Flights answered. Otherwise it stays `FAILED` in
  `collection_jobs`, with the reason, and the next run retries it.
- In live mode only observed fares are stored. A source with no data adds nothing.
- Google Flights requests are 5 to 9 seconds apart. After three refusals in a
  row it is left alone for the rest of the run.
- A run fails (red on GitHub, exit code 1 in the local log) when fewer than half
  of the pairs have a real fare from the last 24 hours, or when `DATABASE_URL`
  is set but unreachable.

### Set up the main collector on a PC

1. Create `.env` in the project folder containing `DATABASE_URL=<Neon connection string>`.
2. Run `powershell -ExecutionPolicy Bypass -File scripts\setup_local_collection.ps1`

It installs a separate environment, tests the sources and schedules hourly runs.
The PC has to be on and signed in; a missed hour is picked up by the next run.
Logs are in `logs\local_collection_<date>.log`. To stop it:
`Unregister-ScheduledTask -TaskName 'APIx Local Collection'`

### Turn on the cloud backup (optional)

Add a [SerpApi](https://serpapi.com/pricing) key as the repository secret
`SERPAPI_KEY`. By default it is only used for T+15, and only for pairs with no
real fare in 24 hours. That is at most about 10 searches a day.

### When something looks wrong

```bash
python scripts/probe_sources.py                      # which sources answer from here
gh workflow run _collect_core.yml -f probe=true      # the same, from GitHub
gh workflow list --all                               # look for disabled_inactivity
```

If Google changes its page, the run keeps the page it could not read: as the
`unreadable-google-page` artifact on GitHub, or in `data/raw/live/rpc/` on a PC.
`services/collectors/google_flights_parser.py` is the only file that reads it.

### Triggers on GitHub

A cron-job.org account starts `_collect_core.yml` four times a day with a scoped
token, because GitHub's own `schedule:` runs hours late or not at all:

```
POST https://api.github.com/repos/AVATAR3905/apixw/actions/workflows/381804634/dispatches
Headers: Authorization: Bearer <PAT>, Accept: application/vnd.github+json,
         X-GitHub-Api-Version: 2022-11-28, Content-Type: application/json
Body:    {"ref":"main"}
```

381804634 is the workflow's ID. The 8 `collect_trigger_*.yml` files are a second
trigger. GitHub disables scheduled workflows after 60 days without a commit, as
happened on 2026-12-19; `keep_schedules_alive.yml` re-enables them weekly.

## 1. Check what's already running

```bash
netstat -ano | grep -E ":8000|:3000" | grep LISTENING
```

If both lines show up, you're already good — skip to step 4 (health check).

## 2. Start the local API server (port 8000)

```bash
nohup python -m uvicorn apps.api.main:app --host 0.0.0.0 --port 8000 > /tmp/api.log 2>&1 &
```

Wait for it to bind before moving on:

```bash
until netstat -ano | grep ":8000" | grep -q LISTENING; do sleep 2; done; echo "API is up"
```

By default (no `DATABASE_URL` env var set locally) this talks to the local
SQLite fallback, not the shared production Postgres — set `DATABASE_URL` to
the Neon connection string first if you want this local server to read/write
the same live data the deployed site uses.

## 3. Start the local dashboard (port 3000) — optional, local dev only

Only needed if you're actively working on the Next.js dashboard itself; it
isn't deployed anywhere and isn't what the live site shows.

```bash
cd apps/dashboard
nohup npm run dev > /tmp/dashboard.log 2>&1 &
cd ../..
```

Wait for it to bind:

```bash
until netstat -ano | grep ":3000" | grep -q LISTENING; do sleep 2; done; echo "Dashboard is up"
```

## 4. Health check

```bash
curl -s "http://localhost:8000/health"
curl -s "http://localhost:8000/api/v1/routes"
```

Then open whichever frontend you're using locally:

- Lightweight viewer (the one actually in use, matches the live `/ui`): http://localhost:8000/ui
- Next.js dashboard (local dev only, not deployed): http://localhost:3000

## Notes

- **Don't use `scripts/run_observatory.py` to start these** unless you want
  both processes tied together — its watchdog loop kills *both* the moment
  *either one* exits, which has caused accidental full outages before. The
  standalone commands above are more resilient if you ever need to restart
  just one side.
- To stop a server: find its PID with the `netstat` command in step 1, then
  `taskkill //PID <pid> //F` (Bash) or `Stop-Process -Id <pid> -Force`
  (PowerShell).
- The local uvicorn server holds a persistent connection to
  `airfare_observatory.db` for as long as it runs. If you need git to update
  that file (e.g. `git pull`, `git checkout`), stop the server first — a
  live connection can block the filesystem write on Windows.
