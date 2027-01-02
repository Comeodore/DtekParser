// DTEK's Incapsula refuses every foreign address, Cloudflare's included: the schedule is read from a copy (COPY_URL).
// Workers Free limits are per account and shared with airdanger, whose Durable Object takes most of the day's time;
// going over stops both until the UTC day turns. So while home is alive nothing may wake or hold a Durable Object,
// but a page open here and the check reads.

import { DurableObject } from "cloudflare:workers";
import PAGE_HTML from "../app/static/page.html";

const SOURCES = {
  kem: {
    page: true,
    victron: true,
    power: "victron",
    batteries: true,
  },
  krem: {
    page: true,
    inverter: true,
    power: "inverter",
  },
};
const SERIAL = /^[0-9A-Za-z]+$/;
// device/latest takes up to 10 devices, the inverter one of them (as at home).
const BATTERIES_MAX = 9;

// DEYE_BATTERIES is a copy of home's .env value. No serial in an error text.
function deyeSerials(env) {
  const entries = `${env.DEYE_BATTERIES ?? ""}`.split(",").filter((entry) => entry.trim());
  const pairs = entries.map((entry) => entry.split(":").map((part) => part.trim()));
  const paired = pairs.length <= BATTERIES_MAX && pairs.every(([name, sn, rest]) => name && SERIAL.test(sn ?? "") && rest === undefined);
  const inverter = `${env.DEYE_DEVICE_SN ?? ""}`.trim();
  const failures = {};
  if (!entries.length) failures.batteries = "DEYE_BATTERIES is not set";
  else if (!paired) failures.batteries = `DEYE_BATTERIES is not 1 to ${BATTERIES_MAX} name:serial pairs`;
  if (!inverter) failures.deye = "DEYE_DEVICE_SN is not set";
  else if (!SERIAL.test(inverter)) failures.deye = "DEYE_DEVICE_SN is not a serial";
  return {
    batteries: paired ? pairs.map(([name, sn]) => [name.toLowerCase(), sn]) : [],
    inverter: SERIAL.test(inverter) ? inverter : null,
    failures,
  };
}

const deyeDevices = (serials, source) => [
  ...(SOURCES[source].batteries ? serials.batteries.map(([, sn]) => sn) : []),
  ...(SOURCES[source].inverter && serials.inverter ? [serials.inverter] : []),
];
// As DEYE_BATTERIES_SOURCE at home: its push carries home's Deye token.
const DEYE_HOLDER = "kem";
const PAGES_HOST = "schedule.comeodore.services";
const pageSource = ({ hostname, pathname }) =>
  hostname === PAGES_HOST ? Object.keys(SOURCES).find((name) => pathname === `/${name}`) : undefined;
const WATCHED = ["kem", "krem"];
// What Cloudflare answers for an origin or tunnel that is down (530: error 1033, no tunnel connected).
const ORIGIN_DOWN = new Set([502, 503, 504, 520, 521, 522, 523, 524, 530]);
const ORIGIN_TIMEOUT_MS = 8 * 1000;
const PAGE_CACHE_MS = 20 * 1000;
const PAGES_MAX = 100;
const OPEN = "open_";
const PAGE_WANTED_MS = 10 * 60 * 1000;
const PAGE_MARK_MS = 60 * 1000;
const NO_CACHE = { "cache-control": "no-cache, no-store, must-revalidate" };
const PAGE_HELD = new Map();
// Kept in step by hand with AWAY_AFTER (3 min) in app/edge.py, which must stay below it.
const LEASE_MIN = 5;
const LEASE_MS = LEASE_MIN * 60 * 1000;
// Until the pushes are this close to the lease the reserve cannot have the turn: a claim need not wake the object.
const CLAIM_MARGIN_MS = 60 * 1000;
// An alarm this long past never fired: the account's Durable Objects were refused when it was due.
const ALARM_LATE_MS = 2 * 60 * 1000;
const VRM_URL = "https://vrmapi.victronenergy.com/v2";
const VRM_TIMEOUT_MS = 15 * 1000;
const POWER_FRESH_MS = 10 * 60 * 1000;
const VRM_UNBROKEN_MS = 3 * 60 * 1000;
// Deye's logger uploads every ~72 s, and Deye counts calls: home makes ~43k of the 100k a month.
const DEYE_EVERY_MS = 90 * 1000;
const DEYE_TIMEOUT_MS = 10 * 1000;
// As DEYE_BASE_URL and DEYE_MIN_GRID_VOLTAGE at home.
const DEYE_BASE_URL = "https://eu1-developer.deyecloud.com";
const DEYE_MIN_GRID_V = 100;
const DEYE_TOKEN_MARGIN_MS = 24 * 3600 * 1000;
// As MESSAGE_TTL at home, where power messages keep 6 h.
const POWER_TTL_MIN = 6 * 60;
const INTERVAL_MIN = 5;
// As EVENT_TTL at home.
const MESSAGE_TTL_MIN = 15;
const SEND_PER_RUN = 3;
const SHOWN = { reserve: "shown", shadow: "shadow_shown" };
// Deleted once from an object whose stored layout is not LAYOUT: bump LAYOUT when adding a key.
const OBSOLETE = [
  "home", "power", "next_power", "deye_token", "house", "house_ts", "read_at",
  "cookies", "fact", "names", "strikes", "next_read", "trace_at",
];
const LAYOUT = 3;
// A hint only at an object's first use: it stays where it was placed (kem's is in Frankfurt).
const LOCATION_HINT = "eeur";
const TELEGRAM_TIMEOUT_MS = 10 * 1000;
const KEEP_DAYS = 30;
const COPY = "outages-data";
// DTEK's own `fact` and `preset` under `raw`; in hidden/, what its address search gave while its page had no schedule.
const COPY_URL = "https://raw.githubusercontent.com/mrkaktuz/outages-data/data";
const COPY_TIMEOUT_MS = 10 * 1000;
// While its collector runs, the notice's `fetchedAt` is renewed every 10-20 min, and hidden/ at most once an hour.
const COPY_FRESH_MS = 3 * 3600 * 1000;
// Half a minute short of the interval: the cron does not come to the second.
const READ_EVERY_MS = INTERVAL_MIN * 60 * 1000 - 30 * 1000;
const NOTICE_MS = 4 * 3600 * 1000;
// DTEK's Telegram channel in its public web preview.
const CHANNEL_URL = "https://t.me/s/dtek_ua";
const CHANNEL_TIMEOUT_MS = 10 * 1000;
const EMERGENCY = "emergency_";
const CHECK_EVERY_H = 6;
const CHECK_MINUTE = 17;
const POWER_CHECK_FAILS = 2;
const READ_AGAIN_MS = (CHECK_EVERY_H + 0.5) * 3600 * 1000;
const READ_LATE_MS = (CHECK_EVERY_H + 1.5) * 3600 * 1000;
// A minute short of 6 h, as readSun is tried only at CHECK_MINUTE.
const SUN_EVERY_MS = 6 * 3600 * 1000 - 60 * 1000;
const SUN_URL = "https://api.open-meteo.com/v1/forecast";
const SUN_TIMEOUT_MS = 15 * 1000;

