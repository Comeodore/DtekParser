from __future__ import annotations

import asyncio
import logging
import statistics
from dataclasses import asdict, replace
from datetime import date, datetime, time, timedelta
from typing import Optional, Protocol

from deye_reserve.archive import Archive
from deye_reserve.config import Config
from deye_reserve.deye import ORDER_DONE, ORDER_ERRORS, ORDER_FINAL, DeyeError, DeyeRateLimited, tou_request
from deye_reserve.inputs import (Emergency, Forecast, InputError, LoadProfile, Schedule, changed_days, combine_forecast,
                                 load_profile, parse_schedule, rank_models)
from deye_reserve.journal import Journal
from deye_reserve.messages import (Report, change_reasons, log_line, night_line, render_alarm, render_charge,
                                   render_days, table_line)
from deye_reserve.planner import FULL_TABLE, Inputs, Planner, Table, local, simulate, table_now, window
from deye_reserve.reserve import FULL_AT_H, WINDOW, Lost, Reserve, find_lost, new_ones, remember, reserve, with_surprises
from deye_reserve.score import Day, score_day, sun_w
from deye_reserve.state import (load_state, read_json, save_state, table_to_list, tables_from_dict, tables_to_dict,
                                write_json)
from deye_reserve.timeutil import KYIV_TZ, now_kyiv

logger = logging.getLogger(__name__)


class Sources(Protocol):
    async def schedule(self) -> dict: ...
    async def inverter(self) -> dict: ...
    async def previous_runs(self, first: date, last: date) -> dict: ...
    async def sun(self) -> dict: ...
    async def ensemble(self) -> dict: ...


class Deye(Protocol):
    async def inverter_sn(self, station_id: int) -> str: ...
    async def history_power(self, station_id: int, start: datetime, end: datetime) -> list[dict]: ...
    async def read_tou(self, device_sn: str) -> tuple[Table, list[dict]]: ...
    async def update_tou(self, request: dict) -> str: ...
    async def order(self, order_id: str) -> dict: ...


class Messenger(Protocol):
    async def send(self, text: str) -> bool: ...


