"""`full` is the table the inverter really has, so `full` against `real` is the simulation's error. `hindsight`
knows nothing of the day after: a bound on the cost, not on the safety."""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable, Mapping, Optional, Sequence

from deye_reserve.inputs import FULL_SOC
from deye_reserve.planner import FULL_TABLE, Outage, Params, Sim, Table, is_night, plain_table, simulate
from deye_reserve.reserve import grid_lost
from deye_reserve.state import table_from_list
from deye_reserve.timeutil import KYIV_TZ

IMPORT_W = 100          # importing more than this, the inverter is not holding the panels down
MIN_POINTS = 260        # of a day's 288
STEP = timedelta(minutes=5)


def sun_w(pv: float, soc: Optional[float], grid: float, forecast: float) -> tuple[float, bool]:
    if (soc is not None and soc < FULL_SOC) or grid > IMPORT_W:
        return pv, True
    return max(pv, forecast), pv >= forecast


class Day:
    def __init__(self, day: date, items: Sequence[Mapping], forecast: Mapping[tuple[date, int], float]):
        self.start = datetime.combine(day, time(0), KYIV_TZ)
        self.end = datetime.combine(day + timedelta(days=1), time(0), KYIV_TZ)
        points = {float(i["timeStamp"]): i for i in items
                  if i.get("batterySOC") is not None and self.start.timestamp() <= float(i["timeStamp"]) < self.end.timestamp()}
        self.stamps = sorted(points)
        self.points = [points[s] for s in self.stamps]
        self.sun, guessed = [], 0
        for s, i in zip(self.stamps, self.points):
            at = datetime.fromtimestamp(s, KYIV_TZ)
            w, measured = sun_w(float(i.get("generationPower") or 0), i["batterySOC"], float(i.get("wirePower") or 0),
                                forecast.get((day, at.hour), 0.0))
            self.sun.append(w)
            guessed += not measured
        self.guessed = guessed

    @property
    def complete(self) -> bool:
        return len(self.points) >= MIN_POINTS

    def at(self, t: datetime) -> int:
        return max(0, bisect_right(self.stamps, t.timestamp() + 150) - 1)     # the point nearest to t

    def load_w(self, t: datetime) -> float:
        return float(self.points[self.at(t)].get("consumptionPower") or 0)

    def pv_w(self, t: datetime) -> float:
        return self.sun[self.at(t)]

    def lost(self) -> tuple[Outage, ...]:
        """A single 0 W with the sun up is the import crossing zero, not an outage."""
        out, start, t = [], None, self.start.astimezone(timezone.utc)
        while t < self.end:
            i = self.at(t)
            near = self.points[max(0, i - 1):i + 2]
            gone = grid_lost(self.points[i]) and sum(map(grid_lost, near)) >= 2
            if gone and start is None:
                start = t
            elif not gone and start is not None:
                out.append((start, t))
                start = None
            t += STEP
        if start is not None:
            out.append((start, self.end))
        return tuple(out)

    def real(self, params: Params) -> dict:
        buy = {True: 0.0, False: 0.0}
        for s, i in zip(self.stamps, self.points):
            buy[is_night(datetime.fromtimestamp(s, KYIV_TZ), params)] += max(0.0, float(i.get("wirePower") or 0)) / 12000
        socs = [i["batterySOC"] for i in self.points]
        return {"uah": round(buy[False] * params.day_price + buy[True] * params.night_price, 2),
                "buy_day": round(buy[False], 2), "buy_night": round(buy[True], 2), "lowest": min(socs), "end": socs[-1],
                "load": round(sum(float(i.get("consumptionPower") or 0) for i in self.points) / 12000, 2),
                "sun": round(sum(float(i.get("generationPower") or 0) for i in self.points) / 12000, 2)}


def tables_of(rows: Sequence[dict]) -> Callable[[datetime], Table]:
    made = sorted((datetime.fromisoformat(r["at"]), table_from_list(r["table"])) for r in rows
                  if r.get("kind") == "replan" and r.get("table"))
    times = [at for at, _ in made]

    def table(t: datetime) -> Table:
        i = bisect_right(times, t)
        return made[i - 1][1] if i else FULL_TABLE
    return table