function modeOf(env) {
  return env.MODE === "live" || env.MODE === "test" ? env.MODE : "off";
}

const iso = (ms) => (ms ? new Date(ms).toISOString() : "never");

function json(text) {
  try {
    return text ? JSON.parse(text) : null;
  } catch {
    return null;
  }
}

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
  const [homes, edges, kv, ...reads] = await env.DB.batch([
    env.DB.prepare("SELECT source, at, alive_at, body FROM home"),
    env.DB.prepare("SELECT * FROM edge"),
    env.DB.prepare("SELECT name, value FROM kv"),
    ...WATCHED.map((source) => env.DB.prepare("SELECT MAX(at) AS at FROM runs WHERE source = ?").bind(source)),
  ]);
  return {
    homes: Object.fromEntries(homes.results.map((row) => [row.source, parseHome(row)])),
    edges: Object.fromEntries(edges.results.map((row) => [row.source, row])),
    kv: Object.fromEntries(kv.results.map((row) => [row.name, json(row.value)])),
    reads: Object.fromEntries(WATCHED.map((source, i) => [source, reads[i].results[0].at])),
  };
}

// The first read of all while none was good. It goes through every failed read since: not for each minute.
const lastGood = (env, source) =>
  env.DB.prepare(
    "SELECT coalesce((SELECT at FROM runs WHERE source = ?1 AND ok = 1 ORDER BY at DESC LIMIT 1), " +
      "(SELECT MIN(at) FROM runs WHERE source = ?1)) AS at",
  ).bind(source);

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

// A home never heard from (no row, as in a new D1) is not taken for one away.
function readsWanted(env, home, edge, now) {
  if (env.PAUSED === "1") return false;
  return modeOf(env) === "test" || Boolean(edge.since) || Boolean(home?.at && now - home.at >= LEASE_MS);
}

function pushedFresh(home, key, now) {
  const body = home?.body || {};
  if (key === "victron") {
    const at = body.victron?.grid_at || body.victron?.battery_at;
    return Boolean(at && now - at < POWER_FRESH_MS);
  }
  const items = body.deye_items || [];
  return items.length > 0 && items.every((item) => now - Number(item.collectionTime) * 1000 < POWER_FRESH_MS);
}

// Not AbortSignal.timeout: its timer runs on after the answer came and keeps the Durable Object awake, and billed,
// until it fires (measured: 15 s a read).
async function within(ms, fn) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new Error(`timed out after ${ms} ms`)), ms);
  try {
    return await fn(controller.signal);
  } finally {
    clearTimeout(timer);
  }
}

// The token is in the URL: keep it out of every error text.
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
      if (response.status === 400 || response.status === 403) return { error, permanent: true };
      return { error };
    });
  } catch (e) {
    return { error: String(e.name || "Error") + ": " + String(e.message || e).replace(token, "<token>").slice(0, 120) };
  }
}

const KYIV_DATE = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Kyiv" });

// An outage notice gone is reported only once it stays gone for a few reads, so those reads must reach dtek-brain
// even when nothing else changed. Only MODE=test sees one go so, in home's pushes.
function confirming(baseline) {
  return (baseline?.clear_streak || 0) > 0;
}

function nextSend(outbox, now) {
  if (!outbox || !outbox.length) return null;
  return Math.min(...outbox.map((item) => Math.max(item.next || 0, now)));
}

// What a file of the copy says, with the hours of `groups` alone; `fact` is null while it has no schedule.
// Cut out of the text by native calls only: kem's file is half a megabyte, and both JSON.parse of the whole and a loop
// over the characters take several times the CPU.
export function readCopy(text, groups) {
  const [, ok, code] = /"status":\s*{\s*"ok":\s*(true|false),\s*"code":\s*"(\w+)"/.exec(text) || [];
  const seen = Date.parse(/"(?:fetchedAt|foundAt)":\s*"([^"]+)"/.exec(text)?.[1]);
  // In both files `fact` is the last, with two braces after it.
  const tail = text.slice(text.lastIndexOf('"fact":') + 7);
  let fact;
  try {
    fact = JSON.parse(tail.slice(0, tail.lastIndexOf("}", tail.lastIndexOf("}") - 1)));
  } catch {
    throw new Error("fact is not where it was");
  }
  const days = Object.entries(fact?.data ?? {});
  const ours = (all) => Object.fromEntries(groups.filter((group) => all?.[group]).map((group) => [group, all[group]]));
  return {
    ok: ok && ok === "true",
    code,
    seen,
    fact: days.length ? { ...fact, data: Object.fromEntries(days.map(([day, all]) => [day, ours(all)])) } : null,
  };
}

// [id, ms, text as HTML] of each post of the channel's page. As `cut` in app/engine/emergency.py: change both together.
export function readChannel(page) {
  const posts = [];
  for (const part of page.split('data-post="').slice(1)) {
    const id = parseInt(part.slice(part.indexOf("/") + 1, part.indexOf('"')), 10);
    const time = part.indexOf('datetime="') + 10;
    const at = Date.parse(part.slice(time, part.indexOf('"', time)));
    if (!id || !at) continue;
    const start = part.indexOf('js-message_text"');
    posts.push([id, at, start < 0 ? "" : part.slice(part.indexOf(">", start) + 1, part.indexOf("</div>", start))]);
  }
  if (!posts.some(([, , text]) => text)) throw new Error("no post on the page");
  return posts;
}

