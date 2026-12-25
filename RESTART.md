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

Any number of collectors can write to the shared Postgres database. They share
one job table, so each only collects what the others have not.

| Collector | Needs | What it collects |
|---|---|---|
| GitHub Actions (`_collect_core.yml`), four times a day | Nothing; `SERPAPI_KEY` secret to be dependable | Ixigo fares; with the key also Google Flights fares for T+15 (the published headline), once a day |
| A PC (`APIx Local Collection` task), hourly while it is on | `.env` with `DATABASE_URL` | All 50 pairs, from Google Flights, Ixigo and sometimes Akasa |

Either one is enough for a daily headline index. The PC does not have to stay
on: one hour a day covers all 50 pairs, and on days it is off GitHub still
collects the headline. **Without the key and without a PC, everything depends on
Ixigo**, plus Google and Akasa on the occasions when they answer GitHub. If Ixigo
stops or changes its page, runs fail and the index keeps its last value, as on
24 December 2026, because a national value needs 80% of the routes.

GitHub needs an API to be dependable because, since 2026-12-17, Google seldom
serves search results to its servers (they get the Flights home page or a bot
check). SpiceJet and EaseMyTrip refuse
automated browsers from any address. Yatra, MakeMyTrip and Cleartrip have no
live collector.

**Rules the collector follows**

- A day (UTC) has four 6-hour slots: 00, 06, 12 and 18. Each of the 50
  route/horizon pairs is collected once per slot, T+15 (the headline) first.
- A pair is done when Google Flights answered. Otherwise it stays `FAILED` in
  `collection_jobs`, with the reason, and the next run retries it.
- In live mode only observed fares are stored. A source with no data adds nothing.
- A fare is stored only for the airports it was found for. Until 2026-12-25 Akasa's
  fares from Delhi were also filed under routes from Mumbai and Bengaluru.
- Google Flights requests are 5 to 9 seconds apart. After three refusals in a
  row it is left alone for the rest of the run.
- A run fails (red on GitHub, exit code 1 in the local log) when fewer than
  80% of the routes have a real T+15 fare from the last 24 hours (the index is not
  published below that), when the index could not be calculated or was last published more
  than a day ago, or when the database does not answer within about two minutes.
- No national value is published either when fewer than half of the routes have
  fares from two or more airlines: one airline does not stand for the market.

### Set up cloud collection (no PC needed)

1. Create an account at [SerpApi](https://serpapi.com/users/sign_up) and copy its API key.
2. Add it as the repository secret `SERPAPI_KEY`
   (Settings, Secrets and variables, Actions, New repository secret).

It uses 8 searches a day, 248 in a 31-day month; the free plan allows 250. For
more days-ahead values, move to a bigger plan and list them in
`SERPAPI_HORIZONS` in `_collect_core.yml`. Each value costs another 248 a month,
so the 1,000-search plan covers four of the five.

SerpApi is an independent company that reads Google's results; it is not licensed
by Google. Google sued it and withdrew the case in December 2026, and could sue
again. If it stops working, runs fail and say so.

### Set up a PC collector (optional, fills in all 50 pairs)

1. Create `.env` in the project folder containing `DATABASE_URL=<Neon connection string>`.
2. Run `powershell -ExecutionPolicy Bypass -File scripts\setup_local_collection.ps1`

It installs a separate environment, tests the sources and schedules hourly runs
for whenever the PC is on and signed in. Logs are in
`logs\local_collection_<date>.log`. To stop it:
`Unregister-ScheduledTask -TaskName 'APIx Local Collection'`

### Official airfare CPI

Every run also reads MoSPI's airfare CPI from `api.mospi.gov.in` (no key) and
stores new or revised months. If that fails, the stored months stay as they are
and the collection carries on; the run's summary shows it as `official_airfare_cpi`.

### Correct the index history

Until 2026-12-22, generated prices were stored as fares from MakeMyTrip, Yatra and
Cleartrip, which were never actually read. August 2026, including the base day of
the index, is demo data only. `scripts/correct_invented_fares.py` recalculates the
history from observed fares, with the first complete day as the new base:

```bash
gh workflow run correct_data.yml                     # preview: changes nothing
gh workflow run correct_data.yml -f mode=apply -f base=<day>
gh workflow run correct_data.yml -f mode=restore     # undo
```

Before `apply`, set `BASE_PERIOD` in `packages/shared/config.py` to the same day and
merge that, or later collections would go on using the old one. Everything that is
replaced is kept in `*_before_correction` tables, in one transaction.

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
