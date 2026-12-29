---
paths:
  - "edge/**"
  - ".github/workflows/**"
  - "app/edge.py"
  - "app/brain.py"
  - "tools/cloudflare.py"
  - "tests/test_edge.py"
  - "tests/test_reader.py"
---
# The reserve: `edge/` on Cloudflare

It stands in for dtek-service while home is down. While home pushes, it keeps the pushes in D1; a Durable Object
wakes only for the reader's check reads and for a stand-in page open here. When a source's good pushes stop for
5 min it takes over DTEK news for that source; power gone/back follows once neither a push nor a sign of life has
come for 5 min. Same chats, bots and wording as home. While home does not answer it also serves the mini app
page. Home claims a source back before its next detection, so nothing is sent twice.

## Pieces
- `dtek-edge` (`edge/worker.js`, with `app/static/page.html` as a Text module): a cron every minute. While home
  is alive it reads D1, and at :17 UTC it may start the reader's 6-hourly check, read VRM and Deye
  (`power_check`) and refresh the sun forecast. The routes `schedule.comeodore.services/kem` and `/krem` carry
  the page only; home's endpoints and `POST /reader` are on workers.dev.
- `Watcher` Durable Object, one per source: the reserve's turn and baseline, the outbox, and the open stand-in
  page sockets (hibernating). Its namespace is named `dtek-watch-test_Watcher`: it is the live one.
- `dtek-brain` (Python worker, service binding `BRAIN`): runs `app/brain.py` and every app module it imports,
  packed by `edge/bundle.py` (the import rule: `server.md`). It holds what a read lacks as home does (`hold`):
  the news from the turn's own baseline, the page and the power messages from the one home pushed.
- Reader: DTEK refuses Cloudflare's addresses, so the cron dispatches `.github/workflows/dtek-read.yml`
  (`edge/reader.py` on `app/dtek/client.py`, Playwright). The reader takes its orders from `POST /reader` and
  brings its reads back there, proving itself with the run's OIDC token, so GitHub holds no secret. It reads
  every 5 min while a source is wanted and stops when none is, after 2 h, or at the first refused read (then
  backs off). A check run reads each source once every 6 h, and after a push that touches the reader's files.
- Home's side is `app/edge.py`: a push after each good cycle, `alive` after a failed one, the claim back.

## Deploy and check
- `tools/cloudflare.py brain show|upload|settings` and `tools/cloudflare.py edge show|upload`. An upload replaces
  code only. Vars, secrets, bindings, cron, routes and the brain's flags are changed by hand (API or dashboard)
  and recorded in `edge/wrangler.jsonc`; nothing applies that file.
- The brain's `kyiv_tzif.py` is built from the local tzdata: on another machine `show` may say it differs.
- `worker.js` has no tests: try a change in miniflare 4 under `node:22-slim`. After a reader change, push and
  check the push-started run and D1 `runs`.
- `edge/schema.sql` is the D1 schema: change the live database by hand to match it.

## What it did: D1 `dtek-edge` (SELECT only)
- `runs`: one row per read (`ok`, `http`, `mode`, `events`, `queued`, `error`, `colo` = `github:<run id>`).
  The `error` of a read that failed after 25 s or more also describes the page the browser had then.
- `home`: the last push per source. Its `body` holds the bot tokens: never select it whole.
- `edge`: `since` (the reserve has the turn), `read` (its last good read), `power`, `power_from`, `page_at`.
- `kv`: `reader` (`error` = a dispatch failed), `power_check`, `victron`, `deye`, `grid_day`, `sun`, `vrm_site`,
  `open_<source>`. `deye_token` is a secret.
- What the reserve could not do comes back to home as `troubles` and shows as `/metrics` check `reserve`.

## Invariants
- Workers Free limits are per account and shared with another project whose Durable Object uses most of the
  day's 13,000 GB-s; going over stops both until the UTC day turns. So nothing new may wake or hold a Durable
  Object while home is alive: no DO call from the push or cron path, no timer left running (`within`, never
  `AbortSignal.timeout`). The only exceptions are a page served from here and the reader's check reads.
- 10 ms of CPU per invocation: a read goes to `dtek-brain` only when it changed or a notice's end is being
  confirmed, page data is held 20 s, and messages go 3 per alarm.
- Never hand home's DTEK cookies or session to a runner or any other address: DTEK may ban the home address.
  One browser session per run; stop at the first refusal.
- The reader prints only whether it read and an error's name, never an address or an error's text: its log is
  public.
- One side messages a source at a time. `EDGE_URL` must be the workers.dev URL and reachable from home.
- To stop messages set var `MODE=off`; to stop everything, `PAUSED=1`. Set `MODE=off` before removing
  `EDGE_URL` / `EDGE_KEY` at home, or the reserve takes over within 5 min. Normal is `MODE=live`. `MODE=test`
  does what live does and also reads DTEK from GitHub non-stop, only logging the news while home is in charge:
  it wakes the Watchers every 5 min, so short trials only.
- Kept in step by hand between the worker and home: the 5-min lease against home's 3-min claim (a test checks
  it), the TTLs (news 15 min, power 6 h), the minimum grid voltage, the tariff hours, the Deye token's holder
  (`DEYE_HOLDER` against `DEYE_BATTERIES_SOURCE`), the workers.dev URL (`page.html`, `dtek-read.yml`, `.env`),
  the repo id and name (`READER_CLAIMS`, `GITHUB_API`).
- Secrets that exist only in Cloudflare: `GITHUB_TOKEN` (fine-grained, this repo, Actions read/write; expires
  yearly, and only the owner can make a new one, in GitHub's web UI), `VRM_TOKEN` and `DEYE_DEVICE_SN` (krem's
  inverter serial; home finds the inverter by `DEYE_STATION_ID`). `EDGE_KEY`, the address parts, the Deye
  credentials and `DEYE_BATTERIES` are copies of `.env` values: change both sides together. A Deye secret that
  is missing or malformed comes back as a power trouble of the house it concerns (kem for `DEYE_BATTERIES`,
  krem for `DEYE_DEVICE_SN`), naming the secret.
- The reserve reads DTEK itself: no third-party schedule sources (the owner's decision).