const downloadChannel = () =>
  within(CHANNEL_TIMEOUT_MS, async (signal) => {
    const response = await fetch(CHANNEL_URL, { signal });
    if (!response.ok) {
      await response.body?.cancel();
      throw new Error(`HTTP ${response.status}`);
    }
    return readChannel(await response.text());
  });

// Home reads the channel itself for as long as it is alive, whether DTEK's site answers it or not: as with the power,
// any sign of life keeps the reserve off it. Without a state in home's pushes the reserve knows no district to tell for.
const channelWanted = (env, home, now) =>
  Boolean(modeOf(env) !== "off" && home?.body?.emergency && home.alive_at && now - home.alive_at >= LEASE_MS);

// DTEK's "DD.MM.YYYY HH:MM" as a number, only to compare with another; 0 for anything else.
export function stamp(text) {
  const [, day, month, year, time] = /^(\d\d)\.(\d\d)\.(\d{4}) (\d\d:\d\d)$/.exec(text) || [];
  return Date.parse(`${year}-${month}-${day}T${time}Z`) || 0;
}

export function flaw(fact, groups) {
  if (!stamp(fact.update)) return "fact.update is not a stamp";
  const short = groups.find((group) => Object.values(fact.data).some((day) => Object.keys(day[group] ?? {}).length !== 24));
  return short ? `not every hour of ${short} is there` : null;
}

// The house's groups by home's last push, and those of them it shows (as chosen_groups in app/dtek/protocol.py).
export function groupsOf({ snapshot, groups: shown = [] }) {
  const days = snapshot?.days || [];
  // Home holds the schedule, but not the groups, while DTEK names the house without one.
  const all = snapshot?.groups?.length ? snapshot.groups : [...new Set(days.flatMap((day) => day.lines.map((line) => line.group)))];
  const chosen = all.filter((group) => shown.includes(group));
  return { all, shown: chosen.length ? chosen : all };
}

// The copy knows nothing of the house itself, so DTEK's entry of it is rebuilt from what home knew: parse_house must
// give `outage` and the availability again, or the reserve tells of a notice's start or end that it cannot know.
export function readFrom(push, outage, fact, now) {
  const { snapshot } = push;
  return {
    house: {
      sub_type_reason: groupsOf(push).all,
      sub_type: outage?.reason ?? "",
      start_date: outage?.start ?? "",
      end_date: outage?.end ?? "",
      type: outage?.kind === "planned" ? "1" : "",
      voluntarily: snapshot.availability === "voluntary",
      cek: snapshot.availability === "cek",
    },
    // The time the page says DTEK's data is of, in getHomeNum's "HH:MM DD.MM.YYYY".
    house_ts: stamp(fact.update) > stamp(snapshot.schedule_updated) ? fact.update.split(" ").reverse().join(" ") : snapshot.outage_updated,
    fact,
    names: Object.fromEntries(snapshot.days.flatMap((day) => day.lines.map((line) => [line.group, line.name]))),
    read_at: now,
  };
}

// With home away nobody hears of a notice lifted or prolonged, and one that suspends the schedules would silence them
// until home is back. So it ends at the restoration time it names ("HH:MM DD.MM.YYYY" in Kyiv), or without one
// NOTICE_MS after home's last push.
export function over(end, homeAt, now) {
  if (now - homeAt < LEASE_MS) return false;
  const utc = stamp((end || "").split(" ").reverse().join(" "));
  if (!utc) return now - homeAt >= NOTICE_MS;
  // The first of the hour that comes twice, as parse_dtek_datetime in app/timeutil.py.
  const summer = utc - 3 * 3600 * 1000;
  return now >= (parseInt(KYIV_HOUR.format(summer), 10) === new Date(utc).getUTCHours() ? summer : summer + 3600 * 1000);
}

// A baseline or a snapshot without a notice that is over.
const standing = (known, homeAt, now) =>
  known?.outage && over(known.outage.end, homeAt, now) ? { ...known, outage: null, clear_streak: 0 } : known;

const NO_NOTICE = { sub_type: "", start_date: "", end_date: "", type: "" };
const HOUSE = "house";
const asAnswered = (read, homeAt, now) => ({
  building: HOUSE,
  answer: {
    result: true,
    data: { [HOUSE]: over(read.house.end_date, homeAt, now) ? { ...read.house, ...NO_NOTICE } : read.house },
    updateTimestamp: read.house_ts,
  },
  fact: read.fact,
  names: read.names,
  read_at: read.read_at,
});

// Where dtek-brain takes the house's schedule and notice from for a message.
function contextOf(push, home, edge, now) {
  const read = json(edge.read);
  const baseline = standing(push.baseline, home?.at, now);
  return read && (!baseline || !home.at || read.read_at >= home.at)
    ? { ...asAnswered(read, home?.at, now), baseline }
    : baseline
      ? { baseline, read_at: home.at }
      : {};
}

function insertRun(env, row) {
  const columns = Object.keys(row);
  return env.DB.prepare(`INSERT INTO runs (${columns.join(", ")}) VALUES (${columns.map(() => "?").join(", ")})`).bind(
    ...columns.map((c) => row[c] ?? null),
  );
}

