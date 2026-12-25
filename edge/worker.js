// dtek-edge: the reserve of dtek-service. While the home service is away it has the DTEK schedules read and messages
// that service's chats in its place.
//
// Who reads DTEK: a real browser on a GitHub runner (the reader: .github/workflows/dtek-read.yml, edge/reader.py),
// since Incapsula refuses this Worker's own requests (every one from 16.12.2026 on; until 25.12.2026 the reading was
// done here). The cron starts it with GITHUB_TOKEN; it asks POST /reader what to read, reads, brings the reads to
// POST /reader and is told there when to read next or to stop. It proves who it is with GitHub's own signed token
// (readerClaims), so GitHub keeps neither a key nor the addresses. The repo and its Actions logs are public: the
// reader prints no address and nothing of the house.
//
// While the home service is alive this side does nothing but note what it is told, and wakes no Durable Object
// (05.11.2026): the account's free Durable Object time and requests are shared with airdanger, whose Poller alone
// takes ~83% of the time, and running out of them on 04.11.2026 took airdanger down for 75 minutes. So:
// - the home service's pushes (POST /home/<source>, app/edge.py) go to D1 (`home`): one after each good cycle, a
//   sign of life (`alive`) after a failed one, each with the power state it holds there;
// - a cron, every minute, reads D1 only, and does more only for a source the home service has gone quiet on;
// - the mini app pages it stands in for are built from D1 too, never from an object.
//
// The turns with the home service (its side is app/edge.py):
// - DTEK's news (schedules, outage notices). With MODE=live or test, once a source's last good push is LEASE_MIN old
//   the cron starts the reader, which reads DTEK every 5 minutes from then on; the source's object (`Watcher`) takes the
//   source over with the first read it is brought and sends each through dtek-brain (the home service's own detector
//   and texts, brain.py) from the last pushed baseline, to the same chats through the same bot. A home service that
//   is back claims the source (POST /claim/<source>) before it detects anything and gets the baseline the reserve
//   went on with, so nothing is sent twice; the reader is told to stop at its next call. While in charge the reserve
//   also sends today's and tomorrow's schedules as they are whenever the chats have not seen them yet (taking over,
//   schedules applying again, tomorrow published with no outages), since the mini app that otherwise shows them is
//   down with the home service; what the chats were shown is kept apart from the turn (`shown`).
// - The power gone or back. The home service sends these while it is alive. Once it has not been heard from at all
//   for LEASE_MIN (neither a push nor a sign of life), the cron watches the power at each address itself, with no
//   Durable Object: kem's Victron from VRM every minute, krem's Deye inverter every 90 s (each cron that is 90 s past
//   the last call), going on from the state the home service last pushed. A change is judged and worded by
//   dtek-brain as at home (`power`) and queued in the source's object, which sends it. A home service that starts
//   claims the power back first (POST /claim/<source> with {power: true}) and goes on from the state left here.
// MODE=test does all that MODE=live does, and tries the reserve's reading out besides: DTEK is read all the time, and
// while the home service is in charge the reads go through dtek-brain from a baseline of their own (the shadow) and
// the news to TEST_CHAT_ID alone, marked. Any other MODE only reads while the home service is away.
//
// The mini apps' pages (schedule.comeodore.services/<source>, Cloudflare Tunnel to the home service) are routed
// through here, the page alone: its requests for data go straight to the home service and cost nothing here. A page
// goes on to the home service as before; only when that does not answer (the tunnel or the service down) the same
// page (app/static/<source>.html) comes from here, and, finding the home server down, asks GET /page/<source> here
// for data dtek-brain builds from the reader's last read (in D1): for kem with the Victron as VRM has it and the
// building's Deye inverters, for krem the inverter diagram, with today's grid by tariff and the sun forecast from
// the home service's last push (and the tariff hours noted here since). A page served here also has the cron and
// the reader read for it for PAGE_WANTED_MS, in case the home service is alive and only the tunnel is down.
//
// Budget on Workers Free (see README.md): while the home service is alive, no Durable Object time or requests at
// all; ~2,900 Worker requests and D1 writes a day for the pushes and 1,440 cron runs. While it is away: the
// reader's call every 5 minutes, a read per source in its object (well under a second each), the VRM and Deye calls
// in the cron.

import { DurableObject } from "cloudflare:workers";
// Served as the mini apps while the home service is away (Text modules).
import KEM_HTML from "../app/static/kem.html";
import KREM_HTML from "../app/static/krem.html";

// html: the source's mini app, stood in for while the home service is away; victron: its page shows the home's
// Victron; deye: the building's inverters its page shows (DEYE_BATTERIES at home), by name and serial; inverter:
// the serial of the inverter its diagram shows (krem); power: what says whether the address has power, for
// the messages that it is gone or back.
const SOURCES = {
  kem: {
    site: "https://www.dtek-kem.com.ua",
    html: KEM_HTML,
    victron: true,
    power: "victron",
    deye: [
      ["elevator", "2407244424"],
      ["water", "2407244735"],
    ],
  },
  krem: {
    site: "https://www.dtek-krem.com.ua",
    html: KREM_HTML,
    inverter: "2511090098",
    power: "inverter",
  },
};
// The Deye inverters a source's page shows, and all of them, read together in one call.
const deyeDevices = (source) => [
  ...(SOURCES[source].deye || []).map(([, sn]) => sn),
  ...(SOURCES[source].inverter ? [SOURCES[source].inverter] : []),
];
const ALL_DEYE = Object.keys(SOURCES).flatMap(deyeDevices);
// Its push carries the home service's Deye token (with DEYE_BATTERIES_SOURCE's baseline).
const DEYE_HOLDER = "kem";
// The host of the mini apps, each at /<source>.
const PAGES_HOST = "schedule.comeodore.services";
// The source whose page a request is for; undefined when it is for none.
const pageSource = ({ hostname, pathname }) =>
  hostname === PAGES_HOST ? Object.keys(SOURCES).find((name) => pathname === `/${name}`) : undefined;