class ReserveService:
    # dtek-service polls the inverter every ~72 s.
    READING_MAX_AGE = timedelta(minutes=15)
    LOAD_DAYS = 7
    RETRY_INPUT = timedelta(minutes=15)
    RETRY_LOAD = timedelta(hours=1)
    COLLECT_LATE = timedelta(hours=36)
    ORDER_POLL_S = 5.0
    # With 30 s the order went unanswered (540) three times; a 120 s order of the same table was done in 5 s.
    ORDER_TIMEOUT_S = 120
    ORDER_WAIT_S = 150.0
    WRITE_ATTEMPTS = 4
    RETRY_AFTER_S = 300.0
    WRITE_BACKOFF = timedelta(minutes=30)
    KEEP_PLAN = timedelta(hours=6)
    SHADOW_GAP = timedelta(hours=1)
    CHARGE_MIN_W = 1000
    CHARGE_SAMPLE_DAYS = 7
    CHARGE_MIN_SAMPLES = 10
    CHARGE_GAP = timedelta(minutes=10)
    CHARGE_REPORT_MIN = 20
    START_WAIT = timedelta(minutes=1)
    START_PAUSE_S = 2.0

    def __init__(self, config: Config, sources: Sources, deye: Deye, messenger: Messenger,
                 clock=now_kyiv, sleep=asyncio.sleep):
        self.cfg = config
        self.p = config.params
        self.planner = Planner(config.params)
        self.sources = sources
        self.deye = deye
        self.messenger = messenger
        self._clock = clock
        self._sleep = sleep
        self._state_path = config.data_dir / "state.json"
        self.state = load_state(self._state_path)
        self.journal = Journal(config.data_dir)
        self.archive = Archive(config.data_dir / "archive")
        self.scores = list(self.archive.read("score"))[-30:]
        # Days before the service's first start had no plan of its own to score.
        self.state.scored = self.state.scored or local(clock()).date().isoformat()
        self._inputs_told: Optional[tuple] = None
        self.started = clock()
        if not self.state.why:
            today = local(clock()).date().isoformat()
            for row in self.journal.read(since=clock() - timedelta(days=2)):
                if row["kind"] == "message" and (row.get("day") or "") >= today and row.get("reasons"):
                    self.state.why[row["day"]] = {"at": row["at"], "reasons": row["reasons"]}
        self.forecast: Optional[Forecast] = None
        self.load: Optional[LoadProfile] = None
        self.ranking: Optional[list[dict]] = None
        self._load_caches()
        self.report: Optional[Report] = None
        self.last_error = ""
        self.last_replan: Optional[datetime] = None
        self._awaiting_input = False
        self._schedule_ok = False
        self._last_reading: Optional[dict] = None
        self._wake = asyncio.Event()
        self._events: list[str] = []
        self._first_event: Optional[datetime] = None
        self.event_due: Optional[datetime] = None
        now = clock()
        self._next_poll = now
        self._next_replan = now
        self._next_forecast = now if not self._forecast_fresh(now) else self.next_forecast_time(now)
        self._next_load = now
        self._forecast_new = False
        self._write_lock = asyncio.Lock()
        self._write_blocked_until: Optional[datetime] = None
        self._next_switch: Optional[datetime] = None
        self._next_watch = now
        self._charge_run: list[list] = []

    def _load_caches(self) -> None:
        data = read_json(self.cfg.data_dir / "forecast.json")
        if data:
            try:
                self.forecast = Forecast.from_dict(data)
            except (KeyError, ValueError) as e:
                logger.warning(f"forecast cache unreadable: {e}")
        data = read_json(self.cfg.data_dir / "load.json")
        if data:
            try:
                self.load = LoadProfile.from_dict(data)
            except (KeyError, ValueError) as e:
                logger.warning(f"load cache unreadable: {e}")
        data = read_json(self.cfg.data_dir / "models.json")
        if data and data.get("scores"):
            self.ranking = data["scores"]

    def _save(self) -> None:
        try:
            save_state(self._state_path, self.state)
        except OSError as e:
            logger.warning(f"state not saved: {e}")

    def _forecast_fresh(self, now: datetime) -> bool:
        today = local(now).date()
        return (self.forecast is not None and self.forecast.covers([today, today + timedelta(days=1)])
                and now - self.forecast.fetched_at < timedelta(hours=12)
                and all(set(m) <= set(self.cfg.sun_models) for m in self.forecast.models.values()))

    def next_forecast_time(self, now: datetime) -> datetime:
        return self.next_time(now, self.cfg.forecast_at)

    @staticmethod
    def next_time(now: datetime, times) -> datetime:
        lt = local(now)
        for days in (0, 1):
            for at in times:
                t = datetime.combine(lt.date() + timedelta(days=days), at, KYIV_TZ)
                if t > lt:
                    return t
        raise ValueError("DEYE_RESERVE_FORECAST_AT is empty")

    def on_event(self, kind: str, now: Optional[datetime] = None) -> datetime:
        now = now or self._clock()
        if self._first_event is None:
            self._first_event = now
        self._events.append(kind)
        self.journal.add("event", now, event=kind)
        self.event_due = min(now + timedelta(seconds=self.cfg.debounce_s),
                             self._first_event + timedelta(seconds=self.cfg.max_wait_s))
        logger.info(f"event {kind}: replan at {local(self.event_due):%H:%M:%S}")
        self._wake.set()
        return self.event_due

    def next_due(self) -> datetime:
        times = [self._next_poll, self._next_replan, self._next_forecast, self._next_load, self._next_watch]
        if self._next_switch is not None:
            times.append(self._next_switch)
        if self.event_due is not None:
            times.append(self.event_due)
        return min(times)

    async def run(self) -> None:
        await self._server_answers()
        while True:
            now = self._clock()
            try:
                await self.tick(now)
                self.last_error = ""
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
                logger.exception("tick failed")
                self._next_replan = min(self._next_replan, now + self.RETRY_INPUT)
            wait = (self.next_due() - self._clock()).total_seconds()
            if wait > 0:
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass
            self._wake.clear()

    async def _server_answers(self) -> None:
        """A deploy starts dtek-service together with this container: a first replan before it listens falls back."""
        until = self._clock() + self.START_WAIT
        while True:
            try:
                await asyncio.wait_for(self.sources.schedule(), (until - self._clock()).total_seconds())
                return
            except Exception:
                if self._clock() >= until:
                    return
                await self._sleep(self.START_PAUSE_S)

    async def tick(self, now: datetime) -> None:
        if now >= self._next_forecast:
            await self.refresh_forecast(now)
        if now >= self._next_load:
            await self.refresh_history(now)
        if now >= self._next_poll:
            self._next_poll = now + timedelta(seconds=self.cfg.poll_s)
            await self.poll_schedule(now)
        if now >= self._next_watch:
            await self.watch(now)
        reason = None
        if self.event_due is not None:
            # A settling batch's replan stands for every other reason.
            if now >= self.event_due:
                reason = "події: " + ", ".join(dict.fromkeys(self._events))
                self._events, self._first_event, self.event_due = [], None, None
        elif self._next_switch is not None and now >= self._next_switch:
            reason = "таблиця на завтра"
        elif self._forecast_new:
            reason = "новий прогноз"
        elif self._awaiting_input and self._inputs_back(now):
            reason = "дані для плану знову є"
        elif now >= self._next_replan:
            reason = "плановий перерахунок"
        if reason:
            self._forecast_new = False
            self._next_replan = now + timedelta(seconds=self.cfg.replan_s)
            await self.replan(now, reason)

    async def refresh_forecast(self, now: datetime) -> None:
        try:
            multi = await self.sources.sun()
            fetched = datetime.fromisoformat(multi["fetched_at"])
            if self.forecast is not None and fetched <= self.forecast.fetched_at:
                raise InputError(f"dtek-service still has the one of {local(fetched):%d.%m %H:%M}")
            try:
                ensemble = await self.sources.ensemble()
            except Exception as e:
                # Then the pessimistic case is half the median: worse, not wrong.
                logger.warning(f"Open-Meteo ensemble failed: {type(e).__name__}: {e}")
                ensemble = None
            self.archive.add("forecast", now, fetched_at=multi["fetched_at"], models=multi["hourly"],
                             ensemble=(ensemble or {}).get("hourly"))
            self.forecast = combine_forecast(multi, ensemble, self.cfg.pv_per_gti, fetched,
                                             self.cfg.sun_models).keep_past(self.forecast, now)
            write_json(self.cfg.data_dir / "forecast.json", self.forecast.to_dict())
            self._forecast_new = True
            self._next_forecast = self.next_forecast_time(now)
            logger.info(f"forecast refreshed (ensemble {'yes' if self.forecast.ensemble else 'no'})")
        except Exception as e:
            self._next_forecast = now + self.RETRY_INPUT
            logger.warning(f"forecast refresh failed: {type(e).__name__}: {e}")

    async def refresh_history(self, now: datetime) -> None:
        today = local(now).date()
        if self.load is not None and local(self.load.fetched_at).date() == today and self.ranking:
            self._next_load = self._next_midnight(now)
            return
        start = now - timedelta(days=max(self.cfg.rank_days, self.LOAD_DAYS))
        try:
            items = await self.deye.history_power(self.cfg.station_id, start, now)
            await self._keep_history(items, now)
            first = local(now - timedelta(days=self.LOAD_DAYS)).date()
            self.load = load_profile(items, first, today, now)
            write_json(self.cfg.data_dir / "load.json", self.load.to_dict())
            self._next_load = self._next_midnight(now)
            logger.info(f"load profile: {sum(self.load.mean.values()) / 1000:.1f} kWh/day over {self.load.days} days")
        except Exception as e:
            self._next_load = now + self.RETRY_LOAD
            logger.warning(f"load history failed: {type(e).__name__}: {e}")
            return
        try:
            first = local(start).date()
            scores = rank_models(await self.sources.previous_runs(first, today), items, self.cfg.pv_per_gti,
                                 first, today)
        except Exception as e:
            logger.warning(f"model ranking failed: {type(e).__name__}: {e}")
            return
        if not scores:
            logger.warning("model ranking: no model with enough hours, keeping the old one")
            return
        self.ranking = [{"model": s.model, "mae_w": round(s.mae_w), "bias_w": round(s.bias_w), "hours": s.hours}
                        for s in scores]
        write_json(self.cfg.data_dir / "models.json", {"at": now.isoformat(), "days": [first.isoformat(), today.isoformat()],
                                                       "scores": self.ranking})
        logger.info("models by fit: " + ", ".join(f"{s.model} {s.mae_w:.0f} W" for s in scores))

    async def _keep_history(self, items: list[dict], now: datetime) -> None:
        """A day of overlap with the last one kept: the logger sends late."""
        since = datetime.fromisoformat(self.state.history_at).timestamp() - 86400 if self.state.history_at else 0
        new = [item for item in items if float(item.get("timeStamp") or 0) >= since]
        if new and self.archive.add("history", now, items=new):
            self.state.history_at = now.isoformat()
            self._save()
        try:
            self._learn(items, now)
        except Exception:
            # Never at the plan's expense: the history is kept, so the days can still be scored later.
            logger.exception("the days gone by not learned from")
        try:
            _, table = await self.deye.read_tou(await self.device_sn())
            self.archive.add("tou", now, table=table)
        except Exception as e:
            logger.warning(f"the inverter's table not read: {type(e).__name__}: {e}")

    def _learn(self, items: list[dict], now: datetime) -> None:
        today = local(now).date()
        old = [Lost.from_line(line) for line in self.archive.read("outage")]
        source = items if old else [i for line in self.archive.read("history") for i in line["items"]]
        begins = min((float(i["timeStamp"]) for i in source), default=now.timestamp())
        rows = self.journal.read(since=datetime.fromtimestamp(begins, KYIV_TZ) - WINDOW)
        for one in with_surprises(new_ones(find_lost(source), old), rows):
            self.archive.add("outage", now, start=local(one.start).isoformat(), end=local(one.end).isoformat(),
                             surprise_h=one.surprise_h)
        first = min((local(datetime.fromtimestamp(float(i["timeStamp"]), KYIV_TZ)).date() for i in items), default=today)
        day = max(first, date.fromisoformat(self.state.scored)) + timedelta(days=1)
        sun = self._sun_forecast_since(day) if day < today else {}
        while day < today:
            seen = Day(day, items, sun)
            if seen.complete:
                line = score_day(seen, rows, self.p, self.state.score_socs)
                self.archive.add("score", now, **line)
                self.scores = (self.scores + [line])[-30:]
                self.state.score_socs = {k: line[k]["end"] for k in ("plan", "full", "hindsight")}
                logger.info(f"{day:%d.%m} scored: plan {line['plan']['uah']} UAH, lowest {line['plan']['lowest']}%, "
                            f"unserved {line['plan']['unserved_kwh']} kWh; full {line['full']['uah']}; "
                            f"hindsight {line['hindsight']['uah']}; real {line['real']['uah']}")
            elif day == today - timedelta(days=1):
                logger.info(f"{day:%d.%m} not scored yet: {len(seen.points)} points in Deye's history")
                break                               # the logger may still send the rest
            else:
                logger.warning(f"{day:%d.%m} not scored: {len(seen.points)} points in Deye's history")
                self.state.score_socs = {}
            self.state.scored = day.isoformat()
            day += timedelta(days=1)
        self._save()

    def _sun_forecast_since(self, first: date) -> dict:
        sun: dict = {}
        for line in self.archive.read("forecast", datetime.combine(first, time(0)) - timedelta(days=2)):
            fetched = datetime.fromisoformat(line["fetched_at"])
            if local(fetched).date() >= first - timedelta(days=2):
                try:
                    sun.update(combine_forecast({"hourly": line["models"]}, None, self.cfg.pv_per_gti, fetched,
                                                self.cfg.sun_models).p50)
                except InputError:
                    continue
        return sun

    def reserve(self) -> Reserve:
        return reserve(self.state.scheduled, self.load.mean if self.load else None, self.p)

    def collecting(self) -> list[str]:
        now, found = self._clock(), []
        for what, at in (("sun forecast", self.forecast and self.forecast.fetched_at.isoformat()),
                         ("Deye history", self.state.history_at)):
            last = datetime.fromisoformat(at) if at else self.started
            if now - last > self.COLLECT_LATE:
                found.append(f"no {what} since {local(last):%d.%m %H:%M}")
        if self.state.history_at and \
                (local(datetime.fromisoformat(self.state.history_at)).date() - date.fromisoformat(self.state.scored)).days > 2:
            found.append(f"no score of the plan since {self.state.scored}")
        return found

    def _next_midnight(self, now: datetime) -> datetime:
        return datetime.combine(local(now).date() + timedelta(days=1), time(0, 20), KYIV_TZ)

    async def poll_schedule(self, now: datetime) -> None:
        try:
            payload = await self.sources.schedule()
            stamp = payload.get("schedule_updated") or None
        except Exception as e:
            self._schedule_ok = False
            logger.warning(f"schedule poll failed: {type(e).__name__}: {e}")
            return
        try:
            parse_schedule(payload, self.cfg.group, now, timedelta(hours=self.cfg.schedule_max_age_h))
            self._schedule_ok = True
        except Exception as e:
            self._schedule_ok = isinstance(e, Emergency)
        if stamp and self.state.seen_stamp and stamp != self.state.seen_stamp:
            self.on_event("schedule (опит)", now)
        if stamp:
            self.state.seen_stamp = stamp

    def _fresh(self, reading: Optional[dict], now: datetime) -> bool:
        return bool(reading) and reading.get("soc") is not None and \
            now - datetime.fromisoformat(reading["at"]) <= self.READING_MAX_AGE

    def _lacking(self, reading_fresh: bool, days) -> Optional[str]:
        if not reading_fresh:
            return "немає свіжих даних інвертора"
        if self.forecast is None or not self.forecast.covers(days):
            return "немає прогнозу сонця"
        if self.load is None:
            return "немає профілю навантаження"
        return None

    def _inputs_back(self, now: datetime) -> bool:
        start, end = window(now, self.p)
        return self._schedule_ok and \
            self._lacking(self._fresh(self._last_reading, now), {local(start).date(), local(end).date()}) is None

    def calibrate(self, now: datetime) -> bool:
        """A full charge keeps the battery's SOC true. With writing off, by the plan's own battery: the real one is
        held full all the time."""
        real = self.load.last_full if self.load and (self.cfg.write or not self.state.last_full) else None
        days = [d for d in (self.state.last_full, real.isoformat() if real else None) if d]
        if not days:
            return True
        _, end = window(now, self.p)
        return (local(end).date() - date.fromisoformat(max(days))).days >= self.cfg.calibration_days

    async def replan(self, now: datetime, reason: str) -> Report:
        logger.info(f"replanning ({reason})")
        report = Report(now, FULL_TABLE)
        schedule, reading, emergency = None, None, False
        try:
            payload = await self.sources.schedule()
            if payload.get("schedule_updated"):
                self.state.seen_stamp = payload["schedule_updated"]
            schedule = parse_schedule(payload, self.cfg.group, now, timedelta(hours=self.cfg.schedule_max_age_h))
            report.schedule = schedule
            self.state.scheduled = remember(self.state.scheduled, schedule.outages, local(now).date())
        except InputError as e:
            report.fallback = f"Немає графіка: {e}"
            emergency = isinstance(e, Emergency)
        except Exception as e:
            report.fallback = f"dtek-service не відповідає ({type(e).__name__})"
        # Recorded here too, or the success of a poll before this replan makes the next tick replan again.
        self._schedule_ok = report.fallback is None or emergency
        try:
            reading = (await self.sources.inverter()).get("reading")
        except Exception as e:
            logger.warning(f"inverter reading failed: {type(e).__name__}: {e}")
        self._last_reading = reading
        if reading:
            report.real_soc, report.grid_present = reading.get("soc"), reading.get("grid_present")
            report.soc = self._shadow_soc(reading, now)
            if report.soc is not None and report.soc >= 99:
                self.state.last_full = local(now).date().isoformat()
        start, end = window(now, self.p)
        days = sorted({local(start).date(), local(end).date()})
        report.reading_fresh = self._fresh(reading, now)
        if report.fallback is None:
            report.fallback = self._lacking(report.reading_fresh, days)
        self._awaiting_input = report.fallback is not None and not emergency
        if report.fallback is None:
            report.reserve = self.reserve()
            floor = report.reserve.soc
            inputs = Inputs(now, float(report.soc), schedule.outages, self.load.mean, self.load.p80,
                            self.forecast.p50, self.forecast.pess, self.calibrate(now))
            self.planner.p = replace(self.p, charge_kw=self.charge_kw(), day_floor=floor,
                                     night_min=max(floor, self.p.night_min), night_max=max(floor, self.p.night_max))
            plan = self.planner.plan(inputs, tables_from_dict(self.state.previous_tables))
            report.plan, report.table, report.tables, report.switch_at = plan, plan.table, plan.tables, plan.switch_at
            self.state.previous_tables, self.state.plan_at = tables_to_dict(plan.tables), now.isoformat()
            if local(end).date() > local(now).date() and not schedule.tomorrow_published:
                report.notes.append("Графік на завтра ще не опубліковано: план без відключень завтра, "
                                    "перерахую, щойно з'явиться")
            if not schedule.group_found:
                report.notes.append(f"У графіку немає черги {self.cfg.group}: беру всі лінії будинку")
        else:
            kept = tables_from_dict(self.state.previous_tables)
            planned = datetime.fromisoformat(self.state.plan_at) if self.state.plan_at else None
            enough = kept and all(s.soc >= self.reserve().soc for table in kept.values() for s in table)
            if enough and not emergency and planned is not None and now - planned <= self.KEEP_PLAN:
                report.tables, report.kept_from = kept, planned
                report.table, report.switch_at = table_now(kept, now)
            else:
                report.tables = {d: report.table for d in days}
            if emergency:
                # A lost reading mid-emergency must not bring back the plan from before, nor its end the least reserve.
                self.state.previous_tables, self.state.plan_at = tables_to_dict(report.tables), now.isoformat()
                self.state.scheduled = {**self.state.scheduled, local(now).date().isoformat(): float(FULL_AT_H)}
        if report.grid_present is False and schedule is not None and \
                not any(a <= now < b for a, b in schedule.outages):
            report.notes.append("Мережі немає поза графіком")
        self._next_switch = report.switch_at if report.switch_at is not None and report.switch_at > now else None
        changed = table_to_list(report.table) != self.state.written_table
        restarted = self.last_replan is None
        self.report, self.last_replan = report, now
        logger.info(f"plan {'differs from the inverter' if changed else 'as in the inverter'}: {table_line(report.table)}"
                    + (f" (fallback: {report.fallback}" + (", last plan kept" if report.kept_from else "") + ")"
                       if report.fallback else ""))
        outcome = await self._apply(report, now) if self.cfg.write else ("off", "")
        self._journal_replan(report, reason, outcome)
        await self._tell(report, schedule, now, outcome, restarted)
        self._save()
        return report

    async def _tell(self, report: Report, schedule: Optional[Schedule], now: datetime,
                    outcome: tuple[str, str], restarted: bool = False) -> None:
        today = local(now).date()
        tomorrow = today + timedelta(days=1)
        news = changed_days(self.state.sent_schedule, schedule.days, today) if schedule is not None else []
        current = today
        if report.switch_at is not None and report.switch_at <= now and tomorrow in report.tables \
                and report.tables[tomorrow] != report.tables.get(today):
            current = tomorrow
        days = [current]
        if current == today and tomorrow in report.tables and (
                tomorrow in news or (schedule is not None and schedule.tomorrow_published)):
            days.append(tomorrow)
        tell = []
        for day in days:
            table = report.tables.get(day)
            if table is None:
                continue
            sent = self.state.sent_tables.get(day.isoformat())
            if sent is None and day in news:
                tell.append(day)                    # its schedule is out: news even if the table is unchanged
            elif table_to_list(table) != (sent if sent is not None else self._last_shown(day)):
                tell.append(day)
        delivered = True
        sent = bool(tell) and self.cfg.table_messages
        ctx = self._context(report, now)
        if tell:
            reasons = self._reasons(report, now, tell, schedule, restarted, ctx)
            if sent:
                delivered = await self.messenger.send(render_days(tell, today, report, outcome, reasons))
            chat = ("sent" if delivered else "not delivered") if sent else "off"
            for day in tell:
                logger.info(log_line(day, today, report, outcome, reasons, chat))
            if delivered:
                for day in tell:
                    self.state.sent_tables[day.isoformat()] = table_to_list(report.tables[day])
                    self.state.why[day.isoformat()] = {"at": now.isoformat(), "reasons": reasons}
                    self.journal.add("message", now, day=day.isoformat(), outcome=outcome[0], reasons=reasons,
                                     sent=sent)
                self.state.told = ctx
                self._prune_sent(today)
        if outcome[0] == "failed" and not sent:
            await self.messenger.send(render_alarm(report.table, outcome[1]))
            self.journal.add("message", now, day=None, outcome="failed")
        if news and delivered:
            self.state.sent_schedule = {d.isoformat(): list(s) for d, s in schedule.days.items()}
            self._prune_sent(today)
        if delivered:
            self.state.plan_ctx = ctx

    def _last_shown(self, day: date) -> Optional[list]:
        earlier = [d for d in self.state.sent_tables if d < day.isoformat()]
        return self.state.sent_tables[max(earlier)] if earlier else None

    def _prune_sent(self, today: date) -> None:
        """The last day shown before today stays: _last_shown needs it."""
        keep = {d for d in self.state.sent_tables if d >= today.isoformat()}
        earlier = [d for d in self.state.sent_tables if d < today.isoformat()]
        if earlier:
            keep.add(max(earlier))
        self.state.sent_tables = {d: t for d, t in self.state.sent_tables.items() if d in keep}
        self.state.why = {d: w for d, w in self.state.why.items() if d >= today.isoformat()}

    def _context(self, report: Report, now: datetime) -> dict:
        today = local(now).date()
        ctx = {"at": now.isoformat(), "hour": local(now).strftime("%Y-%m-%dT%H"),
               "fallback": report.fallback if report.kept_from is None else None}
        if report.schedule is not None:
            ctx["schedule"] = {d.isoformat(): list(s) for d, s in report.schedule.days.items() if d >= today}
        if self.forecast is not None:
            ctx["forecast_at"] = self.forecast.fetched_at.isoformat()
            ctx["sun"] = {d.isoformat(): [round(self.forecast.total_kwh(d), 1),
                                          round(self.forecast.total_kwh(d, pessimistic=True), 1)]
                          for d in (today, today + timedelta(days=1)) if self.forecast.covers([d])}
        if self.load is not None:
            ctx["load_at"] = self.load.fetched_at.isoformat()
            ctx["load_kwh"] = round(sum(self.load.mean.values()) / 1000, 1)
        if report.reserve is not None:
            ctx["reserve"] = [report.reserve.soc, report.reserve.line()]
        if report.plan is not None:
            ctx["calibration"] = report.plan.calibration
            ctx["soc_expected"] = {local(t).strftime("%Y-%m-%dT%H"): round(v, 1)
                                   for t, v in report.plan.expected.soc_at.items()}
        return ctx

    def _reasons(self, report: Report, now: datetime, days: list[date], schedule: Optional[Schedule],
                 restarted: bool, ctx: dict) -> list[str]:
        today = local(now).date()
        tomorrow = today + timedelta(days=1)
        told = dict(self.state.told) or {"schedule": self.state.sent_schedule}
        previous = dict(self.state.plan_ctx) or None

        def night_slot(start: int) -> bool:
            return start < self.p.night_end_h * 60 or start >= self.p.night_start_h * 60

        def moved(day: date) -> Optional[list[int]]:
            """Start minutes of the slots changed since last shown; None: all of them."""
            before = self.state.sent_tables.get(day.isoformat()) or self._last_shown(day)
            after = table_to_list(report.tables[day])
            if not before or len(before) != len(after):
                return None
            return [a[0] for a, b in zip(before, after) if a != b]

        changed = {day: moved(day) for day in days}
        morning = datetime.combine(today, time(self.p.night_end_h), KYIV_TZ)
        only_night = today in changed and bool(changed[today]) and all(night_slot(m) for m in changed[today])
        unpublished = tomorrow if tomorrow in days and (schedule is None or not schedule.tomorrow_published) else None
        expected = told.get("soc_expected", {}).get(ctx.get("hour"))

        def since(then: dict, generic: bool) -> list[str]:
            night_over = only_night and bool(then.get("at")) and datetime.fromisoformat(then["at"]) < morning <= now
            return change_reasons(then, ctx, today, report.soc, night_over, unpublished, restarted, expected, generic)

        out = since(previous, False) if previous else []
        if not out:
            out = since(told, False) or since(previous or told, True)
        if any(m is None or any(night_slot(s) for s in m) for m in changed.values()):
            out.append(night_line(ctx, today if local(now).hour < self.p.night_end_h else tomorrow))
        return out

    def _journal_replan(self, report: Report, reason: str, outcome: tuple[str, str]) -> None:
        now = report.now
        today = local(now).date()
        row = {"reason": reason, "group": self.cfg.group, "write": self.cfg.write, "fallback": report.fallback, "soc": report.real_soc, "plan_soc": report.soc, "grid": report.grid_present,
               "table": table_to_list(report.table), "tables": tables_to_dict(report.tables),
               "switch_at": report.switch_at.isoformat() if report.switch_at else None,
               "kept_from": report.kept_from.isoformat() if report.kept_from else None,
               "outcome": list(outcome), "notes": report.notes}
        if report.schedule is not None:
            row.update(outages=[[a.isoformat(), b.isoformat()] for a, b in report.schedule.outages],
                       tomorrow_published=report.schedule.tomorrow_published, stamp=report.schedule.updated)
        if self.forecast is not None:
            row["forecast"] = {d.isoformat(): [round(self.forecast.total_kwh(d), 2),
                                               round(self.forecast.total_kwh(d, True), 2)]
                               for d in (today, today + timedelta(days=1))}
            row["forecast_at"] = self.forecast.fetched_at.isoformat()
            row["models"] = {d.isoformat(): m for d, m in self.forecast.models.items()
                             if d in (today, today + timedelta(days=1))}
        if self.load is not None:
            row["load_kwh"] = [round(sum(self.load.mean.values()) / 1000, 2),
                               round(sum(max(v, self.load.mean.get(h, 0)) for h, v in self.load.p80.items())
                                     * self.p.safety_load_factor / 1000, 2)]
        if report.reserve is not None:
            row["reserve"] = asdict(report.reserve)
        self._journal_inputs(now, report)
        if report.plan is not None:
            p = report.plan

            def sim(s):
                return {"buy_day": round(s.buy_day, 2), "buy_night": round(s.buy_night, 2),
                        "cost_adj": round(s.cost_adj, 2), "curtailed": round(s.curtailed, 2),
                        "soc_end": round(s.soc_end, 1), "unserved": round(s.unserved, 2),
                        "min_by": {p.outages[k][0].isoformat(): round(v, 1) for k, v in s.min_by.items()}}
            row.update(night=p.night, safe=p.safe, kept_previous=p.kept_previous, calibration=p.calibration,
                       charge_kw=self.planner.p.charge_kw,
                       window=[p.start.isoformat(), p.end.isoformat()], expected=sim(p.expected),
                       pessimistic=sim(p.pessimistic), price=round(p.price, 2),
                       baseline_cost_adj=round(p.baseline.expected.cost_adj, 2) if p.baseline else None,
                       baseline_price=round(p.baseline.price, 2) if p.baseline else None,
                       candidates={n: [s, round(c, 2), round(lo, 1)] for n, (s, c, lo) in p.candidates.items()},
                       soc_expected={local(t).strftime("%d.%m %H:%M"): round(v, 1)
                                     for t, v in p.expected.soc_at.items()})
        self.journal.add("replan", now, **row)

    def _journal_inputs(self, now: datetime, report: Report) -> None:
        told = (self.forecast and self.forecast.fetched_at, self.load and self.load.fetched_at,
                report.reserve and report.reserve.soc)
        if told == self._inputs_told:
            return
        self._inputs_told = told
        sun = self.forecast.to_dict() if self.forecast else {}
        self.journal.add("inputs", now, forecast_at=sun.get("fetched_at"), p50=sun.get("p50"), pess=sun.get("pess"),
                         load_at=self.load.fetched_at.isoformat() if self.load else None,
                         load_mean=self.load and {h: round(v) for h, v in self.load.mean.items()},
                         load_p80=self.load and {h: round(v) for h, v in self.load.p80.items()},
                         params=asdict(self.planner.p))

    def _shadow_soc(self, reading: dict, now: datetime) -> Optional[float]:
        soc = reading.get("soc")
        if self.cfg.write or soc is None or not reading.get("at"):
            self.state.shadow = None if self.cfg.write else self.state.shadow
            return soc
        at, shadow = datetime.fromisoformat(reading["at"]), self.state.shadow
        if shadow is None or now - at > self.READING_MAX_AGE:
            self.state.shadow = shadow or {"at": at.isoformat(), "soc": float(soc)}
            return self.state.shadow["soc"]
        since = max(datetime.fromisoformat(shadow["at"]), at - self.SHADOW_GAP)
        if at <= since:
            return shadow["soc"]
        lt = local(at)
        expected = self.forecast.p50.get((lt.date(), lt.hour), 0.0) if self.forecast else 0.0
        load = float(reading.get("load_w") or 0)
        sun, _ = sun_w(float(reading.get("pv_w") or 0), float(soc), float(reading.get("grid_w") or 0), expected)
        away = [(since, at)] if reading.get("grid_present") is False else []
        kept = tables_from_dict(self.state.previous_tables)
        table = self.report.table if self.report is not None else table_now(kept, now)[0] if kept else FULL_TABLE
        # One step for the whole stretch, a touch longer, so that rounding cannot add another.
        minutes = (at - since).total_seconds() / 60 + 0.001
        sim = simulate(table, since, at, shadow["soc"], lambda _: load, lambda _: sun, away,
                       replace(self.planner.p, step_min=minutes))
        self.state.shadow = {"at": at.isoformat(), "soc": round(sim.soc_end, 3)}
        return self.state.shadow["soc"]

    async def watch(self, now: datetime) -> None:
        self._next_watch = now + timedelta(seconds=self.cfg.watch_s)
        self._last_reading = None
        try:
            reading = (await self.sources.inverter()).get("reading")
        except Exception as e:
            logger.warning(f"inverter reading failed: {type(e).__name__}: {e}")
            return
        if not reading or reading.get("soc") is None or not reading.get("at"):
            return
        self._last_reading = reading
        at = datetime.fromisoformat(reading["at"])
        if now - at > self.READING_MAX_AGE:
            return
        self._shadow_soc(reading, now)
        await self._watch_charge(reading, at, now)

    def charge_kw(self) -> float:
        """Above 90% the BMS tapers the charge."""
        rates = [s[1] for s in self.state.charge_samples if s[4] <= 90]
        if len(rates) < self.CHARGE_MIN_SAMPLES:
            return self.p.charge_kw
        return min(self.p.charge_kw, round(statistics.median(rates) / 1000, 2))

    async def _watch_charge(self, reading: dict, at: datetime, now: datetime) -> None:
        battery, pv = float(reading.get("battery_w") or 0), float(reading.get("pv_w") or 0)
        charging = reading.get("grid_present") is True and battery >= self.CHARGE_MIN_W and pv < 300
        if charging and (not self.state.charge_samples or self.state.charge_samples[-1][0] != at.isoformat()):
            sample = [at.isoformat(), battery, float(reading.get("grid_w") or 0),
                      float(reading.get("load_w") or 0), float(reading["soc"])]
            cutoff = now - timedelta(days=self.CHARGE_SAMPLE_DAYS)
            self.state.charge_samples = [s for s in self.state.charge_samples
                                         if datetime.fromisoformat(s[0]) >= cutoff] + [sample]
            self.journal.add("charge", now, reading_at=sample[0], battery_w=battery, grid_w=sample[2],
                             load_w=sample[3], soc=sample[4])
            if self._charge_run and at - datetime.fromisoformat(self._charge_run[-1][0]) > self.CHARGE_GAP:
                self._charge_run = []
            self._charge_run.append(sample)
            self._save()
        run = self._charge_run
        if not run:
            return
        span = datetime.fromisoformat(run[-1][0]) - datetime.fromisoformat(run[0][0])
        if charging and span < timedelta(minutes=self.CHARGE_REPORT_MIN):
            return
        if self.state.charge_report_due and (charging or len(run) >= 3):
            if await self.messenger.send(render_charge(run, self.p)):
                self.state.charge_report_due = False
                self.journal.add("message", now, day=None, outcome="charge report", samples=len(run))
                logger.info(f"first grid charge with the new settings told ({len(run)} samples)")
                self._save()
        self._charge_run = []

    async def device_sn(self) -> str:
        if self.cfg.device_sn:
            return self.cfg.device_sn
        if not self.state.device_sn:
            self.state.device_sn = await self.deye.inverter_sn(self.cfg.station_id)
        return self.state.device_sn

    def write_blocker(self, report: Report, now: datetime) -> Optional[str]:
        if not self.cfg.write:
            return "запис вимкнено"
        if self._write_lock.locked():
            return "попередня команда ще виконується"
        if self._write_blocked_until and now < self._write_blocked_until:
            return f"після помилки чекаю до {local(self._write_blocked_until):%H:%M}"
        # Not the grid: the logger runs on the battery through outages, and the router is on the Load port.
        if not report.reading_fresh:
            return "інвертор не на зв'язку"
        if self.state.writes_on(local(now).date()) >= self.cfg.max_writes_per_day:
            return f"вже {self.cfg.max_writes_per_day} записів сьогодні"
        return None

    async def _apply(self, report: Report, now: datetime) -> tuple[str, str]:
        """Status 666 counts as written: the cloud's /config/tou shows a new table only minutes later."""
        if table_to_list(report.table) == self.state.written_table:
            return "already", ""
        blocker = self.write_blocker(report, now)
        if blocker is not None:
            logger.info(f"not writing {table_line(report.table)}: {blocker}")
            return "blocked", blocker
        self.state.count_write(local(now).date())
        ok, detail = await self.write(report.table)
        return ("written", "") if ok else ("failed", detail)

    async def write(self, table: Table) -> tuple[bool, str]:
        async with self._write_lock:
            ok, detail, order_id = False, "", None
            for attempt in range(1, self.WRITE_ATTEMPTS + 1):
                try:
                    sn = await self.device_sn()
                    order_id = await self.deye.update_tou(
                        tou_request(sn, table, self.p.slot_power_w, timeout_s=self.ORDER_TIMEOUT_S))
                    logger.info(f"TOU write sent (try {attempt}), order {order_id}: {table_line(table)}")
                    result = await self._wait_order(order_id)
                    status = _int(result.get("status")) if result else None
                    if status == ORDER_DONE:
                        ok = True
                        break
                    code = str((result or {}).get("error") or "")
                    detail = (f"команда {order_id}: статус {status}, {ORDER_ERRORS.get(code, code)}".rstrip(", ")
                              if result else f"інвертор не підтвердив команду {order_id} за {self.ORDER_WAIT_S:.0f} с")
                except DeyeRateLimited:
                    detail = "Deye Cloud: забагато запитів (429)"
                except ValueError as e:
                    detail = str(e)
                    break           # a malformed table does not get better
                except Exception as e:
                    detail = str(e) if isinstance(e, DeyeError) else f"{type(e).__name__}: {e}"
                if attempt < self.WRITE_ATTEMPTS:
                    logger.warning(f"TOU write: {detail}; trying again in {self.RETRY_AFTER_S / 60:.0f} min")
                    await self._sleep(self.RETRY_AFTER_S)
            now = self._clock()
            if not ok:
                detail = f"{_tries(attempt)} з паузою {self.RETRY_AFTER_S / 60:.0f} хв, остання: {detail}"
            self.state.last_write = {"at": now.isoformat(), "table": table_to_list(table), "ok": ok, "detail": detail}
            if ok:
                self.state.written_table = table_to_list(table)
                self._write_blocked_until = None
                logger.info(f"TOU written (order {order_id}, try {attempt})")
            else:
                self._write_blocked_until = now + self.WRITE_BACKOFF
                logger.error(f"TOU write failed: {detail}")
            self.journal.add("write", now, table=table_to_list(table), ok=ok, detail=detail, order=order_id,
                             attempts=attempt)
            self._save()
            return ok, detail

    async def _wait_order(self, order_id: str) -> Optional[dict]:
        waited = 0.0
        while True:
            result = await self.deye.order(order_id)
            if _int(result.get("status")) in ORDER_FINAL:
                return result
            if waited >= self.ORDER_WAIT_S:
                return None
            await self._sleep(self.ORDER_POLL_S)
            waited += self.ORDER_POLL_S

    def health(self) -> dict:
        now = self._clock()
        return {
            "status": "ok" if not self.last_error else "degraded",
            "last_error": self.last_error or None,
            "collecting": self.collecting(),
            "last_replan": self.last_replan.isoformat() if self.last_replan else None,
            "next_replan": self.next_due().isoformat(),
            "event_due": self.event_due.isoformat() if self.event_due else None,
            "forecast_at": self.forecast.fetched_at.isoformat() if self.forecast else None,
            "load_at": self.load.fetched_at.isoformat() if self.load else None,
            "sun_models": list(self.cfg.sun_models),
            "models": self.ranking,
            "write": self.cfg.write,
            "writes_today": self.state.writes_on(local(now).date()),
            "next_switch": self._next_switch.isoformat() if self._next_switch else None,
            "reserve": self.reserve().line(),
            "score": self.score_payload(),
            "deye_calls": getattr(self.deye, "calls", None),
            "charge": {"kw": self.charge_kw(), "samples": len(self.state.charge_samples),
                       "report_due": self.state.charge_report_due},
        }

    def score_payload(self) -> Optional[dict]:
        if not self.scores:
            return None
        total = {who: {what: round(sum(s[who][what] for s in self.scores), 1)
                       for what in (("uah", "unserved_kwh", "sun_lost") if who != "real" else ("uah",))}
                 for who in ("plan", "full", "hindsight", "real")}
        return {"days": len(self.scores), "total": total, "last": self.scores[-1]}

    def plan_payload(self) -> Optional[dict]:
        r = self.report
        if r is None:
            return None
        body = {"at": r.now.isoformat(), "table": [s.__dict__ for s in r.table], "fallback": r.fallback,
                "tables": {d.isoformat(): [s.__dict__ for s in t] for d, t in sorted(r.tables.items())},
                "switch_at": r.switch_at.isoformat() if r.switch_at else None,
                "kept_from": r.kept_from.isoformat() if r.kept_from else None,
                "soc": r.soc, "real_soc": r.real_soc, "grid_present": r.grid_present, "notes": r.notes,
                "reserve": {**asdict(r.reserve), "line": r.reserve.line()} if r.reserve else None,
                # Read by dtek-service's /api/v1/reserve/table.
                "write": self.cfg.write,
                "written_table": [{"start": a, "soc": b, "grid_charge": c} for a, b, c in self.state.written_table]
                if self.state.written_table else None,
                "last_write": {"at": self.state.last_write["at"], "ok": self.state.last_write["ok"]}
                if self.state.last_write else None,
                "why": self.state.why}
        if r.plan is not None:
            p = r.plan
            body.update(night=p.night, safe=p.safe, kept_previous=p.kept_previous, calibration=p.calibration,
                        window=[p.start.isoformat(), p.end.isoformat()],
                        outages=[[a.isoformat(), b.isoformat()] for a, b in p.outages],
                        expected={k: v for k, v in asdict(p.expected).items() if k not in ("soc_at",)},
                        pessimistic={k: v for k, v in asdict(p.pessimistic).items() if k not in ("soc_at",)},
                        soc_expected={local(t).strftime("%d.%m %H:%M"): round(v, 1) for t, v in p.expected.soc_at.items()},
                        candidates={n: {"safe": s, "price": round(c, 2), "lowest": round(lo, 1)}
                                    for n, (s, c, lo) in p.candidates.items()})
        return body


def _tries(n: int) -> str:
    return f"{n} спроба" if n == 1 else f"{n} спроби" if 2 <= n <= 4 else f"{n} спроб"


def _int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