export class Watcher extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    // Answered without waking the object.
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair("ping", "pong"));
  }

  async fetch(request) {
    const source = new URL(request.url).pathname.split("/").pop();
    const body = this.ctx.getWebSockets().length < PAGES_MAX ? await pageBody(this.env, source, Date.now()) : null;
    if (!body) return new Response("no read yet", { status: 503, headers: NO_CACHE });
    await putKv(this.env, OPEN + source, 1, Date.now()).run();
    const { 0: client, 1: server } = new WebSocketPair();
    this.ctx.acceptWebSocket(server);
    server.send(body);
    return new Response(null, { status: 101, webSocket: client });
  }

  async tell(source) {
    const pages = this.ctx.getWebSockets();
    if (!pages.length) {
      await this.env.DB.prepare("DELETE FROM kv WHERE name = ?").bind(OPEN + source).run();
      // One may have come meanwhile.
      if (this.ctx.getWebSockets().length) await putKv(this.env, OPEN + source, 1, Date.now()).run();
      return;
    }
    const body = await pageBody(this.env, source, Date.now());
    if (!body) return;
    for (const page of pages) {
      try {
        page.send(body);
      } catch {}
    }
  }

  webSocketClose(page, code) {
    try {
      page.close(code === 1005 || code === 1006 ? 1000 : code);
    } catch {}
  }

  mode() {
    return modeOf(this.env);
  }

  async wakeToSend() {
    const at = nextSend(await this.ctx.storage.get("outbox"), Date.now() + 500);
    if (at === null) return;
    const alarm = await this.ctx.storage.getAlarm();
    if (alarm === null || alarm > at || alarm < Date.now() - ALARM_LATE_MS) await this.ctx.storage.setAlarm(at);
  }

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

  async enqueue(source, items) {
    const outbox = (await this.ctx.storage.get("outbox")) || [];
    outbox.push(...items);
    await this.ctx.storage.put({ source, outbox });
    await this.wakeToSend();
    return { queued: items.length };
  }

  // Never a token in the answer.
  async status(source) {
    const got = await this.ctx.storage.get(["reserve", "shadow", "outbox", "fact_update", "shown", "shadow_shown"]);
    const { home, edge } = await rowsFor(this.env, source);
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
      fact_update: got.get("fact_update") || null,
      read_at: json(edge.read)?.read_at || null,
      power: json(edge.power),
      power_watched_from: edge.power_from || null,
      page_at: edge.page_at || null,
    };
  }

  async test(source, body) {
    if (this.mode() !== "test") return { error: "MODE is not test" };
    const { home } = await rowsFor(this.env, source);
    if (!home?.body?.baseline) return { error: "no push from the home service yet" };
    const baseline = structuredClone(home.body.baseline);
    if (body.forget === "days" || body.forget === "all") Object.assign(baseline, { days: [] });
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

  async download(row, source, dir, groups) {
    row.colo = dir ? `${COPY}/hidden` : COPY;
    const key = `copy_${dir}`;
    const held = await this.ctx.storage.get(key);
    const kept = held?.groups === groups.join() ? held : null;
    try {
      return await within(COPY_TIMEOUT_MS, async (signal) => {
        const headers = kept ? { "if-none-match": kept.etag } : {};
        const response = await fetch(`${COPY_URL}/${dir}dtek-${source}.json`, { headers, signal });
        row.http = response.status;
        if (kept && response.status === 304) return kept.file;
        if (!response.ok) {
          await response.body?.cancel();
          if (dir && response.status === 404) return null;
          throw new Error(`HTTP ${response.status}`);
        }
        const file = readCopy(await response.text(), groups);
        const etag = response.headers.get("etag");
        if (etag) await this.ctx.storage.put(key, { etag, groups: groups.join(), file });
        return file;
      });
    } catch (e) {
      throw new Error(`${row.colo}: ${e.message}`);
    }
  }

  async schedule(row, source, { all, shown }, now) {
    const main = await this.download(row, source, "", all);
    if (main.ok === undefined) throw new Error(`${COPY}: no status`);
    const wrong = main.fact && flaw(main.fact, shown);
    if (main.ok && main.fact) {
      if (wrong) throw new Error(`${COPY}: ${wrong}`);
      if (!(now - main.seen <= COPY_FRESH_MS)) throw new Error(`${COPY}: not renewed for hours`);
      return main.fact;
    }
    const why = main.ok ? "no schedule" : main.code;
    const hidden = await this.download(row, source, "hidden/", all);
    if (!hidden?.fact || !(now - hidden.seen <= COPY_FRESH_MS)) throw new Error(`${COPY}: ${why}`);
    const hiddenWrong = flaw(hidden.fact, shown);
    if (hiddenWrong) throw new Error(`${row.colo}: ${hiddenWrong}`);
    if (!main.fact || wrong || stamp(main.fact.update) <= stamp(hidden.fact.update)) return hidden.fact;
    row.colo = COPY;
    return main.fact;
  }

  async read(source) {
    const now = Date.now();
    const got = await this.ctx.storage.get(["fact_update", "layout", "reserve"]);
    if (got.get("layout") !== LAYOUT) {
      await this.ctx.storage.delete(OBSOLETE);
      await this.ctx.storage.put("layout", LAYOUT);
    }
    const { home, edge } = await rowsFor(this.env, source);
    const push = home?.body || {};
    const row = { at: now, source, interval: INTERVAL_MIN, ok: 0, refreshed: 0, fact_changed: 0 };
    const writes = [];
    try {
      const groups = groupsOf(push);
      if (!groups.all.length) throw new Error("home has pushed no group of the house");
      const fact = await this.schedule(row, source, groups, now);
      const known = got.get("reserve")?.baseline || push.baseline;
      const left = standing(known, home.at, now);
      const read = readFrom(push, left?.outage, fact, now);
      const { house } = read;
      Object.assign(row, {
        ok: 1,
        groups: groups.all.join(","),
        // Same test the site uses to show a notice instead of "no outage".
        outage: house.sub_type || house.start_date || house.end_date ? `${house.start_date}|${house.end_date}` : "",
        notice: house.sub_type ? `${house.type}:${house.sub_type}`.slice(0, 120) : null,
        updated_ts: read.house_ts,
        fact_update: fact.update,
        fact_changed: fact.update !== got.get("fact_update") ? 1 : 0,
      });
      await this.ctx.storage.put({ source, fact_update: fact.update });
      // The copy lags DTEK by up to 20 min, and is not renewed for a new stamp alone: home may know a newer schedule.
      if (stamp(fact.update) < Math.max(stamp(push.snapshot.schedule_updated), stamp(json(edge.read)?.fact?.update))) {
        // A notice just over still lets out the schedules it kept back: dtek-brain fills in the newest days it knows.
        // And a turn that home, back again, did not claim must end.
        if (left !== known || (edge.since && now - home.at < LEASE_MS)) {
          Object.assign(row, await this.turn(source, { ...read, fact: { ...fact, data: {} } }));
        }
        row.mode = "older";
      } else {
        Object.assign(row, await this.turn(source, read));
        if (!row.error) writes.push(setEdge(this.env, source, { read: JSON.stringify(read) }));
      }
      if (row.error) row.ok = 0;
    } catch (e) {
      Object.assign(row, { ok: 0, error: String(e.message || e).slice(0, 300) });
    }
    row.ms = Date.now() - now;
    const taken = writes.length > 0;
    writes.push(insertRun(this.env, row));
    await this.env.DB.batch(writes);
    await this.wakeToSend();
    if (taken && this.ctx.getWebSockets().length) await this.tell(source);
  }

  // Beside `read`, in a run of its own: neither waits for the other, fails with it or takes its CPU.
  async channel(source) {
    const now = Date.now();
    const row = { at: now, source: "channel", interval: INTERVAL_MIN, ok: 0, refreshed: 0, fact_changed: 0 };
    const writes = [];
    try {
      const posts = await downloadChannel();
      const { home, edge } = await rowsFor(this.env, source);
      // Home may have come back meanwhile.
      if (!channelWanted(this.env, home, now)) return;
      const push = home.body;
      const own = await this.ctx.storage.get("emergency");
      const mine = own?.state.read_at > push.emergency.read_at ? own : null;
      const input = JSON.stringify(posts);
      Object.assign(row, { mode: "reserve", home_age: Math.round((now - home.alive_at) / 1000), queued: 0 });
      let state = mine && mine.input === input ? { ...mine.state, read_at: now } : null;
      const items = [];
      if (!state) {
        const reply = JSON.parse(
          await this.env.BRAIN.emergency(
            JSON.stringify({
              source,
              now,
              lang: push.lang || "uk",
              groups: push.groups || [],
              ...contextOf(push, home, edge, now),
              state: mine?.state || push.emergency,
              posts,
            }),
          ),
        );
        state = reply.state;
        for (const text of reply.texts) {
          for (const chat of push.chat_ids || []) items.push({ chat: String(chat), text, expires: now + MESSAGE_TTL_MIN * 60 * 1000, attempts: 0 });
        }
        Object.assign(row, { fact_changed: 1, queued: items.length, texts: reply.texts.length ? JSON.stringify(reply.texts) : null });
      }
      // Nothing but the storage is awaited from here to `put`, so nothing else of this object comes in between.
      const outbox = (await this.ctx.storage.get("outbox")) || [];
      await this.ctx.storage.put({ source, emergency: { state, input }, outbox: [...outbox, ...items] });
      writes.push(putKv(this.env, EMERGENCY + source, state, now));
      row.ok = 1;
    } catch (e) {
      row.error = String(e.message || e).slice(0, 300);
      console.warn(`${source}: channel: ${row.error}`);
    }
    row.ms = Date.now() - now;
    await this.env.DB.batch([...writes, insertRun(this.env, row)]);
    await this.wakeToSend();
  }

  async turn(source, read) {
    const { house, fact, read_at: now } = read;
    const mode = this.mode();
    if (mode === "off") return { mode };
    // No claim gets in between: a home that comes back gets the baseline of exactly what was queued.
    return this.ctx.blockConcurrencyWhile(async () => {
      try {
        const { home, edge } = await rowsFor(this.env, source);
        const push = home?.body || {};
        if (!push.baseline) return { mode: "no push" };
        const homeAge = home.at ? Math.round((now - home.at) / 1000) : null;
        const got = await this.ctx.storage.get(["reserve", "shadow", "outbox", ...Object.values(SHOWN)]);
        const homeInCharge = homeAge !== null && homeAge < LEASE_MIN * 60;
        if (homeInCharge) {
          if (got.get("reserve") || edge.since) {
            await setEdge(this.env, source, { since: null }).run();
            await this.ctx.storage.delete("reserve");
            console.warn(`${source}: the home service pushed without claiming; the reserve stops`);
          }
          if (mode !== "test") return { mode: "home", home_age: homeAge };
        } else if (got.get("shadow")) {
          await this.ctx.storage.delete("shadow");
        }
        const key = homeInCharge ? "shadow" : "reserve";
        const state = got.get(key);
        // The chats have seen home's baseline days (its messages and its mini app): starting from them, a takeover
        // does not send today's schedule once more. But under a notice that suspends the schedules home only records
        // them: then only what the reserve itself has shown counts.
        const untold = key === "reserve" && push.baseline.outage?.schedules_suspended;
        const seen = !state && !untold && Array.isArray(push.baseline.days) ? push.baseline.days : null;
        const shown = seen || got.get(SHOWN[key]);
        if (key === "reserve" && !edge.since) {
          // Before anything is queued: from now on a claim comes to this object, and waits for this turn.
          await setEdge(this.env, source, { since: state ? state.since : now }).run();
        }
        // dtek-brain only when something changed: a cold call of it costs well over the 10 ms of CPU.
        const input = `${fact.update}|${KYIV_DATE.format(now)}|${JSON.stringify(house)}`;
        if (state && state.input === input && !confirming(state.baseline) && shown !== undefined) {
          return { mode: key, home_age: homeAge };
        }
        const reply = JSON.parse(
          await this.env.BRAIN.process(
            JSON.stringify({
              source,
              now,
              ...asAnswered(read, home.at, now),
              baseline: standing(state ? state.baseline : push.baseline, home.at, now),
              fingerprint: push.fingerprint,
              lang: push.lang,
              notify_outages: push.notify_outages,
              groups: push.groups || [],
              shown: shown || [],
            }),
          ),
        );
        const { texts } = reply;
        const chats = homeInCharge ? [] : push.chat_ids || [];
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
        const said = texts.length ? JSON.stringify(texts) : null;
        return { mode: key, home_age: homeAge, events: reply.events.length, queued, texts: said };
      } catch (e) {
        return { mode, error: `reserve: ${String(e).slice(0, 280)}` };
      }
    });
  }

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
    // What a read or the power watch queued during the sends comes after what was there.
    const added = (await this.ctx.storage.get("outbox")).slice(outbox.length);
    await this.ctx.storage.put("outbox", [...keep, ...added]);
  }
}