const WATCHED = ["kem", "krem"];
// What Cloudflare answers for a tunnel or origin that is down: 530 is error 1033, no tunnel connected.
const ORIGIN_DOWN = new Set([502, 503, 504, 520, 521, 522, 523, 524, 530]);
const ORIGIN_TIMEOUT_MS = 8 * 1000;
// The page asks for its data once a minute while the answers carry `reserve`; one dtek-brain call serves it this long.
const PAGE_CACHE_MS = 20 * 1000;
// A page served here has the cron and the reader read for it this long, and marks itself at most this often.
const PAGE_WANTED_MS = 10 * 60 * 1000;
const PAGE_MARK_MS = 60 * 1000;
const NO_CACHE = { "cache-control": "no-cache, no-store, must-revalidate" };
// The page's data per source, held in this isolate for PAGE_CACHE_MS.
const PAGE_HELD = new Map();
// The home service pushes every minute; this long without a push and the reserve takes the source over. It
// was 10 until 02.11.2026, which with a read every 5 minutes left news up to 15 minutes late. The same lease,
// counted from any sign of life, holds for the power.
const LEASE_MIN = 5;
const LEASE_MS = LEASE_MIN * 60 * 1000;
// A claim goes to the object only once the pushes are this close to the lease (or the reserve has the turn): before
// that it cannot have taken the source over.
const CLAIM_MARGIN_MS = 60 * 1000;
// An alarm this long past never fired: the account's Durable Objects were refused when it was due (04.11.2026).
const ALARM_LATE_MS = 2 * 60 * 1000;
// VRM: the GX logs once a minute; a reading older than POWER_FRESH_MS says nothing about the power now.
const VRM_URL = "https://vrmapi.victronenergy.com/v2";
const VRM_TIMEOUT_MS = 15 * 1000;
const POWER_FRESH_MS = 10 * 60 * 1000;
// Two VRM reads at most this far apart are unbroken: a grid that differs between them changed at the later log.
const VRM_UNBROKEN_MS = 3 * 60 * 1000;
// Deye: the logger uploads every ~72 s, and Deye counts calls (the home service makes ~43k of the 100k a month).
const DEYE_EVERY_MS = 90 * 1000;
const DEYE_TIMEOUT_MS = 10 * 1000;
// As DEYE_BASE_URL and DEYE_MIN_GRID_VOLTAGE at home.
const DEYE_BASE_URL = "https://eu1-developer.deyecloud.com";
const DEYE_MIN_GRID_V = 100;
// Deye's tokens live 60 days; one of its own is renewed a day before that.
const DEYE_TOKEN_MARGIN_MS = 24 * 3600 * 1000;
// As MESSAGE_TTL at home, where power messages keep 6 h.
const POWER_TTL_MIN = 6 * 60;
// Minutes between two reads of the reader.
const INTERVAL_MIN = 5;
// As EVENT_TTL at home: news not delivered by then is dropped rather than sent stale.
const MESSAGE_TTL_MIN = 15;
// Messages sent per run, each a subrequest of its own.
const SEND_PER_RUN = 3;
// Where each turn keeps the days the chats were shown as they are (dtek-brain's `shown`).
const SHOWN = { reserve: "shown", shadow: "shadow_shown" };
// What the object kept before 05.11.2026 and, while it read DTEK itself, before 25.12.2026; dropped once (`layout`).
const OBSOLETE = [
  "home", "power", "next_power", "deye_token", "house", "house_ts", "read_at",
  "cookies", "fact", "names", "strikes", "next_read", "trace_at",
];
const LAYOUT = 3;
// Asked for Eastern Europe; the kem object was still placed in Frankfurt. It stays there either way.
const LOCATION_HINT = "eeur";
const TELEGRAM_TIMEOUT_MS = 10 * 1000;
const KEEP_DAYS = 30;
// The reader's workflow, and what GitHub's signed token must say of the run that calls POST /reader.
const GITHUB_API = "https://api.github.com/repos/Comeodore/DtekParser/actions/workflows/dtek-read.yml/dispatches";
const GITHUB_TIMEOUT_MS = 10 * 1000;
const READER_ISSUER = "https://token.actions.githubusercontent.com";
const READER_CLAIMS = {
  iss: READER_ISSUER,
  aud: "dtek-edge",
  repository_id: "1124390949",
  ref: "refs/heads/main",
  workflow_ref: "Comeodore/DtekParser/.github/workflows/dtek-read.yml@refs/heads/main",
};
// GitHub's signing keys by id, held in this isolate; an unknown id has them fetched anew at most this often.
const READER_KEYS = { at: 0, byId: new Map() };
const READER_KEYS_MS = 60 * 1000;
// A runner is up and calls within a minute; one not heard from this long after its start is started again.
const READER_START_MS = 4 * 60 * 1000;
// A round over both sites with every timeout run out takes under 5 minutes.
const READER_ROUND_MS = 6 * 60 * 1000;
// One run reads this long at most, then the next begins (GitHub ends a job after 6 hours).
const READER_MAX_MS = 2 * 3600 * 1000;
// With the home service alive, one read of both every 6 hours at this minute shows that the reserve still can.
const CHECK_EVERY_H = 6;
const CHECK_MINUTE = 17;
// Minutes without a reader after a round that failed, longer while they go on. The next runs on another address.
const BACKOFF_MIN = [5, 5, 8, 15];

function modeOf(env) {
  return env.MODE === "live" || env.MODE === "test" ? env.MODE : "off";
}

function address(env, source) {
  return source === "kem"
    ? { city: null, street: env.KEM_STREET, building: env.KEM_BUILDING }
    : { city: env.KREM_SETTLEMENT, street: env.KREM_STREET, building: env.KREM_BUILDING };
}

const iso = (ms) => (ms ? new Date(ms).toISOString() : "never");

function json(text) {
  try {
    return text ? JSON.parse(text) : null;
  } catch {
    return null;
  }
}

// D1 holds what the stateless side needs, so that nothing wakes an object while the home service is alive:
// `home` the home service's last push per source (at: the last good one, alive_at: the last of any kind), `edge` the
// reserve's own per source (since: it has DTEK's news since then; read: the reader's last good read; power,
// power_from: the power as judged here, and since when it is watched here; page_at: a page last served), and `kv`
// the Victron and Deye readings, Deye's token and the reader's state (`reader`, see startReader).
function parseHome(row) {
  if (!row) return null;
  return { at: row.at ?? null, alive_at: row.alive_at ?? null, body: json(row.body) || {} };
}

async function rowsFor(env, source) {
  const [home, edge] = await env.DB.batch([
    env.DB.prepare("SELECT at, alive_at, body FROM home WHERE source = ?").bind(source),
    env.DB.prepare("SELECT * FROM edge WHERE source = ?").bind(source),
  ]);
  return { home: parseHome(home.results[0]), edge: edge.results[0] || {} };
}

async function allRows(env) {
  const [homes, edges, kv] = await env.DB.batch([
    env.DB.prepare("SELECT source, at, alive_at, body FROM home"),
    env.DB.prepare("SELECT * FROM edge"),
    env.DB.prepare("SELECT name, value FROM kv"),
  ]);
  return {
    homes: Object.fromEntries(homes.results.map((row) => [row.source, parseHome(row)])),
    edges: Object.fromEntries(edges.results.map((row) => [row.source, row])),
    kv: Object.fromEntries(kv.results.map((row) => [row.name, json(row.value)])),
  };
}

// Sets these columns of a source's `edge` row, adding the row if need be; a statement for .run() or a batch.
function setEdge(env, source, fields) {
  const columns = Object.keys(fields);
  return env.DB.prepare(
    `INSERT INTO edge (source, ${columns.join(", ")}) VALUES (?${", ?".repeat(columns.length)}) ` +
      `ON CONFLICT (source) DO UPDATE SET ${columns.map((c) => `${c} = excluded.${c}`).join(", ")}`,
  ).bind(source, ...columns.map((c) => fields[c] ?? null));
}

function putKv(env, name, value, now) {
  return env.DB.prepare(
    "INSERT INTO kv (name, value, at) VALUES (?, ?, ?) ON CONFLICT (name) DO UPDATE SET value = excluded.value, at = excluded.at",
  ).bind(name, JSON.stringify(value), now);
}

const pageWanted = (edge, now) => Boolean(edge?.page_at && now - edge.page_at < PAGE_WANTED_MS);

// Whether DTEK must be read for a source: always with MODE=test; otherwise while the reserve has the turn, while
// the home service has pushed no good cycle for the lease, and while a page served here is wanted. A home service
// never heard from (no `home` row: a new D1, as at the deploy of 05.11.2026) is not taken for one away. Never while
// PAUSED.
function readsWanted(env, home, edge, now) {
  if (env.PAUSED === "1") return false;
  if (modeOf(env) === "test" || edge.since) return true;
  if (home?.at && now - home.at >= LEASE_MS) return true;
  // A page served here while the home service pushes (only the tunnel down): its pushed snapshot is the page's
  // (pageBody), so DTEK need not be read for it.
  return pageWanted(edge, now) && !home?.body?.snapshot;
}

// Whether what the home service pushed of its own readings (`victron`, `deye_items`) is new enough for a page served
// here, so the cron need not read VRM or Deye for it.
function pushedFresh(home, key, now) {
  const body = home?.body || {};
  if (key === "victron") {
    const at = body.victron?.grid_at || body.victron?.battery_at;
    return Boolean(at && now - at < POWER_FRESH_MS);
  }
  const items = body.deye_items || [];
  return items.length > 0 && items.every((item) => now - Number(item.collectionTime) * 1000 < POWER_FRESH_MS);
}

// Runs `fn(signal)` with a deadline. Not AbortSignal.timeout: its timer runs on after the answer
// came and keeps the Durable Object awake, and billed, until it fires (15 s a read on 02.11.2026).
async function within(ms, fn) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new Error(`timed out after ${ms} ms`)), ms);
  try {
    return await fn(controller.signal);
  } finally {
    clearTimeout(timer);
  }
}

// One message through the Bot API, as the home service's TelegramGateway sends it. The token is in the URL, so
// errors are reported without it.
async function telegram(token, chat, text) {
  try {
    return await within(TELEGRAM_TIMEOUT_MS, async (signal) => {
      const response = await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ chat_id: chat, text, parse_mode: "HTML" }),
        signal,
      });
      const data = await response.json().catch(() => ({}));
      if (data.ok) return { ok: true };
      const error = `HTTP ${response.status}: ${String(data.description || "").slice(0, 120)}`;
      if (response.status === 429) return { error, retryAfter: data.parameters?.retry_after ?? 30 };
      // Blocked, chat gone, bad text: asking again changes nothing.
      if (response.status === 400 || response.status === 403) return { error, permanent: true };
      return { error };
    });
  } catch (e) {
    return { error: String(e.name || "Error") + ": " + String(e.message || e).replace(token, "<token>").slice(0, 120) };
  }
}

