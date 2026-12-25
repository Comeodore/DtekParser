# DTEK service

One process that watches DTEK outage schedules and the home power supply and
tells Telegram about it. It replaces four containers: `dtek-parser-kem`,
`dtek-parser-krem`, `lightbot` and `schedulebot`.

## What it does

- **Schedules.** For each address ("source") it reads the hourly schedule
  and the current outage notice from dtek-kem / dtek-krem. Changes go to that
  source's chats through its bot: kem → `@light_comeodore_bot` (English),
  krem → `@dtek_parser_bot` (Ukrainian). When a change moves the end of the
  outage going on or the next outage the chats already knew of, a line above
  the list says so ("🕐 Restoration: 12:00 → 13:00", "⏭ Next outage: … → …");
  it goes by the schedule, not the power really there.
- **Power.** It watches the Victron AC-input voltage in Home Assistant and
  reports outages and restores to the kem chats, with schedule context.
  0 V is an outage only once the AC input (`HA_INPUT_SOURCE_ENTITY`) reads
  NOT_CONNECTED; while it reads UNKNOWN the GX has no data from the inverter
  (a Remote VEConfigure download or upload, a GX restart) and the 0 V is
  ignored.
  While this service is away, the reserve on Cloudflare (`EDGE_URL`) sends
  these and the krem inverter's below in its place, in the same words, going
  on from the state pushed from here; on a start this service takes back the
  state it left (edge/README.md).