// As parse_battery at home.
function percent(soc) {
  return Number.isFinite(soc) ? `${Math.round(soc)}%` : "N/A";
}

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

// VRM attribute ids: 471 the AC input (0 n/a, 1 grid, 2 generator, 3 shore, 240 inverting), 144 the battery's SOC,
// 243 its power (positive while charging). Not VRM's ~100 KB diagnostics: a run that read them took 18 ms of CPU.
const VRM_GRID = "471";
const VRM_SOC = "144";
const VRM_BATTERY_W = "243";
const AC_INPUTS = new Set([0, 1, 2, 3, 240]);

// A grid value outside AC_INPUTS is one VRM averaged over a change.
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
    noteFailure(kv, "victron", e);
    return before;
  }
}

function victronPower(victron, now) {
  if (!victron || typeof victron.grid !== "boolean" || !(now - victron.grid_at <= POWER_FRESH_MS)) return null;
  return { on: victron.grid, at: victron.grid_at, battery: percent(victron.soc) };
}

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

async function readDeye(env, homes, kv, writes, now) {
  const serials = deyeSerials(env);
  for (const [name, error] of Object.entries(serials.failures)) {
    console.warn(`deye: ${error}`);
    noteFailure(kv, name, error);
  }
  const devices = Object.keys(SOURCES).flatMap((source) => deyeDevices(serials, source));
  if (!devices.length || (kv.deye && now - kv.deye.at < DEYE_EVERY_MS)) return kv.deye || null;
  const pushed = homes[DEYE_HOLDER]?.body?.deye;
  const base = pushed?.base_url || DEYE_BASE_URL;
  try {
    const own = !(pushed?.token && pushed.expires_at > now);
    let token = own ? await deyeToken(env, base, kv, writes, now) : pushed.token;
    let data = token ? await deyeLatest(base, token, devices) : null;
    if (data && !data.success && own) {
      // A token of its own that Deye refuses (home got a new one, say): one more try.
      kv.deye_token = null;
      token = await deyeToken(env, base, kv, writes, now);
      data = token ? await deyeLatest(base, token, devices) : null;
    }
    if (data && !data.success) throw new Error(`device/latest: ${data.code} ${data.msg}`);
    if (!data) return kv.deye || null;
    const before = kv.deye;
    kv.deye = { at: now, items: data.deviceDataList || [] };
    writes.push(putKv(env, "deye", kv.deye, now));
    noteGridDay(env, homes, kv, before, kv.deye, writes, now);
  } catch (e) {
    console.warn(`deye: ${e}`);
    noteFailure(kv, "deye", e);
  }
  return kv.deye || null;
}