const KYIV_DATE = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Kyiv" });

// A day gone from the answer or an outage notice gone is reported only once it stays gone for a few reads, so
// the reads in between must reach dtek-brain even when nothing else changed.
function confirming(baseline) {
  return Object.keys(baseline?.absent || {}).length > 0 || (baseline?.clear_streak || 0) > 0;
}

// Earliest moment a queued message may be sent, or null when none is queued.
function nextSend(outbox, now) {
  if (!outbox || !outbox.length) return null;
  return Math.min(...outbox.map((item) => Math.max(item.next || 0, now)));
}

// GitHub's token of a run of the reader (its claims), or null for anything else.
async function readerClaims(request, now) {
  const [, head, body, signature] = (request.headers.get("authorization") || "").match(/^Bearer ([\w-]+)\.([\w-]+)\.([\w-]+)$/) || [];
  if (!head) return null;
  try {
    const key = await readerKey(json(new TextDecoder().decode(fromBase64url(head)))?.kid, now);
    const signed = new TextEncoder().encode(`${head}.${body}`);
    if (!key || !(await crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, fromBase64url(signature), signed))) return null;
    const claims = json(new TextDecoder().decode(fromBase64url(body)));
    const right = Object.entries(READER_CLAIMS).every(([name, value]) => claims[name] === value);
    return right && claims.exp * 1000 > now ? claims : null;
  } catch (e) {
    console.warn(`reader: token not checked: ${e}`);
    return null;
  }
}

const fromBase64url = (text) =>
  Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), (char) => char.charCodeAt(0));

async function readerKey(id, now) {
  if (!READER_KEYS.byId.has(id) && now - READER_KEYS.at >= READER_KEYS_MS) {
    const { keys } = await within(GITHUB_TIMEOUT_MS, async (signal) =>
      (await fetch(`${READER_ISSUER}/.well-known/jwks`, { signal })).json(),
    );
    const algorithm = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" };
    READER_KEYS.byId = new Map(
      await Promise.all(
        keys
          .filter((jwk) => jwk.kty === "RSA")
          .map(async (jwk) => [jwk.kid, await crypto.subtle.importKey("jwk", jwk, algorithm, false, ["verify"])]),
      ),
    );
    READER_KEYS.at = now;
  }
  return READER_KEYS.byId.get(id);
}

// Starts the reader. `kv.reader`: busy_until: no other is started before then; run, began: the run last heard from,
// and since when; strikes: rounds failed in a row.
async function startReader(env, reader, now) {
  let error = env.GITHUB_TOKEN ? null : "GITHUB_TOKEN is not set";
  if (!error) {
    try {
      const response = await within(GITHUB_TIMEOUT_MS, (signal) =>
        fetch(GITHUB_API, {
          method: "POST",
          headers: {
            authorization: `Bearer ${env.GITHUB_TOKEN}`,
            accept: "application/vnd.github+json",
            "x-github-api-version": "2022-11-28",
            "user-agent": "dtek-edge",
          },
          body: JSON.stringify({ ref: "main" }),
          signal,
        }),
      );
      const text = await response.text();
      if (!response.ok) error = `HTTP ${response.status}: ${text.slice(0, 120)}`;
    } catch (e) {
      error = String(e).slice(0, 120);
    }
  }
  if (error) console.error(`reader: not started: ${error}`);
  await putKv(env, "reader", { ...reader, busy_until: now + READER_START_MS, error }, now).run();
}

// POST /reader. A run's first call, with no reads, is told what to read: the sources wanted, or all of them when none
// is (a check). Each later one brings a round of reads and is told when to read again (`next_s`), or to stop (null):
// when nothing is wanted any more, after READER_MAX_MS, or once a read failed. Whoever is refused does not ask again:
// the next reader comes later, from another address.
async function readerCall(env, run, body, now) {
  const reads = (body.reads || []).filter((read) => WATCHED.includes(read.source));
  for (const read of reads) await watcher(env, read.source).accept(read.source, read, run);
  const { homes, edges, kv } = await allRows(env);
  const wanted = WATCHED.filter((source) => readsWanted(env, homes[source], edges[source] || {}, now));
  const reader = { run, began: kv.reader?.run === run ? kv.reader.began : now, strikes: kv.reader?.strikes || 0 };
  let next = null;
  let busy = 0;
  if (env.PAUSED === "1") {
    // Nothing is read.
  } else if (!reads.length) {
    next = 0;
  } else if (reads.some((read) => !read.ok)) {
    reader.strikes += 1;
    busy = BACKOFF_MIN[Math.min(reader.strikes, BACKOFF_MIN.length) - 1] * 60 * 1000;
  } else {
    reader.strikes = 0;
    if (wanted.length && now - reader.began < READER_MAX_MS) next = INTERVAL_MIN * 60 * 1000;
  }
  if (next) {
    // Read for a page while the home service is still in charge: the next read comes no later than its lease running
    // out, so that the takeover is not a whole interval late.
    for (const source of wanted) {
      const lease = (homes[source]?.at || 0) + LEASE_MS;
      if (!edges[source]?.since && lease > now) next = Math.min(next, lease + 2000 - now);
    }
  }
  if (next !== null) busy = next + READER_ROUND_MS;
  await putKv(env, "reader", { ...reader, busy_until: now + busy }, now).run();
  const sources = (wanted.length ? wanted : WATCHED).map((source) => ({
    source,
    url: `${SOURCES[source].site}/ua/shutdowns`,
    ...address(env, source),
  }));
  return next === null ? { next_s: null } : { next_s: Math.round(next / 1000), sources };
}

// One source, awake only while it takes a read from the reader or has messages to send. The reserve's turn, what the
// chats were shown and the messages live in its own storage.
export class Watcher extends DurableObject {
  mode() {
    return modeOf(this.env);
  }

  // Has the alarm send the queued messages, if there are any.
  async wakeToSend() {
    const at = nextSend(await this.ctx.storage.get("outbox"), Date.now() + 500);
    if (at === null) return;
    const alarm = await this.ctx.storage.getAlarm();
    if (alarm === null || alarm > at || alarm < Date.now() - ALARM_LATE_MS) await this.ctx.storage.setAlarm(at);
  }

  // POST /claim/<source>, passed on while this object may have the turn: the home service is back and about to
  // detect. If the reserve took the source over meanwhile, it hands over the baseline it went on with, and the home
  // service is in charge again.
  async claim(source) {
    const reserve = this.mode() !== "off" ? await this.ctx.storage.get("reserve") : null;
    if (!reserve) return { baseline: null };
    const now = Date.now();
    // Should the home service fail again before its next push, the reserve goes on from here, not from older.
    await this.env.DB.batch([
      this.env.DB.prepare(
        "UPDATE home SET at = ?, body = json_set(coalesce(body, '{}'), '$.baseline', json(?)) WHERE source = ?",
      ).bind(now, JSON.stringify(reserve.baseline), source),
      setEdge(this.env, source, { since: null }),
    ]);
    await this.ctx.storage.delete("reserve");
    console.warn(`${source}: claimed back; the reserve ran from ${iso(reserve.since)}, ${reserve.queued} messages`);
    return { baseline: reserve.baseline, since: reserve.since, queued: reserve.queued };
  }

  // The power messages the cron judged while the home service is away, sent in order with DTEK's news.
  async enqueue(source, items) {
    const outbox = (await this.ctx.storage.get("outbox")) || [];
    outbox.push(...items);
    await this.ctx.storage.put({ source, outbox });
    await this.wakeToSend();
    return { queued: items.length };
  }