- **energy.win (kem).** With `ENERGY_URL` and `ENERGY_TOKEN` the home's power,
  as the power monitor decides it from the Victron, also goes to
  energy.win.co.ua's input (`app/energy.py`): every change at once, with its
  real time (also one noticed late, or seen by the reserve while this service
  was away), and the power as it is now every `ENERGY_REPEAT_S` (60) while
  Home Assistant is connected, which keeps the site's "last record N min ago"
  fresh in an outage too; nothing while it is not, as unknown is not "off".
  The voltage goes with every reading (0 V in an outage), but not on its
  every change: the Victron's jitters by a volt every second or two. The site takes at most 30 requests a minute
  (2.5 s apart at least here). Readings wait in
  `energy_outbox`, a change written there in the same transaction as the power
  state, so a restart or a dead internet loses nothing; a backlog goes out
  oldest first, 500 a request. A 400 drops the readings (the reason is kept
  with them); 401, 429, 5xx and network errors keep them and try again later
  (5 s doubling to 5 min, 429's Retry-After or 60 s, 401 every 10 min).
  Readings not taken within 7 days are dropped. Not part of the heartbeat:
  `energy` in `/api/v1/health` and `energy_feed_*` in `/metrics` show the
  queue, the requests by how they ended (`energy_feed_requests_total{result}`)
  and how long the last one took, drawn in Grafana's "energy.win · feed"
  dashboard. After a long outage that emptied the battery the lab is down too, so
  the power back is sent once it boots, stamped when Home Assistant came up.
- **Inverter (krem).** It reads krem's Deye inverter from Deye Cloud
  (`device/latest`) and shows in the krem mini app where the house's power
  comes from: the house in the middle, sun, grid and battery around it, the
  links coloured and arrowed by what flows where. Its top corners show today:
  the panels' output against the forecast, and what the grid gave, split
  night (23-07, deye-reserve's `DEYE_RESERVE_NIGHT_*`) / day from Deye's
  daily counter at those hours (kept in `data/grid-day-krem.json`; the total
  alone when an hour was missed). When the inverter loses or
  regains the grid it messages the krem chats the way the Victron does for
  kem: duration, battery, and whether the schedule has power off now (with
  its end) or the outage is unscheduled (`DEYE_NOTIFY_GRID`; state in
  `power_events` row 2). The logger uploads every ~72 s and Deye has no push, so polls are
  timed to land just after the next reading reaches the cloud (`/health`
  shows the cadence, the lag and the calls per reading). Settings are
  `DEYE_*`; `tools/deye_probe.py` lists the stations and measures the
  refresh rate. `GET /metrics` gives the last reading to VictoriaMetrics
  (`deye_*`, each sample stamped with the logger's collection time, so a
  scrape with `honor_timestamps` stores one point per upload at its real
  time); it answers on the LAN only, not through the Cloudflare tunnel.
  Grafana's "Krem · Deye inverter" dashboard draws them.
  The krem badge itself follows the schedule, as dtek-krem posts no outage
  notices.
- **Batteries (kem).** The kem mini app shows three batteries: Home (Victron,
  live from the same Home Assistant subscription as the power monitor, with
  the grid's voltage next to its name while the inverter sees the grid, and
  what the whole home takes, to the watt; asked every 2 s while the page is
  open, from `/api/v1/home`) and
  the building's Elevator and Water Deye inverters, read in the very same
  Deye call as the krem one (`DEYE_BATTERIES`), so they cost no extra quota.
- **Battery plan (krem), a container of its own: `deye-reserve`.** It works
  out the Deye inverter's Time of Use tables (six slots: start, target SOC,
  grid charge) for krem from the DTEK schedule (queue `DEYE_RESERVE_GROUP`,
  read from dtek-service on 127.0.0.1:9998), the sun (Open-Meteo irradiance
  on the panels' plane, 30° south: P50 = the median of Météo-France, ICON
  and UKMO, which matched the panels best, pessimistic = min of the
  ECMWF-ensemble P10 and that median; PV W = 4.0 × GTI) and the house's
  load (a week, from one Deye history call a day). All models are still
  ranked against the panels daily, only to watch, leaving out hours with
  the battery near full, when zero export holds the panels down. Today and
  tomorrow are planned together, with a table per day (tomorrow's charges
  in tomorrow's table), simulated with the battery's measured charge and
  discharge losses. The night target is the cheapest one from 45 to 95%
  (priced 70% on the expected case, 30% on the pessimistic one) that keeps
  ≥25% through every outage in the pessimistic case (P80 load ×1.1); by
  day the battery stays at ≥45% for unscheduled outages, and outages the
  night charge cannot cover get a grid charge right before them. Once a
  week the night goes to 100% to keep the SOC calibrated. Without a
  schedule, a forecast or a fresh inverter reading it holds the last plan
  for up to 6 h, then falls back to the old 90/45 table. dtek-service
  posts to it when krem's schedule data changes and when the inverter
  loses or regains the grid (`DEYE_RESERVE_URL`, `/api/v1/inverter/latest`
  gives it SOC and grid); it replans 2.5 min after such an event (batches),
  polls the schedule every 10 min as a fallback, replans hourly, after
  the 05:30 and 22:00 forecast refresh, and when tomorrow's table takes
  over (23:00, or earlier once it does the same as today's for the rest of
  the day). The owner sees the tables at the bottom of the krem mini app,
  and only the owner: the page sends Telegram's signed initData, and
  dtek-service checks it with the krem bot's token and shows the table only
  to `DEYE_RESERVE_OWNER_ID` (else the private `DEYE_RESERVE_CHAT_ID`), at
  `/api/v1/reserve/table`. Each table is a range a row (slots in a row with
  the same target are one, 23–07 runs past midnight), the one the inverter
  is in now marked, tomorrow's too when it differs with when it takes over,
  whether the inverter has it, and why it last changed. In the owner's own
  chat (`DEYE_RESERVE_CHAT_ID`, through the krem bot) a day's table went out
  whenever it changed, with the reason under it; that is off since 25.10
  (`DEYE_RESERVE_TABLE_MESSAGES=true` brings it back). The chat still gets
  an alarm when a write fails. The battery alert in outages ("Батареї може
  не вистачити до ввімкнення світла" to every krem chat, and until when it
  lasts in the mini app) was removed on 02.12.2026 at the owner's request. With
  `DEYE_RESERVE_WRITE=true` each replan writes a changed table straight
  away (`/order/sys/tou/update` with 120 s for the inverter to answer;
  order status 666 means it is written, `/config/tou` is not read back),
  outage or not: the logger runs on the battery, so it only needs a fresh
  reading. A table that does not go in is sent again 5 min later, three
  more times; after that the owner gets the table and what failed. At
  most 6 tables a day, one command at a time. Every replan, write and
  message goes to `reserve-data/journal.jsonl` with what it was based on;
  `docker exec deye-reserve python -m deye_reserve.review` lines a day's
  decisions up with what Deye recorded.
  `GET 127.0.0.1:9997/plan` shows the current plan, `/health` the loop.
- **Mini app and API.** Each source's port serves its Telegram mini app and
  `/api/v1/*`: kem on 9999, krem on 9998. Every port also serves each page by its
  source's name, so both are at one public address, `https://schedule.comeodore.services/kem`
  and `/krem` (tunnel to 9999). The page is `app/static/<source>.html`,
  one self-contained file a source: the two look different and share nothing, and
  each asks for its own source (`?source=kem`) whatever port it came from. A
  source without a page of its own has the API alone. While this service (or
  the lab) is down, the reserve on Cloudflare serves the same page on the same address
  with the data of its own last DTEK read (edge/README.md). `app/page.py`
  builds `/api/v1/schedule` for both.
- **Real power first, DTEK second (kem).** The kem mini app's headline is
  the power really there: the Home Assistant sensor (kept through a
  websocket drop of up to 2 min), else the building's Deye inverters when
  they all agree. Beside it stands a tag when DTEK expects something else
  (back early, not off yet, running late, unscheduled), under it since when,
  and then what comes next by DTEK's schedule or notice. `power` in
  `/api/v1/schedule` carries it (`app/power/verdict.py`); without a live
  sensor it is null and the headline is DTEK's word alone. krem shows DTEK's
  status in a badge: its diagram already shows the grid.
- **kem's look** (`app/static/kem.html`: `renderNow`, `renderPacks`,
  `renderDays`): the power now, what the schedule brings next and in
  how long (DTEK's notice instead when the power is off outside the schedule
  or there is no schedule), the batteries, and each day as two twelve-hour
  rows, what is past dimmed: power as capsules with their length
  inside and their hours right under them, outages as a plain line. It is
  worked out in the page, in Kyiv time, from the same `/api/v1/schedule`.
  Each refresh updates the page in place, and only a change of meaning moves:
  the power switching (with a tap of the phone), the next step, DTEK's notice,
  a changed schedule, noon, midnight. Numbers just change; nothing loops, and
  `prefers-reduced-motion` or a hidden page stops all of it. The arrow by
  DTEK's update time asks again at once (this service only, which goes on
  reading DTEK at its own pace) and shows what the answer changed. A hidden
  page asks nothing, and one that comes back asks at once.
  Its typeface is embedded in the page, as phones do not have it: `pyftsubset
  wqy-zenhei.ttc --font-number=0 --flavor=woff2 --layout-features='*'
  --unicodes=U+0020-007E,U+00A0,U+00B7,U+0400-045F,U+0490-0491,U+2013,U+2014,U+2019,U+2022,U+2026,U+2116,U+2212`
  (Debian's `fonts-wqy-zenhei`).
- **Wake-on-LAN.** `POST /api/v1/wol` is kept for HA's
  `rest_command.wake_pc`.

## How data is read

The site is behind Incapsula, so a headless Chromium keeps one page open per
site. Data comes from the same sources the page itself uses:

- `DisconSchedule.fact`, embedded in the page: the schedule for every group.
- `POST /ua/ajax method=getHomeNum`, called from inside the page. It returns
  the house's groups and the outage notice (reason, start, estimated
  restoration). Passing the known `updateFact` makes it also return a newer
  `fact` when DTEK publishes one.