// DEYE_RESERVE_NIGHT_START / _END's defaults at home.
const GRID_DAY_HOURS = { night_start_h: 23, night_end_h: 7 };
// As GridDay.MAX_GAP at home.
const GRID_DAY_GAP_MS = 10 * 60 * 1000;
const KYIV_HOUR = new Intl.DateTimeFormat("en-GB", { timeZone: "Europe/Kyiv", hour: "numeric", hourCycle: "h23" });

function gridCounter(item) {
  const at = Number(item?.collectionTime) * 1000;
  const point = (item?.dataList || []).find((p) => p.key === "DailyEnergyPurchased");
  const kwh = parseFloat(point?.value);
  return Number.isFinite(at) && at > 0 && Number.isFinite(kwh) ? { at, kwh } : null;
}

// As GridDay.follow at home (app/inverter/grid_day.py): change both together.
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

function noteGridDay(env, homes, kv, before, after, writes, now) {
  const kept = { ...(kv.grid_day || {}) };
  const { inverter } = deyeSerials(env);
  let noted = false;
  for (const source of Object.keys(SOURCES)) {
    if (!SOURCES[source].inverter) continue;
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

function inverterPower(deye, sn, now) {
  const item = (deye?.items || []).find((it) => it.deviceSn === sn);
  const at = Number(item?.collectionTime) * 1000;
  if (!item || !(now - at <= POWER_FRESH_MS)) return null;
  const values = Object.fromEntries((item.dataList || []).map((point) => [point.key, point.value]));
  const gridV = [values.GridVoltageL1L2, values.GridVoltageL1].map(parseFloat).find(Number.isFinite);
  return { on: gridV !== undefined && gridV >= DEYE_MIN_GRID_V, at, battery: percent(parseFloat(values.SOC)) };
}

async function watchPower(env, now, homes, edges, kv) {
  const mode = modeOf(env);
  const watch = {};
  const wanted = {};
  for (const source of WATCHED) {
    const heard = homes[source]?.alive_at;
    watch[source] = mode !== "off" && Boolean(heard) && now - heard >= LEASE_MS;
    wanted[source] = pageWanted(edges[source], now);
  }
  const writes = [];
  const page = (source, key) => wanted[source] && !pushedFresh(homes[source], key, now);
  const victron = watch.kem || page("kem", "victron") ? await readVictron(env, kv, writes, now) : null;
  const deye = watch.krem || page("kem", "deye_items") || page("krem", "deye_items")
    ? await readDeye(env, homes, kv, writes, now)
    : null;
  for (const source of WATCHED) {
    const edge = edges[source] || {};
    if (!watch[source]) {
      if (edge.power_from) {
        writes.push(setEdge(env, source, { power_from: null }));
        console.warn(`${source}: the home service is back; the reserve stops watching the power`);
      }
      continue;
    }
    const observed = SOURCES[source].power === "victron" ? victronPower(victron, now) : inverterPower(deye, deyeSerials(env).inverter, now);
    try {
      await judgePower(env, source, homes[source], edge, observed, now, writes);
    } catch (e) {
      console.error(`${source}: power: ${e}`);
    }
  }
  if (writes.length) await env.DB.batch(writes);
}

async function readSun(env, now, homes, kv) {
  const source = Object.keys(SOURCES).find((name) => SOURCES[name].inverter);
  const from = homes[source]?.body?.inverter?.sun_source;
  if (!from || (kv.sun && now - kv.sun.at < SUN_EVERY_MS)) return;
  const hourly = await within(SUN_TIMEOUT_MS, async (signal) => {
    const response = await fetch(`${SUN_URL}?${new URLSearchParams(from.query)}`, { signal });
    if (!response.ok) {
      await response.body?.cancel();
      throw new Error(`HTTP ${response.status}`);
    }
    return (await response.json()).hourly;
  });
  if (!hourly?.time?.length) throw new Error("an empty answer");
  await putKv(env, "sun", { at: now, hourly, pv_per_gti: from.pv_per_gti }, now).run();
}

function noteFailure(kv, name, e) {
  kv.failures = { ...kv.failures, [name]: String(e?.message || e).slice(0, 100) };
}

async function checkPower(env, now, homes, kv) {
  const writes = [];
  const [victron, deye] = [await readVictron(env, kv, writes, now), await readDeye(env, homes, kv, writes, now)];
  const before = kv.power_check || {};
  const found = {};
  for (const source of WATCHED) {
    const [name, reading] = SOURCES[source].power === "victron" ? ["victron", victron] : ["deye", deye];
    const observed = name === "victron" ? victronPower(victron, now) : inverterPower(deye, deyeSerials(env).inverter, now);
    const error = kv.failures?.[name] || (observed ? null : reading ? "no fresh reading" : "no access") ||
      (SOURCES[source].batteries && kv.failures?.batteries);
    if (!error) continue;
    // The first error is kept: a text that changes would be a new alert each time.
    found[source] = { since: now, error, ...before[source], fails: (before[source]?.fails || 0) + 1 };
    console.warn(`${source}: power check failed (${found[source].fails}): ${error}`);
  }
  kv.power_check = found;
  writes.push(putKv(env, "power_check", found, now));
  await env.DB.batch(writes);
}

async function checkChannel(env, now, kv) {
  let found = null;
  try {
    await downloadChannel();
  } catch (e) {
    const before = kv.channel_check;
    found = { since: now, error: String(e.message || e).slice(0, 100), ...before, fails: (before?.fails || 0) + 1 };
    console.warn(`channel check failed (${found.fails}): ${e}`);
  }
  await putKv(env, "channel_check", found, now).run();
}

// The first error since then: a text that changes would be a new alert each time.
async function troublesOf(env, source, push, now) {
  const [good, check, channel_check] = await env.DB.batch([
    lastGood(env, source),
    env.DB.prepare("SELECT value FROM kv WHERE name = 'power_check'"),
    env.DB.prepare("SELECT value FROM kv WHERE name = 'channel_check'"),
  ]);
  const power_check = json(check.results[0]?.value);
  const found = [];
  const last = good.results[0].at;
  if (last && now - last > READ_LATE_MS) {
    const failed = await env.DB.prepare("SELECT error FROM runs WHERE source = ? AND at >= ? AND ok = 0 ORDER BY at LIMIT 1")
      .bind(source, last).first();
    found.push({ what: "DTEK", since: last, error: (failed?.error || "nothing is read").slice(0, 100) });
  }
  const power = power_check?.[source];
  if (power?.fails >= POWER_CHECK_FAILS) found.push({ what: "power", since: power.since, error: power.error });
  const channel = push.emergency && json(channel_check.results[0]?.value);
  if (channel?.fails >= POWER_CHECK_FAILS) found.push({ what: "channel", since: channel.since, error: channel.error });
  return found;
}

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
  const context = contextOf(push, home, edge, now);
  const reply = JSON.parse(
    await env.BRAIN.power(JSON.stringify({ source, now, lang: push.lang || "uk", groups: push.groups || [], ...context, state, observed })),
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
    battery_at: battery?.battery_at ?? null,
  };
}

export function newerItems(...lists) {
  const by = new Map();
  for (const item of lists.flat()) {
    const was = item?.deviceSn ? by.get(item.deviceSn) : undefined;
    if (item?.deviceSn && (!was || Number(item.collectionTime) > Number(was.collectionTime))) by.set(item.deviceSn, item);
  }
  return [...by.values()];
}

// Without one in home's pushes home no longer follows the channel for this source: the reserve's own is a leftover.
export const newerEmergency = (own, pushed) => (pushed && own?.read_at > pushed.read_at ? own : pushed) ?? null;

async function pageBody(env, source, now) {
  const [edgeRow, homeRow, kvRows] = await env.DB.batch([
    env.DB.prepare("SELECT read, power FROM edge WHERE source = ?").bind(source),
    env.DB.prepare("SELECT at, alive_at, body FROM home WHERE source = ?").bind(source),
    env.DB.prepare("SELECT name, value FROM kv WHERE name IN ('victron', 'deye', 'grid_day', 'sun', ?)").bind(EMERGENCY + source),
  ]);
  const edge = edgeRow.results[0] || {};
  const read = json(edge.read);
  const push = json(homeRow.results[0]?.body) || {};
  const pushedAt = homeRow.results[0]?.at || 0;
  const pushed = push.snapshot && pushedAt && (!read || pushedAt > read.read_at) ? push.snapshot : null;
  if (!read && !pushed) return null;
  const kv = Object.fromEntries(kvRows.results.map((row) => [row.name, json(row.value)]));
  let victron = null;
  const v = SOURCES[source].victron ? newerVictron(kv.victron, push.victron) : null;
  if (v) {
    const agreeing = [json(edge.power), push.power].find((p) => p && p.on === v.grid);
    victron = { ...v, grid_since: v.grid_since ?? agreeing?.since ?? null };
  }
  const serials = deyeSerials(env);
  const mine = new Set(deyeDevices(serials, source));
  const items = newerItems(kv.deye?.items || [], push.deye_items || []).filter((item) => mine.has(item.deviceSn));
  const deye = mine.size && items.length && {
    items,
    batteries: SOURCES[source].batteries ? serials.batteries : [],
    main: SOURCES[source].inverter ? serials.inverter : null,
    min_grid_voltage: DEYE_MIN_GRID_V,
  };
  const dtek = pushed
    ? { snapshot: standing(pushed, pushedAt, now), read_at: pushedAt }
    : { ...asAnswered(read, pushedAt, now), baseline: standing(push.baseline, pushedAt, now) };
  return env.BRAIN.page(
    JSON.stringify({
      source,
      now,
      ...dtek,
      groups: push.groups || [],
      lang: push.lang || "uk",
      victron,
      deye: deye || null,
      inverter: SOURCES[source].inverter ? push.inverter || null : null,
      grid_day: SOURCES[source].inverter ? kv.grid_day?.[source] || null : null,
      sun: SOURCES[source].inverter && kv.sun?.at > (homeRow.results[0]?.alive_at || 0) ? kv.sun : null,
      powers: SOURCES[source].inverter ? [json(edge.power), push.power || null] : [],
      emergency: newerEmergency(kv[EMERGENCY + source], push.emergency),
    }),
  );
}

// As webapp in app/api.py.
const pageOf = (source) => PAGE_HTML.replace('data-source=""', `data-source="${source}"`);

async function standIn(request, env, source) {
  let origin = null;
  try {
    origin = await within(ORIGIN_TIMEOUT_MS, (signal) => fetch(request, { signal }));
  } catch {}
  if (origin && !ORIGIN_DOWN.has(origin.status)) return origin;
  if (request.method !== "GET") return origin || new Response("dtek-service is away", { status: 503, headers: NO_CACHE });
  await origin?.body?.cancel();
  // Only a page served here marks demand, so nothing on workers.dev can make the reserve read.
  try {
    const now = Date.now();
    await env.DB.prepare(
      "INSERT INTO edge (source, page_at) VALUES (?, ?) ON CONFLICT (source) DO UPDATE SET page_at = excluded.page_at " +
        "WHERE edge.page_at IS NULL OR edge.page_at < ?",
    ).bind(source, now, now - PAGE_MARK_MS).run();
  } catch (e) {
    console.warn(`${source}: page not marked: ${e}`);
  }
  return new Response(pageOf(source), { headers: { "content-type": "text/html; charset=utf-8", ...NO_CACHE } });
}

// Called every minute by the cron: only an object with a page open (noted in kv) may be woken.
async function tellPages(env, source, kv) {
  if (!kv[OPEN + source]) return;
  try {
    await watcher(env, source).tell(source);
  } catch (e) {
    console.warn(`${source}: open pages not told: ${e}`);
  }
}

async function pageData(request, env, source) {
  if (request.headers.get("upgrade") === "websocket") {
    if (request.headers.get("origin") !== `https://${PAGES_HOST}`) return new Response("forbidden", { status: 403 });
    return watcher(env, source).fetch(request);
  }
  // The page's fallback when the account's Durable Objects are refused: from D1 alone.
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

// As _extras in app/edge.py.
const ALIVE_KEYS = ["power", "victron", "deye_items", "inverter", "emergency"];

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
    if (body.ask === "emergency") {
      const [, left] = await env.DB.batch([...writes, env.DB.prepare("SELECT value FROM kv WHERE name = ?").bind(EMERGENCY + source)]);
      return { ok: true, emergency: json(left.results[0]?.value) };
    }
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
  return { ok: true, troubles: await troublesOf(env, source, body, now) };
}

async function claimedMarks(env, source) {
  if (!SOURCES[source].inverter) return null;
  const row = await env.DB.prepare("SELECT value FROM kv WHERE name = 'grid_day'").first();
  return json(row?.value)?.[source] || null;
}

async function claimSource(env, source, body, now) {
  const grid_day = await claimedMarks(env, source);
  return { ...(await claimTurn(env, source, body, now)), grid_day };
}

async function claimTurn(env, source, body, now) {
  const { home, edge } = await rowsFor(env, source);
  if (body.power) {
    const watched = edge.power_from ? json(edge.power) : null;
    // A state only first seen here has no known since, and home's own is better.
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
  ]);
}

