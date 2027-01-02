---
paths:
  - "app/static/**"
---
# Client: the mini app page (`app/static/page.html`)

The Telegram mini app of every source: one file (HTML, CSS, JS, embedded font; only Telegram's own script comes
from outside). The server serves
it from `webapp` in `app/api.py` (`/` = the port's source, `/<source>` on any port). The reserve serves the same
file from `standIn` in `edge/worker.js` at `https://schedule.comeodore.services/<source>` while home does not
answer. Both write the source name into the one `data-source=""` and send no-store headers. The page draws only
the cards its data has: kem the emergency shutdowns (`emergency`) and the batteries row (`batteries`), krem the
energy card (`inverter`).

## Structure
- `show(data, {byHand, returned})` renders everything in its newest state (`renderNow`, `renderEmergency`,
  `renderPacks`, `renderEnergy`, `renderNotices`, `renderDays`), then decides what moves. `tick` re-renders every minute:
  countdowns and the present-minute mark go by the clock.
- First card: headline = `power.state` (the real sensor), tag = `power.verdict`, then since when; without `power`,
  DTEK's word (`outage`). `nextStep` takes the next switch from today's and tomorrow's slots (one line only, not
  while suspended), else from DTEK's notice. The `outage_updated` time with its arrow is the manual re-ask.
- Days: today and tomorrow are derived from the phone's Kyiv clock (`nowFor`, `daysNow`), not from `is_today`.
  Each line is two 12-hour rows: `drawRow` builds a row once per schedule; `placeDay` lays every row (`lay`:
  widths and hours from the schedule, the width in px and the running stretch), then places it at the minute
  (`placeRow`). Rows are laid again at every render, once the font is in and, quietly, whenever the days' width
  changes.
- Under the days, last on the page: the reserve line (`#reserve`), shown while the payload's `reserve` is true. It
  is no card but opens, comes and goes as one (`visibleCards`, `slideCard`).

## Data
- WebSocket `/api/v1/live?source=<s>` on the page's own host (`app/live.py`): the first message is the whole of
  `/api/v1/schedule` (`page_payload` in `app/page.py`), later ones only the top-level keys that changed; the page
  merges them. A message with only `batteries` (every 2 s) re-renders that row alone. The page pings every 15 s;
  no first message within 8 s, or 35 s of silence, counts as down.
- On the pages host only, when home fails: the reserve's socket `wss://<workers.dev host>/page/<s>` (full data in
  every message, at least once a minute), else a plain `GET` of the same URL every 60 s. Every reconnect tries
  home first.
- The page calls nothing else and sends no Telegram initData. Either side may be older than the page: tolerate
  missing and null fields.

## Design rules (the owner's)
- The first card is the status: one flat solid fill, green or red, white text, the same in both themes, no
  gradients. Its layout is fixed: headline + tag, since; divider; next step; divider; DTEK's notice; DTEK's update
  time with the refresh arrow in the bottom-right corner. A DTEK notice beside "power left today" is intended.
  Do not propose merging these.
- Real power first, DTEK second. The page never says where its data comes from (home or reserve), but for the one
  small grey line at the very bottom, "Працює через резервний Cloudflare Worker". It goes by the payload's
  `reserve` alone, never by the socket the page is on: home sends true too while it shows the reserve's read of
  DTEK.
