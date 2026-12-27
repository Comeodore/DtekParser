"""The inverter holds one six-slot table, repeated daily. With the grid, the battery is not discharged below a
slot's SOC and grid charge fills it up to it; in an outage it runs down to shutdown_soc whatever the slot says."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable, Mapping, Optional, Sequence, Union

from deye_reserve.timeutil import KYIV_TZ

MINUTES_IN_DAY = 24 * 60
SLOTS = 6
GRID = 15   # minutes


@dataclass(frozen=True)
class Params:
    capacity_kwh: float = 10.24
    efficiency: float = 0.95          # measured: the load gets 9.75 kWh per 100% SOC
    charge_efficiency: float = 0.83   # measured: 12.3 kWh from the grid per 100%
    pv_efficiency: float = 0.91       # measured: 11.2 kWh of PV surplus per 100%
    charge_kw: float = 4.3            # grid side, at Grid Charge 80 A (50 A gave 2.7 kW)
    grid_limit_kw: float = 4.5        # Grid Peak Shaving: the house plus the charger draw no more
    pv_charge_kw: float = 5.0         # Max A Charge 100 A
    shutdown_soc: float = 10.0        # Batt Shutdown: in an outage the lights go out here
    outage_min_soc: float = 25.0
    day_floor: int = 35
    day_floor_max: int = 100
    night_min: int = 35
    night_max: int = 95
    night_step: int = 5
    calibration_soc: int = 100
    day_price: float = 4.32           # UAH/kWh
    night_price: float = 2.16
    night_start_h: int = 23
    night_end_h: int = 7
    slot_power_w: int = 6000
    safety_load_factor: float = 1.1
    pess_cost_weight: float = 0.3
    step_min: int = 5
    charge_lead_min: int = 30
    charge_extra_soc: float = 2.5
    hysteresis_uah: float = 0.3       # nights are tried upwards: a higher target must be cheaper by more than this
    keep_previous_uah: float = 0.5


@dataclass(frozen=True)
class Slot:
    start: int          # minute of day
    soc: int
    grid_charge: bool

    @property
    def time(self) -> str:
        return f"{self.start // 60:02d}:{self.start % 60:02d}"


Table = tuple[Slot, ...]
Tables = Union[Table, Mapping[date, Table], Callable[[datetime], Table]]
Outage = tuple[datetime, datetime]


FULL_TABLE: Table = tuple(Slot(h * 60, 100, True) for h in (0, 7, 11, 15, 19, 23))


def plain_table(params: Params, night: int) -> Table:
    return pad(profile_table(night, [], params))


def slot_at(table: Sequence[Slot], minute: int) -> Slot:
    current = table[0]
    for slot in table:
        if slot.start > minute:
            break
        current = slot
    return current


def table_on(tables: Tables, day: date) -> Table:
    if not isinstance(tables, Mapping):
        return tables
    if day in tables:
        return tables[day]
    return tables[max(tables)] if day > max(tables) else tables[min(tables)]


def switch_minute(today: Sequence[Slot], tomorrow: Sequence[Slot]) -> int:
    m = MINUTES_IN_DAY
    while m > 0:
        a, b = slot_at(today, m - GRID), slot_at(tomorrow, m - GRID)
        if (a.soc, a.grid_charge) != (b.soc, b.grid_charge):
            break
        m -= GRID
    return m


def table_now(tables: Mapping[date, Table], now: datetime) -> tuple[Table, Optional[datetime]]:
    today = local(now).date()
    t0, t1 = table_on(tables, today), tables.get(today + timedelta(days=1))
    if t1 is None:
        return t0, None
    at = datetime.combine(today, time(0), KYIV_TZ) + timedelta(minutes=switch_minute(t0, t1))
    return (t1 if local(now) >= at else t0), at


@dataclass(frozen=True)
class Inputs:
    now: datetime
    soc: float
    outages: tuple[Outage, ...]
    load_mean: Mapping[int, float]                  # W by hour of day
    load_high: Mapping[int, float]                  # P80, before the safety factor
    pv_p50: Mapping[tuple[date, int], float]        # W by (Kyiv date, hour)
    pv_pess: Mapping[tuple[date, int], float]
    calibrate: bool = False


@dataclass
class Sim:
    soc_start: float
    soc_end: float = 0.0
    buy_day: float = 0.0        # kWh
    buy_night: float = 0.0
    curtailed: float = 0.0
    unserved: float = 0.0
    min_by: dict[int, float] = field(default_factory=dict)   # by outage index
    unserved_by: dict[int, float] = field(default_factory=dict)  # kWh by outage index
    soc_at: dict[datetime, float] = field(default_factory=dict)
    lowest: float = 100.0
    delivered: float = 0.0
    cost: float = 0.0
    cost_adj: float = 0.0


def local(t: datetime) -> datetime:
    return t.astimezone(KYIV_TZ)


def minute_of_day(t: datetime) -> int:
    lt = local(t)
    return lt.hour * 60 + lt.minute


def is_night(t: datetime, params: Params) -> bool:
    h = local(t).hour
    return h >= params.night_start_h or h < params.night_end_h


def window(now: datetime, params: Params) -> tuple[datetime, datetime]:
    lt = local(now)
    day = lt.date() if lt.hour < params.night_end_h else lt.date() + timedelta(days=1)
    end = datetime.combine(day, time(params.night_start_h), KYIV_TZ)
    start = now - timedelta(minutes=lt.minute % params.step_min, seconds=lt.second, microseconds=lt.microsecond)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def simulate(tables: Tables, start: datetime, end: datetime, soc: float,
             load_w: Callable[[datetime], float], pv_w: Callable[[datetime], float],
             outages: Sequence[Outage], params: Params) -> Sim:
    """load_w and pv_w take Kyiv time and give W."""
    sim = Sim(soc_start=soc)
    h = params.step_min / 60
    cap, eta = params.capacity_kwh, params.efficiency
    t = start.astimezone(timezone.utc)
    end = end.astimezone(timezone.utc)
    while t < end:
        lt = local(t)
        if lt.minute == 0:
            sim.soc_at[lt] = soc
        load, pv = load_w(lt) / 1000, pv_w(lt) / 1000
        k = next((i for i, (a, b) in enumerate(outages) if a <= t < b), None)
        absent = k is not None
        table = tables(lt) if callable(tables) else table_on(tables, lt.date())
        slot = slot_at(table, lt.hour * 60 + lt.minute)
        grid = 0.0
        surplus = pv - load
        took = 0.0
        if surplus >= 0:
            room = (100 - soc) / 100 * cap / params.pv_efficiency / h
            took = min(surplus, room, params.pv_charge_kw)
            soc += took * h * params.pv_efficiency / cap * 100
            sim.curtailed += (surplus - took) * h
        else:
            deficit = -surplus
            floor = params.shutdown_soc if absent else slot.soc
            avail = max(0.0, (soc - floor) / 100 * cap * eta / h)
            from_battery = min(deficit, avail)
            soc -= from_battery * h / eta / cap * 100
            sim.delivered += from_battery * h
            rest = deficit - from_battery
            if absent:
                sim.unserved += rest * h
                sim.unserved_by[k] = sim.unserved_by.get(k, 0.0) + rest * h
            else:
                grid += rest
        if not absent and slot.grid_charge and soc < slot.soc:
            # `grid` holds the house's draw by now: peak shaving leaves the charger the rest of the limit.
            rate = max(0.0, min(params.charge_kw, params.pv_charge_kw - took, params.grid_limit_kw - grid))
            charge = min(rate, (slot.soc - soc) / 100 * cap / params.charge_efficiency / h)
            soc += charge * h * params.charge_efficiency / cap * 100
            grid += charge
        soc = min(soc, 100.0)
        sim.lowest = min(sim.lowest, soc)
        if absent:
            sim.min_by[k] = min(sim.min_by.get(k, 100.0), soc)
        if is_night(t, params):
            sim.buy_night += grid * h
        else:
            sim.buy_day += grid * h
        t += timedelta(minutes=params.step_min)
    sim.soc_end = soc
    sim.cost = sim.buy_day * params.day_price + sim.buy_night * params.night_price
    sim.cost_adj = sim.cost - (soc - sim.soc_start) / 100 * cap / params.charge_efficiency * params.night_price
    return sim


def shortfall(sim: Sim, k: int, params: Params) -> float:
    """In SOC points."""
    below = max(0.0, params.outage_min_soc - sim.min_by.get(k, 100.0))
    return below + sim.unserved_by.get(k, 0.0) / params.efficiency / params.capacity_kwh * 100


@dataclass(frozen=True)
class Charge:
    start: datetime
    end: datetime
    soc: int


def _inside(minute: int, a: int, b: int) -> bool:
    return a <= minute < b if a <= b else (minute >= a or minute < b)


def profile_table(night: int, charges: Sequence[Charge], params: Params, day: Optional[date] = None) -> list[Slot]:
    if day is None:
        spans = [(minute_of_day(c.start), minute_of_day(c.end), c.soc) for c in charges]
    else:
        d0 = datetime.combine(day, time(0), KYIV_TZ)
        d1 = d0 + timedelta(days=1)
        spans = []
        for c in charges:
            a, b = max(local(c.start), d0), min(local(c.end), d1)
            if a < b:
                spans.append((minute_of_day(a), MINUTES_IN_DAY if b == d1 else minute_of_day(b), c.soc))

    def at(minute: int) -> tuple[int, bool]:
        if _inside(minute, params.night_start_h * 60, params.night_end_h * 60):
            soc, gc = night, True
        else:
            soc, gc = params.day_floor, True
        for a, b, target in spans:
            if a != b and _inside(minute, a, b):
                soc, gc = max(soc, target), True
        return soc, gc

    points, last = [], None
    for minute in range(0, MINUTES_IN_DAY, GRID):
        value = at(minute)
        if value != last:
            points.append(Slot(minute, *value))
            last = value
    return points


def pad(points: Sequence[Slot]) -> Table:
    slots = list(points)
    while len(slots) < SLOTS:
        ends = [s.start for s in slots[1:]] + [MINUTES_IN_DAY]
        length, i = max((e - s.start, i) for i, (s, e) in enumerate(zip(slots, ends)))
        mid = slots[i].start + length // 2
        for step in (60, GRID):
            if slots[i].start < mid - mid % step:
                mid -= mid % step
                break
        else:
            raise ValueError(f"cannot split {slots} into {SLOTS} slots")
        slots.insert(i + 1, Slot(mid, slots[i].soc, slots[i].grid_charge))
    return tuple(slots)


@dataclass
class Candidate:
    tables: dict[date, Table]
    night: int
    expected: Sim
    pessimistic: Sim
    deficit: float          # SOC points, summed over outages
    lowest: float
    price: float            # UAH

    @property
    def safe(self) -> bool:
        return self.deficit < 0.05


@dataclass
class Plan:
    table: Table
    tables: dict[date, Table]
    switch_at: Optional[datetime]
    night: int
    safe: bool
    start: datetime
    end: datetime
    outages: tuple[Outage, ...]
    expected: Sim
    pessimistic: Sim
    price: float = 0.0
    baseline: Optional[Candidate] = None
    kept_previous: bool = False
    calibration: bool = False
    # night -> (safe, price, lowest pessimistic SOC in an outage)
    candidates: dict[int, tuple[bool, float, float]] = field(default_factory=dict)


class Planner:
    def __init__(self, params: Params):
        self.p = params

    def _fns(self, inputs: Inputs):
        p = self.p

        def hourly(by_hour: Mapping[int, float], factor: float = 1.0):
            return lambda t: by_hour.get(t.hour, 0.0) * factor

        def pv(by_hour: Mapping[tuple[date, int], float]):
            return lambda t: by_hour.get((t.date(), t.hour), 0.0)

        # A few spikes can leave an hour's P80 under its mean.
        high = {h: max(v, inputs.load_mean.get(h, 0.0)) for h, v in inputs.load_high.items()}
        return (hourly(inputs.load_mean), pv(inputs.pv_p50),
                hourly(high, p.safety_load_factor), pv(inputs.pv_pess))

    def plan(self, inputs: Inputs, previous: Optional[Tables] = None) -> Plan:
        p = self.p
        start, end = window(inputs.now, p)
        outages = tuple((a, b) for a, b in inputs.outages if b > start and a < end)
        if outages:
            end = max(end, max(b for _, b in outages))
        days = sorted({local(start).date(), local(end - timedelta(minutes=1)).date()})
        load_mean, pv_p50, load_safe, pv_pess = self._fns(inputs)
        judged = [k for k, (a, _) in enumerate(outages) if a >= start]

        def evaluate(tables: dict[date, Table], night: int) -> Candidate:
            pess = simulate(tables, start, end, inputs.soc, load_safe, pv_pess, outages, p)
            exp = simulate(tables, start, end, inputs.soc, load_mean, pv_p50, outages, p)
            deficit = sum(shortfall(pess, k, p) for k in judged)
            low = min((pess.min_by.get(k, 100.0) for k in judged), default=100.0)
            price = (1 - p.pess_cost_weight) * exp.cost_adj + p.pess_cost_weight * pess.cost_adj
            return Candidate(tables, night, exp, pess, deficit, low, price)

        def better(a: Candidate, b: Optional[Candidate], margin: float) -> bool:
            if b is None:
                return True
            if abs(a.deficit - b.deficit) >= 0.5:
                return a.deficit < b.deficit
            return a.price < b.price - margin

        ctx = (inputs, start, end, outages, judged, load_safe, pv_pess, evaluate, days)
        nights = [p.calibration_soc] if inputs.calibrate else list(range(p.night_min, p.night_max + 1, p.night_step))
        best, tried = None, {}
        for night in nights:
            cand = self._candidate(night, *ctx)
            tried[night] = (cand.safe, cand.price, cand.lowest)
            if better(cand, best, p.hysteresis_uah):
                best = cand
        if not best.safe and not inputs.calibrate and p.calibration_soc > p.night_max:
            cand = self._candidate(p.calibration_soc, *ctx)
            tried[p.calibration_soc] = (cand.safe, cand.price, cand.lowest)
            if better(cand, best, p.hysteresis_uah):
                best = cand

        kept = False
        if previous is not None:
            before = {d: tuple(table_on(previous, d)) for d in days}
            # Tables below today's floor, or kept against a calibration, are cheaper only for keeping less.
            keeps = not inputs.calibrate and all(
                s.soc >= p.day_floor and s.grid_charge for table in before.values() for s in table)
            if keeps and before != best.tables:
                prev = evaluate(before, before[days[0]][-1].soc)
                if prev.safe >= best.safe and prev.deficit <= best.deficit + 0.5 and \
                        prev.price <= best.price + p.keep_previous_uah:
                    best, kept = prev, True

        baseline = evaluate({d: FULL_TABLE for d in days}, 100)
        table, switch_at = table_now(best.tables, inputs.now)
        return Plan(table, best.tables, switch_at, best.night, best.safe, start, end, outages, best.expected,
                    best.pessimistic, best.price, baseline, kept, inputs.calibrate, tried)

    def _candidate(self, night, inputs, start, end, outages, judged, load_safe, pv_pess, evaluate, days) -> Candidate:
        p = self.p
        charges: dict[int, Charge] = {}
        earliest = _ceil(inputs.now, GRID)

        def build() -> dict[date, list[Slot]]:
            return {d: profile_table(night, list(charges.values()), p, d) for d in days}

        for _ in range(4):
            tables = {d: tuple(v) for d, v in build().items()}
            pess = simulate(tables, start, end, inputs.soc, load_safe, pv_pess, outages, p)
            bad = next((k for k in judged if shortfall(pess, k, p) > 0.05), None)
            if bad is None:
                break
            a, _ = outages[bad]
            short = shortfall(pess, bad, p)
            at_start = simulate(tables, start, a, inputs.soc, load_safe, pv_pess, outages, p).soc_end
            if is_night(a, p) and bad not in charges and at_start >= night - 1:
                break       # the night charge got there in time: only a higher night target helps
            previous = charges.get(bad)
            target = min(100, math.ceil(at_start + short + p.charge_extra_soc))
            if previous is not None:
                target = min(100, max(target, math.ceil(previous.soc + short + p.charge_extra_soc)))
            if target <= at_start + 0.5 or (previous is not None and target <= previous.soc):
                break
            rate = max(0.5, min(p.charge_kw, p.grid_limit_kw - load_safe(local(a)) / 1000))
            hours = (target - at_start) / 100 * p.capacity_kwh / p.charge_efficiency / rate \
                + p.charge_lead_min / 60
            begin = _floor(a - timedelta(hours=hours), GRID)
            if previous is not None:
                begin = min(begin, previous.start)
            begin = max(begin, earliest)
            if begin >= a:
                break
            charges[bad] = Charge(begin, a, target)
        points = build()
        for d in days:
            while len(points[d]) > SLOTS:
                points[d] = self._drop_one(points, d, night, evaluate)
        return evaluate({d: pad(v) for d, v in points.items()}, night)

    def _drop_one(self, points: dict[date, list[Slot]], day: date, night: int, evaluate) -> list[Slot]:
        best, best_key = None, None
        own = points[day]
        for i in range(1, len(own)):
            trial = own[:i] + own[i + 1:]
            merged = [s for j, s in enumerate(trial) if j == 0 or (s.soc, s.grid_charge) != (trial[j - 1].soc, trial[j - 1].grid_charge)]
            cand = evaluate({d: tuple(merged) if d == day else tuple(v) for d, v in points.items()}, night)
            if best is None or (cand.deficit, cand.price) < best_key:
                best, best_key = merged, (cand.deficit, cand.price)
        return best


def _floor(t: datetime, minutes: int) -> datetime:
    lt = local(t)
    return (lt - timedelta(minutes=lt.minute % minutes, seconds=lt.second, microseconds=lt.microsecond)).astimezone(timezone.utc)


def _ceil(t: datetime, minutes: int) -> datetime:
    f = _floor(t, minutes)
    return f if f == t else f + timedelta(minutes=minutes)
