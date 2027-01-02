---
paths:
  - "app/**/*.py"
  - "tests/**"
  - "tools/deploy.sh"
  - "tools/test.sh"
  - "tools/solve_captcha.*"
  - "tools/deye_probe.py"
  - "Dockerfile"
  - "docker-compose.yml"
  - "requirements.txt"
  - "requirements-dev.txt"
  - ".env.example"
---
# Server: dtek-service (`app/`)

One asyncio process (`python -m app`, compose service `dtek`). For each source it reads DTEK in headless Chromium,
detects schedule and notice changes and queues Telegram messages. It watches the real power (Victron through Home
Assistant for kem, the Deye inverter through Deye Cloud for krem), feeds energy.win, and serves `/api/v1/*` and
the mini app on each source's port.

## Map
- `service.py` wires the parts and runs every loop under `supervise`. `live.py` is the page's WebSocket push.
- `collector.py`: one cycle = fetch, strict parse (`dtek/protocol.py`), `engine/hold.py`, `engine/detector.py`,
  `notify/router.py`, one transaction.
- `dtek/client.py`: one shared Chromium, one context per site, seeded with `data/state-<source>.json`. It takes
  the cookies and the CSRF token from the shutdowns page, parks the tab on robots.txt and calls `getHomeNum` with
  fetch(). A relaunch leaves the other source's page in the old browser, which closes with its last context.
- `channel.py` reads DTEK's Telegram channel every 5 min, apart from the collectors, and tells the chats and the page
  of emergency shutdowns in Kyiv. `engine/emergency.py` holds the rules. On only for a source with
  `<SOURCE>_DISTRICT` (kem).
- `edge.py` hands over with the reserve. `brain.py` never runs here: it is the reserve's `dtek-brain`.
- `power/verdict.py`: real power against DTEK, for the page's headline. `power/state.py`: the transition rule.
- `inverter/`: `deye.py` times its polls to the logger's ~72 s upload, `grid_day.py` splits grid use into night and
  day, `archive.py` keeps every reading, `sun.py` fetches the Open-Meteo forecast.
- `reserve_hook.py`: webhooks to deye-reserve, and the owner's TOU table. `energy.py`: the energy.win feed, with
  its own outbox.
- `storage/memory.py` is the tests' store, with the same transaction rules as `postgres.py`.

## Running
- Host network. kem's port 9999 is the tunnel's target. krem's 9998 is read by deye-reserve and by the deploy's
  health check. Home Assistant's `rest_command.wake_pc` posts to `:9999/api/v1/wol`; nvidia-driver-watch on the
  server posts to `:9998/api/v1/wol` and reads the answer's `status` and `detail`.
- `.env`, `data/` (= `/app/data`) and `reserve-data/` exist only on the server.
- No test runs the SQL of `postgres.py` against a database (only the lock is tested): check new SQL on a real one.
- A staging instance needs its own `DB_SCHEMA`, `NOTIFY_DRY_RUN=true`, other ports, and no `EDGE_URL`,
  `ENERGY_URL`, `HEARTBEAT_URL`, `DEYE_RESERVE_URL` or `DEYE_APP_ID`: with any of those set it acts for production
  or spends the shared Deye quota.

## Invariants
- A failed fetch or parse never reaches the detector. Snapshot, baseline and messages commit in one transaction.
- Only a day DTEK publishes without outages clears a schedule. Today or tomorrow missing from an answer, or the
  house without its group (then its blank notice too), is filled with the last known by `hold` before anything
  detects from, words, stores or shows it, here and in the reserve. The collector logs when holding begins and ends.
  "Building-managed" and "other operator" are DTEK's word: nothing is held.
- The schedule comes from `getHomeNum` alone: for hours at a time DTEK serves the page without its
  `DisconSchedule`. `fact` and `preset` come only for an `updateFact` that is not empty and differs from the
  server's own stamp, so the first ask sends a constant old one. Some of DTEK's backends lag by a day: a fact
  older than the held one is not taken, and the held one is dropped after 6 h, so that no wrong stamp stays.