The address form is never filled in. A house fed by two lines (`krem`) gets
both lines, unless `<SOURCE>_GROUPS` picks some: since
11.12.2026 DTEK gives krem GPV2.2 and GPV4.1, and the inverter loses the grid
by GPV4.1 alone, so `KREM_GROUPS=GPV4.1` shows the chats and the mini app
that line only (and so does the reserve on Cloudflare, which gets the choice
with each push). The lines not shown are still watched: each change of any
line's schedule for today or tomorrow, and of the groups DTEK gives the house,
goes to the log ("hidden line …") and to `data/lines-<source>.jsonl`, which a
deploy keeps (`app/dtek/lines.py`). Should DTEK give the house none of the
chosen groups, all its lines are shown again, with a warning in the log.

Cookies of the last successful load are kept in `data/state-<source>.json`
and seed every new browser context, so resets and restarts keep the
Incapsula session. If Incapsula still escalates to an hCaptcha (the log says
"Incapsula shows an hCaptcha"), pass it by hand over VNC with
`tools/solve_captcha.sh <source>` on the server; see the script for the
tunnel. The service picks the saved cookies up on its next attempt.

## Reliability rules

- Change detection (`app/engine/detector.py`) matches days by date, so
  midnight is not a special case.
- A failed fetch never reaches the detector, so "DTEK did not answer" can't
  look like "nothing is published".