- DTEK's update time in the first card is all the page says about the data's age: no notice of outdated data.
- Chart: power is a green capsule with its length inside and its hours under it; an outage is a thin line broken
  by its length. A row's width is shared by its pieces in proportion to their time, but every piece holds its
  number (an outage also 8 px of line on either side) and a longer piece is never narrower than a shorter one of
  its kind; a row too tight for that first shortens the outages' line, down to none, then takes the numbers of
  its shortest pieces, all of one kind and length at once, which stay small and bare. On today's card the piece
  of the present minute also holds its number beside the mark wherever the mark is in it (two numbers and the
  mark's gaps, a width of its own that longer pieces do not follow); the stubs and the other numbers go for that
  only where it then fits, else it gives that up first. The present-minute mark, the dimmed past and the numbers
  stepping aside follow the pieces, time running evenly within each; the widths change only when a stretch ends,
  sliding like the mark, and nothing else moves with the minute. The past is dimmed but keeps its numbers; the
  running stretch shows its length; numbers step aside from the mark to its roomier side and hide only where the
  row could not make that room. Hours sit under the middle of their capsule, moved apart just enough to keep
  8 px between them, in order, inside the row and each over its own capsule; a row that cannot hold them all
  drops the hours of its shortest stretches first, those of the running or next power stretch last. Each piece
  of a stretch cut by noon carries the stretch's numbers where its row leaves them. A row that is one unbroken
  stretch already shown in the other row is not drawn, at any hour, and the other row stands for the whole day:
  its piece of that stretch counts with the stretch's whole time, and the mark runs through it all day. When
  both rows are the one stretch, the first stays. No loose axis numbers.
- Under the chart of a day with one line, in small grey text: on today's card, not while suspended, the power still
  to come ("Ще 3г зі світлом"); then on every such day, suspended too, the day's totals by the schedule, the hours
  with power green and without red ("За день: 7,5г зі світлом · 16,5г без"). A zero part is left out and the
  other said in full ("За день: 24г без світла").
- Motion only says that something changed: nothing loops. The page opens as one picture fading in at once in
  400 ms — no staggered cards, no growing capsules, nothing arriving on its own. The power switching is the one
  big moment (colour through dark grey, words swap, one haptic tap). A hidden page or reduced motion moves nothing.
- Emergency shutdowns in Kyiv: a low card of its own right under the first one, in the words of the bot's message. It
  is a dated fact, DTEK's last post that spoke of them, and never says that they last. It goes when the data drops it,
  or at its `until` by the page's own clock. The address's notice in the first card is another thing: both may show.
  The page does not say which of the named parts is the house's.
- kem batteries: Home (Victron) first, then the Deye ones; each battery's flow to the watt with its sign, coloured
  only from 50 W (green in, red out); the grid voltage with a green dot after "Home" only while the grid is seen.
- krem energy card: rings for the grid (night/day share), the sun (against its forecast) and the battery, wires
  to Home; the battery red while discharging, green while charging, orange at 20% and below; today's kWh as one
  line at the bottom. A TOU table on this page is to be designed from scratch, as the last thing.
- Typeface: the embedded 'Kem Zen Hei', one weight declared for 100-900, digits equally wide: set no font-weight
  and no tabular figures. It has no minus sign: negatives take '–'.

## Checking a change
- No test runs the JS. `tests/test_config_api.py` checks the served page, the single `data-source=""`, that every
  `/api/v1/…` or `workers.dev/page/…` string in the file (comments too) ends with `${SOURCE}`, and that the worker
  imports this file.
- Preview before the owner accepts: the `dtek-service` image has Playwright with Chromium. Serve the file with
  `data-source` written, answer `/api/v1/live` with `page.route_web_socket` from a real
  `GET /api/v1/schedule?source=<s>`, and screenshot at phone width and about 600 px tall (the `max-height: 720px`
  rules must keep the first card and today unscrolled). Outside Telegram the theme is the dark fallback; set the
  `--tg-theme-*` variables for light.
- The owner judges the page in Telegram Desktop on Windows at 100% scale: text renders differently there than in
  a Linux screenshot.

## Gotchas
- `dtek-edge` bundles this file as a Text module: after a change upload it (`tools/cloudflare.py edge upload`),
  or the reserve serves the old page.
- No caching anywhere (no-store, no storage, no service worker), so no version in the URL; a mini app already
  open keeps its old code until reopened.
- Hosts are hard-coded: the pages host in `RESERVE` here and in `PAGES_HOST` and the socket's Origin check in
  `worker.js`; the routes `/kem` and `/krem` in `edge/wrangler.jsonc`. On any other host there is no reserve.
- New glyphs need a new font subset: `pyftsubset wqy-zenhei.ttc --font-number=0 --flavor=woff2
  --layout-features='*' --unicodes=U+0020-007E,U+00A0,U+00B7,U+0400-045F,U+0490-0491,U+2013,U+2014,U+2019,U+2022,U+2026,U+2116,U+2212`
  (Debian `fonts-wqy-zenhei`), then set its `gasp` table to version 1 `{65535: 15}` with fontTools: with version 0
  Chromium on Windows leaves text of 20 px and below grainy.
- Some WebViews call themselves hidden all the time: `away` is set only by a `visibilitychange` seen. The zone is
  named `Europe/Kiev`: Chromium before 106 throws on `Europe/Kyiv`.