- The schema is `SCHEMA_SQL`, run at every start: idempotent DDL only. One instance per `DB_SCHEMA` (advisory
  lock: a second one waits 120 s, then exits).
- The channel's state is the baseline of the row `<source>:emergency` in `dtek_source_state`, committed with its
  messages. It has no claim that an emergency still lasts: DTEK often never announces the end. So the house's first
  read, a change of the district and a post over 12 h old tell nothing. The page shows the last one known, told or not,
  for 30 h after its last mention.
- That state's `on.places` may be missing, as an older home or reserve writes it: the page then goes by `on.parts`, which
  names none, until the next read fills them in.
- The rules of `engine/emergency.py` are fitted to real posts: add the post that broke one to
  `tests/fixtures/dtek_channel.json`, never an invented one. The district is a part of the address: no logs of it,
  and nothing in `page_payload`, open to anyone with the link, that marks it. Only the bot's message does, in bold.
- `power_events` row 1 is kem's power from Home Assistant, row 2 krem's grid from Deye; values `OK` / `ALARM`.
- A Telegram send whose answer timed out counts as sent (`unconfirmed:`) and is never retried. Unsent DTEK news
  expires after 15 min (the reserve covers the gap), power messages after 6 h.
- The heartbeat and `/api/v1/health` go only by `Service.failing`: DTEK data over 3 min old (unless the site is only
  timing out), Home Assistant disconnected, or the outbox not cycling. Trouble with Deye, energy.win, deye-reserve,
  the reserve or the Telegram channel (not read for 3 h) goes to `/metrics` only and must never pause the heartbeat.
- `dtek-brain` bundles every module `app/brain.py` imports, directly or not. They must import only the standard
  library at load time (hence the lazy aiohttp import in `sun.py`, and energy settings outside `config.py`). The
  baseline format (`BASELINE_VERSION`) and the message texts are shared with the reserve.
- `edge.AWAY_AFTER` (3 min) stays below the worker's 5-min lease. Every push carries the bot token and chat ids
  to the reserve; kem's also carries the Deye token.
- `/metrics` and `/api/v1/inverter/sun` refuse requests with `cf-connecting-ip` (the tunnel). Keep LAN-only data
  behind that check.
- `page.html` holds exactly one `data-source=""`, and `/{source}` stays the last route.
- deye-reserve's inputs are `/api/v1/schedule` on krem's port (only the lines shown), `/api/v1/inverter/latest`
  and `/api/v1/inverter/sun`: never rename their fields on one side alone (`tests/test_reserve_contracts.py`).
  Changing `<SOURCE>_GROUPS` changes the fingerprint, which silently resets the detector's baseline.
- `page_payload` (`/api/v1/schedule`, the live push and the reserve's page) carries only what the page or
  deye-reserve reads; a field with no reader is removed, not kept. Its `reserve` is true while what is shown came
  through the reserve. No OpenAPI schema or docs are served.
- The server reads deye-reserve's `DEYE_RESERVE_NIGHT_*`, panel and sun-model settings with the defaults of
  `deye_reserve/config.py`. Tests check that the two agree.
- `requirements.txt`: `uvicorn[standard]` provides the WebSocket support.

## Owner decisions
- krem's house is on two DTEK lines, and only GPV4.1 cuts its power: `KREM_GROUPS=GPV4.1` shows the chats and the
  page that line alone. The other is journaled by `dtek/lines.py`; emptying `KREM_GROUPS` stops
  `data/lines-krem.jsonl`.
- From home the page gets everything by push: whatever it shows must reach `Service.on_change`.
- Home reads DTEK's own site and Telegram channel only: no third-party schedule sources. (What the reserve reads:
  `edge.md`.)
- `/api/v1/reserve/table` and `webapp_auth.py` stay though no page calls them: they are for the TOU table still
  to be designed for krem's page.

## On the server
- `data/state-*.json` are the Incapsula cookies. They never leave the server; losing them invites an hCaptcha.
  To pass one: `tools/solve_captcha.sh <source>` there.
