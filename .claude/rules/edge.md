---
paths:
  - "edge/**"
  - "app/edge.py"
  - "app/brain.py"
  - "tools/cloudflare.py"
  - "tests/test_edge.py"
---
# The reserve: `edge/` on Cloudflare

It stands in for dtek-service while home is down. While home pushes, it keeps the pushes in D1; a Durable Object
wakes only for the check reads and for a stand-in page open here. When a source's good pushes stop for
5 min it takes over DTEK news for that source; power gone/back follows once neither a push nor a sign of life has
come for 5 min. Same chats, bots and wording as home. While home does not answer it also serves the mini app
page. Home claims a source back before its next detection, so nothing is sent twice.

## Pieces
- `dtek-edge` (`edge/worker.js`, with `app/static/page.html` as a Text module): a cron every minute. While home is
  alive it reads D1, and at :17 UTC it may have the schedule read as a check, read VRM and Deye (`power_check`), read
  the channel (`channel_check`, no Durable Object) and refresh the sun forecast. The routes
  `schedule.comeodore.services/kem` and `/krem` carry the page only; home's endpoints are on workers.dev.
- `Watcher` Durable Object, one per source: the schedule's reads, the reserve's turn and baseline, the outbox, and
  the open stand-in page sockets (hibernating). Its namespace is named `dtek-watch-test_Watcher`: it is the live one.
- `dtek-brain` (Python worker, service binding `BRAIN`): runs `app/brain.py` and every app module it imports,
  packed by `edge/bundle.py` (the import rule: `server.md`). It holds what a read lacks as home does (`hold`):
  the news from the turn's own baseline, the page and the power messages from the one home pushed.
- The schedule: DTEK refuses every foreign address (Incapsula error 15), so `Watcher.read` takes DTEK's own `fact`
  from a copy of it: the repo mrkaktuz/outages-data, branch `data`, `dtek-<source>.json`, `raw.fact`. Every 5 min
  while a source is wanted; as a check every 6 h, and hourly once the last good read is late.
- The copy lags DTEK by up to 20 min, and a new stamp over the same hours does not renew it. `updatedAt` is when its
  content changed; the sign that its collector lives is `notice.fetchedAt`, renewed every 10-20 min.
- In emergencies DTEK's page has no schedule: then the copy's `status.ok` is false (the last schedule stays in it),
  and what DTEK's address search gave is in `hidden/dtek-<source>.json`, asked at most hourly (404 until the first
  time). The reserve takes `lookup.fact` from there when `foundAt` is under 3 h old.
- DTEK's Telegram channel (`t.me/s/dtek_ua`, emergency shutdowns in Kyiv): `Watcher.channel` reads it beside
  `Watcher.read`, each in a run of its own, for a source whose pushes carry an `emergency` state (kem). It goes by
  any sign of life, as the power does: while only DTEK's site fails at home, home still reads the channel.
- The channel's state goes with each push and `alive`, and the later `read_at` wins, in the page's data too. Home
  takes it back from kv `emergency_<source>` by an `alive` with `ask`, not by `/claim`, which would also take the
  baseline.
- Home's side is `app/edge.py`: a push after each good cycle, `alive` after a failed one, the claim back.

## Deploy and check
- `tools/cloudflare.py brain show|upload|settings` and `tools/cloudflare.py edge show|upload`. An upload replaces
  code only. Vars, secrets, bindings, cron, routes and the brain's flags are changed by hand (API or dashboard)
  and recorded in `edge/wrangler.jsonc`; nothing applies that file.
- The brain's `kyiv_tzif.py` is built from the local tzdata: on another machine `show` may say it differs.
- Tests run only the pure functions of `worker.js` (in `tests/test_edge.py`, on the Node.js inside Playwright's
  package): try any other change in miniflare 4 under `node:22-slim`. After an upload that touches the reads, look at
  D1 `runs` after the next check.
- `edge/schema.sql` is the D1 schema: change the live database by hand to match it.

## What it did: D1 `dtek-edge` (SELECT only)
- `runs`: one row per read (`ok`, `http`, `mode`, `events`, `queued`, `error`; `colo` is the file it came from,
  `outages-data` or `outages-data/hidden`). `http` 304 is an unchanged file, a good read; `mode` `older` a schedule
  older than one already known, a good read that is not taken. `groups`, `outage` and `notice` are what home knew.
  The channel's reads have `source` `channel`; `fact_changed` there means that `dtek-brain` was asked, and `texts`
  marks the house's district: do not select it.