  // POST /status/<source>: what this side knows, for checks; never a token.
  async status(source) {
    const got = await this.ctx.storage.get(["reserve", "shadow", "outbox", "fact_update", "shown", "shadow_shown"]);
    const { home, edge } = await rowsFor(this.env, source);
    const reader = await this.env.DB.prepare("SELECT value FROM kv WHERE name = 'reader'").first();
    const now = Date.now();
    const push = home?.body || {};
    const ago = (ms) => (ms ? Math.round((now - ms) / 1000) : null);
    const turn = (state) => state && { since: state.since, updated_at: state.updated_at, queued: state.queued };
    return {
      mode: this.mode(),
      home: home && {
        age_s: ago(home.at),
        heard_s: ago(home.alive_at),
        chats: (push.chat_ids || []).length,
        token: Boolean(push.token),
        lang: push.lang,
        notify_outages: push.notify_outages,
        days: (push.baseline?.days || []).map((d) => d.date),
        outage: Boolean(push.baseline?.outage),
        power: push.power || null,
        deye_token: Boolean(push.deye?.token),
      },
      reserve: turn(got.get("reserve")),
      reserve_since: edge.since || null,
      shadow: turn(got.get("shadow")),
      shown: (got.get("shown") || []).map((d) => d.date),
      shadow_shown: (got.get("shadow_shown") || []).map((d) => d.date),
      outbox: (got.get("outbox") || []).length,
      alarm: await this.ctx.storage.getAlarm(),
      reader: json(reader?.value),
      fact_update: got.get("fact_update") || null,
      read_at: json(edge.read)?.read_at || null,
      power: json(edge.power),
      power_watched_from: edge.power_from || null,
      page_at: edge.page_at || null,
    };
  }

  // POST /test/<source>, MODE=test only: the shadow begins anew from the home service's baseline, and
  // forgets what the home service has seen ("days", "outage" or "all") or the schedules it showed ("shown", also in "all"), so the reader's next read
  // reports it to TEST_CHAT_ID as news.
  async test(source, body) {
    if (this.mode() !== "test") return { error: "MODE is not test" };
    const { home } = await rowsFor(this.env, source);
    if (!home?.body?.baseline) return { error: "no push from the home service yet" };
    const baseline = structuredClone(home.body.baseline);
    if (body.forget === "days" || body.forget === "all") Object.assign(baseline, { days: [], absent: {} });
    if (body.forget === "outage" || body.forget === "all") Object.assign(baseline, { outage: null, clear_streak: 0 });
    const shown = body.forget === "shown" || body.forget === "all" ? [] : home.body.baseline.days || [];
    await this.ctx.storage.put({ source, shadow: { since: Date.now(), baseline, queued: 0 }, shadow_shown: shown });
    return { ok: true, forgot: body.forget || "nothing" };
  }

  // Messages get runs of their own: a read and a few messages in one could pass the 10 ms of CPU.
  async alarm() {
    const source = await this.ctx.storage.get("source");
    if (!source || this.env.PAUSED === "1") return;
    try {
      await this.send(source, (await rowsFor(this.env, source)).home);
    } catch (e) {
      console.error(`${source}: ${e}`);
      await this.ctx.storage.setAlarm(Date.now() + 60 * 1000);
      return;
    }
    await this.wakeToSend();
  }

  // One read of the reader (edge/reader.py): logged to D1, a good one kept there for the pages and the power messages.
  async accept(source, read, run) {
    const got = await this.ctx.storage.get(["fact_update", "layout"]);
    if (got.get("layout") !== LAYOUT) {
      await this.ctx.storage.delete(OBSOLETE);
      await this.ctx.storage.put("layout", LAYOUT);
    }
    const row = {
      at: read.at,
      source,
      interval: INTERVAL_MIN,
      ok: read.ok ? 1 : 0,
      refreshed: 0,
      challenged: read.http === 403 ? 1 : 0,
      http: read.http,
      iinfo: read.iinfo?.slice(0, 100),
      ms: read.ms,
      fact_changed: 0,
      error: read.error?.slice(0, 300),
      colo: `github:${run}`,
    };
    const writes = [];
    if (read.ok) {
      const { house } = read;
      const reason = String(house.sub_type || "").trim();
      const start = String(house.start_date || "").trim();
      const end = String(house.end_date || "").trim();
      Object.assign(row, {
        groups: (house.sub_type_reason || []).join(","),
        // Same test the site uses to show a notice instead of "no outage".
        outage: reason || start || end ? `${start}|${end}` : "",
        notice: reason ? `${house.type || ""}:${reason}`.slice(0, 120) : null,
        updated_ts: read.house_ts,
        fact_update: read.fact.update,
        fact_changed: read.fact.update !== got.get("fact_update") ? 1 : 0,
      });
      await this.ctx.storage.put({ source, fact_update: read.fact.update });
      Object.assign(row, await this.turn(source, read));
      const kept = { house, house_ts: read.house_ts, read_at: read.at, fact: read.fact, names: read.names };
      writes.push(setEdge(this.env, source, { read: JSON.stringify(kept) }));
    }
    const columns = Object.keys(row);
    writes.push(
      this.env.DB.prepare(`INSERT INTO runs (${columns.join(", ")}) VALUES (${columns.map(() => "?").join(", ")})`).bind(
        ...columns.map((c) => row[c] ?? null),
      ),
    );
    await this.env.DB.batch(writes);
    await this.wakeToSend();
  }

  // The reserve's part of a good read: nothing while the home service is in charge, or, with MODE=test, only the
  // shadow's news to TEST_CHAT_ID; otherwise the read goes through dtek-brain and its texts into the outbox. No claim gets in between, so a home service that comes back
  // sees the baseline of exactly what was queued. Returns what the run logs.
  async turn(source, { house, house_ts, fact, names, at: now }) {
    const { building } = address(this.env, source);
    const mode = this.mode();
    if (mode === "off") return { mode };
    return this.ctx.blockConcurrencyWhile(async () => {
      try {
        const { home, edge } = await rowsFor(this.env, source);
        const push = home?.body || {};
        if (!push.baseline) return { mode: "no push" };
        const homeAge = home.at ? Math.round((now - home.at) / 1000) : null;
        const got = await this.ctx.storage.get(["reserve", "shadow", "outbox", ...Object.values(SHOWN)]);
        const homeInCharge = homeAge !== null && homeAge < LEASE_MIN * 60;
        if (homeInCharge) {
          // It pushed without claiming (it could not reach here): from now on it is in charge again, from its own
          // baseline.
          if (got.get("reserve")) {
            await setEdge(this.env, source, { since: null }).run();
            await this.ctx.storage.delete("reserve");
            console.warn(`${source}: the home service pushed without claiming; the reserve stops`);
          }
          if (mode !== "test" || !this.env.TEST_CHAT_ID) return { mode: "home", home_age: homeAge };
        } else if (got.get("shadow")) {
          // It begins anew from the home service's baseline afterwards, not with what the reserve reports now.
          await this.ctx.storage.delete("shadow");
        }
        const key = homeInCharge ? "shadow" : "reserve";
        const state = got.get(key);
        // A turn begins where the home service left the chats: they have seen its baseline's days (in its messages
        // and its mini app), so only what differs from them is sent, not today's schedule once more on every
        // takeover. Within a turn, what the reserve itself has shown.
        const seen = !state && Array.isArray(push.baseline.days) ? push.baseline.days : null;
        const shown = seen || got.get(SHOWN[key]);
        if (key === "reserve" && !edge.since) {
          // Before anything is queued: from now on a claim comes to this object, and waits for this turn.
          await setEdge(this.env, source, { since: state ? state.since : now }).run();
        }
        // The same fact, house and day as the last time leave the baseline and what was shown as they were:
        // dtek-brain is asked only when something changed, since a cold call of it costs well over the 10 ms of
        // CPU. Nothing shown yet (a new turn, or the first read since this was deployed) asks it as well.
        const input = `${fact.update}|${KYIV_DATE.format(now)}|${JSON.stringify(house)}`;
        if (state && state.input === input && !confirming(state.baseline) && shown !== undefined) {
          return { mode: key, home_age: homeAge };
        }
        const reply = JSON.parse(
          await this.env.BRAIN.process(
            JSON.stringify({
              source,
              now,
              building,
              answer: { result: true, data: { [building]: house }, updateTimestamp: house_ts },
              fact,
              names,
              baseline: state ? state.baseline : push.baseline,
              fingerprint: push.fingerprint,
              lang: push.lang,
              notify_outages: push.notify_outages,
              groups: push.groups || [],
              shown: shown || [],
            }),
          ),
        );
        const chats = homeInCharge ? [this.env.TEST_CHAT_ID] : push.chat_ids || [];
        const texts = !homeInCharge ? reply.texts : reply.texts.map((text) => `🧪 <i>${source}, reserve</i>\n\n${text}`);
        const outbox = got.get("outbox") || [];
        for (const text of texts) {
          for (const chat of chats) outbox.push({ chat: String(chat), text, expires: now + MESSAGE_TTL_MIN * 60 * 1000, attempts: 0 });
        }
        const queued = texts.length * chats.length;
        if (!state) console.warn(`${source}: the ${key} takes over; last push ${homeAge} s ago`);
        await this.ctx.storage.put({
          [key]: { since: state ? state.since : now, baseline: reply.baseline, input, updated_at: now, queued: (state?.queued || 0) + queued },
          [SHOWN[key]]: reply.shown || [],
          outbox,
        });
        return { mode: key, home_age: homeAge, events: reply.events.length, queued };
      } catch (e) {
        return { mode, error: `reserve: ${String(e).slice(0, 280)}` };
      }
    });
  }

