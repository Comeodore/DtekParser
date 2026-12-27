---
paths:
  - "deye_reserve/**"
  - "Dockerfile.reserve"
  - "requirements-reserve.txt"
  - "tests/test_reserve_*.py"
  - "app/reserve_hook.py"
---
# deye-reserve: krem's battery planner (`deye_reserve/`)

Plans the krem Deye inverter's Time of Use table (six slots: start, target SOC, grid charge) from the DTEK
schedule, the sun forecast and the house's load.

## The owner's rules
- With outage schedules, above all heavy ones, staying lit comes first: small savings are worth no risk.
- Without schedules, use the sun and the night tariff, with a reserve that lasts the night.
- Prefer the simple safe rule, and judge a change per season. Do not change the planner unless asked.
- Writing to the inverter is off (`DEYE_RESERVE_WRITE=false`). Only the owner turns it on, for a season with few
  or no schedules. Until then it plans, scores and records as much as it can, and the inverter keeps the owner's
  table: 100% with grid charge in every slot.

## Map
- `service.py`: the loop (when to replan, fallbacks, the shadow battery, writes, the journal) and the bodies of
  `/plan` and `/health`, served by `web.py`.
- `planner.py`: a 5-min battery simulation; searches the night target and just-in-time charges, one table per date.
- `reserve.py`: the day floor from the last week's schedules; real outages found in Deye's history.
- `inputs.py`: the schedule as outages; sun P50 and pessimistic; hourly load mean and P80; a daily ranking of sun
  models (watched only).
- `score.py`: each finished day replayed for three batteries (the plan, always full, hindsight) beside the meter.
- `review.py`: `docker exec deye-reserve python -m deye_reserve.review [END]`, the 24 h before END in words.
- `messages.py`: Ukrainian texts for the owner (code and logs are English). `archive.py`, `journal.py`: the files
  kept for good.

## Running
- Compose service `reserve`: host network, serves 127.0.0.1:9997, reads dtek-service on 127.0.0.1:9998.
  `./reserve-data` is its `/app/data`. Settings: `DEYE_RESERVE_*`, the server's `DEYE_*` login and the bot's
  token (`BOT_SCHEDULEBOT_TOKEN`), from the same `.env`.
- The `*_20261017_*` Open-Meteo fixtures are horizontal radiation, hence `PV_PER_GTI=5.35` in the tests' settings.

## The model, where the code does not say it at once
- Window: now to 23:00 of the day whose night is coming, stretched to the end of an outage that starts in it.
  The inverter takes tomorrow's table at `switch_at`.
- Day slots hold the reserve: `DAY_FLOOR` with no schedules, rising to `DAY_FLOOR_MAX` at 8 h off in the worst
  day of the last 7, today and tomorrow. The night slot gets the cheapest safe target; outages the night cannot
  cover get a grid charge right before them.
- Safe = the pessimistic case (load max(mean, P80) x 1.1, sun min(ensemble P10, P50)) stays at or above
  `OUTAGE_MIN_SOC` through every scheduled outage not yet begun.
- An input missing: the last plan for up to 6 h if it holds the reserve, then the full table. It replans as soon
  as the polls see every input back, not at the next hourly replan, and the first replan after a start waits up
  to a minute for dtek-service to answer. Schedules suspended by DTEK mean an emergency: full at once, and today
  counts as 8 h off.
- With writing off it plans from a shadow battery it drives itself (`state.json` `shadow`, journal `plan_soc`);
  `soc` is the real one.

## Invariants
- No schedule for today while the server has read DTEK today = a quiet season, no outages. Tomorrow without an
  outage = not published yet. An unknown slot value = no power.
- The server gives krem's lines already filtered by `KREM_GROUPS`. `DEYE_RESERVE_GROUP` (default `GPV2.2`) must
  be one of them, or every line given is taken.
- Read by both containers: the panels (`LATITUDE`, `LONGITUDE`; `TILT`, `AZIMUTH`, `PV_PER_GTI`, `SUN_MODELS`
  with defaults duplicated in `app/config.py`) and the tariff hours (`NIGHT_START`, `NIGHT_END`). Change a
  default on both sides.
- The sun models come from the server's `/api/v1/inverter/sun`, fetched there at 05:30 and 22:00; `FORECAST_AT`
  stays after those.
- `/plan` and `/health` are contracts with `app/reserve_hook.py` (`charge_table` reads the plan's fields; the
  server turns `collecting` into a `/metrics` problem). Never rename one side alone:
  `tests/test_reserve_contracts.py` feeds each side's real answers to the other's parser, in both directions.
- Deye: its own token in `token.json`. The app's monthly call quota is shared with the server: readings come only
  from the server; the history and the inverter's table cost one call each a day.
- Measured PV is throttled when SOC >= 95 with no import (zero export): never fit or score on those hours raw.
- Telegram goes to the owner's private chat only, never the shared krem chats. Table news goes there only with
  `TABLE_MESSAGES=true`; otherwise to a `table for ...` log line and a journal `message` row.
- Archive files are appended gzip members, read past a member cut short by a power cut: append only.
- In `reserve-data/`, `state.json`, `forecast.json`, `load.json`, `models.json` and `token.json` are caches; the
  rest is kept for good (`CLAUDE.md`).

## Before turning writing on
- Any plan can be made again from the journal: an `inputs` row (sun and load by hour, the `Params`) holds until
  the next one; `replan` rows have the schedule, SOC, tables and candidates.
- All the saving is in the quiet season; with heavy schedules the plan is the full table. The 35% quiet-season
  floor rests on satellite sun: check it against the real SOC at dusk.
- Unannounced outages are the main risk, and no affordable margin in the table covers them.
- Open: the panels' W per W/m2 and the grid charge rate at high SOC fall short of the model; a table for tomorrow
  published after 23:00 misses the night target; how the inverter handles a grid-charge floor by day is unknown.
- The back-test kit with its numbers is outside the repo, on the agent's machine: `~/work/planner-data/replay`
  (its README says what was found; `newplan.py` imports the planner from the checkout).
