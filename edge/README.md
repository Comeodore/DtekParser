# dtek-edge: the reserve of dtek-service on Cloudflare

The schedules keep coming when the homelab is off: while the home service is away, `dtek-edge`
(a Cloudflare Worker) has DTEK read by a browser on a GitHub runner and messages that service's
chats in its place, with DTEK's news and the power gone or back, through the same bots and in the
same words. It started on 01.11.2026 as a test that only read (as `dtek-watch-test`, in
`cf-watch/`), and has been the reserve since 02.11.2026; renamed `dtek-edge` on 04.11.2026. Until
25.12.2026 it read DTEK itself (see "How it reads DTEK").

Since 05.11.2026 it spends nothing of the account's free Durable Object time while the home service
is alive (see "No Durable Object while home is alive" below): its Durable Object (`Watcher`, one per
source, kem and krem) only takes the reads it is brought and sends the messages.

## Taking turns with the home service

Only one side messages a source's chats at a time. While the home service runs, it does everything:
DTEK's news, the power gone or back, the mini apps. The reserve steps in for what it can only once
the home service has gone quiet.

- **The home service pushes.** After each good cycle (a successful DTEK read, about once a
  minute) a source of dtek-service sends the worker its detector baseline and the source's bot
  token, chats, language, `notify_outages`, the lines it shows (`groups`, empty for all), the power state it holds for the source (`power`: on,
  since when) and, for kem, its Deye token (`deye`) (`POST /home/<source>`, app/edge.py). Since
  02.12.2026 a push also carries the service's newest data for the stand-in page: the snapshot of
  that cycle (`snapshot`), kem's Victron from Home Assistant (`victron`, as `kv.victron` keeps VRM's)
  and the Deye items the source's page draws from (`deye_items`, device/latest as Deye gave them). A
  cycle that failed sends only a sign of life (`{alive: true, power, victron, deye_items, inverter}`,
  at most once a minute, each kept in place of the push's), with `known`, when the service's newest
  DTEK data was read: the answer then has the reserve's own last good read when that is newer
  (`read`), which the home service shows in its mini app while DTEK fails there (only shown: no
  success, no detection, the alarm stands). The worker keeps them in D1 (`home`: `at` the last good
  push, `alive_at` the last of any kind, `body` the push), and nothing else: no Durable Object is
  woken, and no request is added. The pushes go out to `workers.dev`, so a broken tunnel does not
  count as the service being away. A claim (below) is answered with the tariff hours' counter noted
  here while the service was away (`grid_day`), for the hours it missed, so its own mini app splits
  today's grid into night and day too.
- **The cron, every minute, reads D1 only** (`home`, `edge`, `kv`) and does more only for a source
  whose home service has gone quiet: it starts the reader once DTEK must be read (readsWanted: the
  last good push is 5 minutes old, or the reserve has the turn, or a stand-in page was asked for in
  the last 10 minutes) and none is at it (`kv.reader`), and it watches the power (below). A source
  never heard from (no `home` row) is not taken for one away.
- **The reserve takes over DTEK's news.** With `MODE=live` (or `test`), the object brought a read of a source
  whose last good push is 5 minutes old (`LEASE_MIN`) takes it over on that read: from then on every read goes
  through `dtek-brain`, starting from the last pushed baseline, and the texts go to the same chats
  through the same bot. `dtek-brain` (brain.py, a Python Worker on a service binding) runs the
  home service's own parser, detector and message texts (app/brain.py), so it decides and
  writes exactly as the home service would. It is asked only when the read differs from the
  last one (or a day or a notice is being confirmed gone); messages go out in runs of their own,
  three at a time, and are dropped after 15 minutes undelivered. Taking over, the object first notes
  it in D1 (`edge.since`).
- **The home service claims it back.** A source that has not pushed for 3 minutes (or just
  started) first asks the worker (`POST /claim/<source>`). The claim goes to the object only while it
  may have the turn (`edge.since`, or the last good push at least 4 minutes old); then, if the
  reserve took over meanwhile, the object hands over the baseline it went on with and stops, and the
  home service detects from that baseline, so what the reserve sent is not sent again and only later
  news follows. The reader is told to stop at its next call.
- **Power gone or back: home first, the reserve only while it is away (05.11.2026).** The home
  service sends these while it runs (Home Assistant for kem, the Deye inverter for krem). Once a
  source has not been heard from at all for 5 minutes (`alive_at`: no push and no sign of life), the
  cron watches the power at its address itself, with no Durable Object: kem's Victron from VRM every
  minute (the graph of three attributes for the last 10 minutes, ~600 bytes: AC input 471, SOC 144,
  battery power 243; `VRM_TOKEN`, `VRM_SITE_ID` 514696), krem's inverter (grid voltage ≥ 100 V) from
  Deye's `device/latest` at most every 90 s (each cron that is 90 s past the last call; all three
  inverters in one call), going on from the state the home service last pushed. A change is judged
  and worded by dtek-brain's `power` with the home service's own `next_state` and `render_power`
  (duration, battery, the schedule's end or "unscheduled", DTEK's notice; the schedule of the
  reader's last read, or of the home service's last baseline when that is newer) and queued in the
  source's object, which sends it with DTEK's news, kept 6 h as at home. A turn with no pushed state
  only sets one at its first look (`first`). A home service that starts claims the power back before
  it watches it again (`POST /claim/<source>` with `{"power": true}`, Edge.take_back_power): it keeps
  the state left here (not a `first` one), so a change the reserve has reported is not reported
  again. This took over svitlo-edge's VRM reading (svitlo-edge, with its SvitloBot pings, was deleted
  on 05.11.2026; the user had removed the SvitloBot channel).
