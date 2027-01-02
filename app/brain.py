"""dtek-brain on the reserve (edge/brain.py): must decide exactly as a cycle and the monitors here do."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Iterable, Optional

from app.dtek.models import DaySchedule, Snapshot
from app.dtek.protocol import build_snapshot, parse_fact, parse_house
from app.engine.detector import Baseline, detect
from app.engine.emergency import follow
from app.engine.events import Event, ScheduleEvent
from app.engine.hold import hold
from app.inverter.grid_day import GridDay
from app.inverter.reading import STALE_S, DeyeError, InverterReading, parse_device_latest
from app.inverter.sun import daily, hourly
from app.notify.messages import render_days, render_emergency, render_power
from app.notify.router import event_texts
from app.page import page_payload
from app.power.state import PowerState, PowerStatus, next_state
from app.power.verdict import Actual
from app.timeutil import KYIV_TZ

# The GX logs to VRM every minute.
VICTRON_FRESH = timedelta(minutes=10)
BATTERY_FRESH = timedelta(minutes=5)
# Kept equal to DEYE_MIN_GRID_VOLTAGE at home.
MIN_GRID_V = 100.0
# Kept equal to the defaults of DEYE_RESERVE_NIGHT_START / _END at home.
NIGHT_START_H, NIGHT_END_H = 23, 7


def describe(event: Event) -> str:
    if isinstance(event, ScheduleEvent):
        return f"schedule {event.day.isoformat()} {event.change.value}"
    return f"outage {event.change.value}"


def to_show(shown: dict[date, DaySchedule], events: Iterable[Event], snapshot: Snapshot,
            now: datetime) -> tuple[dict[date, DaySchedule], list[DaySchedule]]:
    local_now = now.astimezone(KYIV_TZ)
    today = local_now.date()
    reported = {e.day for e in events if isinstance(e, ScheduleEvent)}
    seen: dict[date, DaySchedule] = {}
    due: list[DaySchedule] = []
    for day in (today, today + timedelta(days=1)):
        previous, current = shown.get(day), snapshot.day(day)
        if current is None or snapshot.schedules_suspended:
            if previous is not None:
                seen[day] = previous
            continue
        from_hour = local_now.hour if day == today else 0
        if day not in reported and (previous is None or previous.view(from_hour) != current.view(from_hour)):
            due.append(current)
        seen[day] = current
    return seen, due


def _at(ms: Optional[float]) -> Optional[datetime]:
    return datetime.fromtimestamp(ms / 1000, KYIV_TZ) if ms else None


def _snapshot(request: dict, fetched_at: datetime, baseline: Optional[Baseline]) -> Snapshot:
    read = build_snapshot(
        request["source"],
        parse_house(request["answer"], request["building"]),
        parse_fact(request["fact"]),
        request.get("names") or {},
        fetched_at,
        request.get("groups") or (),
    )
    return hold(read, baseline, _at(request["now"]))


def deye_readings(deye: Optional[dict]) -> dict[str, InverterReading]:
    readings = {}
    for item in (deye or {}).get("items") or []:
        try:
            readings[item.get("deviceSn")] = parse_device_latest(item, deye.get("min_grid_voltage", MIN_GRID_V))
        except DeyeError:
            continue
    return readings


def power_now(victron: Optional[dict], deye: Optional[dict], now: datetime) -> tuple[Optional[Actual], list[dict]]:
    """`victron` and `deye` as worker.js reads them; `deye["items"]` is device/latest's deviceDataList."""
    actual, rows = None, []
    if victron:
        grid_at = _at(victron.get("grid_at"))
        if victron.get("grid") is not None and grid_at is not None and now - grid_at <= VICTRON_FRESH:
            actual = Actual(bool(victron["grid"]), _at(victron.get("grid_since")))
        battery_at = _at(victron.get("battery_at"))
        if victron.get("soc") is not None and battery_at is not None:
            rows.append({"name": "home", "soc": victron["soc"], "battery_w": victron.get("battery_w"),
                         "stale": now - battery_at > BATTERY_FRESH})
    readings = deye_readings(deye)
    grids = set()
    for name, sn in (deye or {}).get("batteries") or []:
        reading = readings.get(sn)
        if reading is None:
            continue
        stale = (now - reading.at).total_seconds() > STALE_S
        rows.append({"name": name, "soc": reading.soc, "battery_w": reading.battery_w, "stale": stale})
        if not stale:
            grids.add(reading.grid_present)
    if actual is None and len(grids) == 1:
        actual = Actual(grids.pop(), None)
    return actual, rows


def grid_now(inverter: Optional[dict], states: list) -> Optional[Actual]:
    """As InverterMonitor.actual at home. `states` ({on, since}): the reserve's own first, then home's."""
    if inverter is None or inverter["stale"]:
        return None
    on = inverter["grid_present"]
    since = next((state.get("since") for state in states if state and state.get("on") == on), None)
    return Actual(on, _at(since))