def cover_h(sim: Sim, load_w: Callable[[datetime], float], params: Params) -> float:
    """Hours the battery would have lasted from its worst hour of the day, with no sun."""
    by_hour = {}
    for at in sim.soc_at:
        by_hour[at.hour] = sum(load_w(at + timedelta(minutes=5 * k)) for k in range(12)) / 12000
    worst = 48.0
    for at, soc in sim.soc_at.items():
        left, hours = (soc - params.shutdown_soc) / 100 * params.capacity_kwh * params.efficiency, 0.0
        while left > 0 and hours < worst:
            draw = max(0.05, by_hour.get((at.hour + int(hours)) % 24, 0.3))
            hours += min(1.0, left / draw)
            left -= draw
        worst = min(worst, hours)
    return worst


def score_day(day: Day, rows: Sequence[dict], params: Params, socs: Mapping[str, float]) -> dict:
    lost = day.lost()
    began = float(day.points[0]["batterySOC"])

    def run(tables, name: str) -> Sim:
        return simulate(tables, day.start, day.end, float(socs.get(name, began)), day.load_w, day.pv_w, lost, params)

    def told(sim: Sim) -> dict:
        return {"uah": round(sim.cost, 2), "uah_adj": round(sim.cost_adj, 2), "buy_day": round(sim.buy_day, 2),
                "buy_night": round(sim.buy_night, 2), "sun_lost": round(sim.curtailed, 2),
                "battery_kwh": round(sim.delivered, 2), "start": round(sim.soc_start, 1), "lowest": round(sim.lowest, 1),
                "end": round(sim.soc_end, 1), "unserved_kwh": round(sim.unserved, 2),
                "cover_h": round(cover_h(sim, day.load_w, params), 1)}

    best, pick = None, None
    for floor in range(20, 101, 20):
        for night in range(floor, 101, 20):
            sim = run(plain_table(replace(params, day_floor=floor), night), "hindsight")
            key = (round(sim.unserved, 2), sim.cost_adj)
            if best is None or key < (round(best.unserved, 2), best.cost_adj):
                best, pick = sim, [night, floor]
    return {"day": day.start.date().isoformat(), "lost_h": round(sum((b - a).total_seconds() for a, b in lost) / 3600, 2),
            "sun_guessed_h": round(day.guessed / 12, 1), "real": day.real(params),
            "plan": told(run(tables_of(rows), "plan")), "full": told(run(FULL_TABLE, "full")),
            "hindsight": {**told(best), "night": pick[0], "floor": pick[1]}}


def score_lines(scores: Sequence[dict]) -> list[str]:
    out = []
    for s in scores:
        p, f, h, r = s["plan"], s["full"], s["hindsight"], s["real"]
        out.append(f"{s['day'][8:10]}.{s['day'][5:7]} no grid {s['lost_h']:.1f} h | plan {p['uah']:.1f} UAH, lowest {p['lowest']:.0f}%, "
                   f"covers {p['cover_h']:.0f} h, unserved {p['unserved_kwh']:.1f}, sun lost {p['sun_lost']:.1f} | full {f['uah']:.1f}, "
                   f"lowest {f['lowest']:.0f}%, sun lost {f['sun_lost']:.1f} | hindsight {h['uah']:.1f} | real {r['uah']:.1f} UAH, lowest {r['lowest']:.0f}%")
    if scores:
        def total(who: str, what: str) -> float:
            return sum(s[who][what] for s in scores)
        out.append(f"{len(scores)} days: plan {total('plan', 'uah'):.0f} UAH, full {total('full', 'uah'):.0f}, hindsight "
                   f"{total('hindsight', 'uah'):.0f}, real {total('real', 'uah'):.0f}; unserved kWh: plan "
                   f"{total('plan', 'unserved_kwh'):.1f}, full {total('full', 'unserved_kwh'):.1f}, "
                   f"hindsight {total('hindsight', 'unserved_kwh'):.1f}")
    return out