  // Up to SEND_PER_RUN queued messages, in order per chat; a chat that has to wait holds back its later ones.
  async send(source, home) {
    const outbox = (await this.ctx.storage.get("outbox")) || [];
    if (!outbox.length) return;
    const token = home?.body?.token;
    const now = Date.now();
    const keep = [];
    const held = new Set();
    let tried = 0;
    for (const item of outbox) {
      if (item.expires <= now) {
        console.error(`${source}: dropping a message to ${item.chat}, not delivered in time`);
        continue;
      }
      if (!token || tried >= SEND_PER_RUN || held.has(item.chat) || (item.next || 0) > now) {
        held.add(item.chat);
        keep.push(item);
        continue;
      }
      tried += 1;
      const result = await telegram(token, item.chat, item.text);
      if (result.ok) continue;
      if (result.permanent) {
        console.error(`${source}: message to ${item.chat} failed for good: ${result.error}`);
        continue;
      }
      item.attempts += 1;
      item.next = now + (result.retryAfter ?? Math.min(10 * 2 ** item.attempts, 600)) * 1000;
      console.warn(`${source}: message to ${item.chat}: ${result.error}; again in ${Math.round((item.next - now) / 1000)} s`);
      held.add(item.chat);
      keep.push(item);
    }
    await this.ctx.storage.put("outbox", keep);
  }
}

// A battery's charge as the power messages show it, as parse_battery at home.
function percent(soc) {
  return Number.isFinite(soc) ? `${Math.round(soc)}%` : "N/A";
}

// --- The Victron, from VRM (svitlo-edge's reading until 05.11.2026, folded in here) ---

// GET a VRM API path as JSON with the access token.
async function vrmGet(env, path) {
  if (!env.VRM_TOKEN) throw new Error("VRM_TOKEN is not set");
  return within(VRM_TIMEOUT_MS, async (signal) => {
    const response = await fetch(VRM_URL + path, { headers: { "x-authorization": `Token ${env.VRM_TOKEN}` }, signal });
    if (!response.ok) {
      await response.body?.cancel();
      throw new Error(`VRM ${path.split("?")[0]}: HTTP ${response.status}`);
    }
    return response.json();
  });
}

// VRM_SITE_ID, else the only installation the token sees (kept in kv).
async function vrmSite(env, kv, writes, now) {
  if (env.VRM_SITE_ID) return env.VRM_SITE_ID;
  if (kv.vrm_site) return kv.vrm_site;
  const me = await vrmGet(env, "/users/me");
  const sites = (await vrmGet(env, `/users/${me.user.id}/installations`)).records || [];
  if (sites.length !== 1) throw new Error(`the VRM token sees ${sites.length} installations; set VRM_SITE_ID`);
  kv.vrm_site = String(sites[0].idSite);
  writes.push(putKv(env, "vrm_site", kv.vrm_site, now));
  return kv.vrm_site;
}

// What is read of the Victron: VRM's graph of the last POWER_FRESH_MS for three attributes of the system service, a
// point per GX log (~600 bytes, against ~100 KB for the diagnostics svitlo-edge read). 471: /Ac/ActiveIn/Source,
// the AC input (0 n/a, 1 grid, 2 generator, 3 shore, 240 inverting); 144: the battery's SOC; 243: its power, positive
// while charging.
const VRM_GRID = "471";
const VRM_SOC = "144";
const VRM_BATTERY_W = "243";
const AC_INPUTS = new Set([0, 1, 2, 3, 240]);

// The attributes VRM has of the installation whose path holds `text`, as [id, path, value]: where to find an id for the
// above (POST /status/kem {"vrm": text}).
async function vrmAttributes(env, text) {
  const { records } = await vrmGet(env, `/installations/${env.VRM_SITE_ID}/diagnostics?count=1000`);
  return records
    .filter((r) => String(r.dbusPath).includes(text))
    .map((r) => [r.idDataAttribute, `${r.dbusServiceType}${r.dbusPath}`, r.rawValue]);
}

// The newest point of each attribute; a grid value that is none of AC_INPUTS (one averaged over a change) is passed
// over. grid: true, false, or null when there is no point.
export function readGraph(data) {
  const last = (id, ok) => {
    const points = (data && data[id]) || [];
    for (let i = points.length - 1; i >= 0; i--) {
      const [at, value] = points[i];
      if (ok(value)) return { at: at * 1000, value };
    }
    return null;
  };
  const grid = last(VRM_GRID, (v) => AC_INPUTS.has(v));
  const soc = last(VRM_SOC, Number.isFinite);
  const power = last(VRM_BATTERY_W, Number.isFinite);
  return {
    grid: grid ? grid.value === 1 || grid.value === 3 : null,
    value: grid ? grid.value : null,
    grid_at: grid ? grid.at : null,
    soc: soc ? soc.value : null,
    battery_w: power ? power.value : null,
    battery_at: (soc || power)?.at ?? null,
  };
}

// kem's Victron now, kept in kv as `victron`: the grid (and since when, while the reads go on unbroken), the battery;
// the last one kept when VRM cannot be read.
async function readVictron(env, kv, writes, now) {
  const before = kv.victron || null;
  try {
    const site = await vrmSite(env, kv, writes, now);
    const end = Math.floor(now / 1000);
    const ids = [VRM_GRID, VRM_SOC, VRM_BATTERY_W].map((id) => `attributeIds%5B%5D=${id}`).join("&");
    const answer = await vrmGet(env, `/installations/${site}/widgets/Graph?${ids}&instance=0&start=${end - POWER_FRESH_MS / 1000}&end=${end}`);
    const read = readGraph(answer.records?.data);
    const unbroken = before && now - before.at <= VRM_UNBROKEN_MS && typeof before.grid === "boolean" && typeof read.grid === "boolean";
    const since = !unbroken ? null : before.grid === read.grid ? before.grid_since ?? null : read.grid_at;
    const victron = { at: now, ...read, grid_since: since };
    kv.victron = victron;
    writes.push(putKv(env, "victron", victron, now));
    return victron;
  } catch (e) {
    console.warn(`victron: ${e}`);
    return before;
  }
}

// kem's power from the Victron, while its reading is fresh.
function victronPower(victron, now) {
  if (!victron || typeof victron.grid !== "boolean" || !(now - victron.grid_at <= POWER_FRESH_MS)) return null;
  return { on: victron.grid, at: victron.grid_at, battery: percent(victron.soc) };
}

// --- The Deye inverters ---

// device/latest for these inverters' serials; Deye's answer, or one with success false when it gave no JSON.
async function deyeLatest(base, token, serials) {
  return within(DEYE_TIMEOUT_MS, async (signal) => {
    const response = await fetch(`${base}/v1.0/device/latest`, {
      method: "POST",
      headers: { "content-type": "application/json", authorization: `Bearer ${token}` },
      body: JSON.stringify({ deviceList: serials }),
      signal,
    });
    return response.json().catch(() => ({ success: false, code: `HTTP ${response.status}`, msg: "not JSON" }));
  });
}