export default {
  async scheduled(controller, env) {
    const now = Date.now();
    const at = new Date(controller.scheduledTime);
    const { homes, edges, kv, reads } = await allRows(env);
    const minute = env.PAUSED !== "1" && at.getUTCMinutes() === CHECK_MINUTE;
    const check = minute && at.getUTCHours() % CHECK_EVERY_H === 0;
    const good = minute ? await env.DB.batch(WATCHED.map((source) => lastGood(env, source))) : [];
    const due = WATCHED.filter((source, i) => {
      if (!readsWanted(env, homes[source], edges[source] || {}, now)) {
        return check || (minute && now - good[i].results[0].at > READ_AGAIN_MS);
      }
      const last = reads[source];
      const lease = (homes[source]?.at || 0) + LEASE_MS;
      // At the lease's end whenever the last read was, so that a takeover is not a whole interval late.
      return now - last >= READ_EVERY_MS || (last < lease && lease <= now);
    });
    // Beside the rest, which must not wait for the copy's timeouts.
    const ask = async (source, what) => {
      try {
        await watcher(env, source)[what](source);
      } catch (e) {
        console.error(`${source}: ${what}: ${e}`);
      }
    };
    const reading = Promise.all([
      ...due.map((source) => ask(source, "read")),
      ...due.filter((source) => channelWanted(env, homes[source], now)).map((source) => ask(source, "channel")),
    ]);
    if (env.PAUSED !== "1") {
      const hourly = minute && Object.keys(kv.power_check || {}).length > 0;
      const alive = WATCHED.every((source) => homes[source]?.alive_at && now - homes[source].alive_at < LEASE_MS);
      try {
        // Away, watchPower reads both itself.
        if ((check || hourly) && alive) await checkPower(env, now, homes, kv);
      } catch (e) {
        console.error(`power check: ${e}`);
      }
      try {
        const told = WATCHED.some((source) => homes[source]?.body?.emergency && now - homes[source].alive_at < LEASE_MS);
        if (told && (check || (minute && kv.channel_check))) await checkChannel(env, now, kv);
      } catch (e) {
        console.error(`channel check: ${e}`);
      }
      try {
        if (minute) await readSun(env, now, homes, kv);
      } catch (e) {
        console.warn(`sun: ${e}`);
      }
      try {
        await watchPower(env, now, homes, edges, kv);
      } catch (e) {
        console.error(`power: ${e}`);
      }
      // Every minute, as what a page says also goes by the time.
      for (const source of WATCHED) await tellPages(env, source, kv);
    }
    if (at.getUTCHours() === 3 && at.getUTCMinutes() === 0) await prune(env, now);
    await reading;
  },

  async fetch(request, env) {
    const url = new URL(request.url);
    const page = pageSource(url);
    if (page) return standIn(request, env, page);
    const data = url.pathname.match(/^\/page\/([a-z]+)$/);
    if (request.method === "GET" && data && SOURCES[data[1]]?.page) return pageData(request, env, data[1]);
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
      : await watcher(env, source).status(source);
    return Response.json(result);
  },
};