- `home`: the last push per source. Its `body` holds the bot tokens, and like `emergency_kem` in `kv` the house's
  district, a part of the address: select neither whole.
- `edge`: `since` (the reserve has the turn), `read` (the last read it took), `power`, `power_from`, `page_at`.
- `kv`: `power_check`, `channel_check`, `emergency_<source>`, `victron`, `deye`, `grid_day`, `sun`, `vrm_site`,
  `open_<source>`. `deye_token` is a secret.
- What the reserve could not do comes back to home as `troubles` and shows as `/metrics` check `reserve`.

## Invariants
- Workers Free limits are per account and shared with another project whose Durable Object uses most of the
  day's 13,000 GB-s; going over stops both until the UTC day turns. So nothing new may wake or hold a Durable
  Object while home is alive: no DO call from the push or cron path, no timer left running (`within`, never
  `AbortSignal.timeout`). The only exceptions are a page served from here and the check reads.
- 10 ms of CPU per invocation: the copy's file is asked for by its ETag and `fact` is cut out of the text by native
  calls (`readCopy`), so are the channel's posts (`readChannel`; views change all the time), a read goes to
  `dtek-brain` only when it changed, page data is held 20 s, and messages go 3 per alarm.
- Never backwards: a copy whose stamp is older than that of home's last push or of the reserve's last taken read
  reaches neither the news nor the page.
- The copy knows nothing of a single house. The house's groups and notice are those home last pushed, or those of the
  reserve's own baseline (`readFrom`): the reserve never tells of a notice's start or end.
- A notice that suspends the schedules holds back the schedule news here as at home, but only until it is over
  (`over`): at the restoration time it names, or 4 h after home's last push without one. Then the reserve drops it
  without a word from its page, power messages and baseline (never while home still pushes), and the next good read,
  even of an unchanged or older file, sends the days the chats have not been shown. Home then claims a baseline
  without the notice, so one that DTEK still shows is told as new.
- What is not understood fails the read (`ok` 0, nothing taken), and its error must read the same each time: it
  reaches home's alert.
- Never hand home's DTEK cookies or session to any other address: DTEK may ban the home address.
- One side messages a source at a time. `EDGE_URL` must be the workers.dev URL and reachable from home.
- To stop messages set var `MODE=off`; to stop everything, `PAUSED=1`. Set `MODE=off` before removing
  `EDGE_URL` / `EDGE_KEY` at home, or the reserve takes over within 5 min. Normal is `MODE=live`. `MODE=test`
  does what live does and also reads the schedule non-stop, only logging the news while home is in charge: it wakes
  the Watchers every 5 min, so short trials only.
- Kept in step by hand between the worker and home: the 5-min lease against home's 3-min claim (a test checks
  it), the TTLs (news 15 min, power 6 h), the minimum grid voltage, the tariff hours, the Deye token's holder
  (`DEYE_HOLDER` against `DEYE_BATTERIES_SOURCE`), the workers.dev URL (`page.html`, `.env`), `readChannel` against
  `cut` in `app/engine/emergency.py` (a test checks it).
- Secrets that exist only in Cloudflare: `VRM_TOKEN` and `DEYE_DEVICE_SN` (krem's inverter serial; home finds the
  inverter by `DEYE_STATION_ID`). `EDGE_KEY`, the Deye credentials and `DEYE_BATTERIES` are copies of `.env` values:
  change both sides together. A Deye secret that is missing or malformed comes back as a power trouble of the house
  it concerns (kem for `DEYE_BATTERIES`, krem for `DEYE_DEVICE_SN`), naming the secret.
  The reserve reads no address: `KEM_STREET`, `KEM_BUILDING`, `KREM_SETTLEMENT`, `KREM_STREET`, `KREM_BUILDING` and
  `GITHUB_TOKEN` are still set as secrets, nothing reads them, and they are removed only when the owner says so.
- The schedule comes from that copy of DTEK's own data alone, never from YASNO or any other source, and the reserve
  does not try DTEK's site (the owner's decisions).