// A Deye token of its own, from the home service's credentials in the DEYE_APP_ID, DEYE_APP_SECRET, DEYE_EMAIL and
// DEYE_PASSWORD_SHA256 secrets; kept in kv until a day before it expires. Null without them.
async function deyeToken(env, base, kv, writes, now) {
  const { DEYE_APP_ID, DEYE_APP_SECRET, DEYE_EMAIL, DEYE_PASSWORD_SHA256 } = env;
  if (!DEYE_APP_ID || !DEYE_APP_SECRET || !DEYE_EMAIL || !DEYE_PASSWORD_SHA256) return null;
  if (kv.deye_token && kv.deye_token.until > now) return kv.deye_token.token;
  const data = await within(DEYE_TIMEOUT_MS, async (signal) => {
    const response = await fetch(`${base}/v1.0/account/token?appId=${encodeURIComponent(DEYE_APP_ID)}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ appSecret: DEYE_APP_SECRET, email: DEYE_EMAIL, password: DEYE_PASSWORD_SHA256 }),
      signal,
    });
    return response.json();
  });
  if (!data.success || !data.accessToken) throw new Error(`account/token: ${data.code} ${data.msg}`);
  kv.deye_token = { token: data.accessToken, until: now + Math.max(0, Number(data.expiresIn || 0) * 1000 - DEYE_TOKEN_MARGIN_MS) };
  writes.push(putKv(env, "deye_token", kv.deye_token, now));
  console.log(`deye: a token of its own until ${iso(kv.deye_token.until)}`);
  return data.accessToken;
}

// Every inverter of ALL_DEYE from Deye Cloud (device/latest's deviceDataList) in one call, kept in kv as `deye`, at
// most every DEYE_EVERY_MS; with the token the home service pushed while it is good, else one of its own. The last
// one kept when the call fails.
async function readDeye(env, homes, kv, writes, now) {
  if (kv.deye && now - kv.deye.at < DEYE_EVERY_MS) return kv.deye;
  const pushed = homes[DEYE_HOLDER]?.body?.deye;
  const base = pushed?.base_url || DEYE_BASE_URL;
  try {
    const own = !(pushed?.token && pushed.expires_at > now);
    let token = own ? await deyeToken(env, base, kv, writes, now) : pushed.token;
    let data = token ? await deyeLatest(base, token, ALL_DEYE) : null;
    if (data && !data.success && own) {
      // A token of its own that Deye no longer takes (the home service got a new one, say): one more try.
      kv.deye_token = null;
      token = await deyeToken(env, base, kv, writes, now);
      data = token ? await deyeLatest(base, token, ALL_DEYE) : null;
    }
    if (data && !data.success) throw new Error(`device/latest: ${data.code} ${data.msg}`);
    if (!data) return kv.deye || null;
    const before = kv.deye;
    kv.deye = { at: now, items: data.deviceDataList || [] };
    writes.push(putKv(env, "deye", kv.deye, now));
    noteGridDay(env, homes, kv, before, kv.deye, writes, now);
  } catch (e) {
    console.warn(`deye: ${e}`);
  }
  return kv.deye || null;
}

// The tariff's hours when the home service has not pushed its own (DEYE_RESERVE_NIGHT_START / _END's defaults).
const GRID_DAY_HOURS = { night_start_h: 23, night_end_h: 7 };
// As GridDay.MAX_GAP at home: readings further apart across a tariff hour leave the counter there unknown.
const GRID_DAY_GAP_MS = 10 * 60 * 1000;
const KYIV_HOUR = new Intl.DateTimeFormat("en-GB", { timeZone: "Europe/Kyiv", hour: "numeric", hourCycle: "h23" });

// An inverter's daily grid counter (DailyEnergyPurchased, kWh) and when Deye collected it; null without either.
function gridCounter(item) {
  const at = Number(item?.collectionTime) * 1000;
  const point = (item?.dataList || []).find((p) => p.key === "DailyEnergyPurchased");
  const kwh = parseFloat(point?.value);
  return Number.isFinite(at) && at > 0 && Number.isFinite(kwh) ? { at, kwh } : null;
}

// GridDay.follow at home (app/inverter/grid_day.py): the counter at a tariff hour that lies between two readings of an
// inverter in a row (device/latest items) is the earlier one's, when both are of the same Kyiv day and at most
// GRID_DAY_GAP_MS apart. kept: {day, marks: {hour: kWh}} so far, or null; returns it with what was noted (a new
// day's mark starts the day over), the same object when nothing was.
export function followGridDay(kept, before, after, hours) {
  const a = gridCounter(before);
  const b = gridCounter(after);
  if (!a || !b || b.at - a.at > GRID_DAY_GAP_MS) return kept;
  const day = KYIV_DATE.format(b.at);
  if (KYIV_DATE.format(a.at) !== day) return kept;
  const [from, to] = [a.at, b.at].map((at) => parseInt(KYIV_HOUR.format(at), 10));
  let next = kept;
  for (const hour of [hours.night_end_h, hours.night_start_h]) {
    if (from < hour && hour <= to) next = { day, marks: { ...(next?.day === day ? next.marks : {}), [hour]: a.kwh } };
  }
  return next;
}

// Today's grid by tariff for the pages with an inverter diagram (krem), from the readings of the cron: the counter
// at the tariff's hours, noted here while the home service is away (its own comes with its pushes, `inverter`), kept
// in kv as `grid_day`, per source. dtek-brain's page splits the day with both.
function noteGridDay(env, homes, kv, before, after, writes, now) {
  const kept = { ...(kv.grid_day || {}) };
  let noted = false;
  for (const [source, { inverter }] of Object.entries(SOURCES)) {
    if (!inverter) continue;
    const pushed = homes[source]?.body?.inverter?.grid_day || {};
    const hours = {
      night_start_h: pushed.night_start_h ?? GRID_DAY_HOURS.night_start_h,
      night_end_h: pushed.night_end_h ?? GRID_DAY_HOURS.night_end_h,
    };
    const find = (deye) => (deye?.items || []).find((item) => item.deviceSn === inverter);
    const was = kept[source] || null;
    const next = followGridDay(was, find(before), find(after), hours);
    if (next === was) continue;
    kept[source] = next;
    noted = true;
    console.log(`${source}: grid today at the tariff hours ${JSON.stringify(next)}`);
  }
  if (!noted) return;
  kv.grid_day = kept;
  writes.push(putKv(env, "grid_day", kept, now));
}

// krem: its inverter's grid voltage held against DEYE_MIN_GRID_V, as at home, from a fresh reading.
function inverterPower(deye, source, now) {
  const item = (deye?.items || []).find((it) => it.deviceSn === SOURCES[source].inverter);
  const at = Number(item?.collectionTime) * 1000;
  if (!item || !(now - at <= POWER_FRESH_MS)) return null;
  const values = Object.fromEntries((item.dataList || []).map((point) => [point.key, point.value]));
  const gridV = [values.GridVoltageL1L2, values.GridVoltageL1].map(parseFloat).find(Number.isFinite);
  return { on: gridV !== undefined && gridV >= DEYE_MIN_GRID_V, at, battery: percent(parseFloat(values.SOC)) };
}

// --- The power while the home service is away (from the cron) ---

// Each minute: for every source the home service has not been heard from for the lease (unless MODE is off), the
// power at its address, judged against the state it is watched from; a change goes to
// dtek-brain and its message to the source's object. A page served lately has the Victron and Deye read for it too.
async function watchPower(env, now, homes, edges, kv) {
  const mode = modeOf(env);
  const watch = {};
  const wanted = {};
  for (const source of WATCHED) {
    // Never heard from at all: not away, just not known (see readsWanted).
    const heard = homes[source]?.alive_at;
    watch[source] = mode !== "off" && Boolean(heard) && now - heard >= LEASE_MS;
    wanted[source] = pageWanted(edges[source], now);
  }
  const writes = [];
  // For a page alone, only what the home service has not just pushed itself.
  const page = (source, key) => wanted[source] && !pushedFresh(homes[source], key, now);
  const victron = watch.kem || page("kem", "victron") ? await readVictron(env, kv, writes, now) : null;
  const deye = watch.krem || page("kem", "deye_items") || page("krem", "deye_items")
    ? await readDeye(env, homes, kv, writes, now)
    : null;
  for (const source of WATCHED) {
    const edge = edges[source] || {};
    if (!watch[source]) {
      // Heard from again without claiming the power (a home service of before 05.11.2026): it watches it.
      if (edge.power_from) {
        writes.push(setEdge(env, source, { power_from: null }));
        console.warn(`${source}: the home service is back; the reserve stops watching the power`);
      }
      continue;
    }
    const observed = SOURCES[source].power === "victron" ? victronPower(victron, now) : inverterPower(deye, source, now);
    try {
      await judgePower(env, source, homes[source], edge, observed, now, writes);
    } catch (e) {
      console.error(`${source}: power: ${e}`);
    }
  }
  if (writes.length) await env.DB.batch(writes);
}

// One source's power while it is watched here. A turn starts from the home service's last state (none: the first
// look only sets it, marked `first`, since when it began is not known); a change is worded by dtek-brain with the
// schedule of the reader's last read, or of the home service's last baseline when that is newer.
async function judgePower(env, source, home, edge, observed, now, writes) {
  const push = home?.body || {};
  let state = json(edge.power);
  let from = edge.power_from || null;
  if (!from) {
    from = now;
    state = push.power || null;
    const last = state ? `${state.on ? "on" : "off"} since ${iso(state.since)}` : "none";
    console.warn(`${source}: the home service is away; the reserve watches the power (its last state: ${last})`);
  }
  const keep = (next) => {
    if (from !== edge.power_from || JSON.stringify(next) !== edge.power) {
      writes.push(setEdge(env, source, { power: next ? JSON.stringify(next) : null, power_from: from }));
    }
  };
  if (!observed || (state && state.on === observed.on)) return keep(state);
  if (!state) {
    console.warn(`${source}: power first seen ${observed.on ? "on" : "off"} at ${iso(observed.at)}`);
    return keep({ on: observed.on, since: Math.min(observed.at, now), first: true });
  }
  const { building } = address(env, source);
  const read = json(edge.read);
  const context =
    read && (!push.baseline || !home.at || read.read_at >= home.at)
      ? {
          answer: { result: true, data: { [building]: read.house }, updateTimestamp: read.house_ts },
          fact: read.fact,
          names: read.names,
          read_at: read.read_at,
        }
      : push.baseline
        ? { baseline: push.baseline, read_at: home.at }
        : {};
  const reply = JSON.parse(
    await env.BRAIN.power(JSON.stringify({ source, now, lang: push.lang || "uk", building, groups: push.groups || [], ...context, state, observed })),
  );
  const items = [];
  for (const text of reply.texts) {
    for (const chat of push.chat_ids || []) items.push({ chat: String(chat), text, expires: now + POWER_TTL_MIN * 60 * 1000, attempts: 0 });
  }
  // Queued before the state is kept: rather repeated next minute than lost.
  if (items.length) await watcher(env, source).enqueue(source, items);
  keep(reply.state);
  console.warn(`${source}: power ${observed.on ? "back" : "gone"} at ${iso(observed.at)} (${observed.battery}); ${items.length} messages`);
}

// --- The mini apps ---

// The Victron for a page: the grid from whichever of the reserve's VRM read (`own`, kv victron) and the home service's
// Home Assistant (`pushed`, its last push or sign of life) has it newer, the battery likewise; null without either.
export function newerVictron(own, pushed) {
  if (!own && !pushed) return null;
  const pick = (at) => ((pushed?.[at] || 0) > (own?.[at] || 0) ? pushed : own);
  const grid = pick("grid_at");
  const battery = pick("battery_at");
  return {
    grid: grid?.grid ?? null,
    grid_since: grid?.grid_since ?? null,
    grid_at: grid?.grid_at ?? null,
    soc: battery?.soc ?? null,
    battery_w: battery?.battery_w ?? null,
    load_w: battery?.load_w ?? null,
    battery_at: battery?.battery_at ?? null,
  };
}

// device/latest items, each inverter's newest by collectionTime, from the reserve's read and the home service's push.
export function newerItems(...lists) {
  const by = new Map();
  for (const item of lists.flat()) {
    const was = item?.deviceSn ? by.get(item.deviceSn) : undefined;
    if (item?.deviceSn && (!was || Number(item.collectionTime) > Number(was.collectionTime))) by.set(item.deviceSn, item);
  }
  return [...by.values()];
}

// The mini app's data while the home service's own is down (GET /page/<source>, which the page asks once the home
// server does not answer): dtek-brain's page from the newer of the reader's last good read and the home service's
// last push (its snapshot), with the Victron and the Deye inverters where the source has them (each the newer of the
// reserve's read and the home service's), and for the inverter diagram today's grid by tariff and the sun forecast
// (noteGridDay), all from D1. A JSON string, or null before either has read DTEK.
async function pageBody(env, source, now) {
  const [edgeRow, homeRow, kvRows] = await env.DB.batch([
    env.DB.prepare("SELECT read, power FROM edge WHERE source = ?").bind(source),
    env.DB.prepare("SELECT at, body FROM home WHERE source = ?").bind(source),
    env.DB.prepare("SELECT name, value FROM kv WHERE name IN ('victron', 'deye', 'grid_day')"),
  ]);
  const edge = edgeRow.results[0] || {};
  const read = json(edge.read);
  const push = json(homeRow.results[0]?.body) || {};
  const pushedAt = homeRow.results[0]?.at || 0;
  const pushed = push.snapshot && pushedAt && (!read || pushedAt > read.read_at) ? push.snapshot : null;
  if (!read && !pushed) return null;
  const kv = Object.fromEntries(kvRows.results.map((row) => [row.name, json(row.value)]));
  const { building } = address(env, source);
  let victron = null;
  const v = SOURCES[source].victron ? newerVictron(kv.victron, push.victron) : null;
  if (v) {
    // Since when, from the reads themselves, else from the reserve's or the home service's state when it agrees.
    const agreeing = [json(edge.power), push.power].find((p) => p && p.on === v.grid);
    victron = { ...v, grid_since: v.grid_since ?? agreeing?.since ?? null };
  }
  const mine = new Set(deyeDevices(source));
  const items = newerItems(kv.deye?.items || [], push.deye_items || []).filter((item) => mine.has(item.deviceSn));
  const deye = mine.size && items.length && {
    items,
    batteries: SOURCES[source].deye || [],
    main: SOURCES[source].inverter || null,
    min_grid_voltage: DEYE_MIN_GRID_V,
  };
  const dtek = pushed
    ? { snapshot: pushed, read_at: pushedAt }
    : {
        building,
        answer: { result: true, data: { [building]: read.house }, updateTimestamp: read.house_ts },
        fact: read.fact,
        names: read.names,
        read_at: read.read_at,
      };
  return env.BRAIN.page(
    JSON.stringify({
      source,
      now,
      ...dtek,
      groups: push.groups || [],
      lang: push.lang || "uk",
      victron,
      deye: deye || null,
      // The diagram's grid by tariff and sun forecast: as the home service last pushed them, and the tariff hours
      // noted here since.
      inverter: SOURCES[source].inverter ? push.inverter || null : null,
      grid_day: SOURCES[source].inverter ? kv.grid_day?.[source] || null : null,
    }),
  );
}

// A request for a mini app's page (the routes cover `/<source>` alone): to the home service as always; while that
// does not answer, the same page from here, which then asks GET /page/<source> for its data
// (app/static/<source>.html). Served from here, the page is marked wanted, so the cron and the reader read for it
// for PAGE_WANTED_MS (in case the home service is alive and only the tunnel is down); only this marks it, so
// nothing on workers.dev can wake a read.
async function standIn(request, env, source) {
  let origin = null;
  try {
    origin = await within(ORIGIN_TIMEOUT_MS, (signal) => fetch(request, { signal }));
  } catch {}
  if (origin && !ORIGIN_DOWN.has(origin.status)) return origin;
  if (request.method !== "GET") return origin || new Response("dtek-service is away", { status: 503, headers: NO_CACHE });
  await origin?.body?.cancel();
  try {
    const now = Date.now();
    await env.DB.prepare(
      "INSERT INTO edge (source, page_at) VALUES (?, ?) ON CONFLICT (source) DO UPDATE SET page_at = excluded.page_at " +
        "WHERE edge.page_at IS NULL OR edge.page_at < ?",
    ).bind(source, now, now - PAGE_MARK_MS).run();
  } catch (e) {
    console.warn(`${source}: page not marked: ${e}`);
  }
  return new Response(SOURCES[source].html, { headers: { "content-type": "text/html; charset=utf-8", ...NO_CACHE } });
}

// GET /page/<source>: the page's data, for the pages on PAGES_HOST only (CORS); held 20 s in an isolate. 503 before
// the first good read.
async function pageData(env, source) {
  const cors = { "access-control-allow-origin": `https://${PAGES_HOST}` };
  const held = PAGE_HELD.get(source);
  let body = held && Date.now() - held.at < PAGE_CACHE_MS ? held.body : null;
  try {
    if (!body) {
      body = await pageBody(env, source, Date.now());
      if (body) PAGE_HELD.set(source, { at: Date.now(), body });
    }
  } catch (e) {
    console.error(`${source}: page: ${e}`);
  }
  if (!body) return new Response("no read yet", { status: 503, headers: { ...cors, ...NO_CACHE } });
  return new Response(body, { headers: { "content-type": "application/json", ...cors, ...NO_CACHE } });
}

// --- The home service's side (app/edge.py) ---

// What a sign of life carries besides `alive`, each kept in place of the last push's: the power state the home service
// holds, its newest readings for the stand-in page and the inverter's day (app/edge.py _extras).
const ALIVE_KEYS = ["power", "victron", "deye_items", "inverter"];

// POST /home/<source>: a push after a good cycle (the whole body kept), or a sign of life after a failed one
// (`alive`: only when it was heard from, and what it carries of ALIVE_KEYS). A sign of life with `known` (ms: when the
// home service's newest DTEK data was read) is answered with the reserve's own last good read when that is newer
// (`read`, as kept in edge), which the home service then shows: no request of its own for that.
async function homePush(env, source, body, now) {
  if (body.alive) {
    const keys = ALIVE_KEYS.filter((key) => body[key] != null);
    const kept = Object.fromEntries(keys.map((key) => [key, body[key]]));
    const sets = keys.map((key) => `'$.${key}', json(?)`).join(", ");
    const values = keys.map((key) => JSON.stringify(body[key]));
    const writes = [
      env.DB.prepare(
        "INSERT INTO home (source, alive_at, body) VALUES (?, ?, ?) ON CONFLICT (source) DO UPDATE SET " +
          `alive_at = excluded.alive_at${keys.length ? `, body = json_set(coalesce(home.body, '{}'), ${sets})` : ""}`,
      ).bind(source, now, keys.length ? JSON.stringify(kept) : null, ...values),
    ];
    if (typeof body.known !== "number") {
      await env.DB.batch(writes);
      return { ok: true };
    }
    const [, edgeRow, homeRow] = await env.DB.batch([
      ...writes,
      env.DB.prepare("SELECT read FROM edge WHERE source = ?").bind(source),
      env.DB.prepare("SELECT at FROM home WHERE source = ?").bind(source),
    ]);
    const read = json(edgeRow.results[0]?.read);
    const known = Math.max(body.known, homeRow.results[0]?.at || 0);
    return read && read.read_at > known ? { ok: true, read } : { ok: true };
  }
  await env.DB.prepare(
    "INSERT INTO home (source, at, alive_at, body) VALUES (?, ?, ?, ?) ON CONFLICT (source) DO UPDATE SET " +
      "at = excluded.at, alive_at = excluded.alive_at, body = excluded.body",
  ).bind(source, now, now, JSON.stringify(body)).run();
  return { ok: true };
}

// The tariff hours' counter noted here for a source with an inverter diagram (kv grid_day), handed back with a claim;
// null for the others.
async function claimedMarks(env, source) {
  if (!SOURCES[source].inverter) return null;
  const row = await env.DB.prepare("SELECT value FROM kv WHERE name = 'grid_day'").first();
  return json(row?.value)?.[source] || null;
}

// POST /claim/<source>. Every answer has `grid_day`, the tariff hours' counter noted here while the home service was
// away (claimedMarks), for the hours it missed. With {power: true}, at the home service's start: the power state left
// here when the power was watched here meanwhile (not one only first seen here: its since is not known, and the home
// service's own is better), and it is watched here no more. Else, before a cycle that follows a time away: the
// baseline the reserve went on with, from the object only when it may have the turn.
async function claimSource(env, source, body, now) {
  const grid_day = await claimedMarks(env, source);
  return { ...(await claimTurn(env, source, body, now)), grid_day };
}

async function claimTurn(env, source, body, now) {
  const { home, edge } = await rowsFor(env, source);
  if (body.power) {
    const watched = edge.power_from ? json(edge.power) : null;
    const left = watched && !watched.first ? { on: watched.on, since: watched.since } : null;
    await env.DB.batch([
      env.DB.prepare(
        "INSERT INTO home (source, alive_at) VALUES (?, ?) ON CONFLICT (source) DO UPDATE SET alive_at = excluded.alive_at",
      ).bind(source, now),
      setEdge(env, source, { power_from: null }),
    ]);
    if (left) console.warn(`${source}: the power claimed back, watched here from ${iso(edge.power_from)}; ${left.on ? "on" : "off"} since ${iso(left.since)}`);
    return { power: left, since: edge.power_from || null };
  }
  const near = !home?.at || now - home.at >= LEASE_MS - CLAIM_MARGIN_MS;
  if (modeOf(env) === "off" || (!edge.since && !near)) return { baseline: null };
  return watcher(env, source).claim(source);
}

function watcher(env, source) {
  return env.WATCHER.get(env.WATCHER.idFromName(source), { locationHint: LOCATION_HINT });
}

function authorized(request, env) {
  if (!env.EDGE_KEY) return false;
  const given = new TextEncoder().encode(request.headers.get("authorization") || "");
  const wanted = new TextEncoder().encode(`Bearer ${env.EDGE_KEY}`);
  return given.byteLength === wanted.byteLength && crypto.subtle.timingSafeEqual(given, wanted);
}

async function prune(env, now) {
  const cutoff = now - KEEP_DAYS * 24 * 3600 * 1000;
  await env.DB.batch([
    env.DB.prepare("DELETE FROM runs WHERE at < ?").bind(cutoff),
    env.DB.prepare("DELETE FROM facts WHERE at < ?").bind(cutoff),
  ]);
}

export default {
  // Every minute, from D1 alone while the home service is alive: starts the reader when DTEK must be read and none is
  // at it, and watches the power while the home service is away.
  async scheduled(controller, env) {
    const now = Date.now();
    const at = new Date(controller.scheduledTime);
    const { homes, edges, kv } = await allRows(env);
    const wanted = WATCHED.filter((source) => readsWanted(env, homes[source], edges[source] || {}, now));
    const check = env.PAUSED !== "1" && at.getUTCHours() % CHECK_EVERY_H === 0 && at.getUTCMinutes() === CHECK_MINUTE;
    if ((wanted.length || check) && !(kv.reader?.busy_until > now)) {
      const pushed = (source) => (homes[source]?.at ? `${Math.round((now - homes[source].at) / 1000)} s ago` : "never");
      console.warn(`reader: started ${wanted.length ? `for ${wanted.map((s) => `${s} (last good push ${pushed(s)})`).join(", ")}` : "as a check"}`);
      try {
        await startReader(env, kv.reader || {}, now);
      } catch (e) {
        console.error(`reader: ${e}`);
      }
    }
    if (env.PAUSED !== "1") {
      try {
        await watchPower(env, now, homes, edges, kv);
      } catch (e) {
        console.error(`power: ${e}`);
      }
    }
    if (at.getUTCHours() === 3 && at.getUTCMinutes() === 0) await prune(env, now);
  },

  // The mini apps' pages (standIn) and their data (GET /page/<source>), and the home service's side of the turns
  // (app/edge.py), with EDGE_KEY: POST /home|claim|status|test/<source>. POST /reader is the reader's (readerCall).
  async fetch(request, env) {
    const url = new URL(request.url);
    const page = pageSource(url);
    if (page) return standIn(request, env, page);
    const data = url.pathname.match(/^\/page\/([a-z]+)$/);
    if (request.method === "GET" && data && SOURCES[data[1]]?.html) return pageData(env, data[1]);
    if (request.method === "POST" && url.pathname === "/reader") {
      const now = Date.now();
      const claims = await readerClaims(request, now);
      if (!claims) return new Response("unauthorized", { status: 401 });
      return Response.json(await readerCall(env, claims.run_id, (await request.json().catch(() => null)) || {}, now));
    }
    const match = url.pathname.match(/^\/(home|claim|status|test)\/([a-z]+)$/);
    if (request.method !== "POST" || !match || !SOURCES[match[2]]) return new Response("not found", { status: 404 });
    if (!authorized(request, env)) return new Response("unauthorized", { status: 401 });
    const [, action, source] = match;
    const body = (await request.json().catch(() => null)) || {};
    const now = Date.now();
    const result =
      action === "home" ? await homePush(env, source, body, now)
      : action === "claim" ? await claimSource(env, source, body, now)
      : action === "test" ? await watcher(env, source).test(source, body)
      : body.vrm ? await vrmAttributes(env, String(body.vrm))
      : await watcher(env, source).status(source);
    return Response.json(result);
  },
};