- **The schedules themselves.** While the home service runs, its mini app shows today's and
  tomorrow's schedules; it is down with it. So while the reserve is in charge, the chats also get
  the schedules as text ("Графік на сьогодні" / "Today's schedule") whenever they have not seen
  them as they are: when schedules apply again after an emergency without them, and when tomorrow is
  published with no outages. A day DTEK changed is already in its "оновлено" message and is not sent
  twice. A turn begins where the home service left the chats: they have seen the days of its last
  pushed baseline (in its messages and its mini app), so taking a source over sends only what differs
  from them (since 02.12.2026; before, every takeover sent today's schedule once more). Within a turn
  what the chats were shown (`shown`) is the reserve's own. Added on 04.11.2026, after kem's
  emergency without schedules turned into an outage by the schedule at 11:09 and the kem chats, with
  the lab off, had no way to see the day.
- **The mini app, stood in for (05.11.2026).** The Worker routes `schedule.comeodore.services/kem` and `/krem`
  (since 25.12.2026; before, a host for each) cover the page alone, with no query (Telegram
  opens it so, its own data going after `#`); since 05.11.2026 ~04:41 Kyiv, before that `/*`. So the
  page's requests for data, every 10 s while it is open, go straight to the home service through the
  tunnel and cost the reserve nothing; only opening the page is a request here, which goes on to the
  home service as before. When that does not answer (530 no tunnel, 502–504 or 520–524, or nothing
  within 8 s), it is the same page from here (app/static/kem.html or krem.html, uploaded with the worker as
  Text modules), and the page, finding the home server down the same way (or no answer in 8 s), asks
  `GET https://dtek-edge.maksymchuk-vladimir.workers.dev/page/<source>` for its data (CORS for
  the pages' host only; `RESERVE_API` in the page). That data is built from D1 alone: dtek-brain's `page`
  from the newer of the reader's last good read (`edge.read`: the house, `read_at`, the house's part of
  the fact) and the home service's last push (`snapshot`, since 02.12.2026: before, a page served just
  after the lab went down showed the read of the reserve's last turn, often days old), with
  `reserve: true`, which the page shows as a note with the time of that read. For kem it also has
  the power really there and the batteries row: the Victron, the newer of the cron's VRM read
  (`kv.victron`) and the home service's pushed `victron` (grid and battery each), and the building's
  Deye inverters (Elevator, Water), each the newer of the cron's and the pushed `deye_items`; krem's page has the inverter
  diagram of its house (2511090098), and since 07.11.2026 today's grid by tariff (night / day) and the
  day's sun forecast as at home: krem's pushes carry them (`inverter`: the inverter's daily grid
  counter at 07:00 and 23:00 as the home service noted it, GridDay, and deye-reserve's P50 for each of
  the three days its forecast covers, so a lab off past midnight still has the next day's), and while
  the home service is away the cron notes the counter at those hours itself from its Deye reads
  (`kv.grid_day`, worker.js followGridDay, the same rule as at home: the last reading before the hour,
  the one after at most 10 minutes later). A tariff hour neither side saw leaves the total alone, as at
  home. The Deye readings are the cron's
  (`kv.deye`), with the token the home service pushes with kem's baseline while that is good, else one
  of its own from the secrets `DEYE_APP_ID`, `DEYE_APP_SECRET`, `DEYE_EMAIL`, `DEYE_PASSWORD_SHA256`
  (the home service's `DEYE_*`), kept in `kv` until a day before it expires. dtek-brain parses the
  readings with the home service's own `app/inverter/reading.py`. A page served from here marks itself
  wanted (`edge.page_at`, at most once a minute), and for 10 minutes the cron reads the Victron and
  Deye and the reader DTEK for it, in case the home service is alive and only the tunnel is down; since
  02.12.2026 only what the home service has not pushed fresh itself (its `snapshot`, a `victron` or
  `deye_items` under 10 minutes old: pushedFresh), so a tunnel down costs no Durable Object time; asking
  `/page/<source>` marks nothing, so nothing on workers.dev can wake a read. One dtek-brain call serves
  the data for 20 s in an isolate. The page asks once a minute instead of every 10 s while its answers
  carry `reserve`, and leaves the owner's TOU table alone, which only the home service has. Both routes
  fail open (`request_limit_fail_open`): past the daily Workers limit the page goes straight to the
  tunnel as before, not to error 1027.
- **Nothing piles up.** dtek-service now drops DTEK's news it could not deliver within 15
  minutes (`EVENT_TTL`) instead of 6 hours: after an outage its next cycle reports the difference
  as it is then.

Both ends fail open: a home service that cannot reach the worker works as it did without it,
and would rather repeat a message than lose one. A duplicate is possible only when the home
service is alive and can message Telegram but cannot reach `workers.dev` for 5 minutes (for the
power: when its internet is down that long, so that its own messages go out only once it is back).

`MODE=test` does all that `MODE=live` does and tries the reading out besides (since 25.12.2026;
before, it sent nothing to the chats at all): DTEK is read all the time, and while the home service
is in charge the reads go through dtek-brain from a baseline of their own (the shadow) and the news
is not sent, only logged (`texts` in `runs`). The power is not tried out so.
`POST /test/<source>` with `{"forget": "days" | "outage" | "shown" | "all"}` makes the shadow begin
anew from the home service's baseline and forget what that has seen (or the schedules it showed), so the reader's next read reports the current state as news. `POST /status/<source>` shows the last
push (age, chats, language, power), the reserve's turn, the outbox, the object's alarm and the power as
watched here; it wakes the object, so it is for checks only; all endpoints take
`Authorization: Bearer <EDGE_KEY>`, the key in the home `.env`. Tested on 02.11.2026: both bots
delivered to the owner's chat, kem's emergency notice in English and krem's day in Ukrainian.

Then live, the same day, with dtek-service stopped from 14:53 to 15:07 (Kyiv time):
- **Takeover.** The reserve took both sources over at 15:06:29, its first read after the 10-minute lease.
- **A real change in between.** DTEK had added 23:00–24:00 to krem's day at 14:54, after the home service stopped. The reserve sent it as "Графік на сьогодні оновлено" to the 4 krem chats at 15:06:31.
- **Handover.** Back at 15:07, the home service claimed both sources and went on from the reserve's baseline. It sent nothing again.

So while the home service is away, news could be late by up to the lease plus one read interval: 15
minutes with the lease of 10 minutes it then had. The user had it cut to 5 minutes the same day. Since
25.12.2026 the first read comes 6 to 8 minutes after the home service's last push: the lease, the cron's
minute and the start of a runner.

## No Durable Object while home is alive (05.11.2026)

Until 05.11.2026 every push of the home service was a call to its source's object, and the objects read
DTEK every 5 minutes and watched the power all the time: ~3,000 Durable Object requests a day and a
loop that never slept, on an account where airdanger's Poller takes ~83% of the free time. Since then
(commit 1bfc65e, deployed 03:40 Kyiv) the objects run only while the home service is away, and the
power is watched only then too, from the cron. Measured per 15 minutes (GraphQL, Kyiv time):

| | DO requests | DO GB-s |
| --- | --- | --- |
| before, the home service pushing (03:00–03:40) | 36, 34, 24 | 0.16–0.34 |
| after, the home service alive (03:42–03:59) | 0 | 0 |

The cron then takes 1–3 ms of CPU a run (D1 alone), a push 1–3 ms.

The takeover tested the same night, dtek-service stopped from 03:55:54 to 04:05:07 (Kyiv time), its last
push at 03:55:43:
- **Power.** Watched from 04:01:23, the first cron 5 minutes after the last sign of life, from the
  home service's own states (kem on since 02:37:09, krem off since 00:30); VRM read as the graph
  (~600 bytes), the cron at 5 ms of CPU.
- **DTEK.** Both objects had been woken at 03:59:23, since both mini apps were opened at 03:58 and
  served from here (their data still 502: no read of the objects was in D1 yet), and they took both
  sources over on their next read, at 04:04:24. Such a read now comes no later than the lease running
  out, so the takeover is 5 to 6 minutes after the last push either way. Nothing had changed: no
  messages. The alarms took 9–17 ms of CPU (an object's limit is 30 s).
- **Back.** At 04:05:08 the home service took back the power states left there (the same) and the
  baselines ("queued 0 messages"), and sent nothing again; the objects read for the open page another
  10 minutes and went to sleep.

Found on the way: the objects' alarms had stood in the past since 04.11.2026 23:50 UTC (the Durable
Object time ran out then, and the alarms never fired afterwards, while `getAlarm()` still returned
them), so the old loop had not read since; the cron now re-arms an alarm more than 2 minutes late. And
at the deploy D1 had no pushes yet, so the first cron took the home service for away and watched the
power from a first look, which the home service's start then took over as its own (kem and krem
"since" an hour off, restored by hand from VRM and Deye): a source never heard from is no longer taken
for away, and a state only first seen here is not handed back.

## How it reads DTEK

With the home service's own browser client (app/dtek/client.py) on a GitHub runner:
`.github/workflows/dtek-read.yml` runs `edge/reader.py`, the reader. All the rules are in the worker
(worker.js startReader, readerCall):

- **Start.** The cron starts the workflow through GitHub's API (`workflow_dispatch`) with the secret
  `GITHUB_TOKEN`: a fine-grained token for this repo alone, with Actions read and write. A runner
  calls about 45 seconds later, so the first read comes 6 to 8 minutes after the home service's last
  push. With the home service alive it is started every 6 hours (00:17, 06:17… UTC) for one read of
  both sites, which shows in `runs` that the reserve still can.
- **What to read.** The reader asks `POST /reader` and gets the addresses there, so neither they nor
  any key is kept at GitHub. It proves who it is with GitHub's signed token of the run (OIDC,
  readerClaims): only this workflow on `main` of this repo is let in.
- **Reads.** It loads the page once, asks about the street, brings the house and its groups' schedules
  to `POST /reader`, and is told when to read next (5 minutes) or to stop: once the home service is
  back, after 2 hours (the cron then starts the next one), or after a read that failed.
- **Refusals.** Whoever is refused does not ask again: the run ends, and the next begins on another
  address 5, 5, 8, then 15 minutes later. Never give a runner the home service's cookies: a visitor
  seen at two addresses can cost the home address its access.
- **The log.** The repo and its Actions logs are public: the reader prints "read" or "not read" and
  nothing else. Errors go to D1 (`runs.error`). When a run was made can be seen by anyone, and with it
  roughly when the home service was away.

Until 25.12.2026 the worker asked `POST /ua/ajax` itself, without a browser. In November most of
those reads went through (103 of 111 in the night of 02.11.2026), some with a challenge in between;
from 16.12.2026 on Incapsula refused every one with a fixed rule per site (HTTP 403, `B15(11,…)` in
`x-iinfo`, 27 of 27), most likely for coming from Cloudflare. On 25.12.2026 a browser on a GitHub
runner read both sites at the first try, with the same update times as at home. That code is in
the history before the reader (edge/worker.js getHomeNum).

## Budget on Workers Free (shared with airdanger)

Free limits are per account and per day (UTC) unless noted; going over one makes further
operations of that kind fail until midnight UTC, for airdanger too (on 05.11.2026 the Durable
Objects stayed refused until 01:01 UTC, not 00:00). airdanger as measured on 30.10–05.11.2026;
dtek-edge as designed since 05.11.2026, with the home service pushing each source about once a
minute.

| Limit (Free) | airdanger | dtek-edge + dtek-brain, home alive | dtek-edge + dtek-brain, home away |
| --- | --- | --- | --- |
| Worker requests, 100,000 | ~1,450 (edge cron) | ~4,300 (2 × 1,440 pushes, 1,440 cron runs) plus one a mini app opened | 1,440 cron runs, dtek-brain on changes, the stand-in pages and their data once a minute |
| Durable Objects duration, 13,000 GB-s | ~10,800 (Poller active all day) | 0 | ~30 a day (taking a read every 5 minutes per source, well under a second each) |
| Durable Objects requests, 100,000 | ~43,200 | 0 | ~600 a day (2 × 288 reads brought, the sends) |
| Cron triggers, 5 per account | 1 | 1 (every minute) | |
| D1 rows written, 100,000 | 0 | ~2,900 (a push is one upsert) | ~1,200 for the reads + ~1,500 power readings |
| D1 rows read, 5,000,000 | 0 | ~10,000 (the cron's 3 queries) | about the same |
| CPU, 10 ms per invocation | edge p99 ~1.1 ms | push 1–3 ms; cron ~1 ms | cron: D1, VRM (~600 B), Deye (~14 KB, every other minute), D1; dtek-brain 5–9 ms a call |
| Subrequests, 50 per invocation | | 1 | cron 3–5; a read brought 3 to 6 (the objects, D1, dtek-brain, GitHub's keys); 3 messages a send run |

The Durable Objects duration is the tight line: airdanger's Poller is active all day and uses
about 83% of it, so a Durable Object anywhere else on the account that is held awake (a timer, a
hanging call) can run it out for everyone, as on 04.11.2026. A Durable Object is billed only while
it runs or is held in memory unable to hibernate; this one waits for the next read, or on
nothing. Check it with GraphQL `durableObjectsPeriodicGroups` (`activeTime`, microseconds, times
0.125 GB) and `durableObjectsInvocationsAdaptiveGroups` (`requests`) per `namespaceId` (dtek-edge's is
`eedf1aa9b3cc4f26bcfb4ba71b332a2d`, still named `dtek-watch-test_Watcher`). CPU is per invocation: a
run that goes over fails on its own and does not touch airdanger. In the cron version 3 reads of 78
went over 10 ms and still finished, which is why detection runs in dtek-brain's own invocation and
messages in runs of their own; the first cron of 05.11.2026, with VRM's 105 KB diagnostics, a new
Deye token and two wake-ups, took 18 ms, which is why VRM is read as a graph of three attributes.
Pyodide makes a cold dtek-brain call expensive (173 ms on the first deploy, against 0.06 ms for the
same work in CPython), so brain.py runs one pass through everything at import, which Python Workers
keep in their snapshot; that brought a call down to 5-9 ms.

## Reading the results

In the dashboard, D1 > `dtek-edge` > Console, or with
`npx wrangler d1 execute dtek-edge --remote --command "<SQL>"`. Everything from before the rename
was copied over (the old D1 `dtek-watch-test` was deleted on 05.11.2026).

Last runs (`mode`: `home` while the home service is in charge, `reserve` while the worker is;
`home_age`: seconds since the last push):

```sql
SELECT datetime(at / 1000, 'unixepoch') AS utc, source, ok, challenged, http, ms,
       fact_update, outage, mode, home_age, events, queued, error
FROM runs ORDER BY at DESC LIMIT 20;
```

What it had to say, and with `MODE=test` would have (`mode` = `shadow`; a JSON list of messages):

```sql
SELECT datetime(at / 1000, 'unixepoch') AS utc, source, mode, queued, texts
FROM runs WHERE texts IS NOT NULL ORDER BY at DESC LIMIT 20;
```

When the reserve had the turn:

```sql
SELECT datetime(min(at) / 1000, 'unixepoch') AS from_utc, datetime(max(at) / 1000, 'unixepoch') AS to_utc,
       source, count(*) AS reads, sum(events) AS events, sum(queued) AS messages
FROM runs WHERE mode = 'reserve' GROUP BY source, at / 3600000 ORDER BY 1;
```

A day per row:

```sql
SELECT date(at / 1000, 'unixepoch') AS day, source, count(*) AS runs, sum(ok) AS ok,
       sum(challenged) AS challenged,
       sum(match_fact = 0) AS fact_differs, sum(match_outage = 0) AS outage_differs,
       sum(prod_ok = 0) AS home_down, max(ms) AS max_ms
FROM runs GROUP BY day, source ORDER BY day DESC, source;
```

`prod_*` and `match_*` compared each read with the home service until 02.11.2026; since the
reserve went live the worker no longer asks the home service, the home service tells it.

`colo` is `github:<run id>`: the run is at `github.com/Comeodore/DtekParser/actions/runs/<run id>`.

CPU per read is in Workers Observability (`$workers.cpuTimeMs` of `dtek-edge`).

## Pausing and removing it

To pause, add a plain-text variable `PAUSED` = `1`: the cron starts no reader and watches no power,
a reader at work is told to stop, and nothing queued is sent. Remove the variable to start again.

To stop only the messages, set `MODE` to `off`: the worker keeps taking the pushes and reading while
the home service is away, but never takes a source over or watches the power (claims then always
answer that it did not). Removing `EDGE_URL`
and `EDGE_KEY` from the home `.env` stops the pushes; the worker, unless `MODE` is `off`, would then
take both sources over after 5 minutes, so set `MODE=off` first.

To remove everything, delete the Workers `dtek-edge` (with its Durable Object namespace) and
`dtek-brain`, the D1 database `dtek-edge` (`npx wrangler delete` and
`npx wrangler d1 delete dtek-edge`), and `EDGE_URL`/`EDGE_KEY` from the home `.env`. D1's `home`
table holds the bots' tokens from the pushes (and `kv` a Deye token): the database goes with them.

## The rename (04.11.2026)

`dtek-watch-test` was renamed in place (`PATCH /workers/workers/<id>` with the new name): the
Worker's id, its Durable Object namespace with all its storage (cookies, the last push, the turn,
the outbox), the cron and the secrets stayed; only the `workers.dev` address changed. The
namespace keeps its old name, `dtek-watch-test_Watcher`. The D1 database cannot be renamed, so
`dtek-edge` is a copy that the binding now points to.

Until the home service's `EDGE_URL` could be changed (the lab was off), a Worker named
`dtek-watch-test` stayed at the old address and forwarded every request to `dtek-edge`. On
05.11.2026 the forwarder and the old D1 database were deleted, and `EDGE_URL` became
`https://dtek-edge.maksymchuk-vladimir.workers.dev`. A home service that cannot reach this
worker cannot claim the sources back, so both would message the chats: keep `EDGE_URL` right.

To update dtek-brain after a change in the app modules it uses: `python edge/bundle.py out.json`,
then upload every file in it as a `text/x-python` module with `main_module` `worker.py` and the
flags `python_workers` and `disable_python_external_sdk`, before worker.js if both change.