- A day disappearing, or an outage notice clearing, has to be seen several
  times in a row before it counts.
- For today only the remaining hours are compared.
- Snapshot, detector baseline and outgoing messages are written in one
  database transaction. A crash or restart never re-sends or loses a
  notification.
- Messages go through `notification_outbox`. Delivery retries with backoff,
  keeps per-chat order, honours Telegram rate limits, and drops a message
  after 6 h rather than sending it stale. A send whose answer timed out
  (`httpx.ReadTimeout`) is not repeated: Telegram had the request and
  delivers it late, and a retry showed it twice. It is marked sent with
  `last_error` starting `unconfirmed:`.
- A Postgres advisory lock allows only one instance per schema. Its sessions
  ask Postgres to probe the client after a minute idle, so the lock of an
  instance that vanished with the network frees in about 90 s, not after the
  OS default of 2 h. A starting instance waits up to 2 minutes for the lock.
- The power monitor uses HA `subscribe_entities`. After a reconnect it gets
  the current state with its `last_changed`, so an outage that began during
  the gap is still reported, with its real start time.
- Every loop is supervised and restarted on a crash.
- One heartbeat, `dtek-service`, is sent every 30 s, but only while every
  check passes: both addresses fetched within 3 minutes, Home Assistant
  connected, the delivery loop cycling. `GET /api/v1/health` lists which
  check fails, and the log says so the moment the heartbeat pauses.
  DTEK's site timing out does not count (`SiteDown`): it is only waited
  out. A page that came without its schedule is saved to
  `data/snapshots/` (newest 20 per source).

## Run

```bash
cp .env.example .env   # fill in tokens and chats
docker compose up -d --build
```

Health is at `GET /api/v1/health`. It returns 503 if a source has had no
successful fetch for 5 minutes, or if Home Assistant is disconnected.

To stage next to production, set `DB_SCHEMA=dtek_staging` (separate tables
and lock), `NOTIFY_DRY_RUN=true`, and other `*_PORT` values.

## Deploy

Only the pushed `main` is deployed, and only with `tools/deploy.sh`:

```bash
tools/deploy.sh --dry-run   # what would change on the server
tools/deploy.sh             # ship it, rebuild, show /health
```

It refuses unless the checkout is on `main`, has no uncommitted changes and
equals `origin/main`. It ships `git archive HEAD`, not the working tree, and
writes the commit to `/opt/dtek-service/REVISION`. Roll back with
`git revert`, push, deploy.

There is no branch but `main`. `.githooks/` refuses to create one, to commit
anywhere else and to push anything else; enable it once per clone with
`git config core.hooksPath .githooks`.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

`tests/fixtures` holds real DTEK responses from 01.10.2026, and for
deye-reserve the Deye station history of 09-17.10.2026 and Open-Meteo
day-ahead forecasts (previous runs) of those days.