def grid_split(reading: InverterReading, pushed: Optional[dict], own: Optional[dict]) -> tuple:
    hours = pushed or {}
    grid = GridDay(int(hours.get("night_start_h", NIGHT_START_H)), int(hours.get("night_end_h", NIGHT_END_H)))
    # `pushed` last: home's marks win where both have one.
    for marks in (own, pushed):
        if marks:
            grid.add(marks.get("day"), marks.get("marks"))
    return grid.split(reading) or (None, None)


def inverter_now(deye: Optional[dict], now: datetime, home: Optional[dict] = None,
                 grid_day: Optional[dict] = None, sun: Optional[dict] = None) -> Optional[dict]:
    """As InverterMonitor.payload at home."""
    reading = deye_readings(deye).get((deye or {}).get("main"))
    if reading is None:
        return None
    body = reading.to_dict(now, STALE_S)
    home = home or {}
    night, day = grid_split(reading, home.get("grid_day"), grid_day)
    # By the reading's own day: a reading still of yesterday (Deye failing) must not meet today's sun.
    forecasts = {**(home.get("sun") or {}), **(daily(hourly(sun, sun["pv_per_gti"])) if sun else {})}
    forecast = forecasts.get(reading.at.astimezone(KYIV_TZ).date().isoformat())
    body.update(grid_night_kwh=night, grid_day_kwh=day, pv_forecast_kwh=forecast)
    return body


def page(request: dict) -> dict:
    """`snapshot` as home pushed it, or a read with home's pushed `baseline`."""
    now = _at(request["now"])
    read_at = _at(request["read_at"])
    actual, batteries = power_now(request.get("victron"), request.get("deye"), now)
    inverter = inverter_now(request.get("deye"), now, request.get("inverter"), request.get("grid_day"),
                            request.get("sun"))
    actual = actual or grid_now(inverter, request.get("powers") or [])
    if request.get("snapshot"):
        snapshot = Snapshot.from_dict(request["snapshot"])
    else:
        snapshot = _snapshot(request, read_at, Baseline.from_dict(request.get("baseline")))
    return page_payload(snapshot, now, request["lang"], read_at, True, inverter, batteries, actual,
                        request.get("emergency"))


def _ms(at: datetime) -> int:
    return int(at.timestamp() * 1000)


def _context(request: dict) -> Optional[Snapshot]:
    baseline = Baseline.from_dict(request.get("baseline"))
    if request.get("answer"):
        return _snapshot(request, _at(request["read_at"]), baseline)
    if baseline is None:
        return None
    return Snapshot(request["source"], _at(request.get("read_at") or request["now"]), (),
                    tuple(baseline.days.values()), baseline.outage, "", "")


def power(request: dict) -> dict:
    """`state` round-trips through worker.js (null at first); `observed.at` is the reading's own time, not now."""
    now = _at(request["now"])
    stored = request.get("state")
    previous = PowerState(PowerStatus.ON if stored["on"] else PowerStatus.OFF, _at(stored["since"])) if stored else None
    observed = request["observed"]
    at = _at(observed["at"])
    state, transition = next_state(previous, PowerStatus.ON if observed["on"] else PowerStatus.OFF, at, at,
                                   observed.get("battery") or "N/A")
    texts = []
    if transition is not None:
        texts.append(render_power(transition, _context(request), now, request["lang"]))
    return {"state": {"on": state.status is PowerStatus.ON, "since": _ms(state.since)}, "texts": texts}


def emergency(request: dict) -> dict:
    """`state` as home pushed it or this gave it, `posts` as from `cut`."""
    now = _at(request["now"])
    district = request["state"]["district"]
    state, news = follow(request["state"], request["posts"], now, district)
    texts = [render_emergency(news, district, _context(request), now, request["lang"])] if news is not None else []
    return {"state": state, "texts": texts}


def process(request: dict) -> dict:
    """`shown` round-trips through worker.js: absent sends no schedules, [] means the chats were shown none."""
    now = _at(request["now"])
    baseline = Baseline.from_dict(request.get("baseline"), request["fingerprint"])
    snapshot = _snapshot(request, now, baseline)
    detection = detect(baseline, snapshot, now, request["fingerprint"])
    source = SimpleNamespace(name=request["source"], lang=request["lang"], notify_outages=request["notify_outages"])
    reply = {
        "baseline": detection.baseline.to_dict(),
        "texts": event_texts(source, detection.events, snapshot, now),
        "events": [describe(e) for e in detection.events],
        "initialized": detection.initialized,
    }
    shown: Optional[list] = request.get("shown")
    if shown is not None:
        seen, due = to_show({d.date: d for d in map(DaySchedule.from_dict, shown)}, detection.events, snapshot, now)
        if due:
            reply["texts"].append(render_days(due, snapshot, now, request["lang"]))
        reply["shown"] = [d.to_dict() for d in seen.values()]
    return reply
