from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from html import escape
from typing import Optional, Sequence

from deye_reserve.inputs import Schedule, changed_days
from deye_reserve.planner import Plan, Slot, Table, local
from deye_reserve.reserve import Reserve


@dataclass
class Report:
    now: datetime
    table: Table
    tables: dict[date, Table] = field(default_factory=dict)
    switch_at: Optional[datetime] = None
    plan: Optional[Plan] = None
    fallback: Optional[str] = None
    kept_from: Optional[datetime] = None
    schedule: Optional[Schedule] = None
    soc: Optional[float] = None
    grid_present: Optional[bool] = None
    reading_fresh: bool = False
    real_soc: Optional[float] = None        # the battery's own charge; `soc` is the plan's while nothing is written
    reserve: Optional[Reserve] = None
    notes: list[str] = field(default_factory=list)


def table_line(table: Sequence[Slot]) -> str:
    return " · ".join(f"{s.time} {s.soc}%{' ⚡' if s.grid_charge else ''}" for s in table)


def table_block(table: Sequence[Slot]) -> str:
    rows = [f"{s.time}  {s.soc:>3}%{'  ⚡ заряд від мережі' if s.grid_charge else ''}" for s in table]
    return "<pre>" + "\n".join(rows) + "</pre>"


def day_title(day: date, today: date, last: Optional[date] = None) -> str:
    if last is not None and last != day:
        span = f"{day:%d}–{last:%d.%m}" if day.month == last.month else f"{day:%d.%m}–{last:%d.%m}"
        if day == today and last == today + timedelta(days=1):
            return f"на сьогодні і завтра, {span}"
        return f"на {span}"
    if day == today:
        return f"на сьогодні, {day:%d.%m}"
    if day == today + timedelta(days=1):
        return f"на завтра, {day:%d.%m}"
    return f"на {day:%d.%m}"


# Empty: a table in the chat is in the inverter unless a line says otherwise.
OUTCOME = {
    "off": "ℹ️ Лише рекомендація: запис вимкнено",
    "already": "",
    "written": "",
    "blocked": "⏸ Запишу, щойно буде можна: {}",
    "failed": "🚨 Не вдалося записати: {}",
}


def fallback_line(report: Report) -> str:
    if report.kept_from is not None:
        return f"⚠️ Тримаю план від {local(report.kept_from):%H:%M}: {escape(report.fallback)}"
    return f"⚠️ Батарея повна весь час, 100%: {escape(report.fallback)}"


def render_days(days: Sequence[date], today: date, report: Report, outcome: tuple[str, str],
                reasons: Sequence[str] = ()) -> str:
    groups: list[list[date]] = []
    for day in days:
        if groups and groups[-1][-1] + timedelta(days=1) == day and \
                tuple(report.tables.get(day, report.table)) == tuple(report.tables.get(groups[-1][0], report.table)):
            groups[-1].append(day)
        else:
            groups.append([day])
    blocks = []
    for i, group in enumerate(groups):
        day = group[0]
        table = report.tables.get(day, report.table)
        lines = [f"🔋 <b>Таблиця TOU {day_title(day, today, group[-1])}</b>"]
        if report.fallback and i == 0:
            lines.append(fallback_line(report))
        lines.append(table_block(table))
        kind, detail = outcome
        if tuple(table) == tuple(report.table):
            if OUTCOME[kind]:
                lines.append(escape(OUTCOME[kind].format(detail)))
        elif day > today and kind != "off" and report.switch_at is not None:
            at = local(report.switch_at)
            lines.append(f"⏭ Застосую о {at:%H:%M}" if at.date() == today else "⏭ Застосую після 00:00")
        blocks.append("\n".join(lines))
    if reasons:
        blocks.append("Причина: " + escape("; ".join(reasons)))
    return "\n\n".join(blocks)


def range_line(table: Sequence[Slot]) -> str:
    out: list[list] = []
    for s in sorted(table, key=lambda s: s.start):
        if out and (out[-1][2], out[-1][3]) == (s.soc, s.grid_charge):
            continue
        if out:
            out[-1][1] = s.start
        out.append([s.start, None, s.soc, s.grid_charge])
    if len(out) == 1:
        out = [[0, 24 * 60, out[0][2], out[0][3]]]
    elif out:
        out[-1][1] = out[0][0] or 24 * 60
        if (out[0][2], out[0][3]) == (out[-1][2], out[-1][3]):
            out[-1][1] = out.pop(0)[1]
    whole = all(m % 60 == 0 for r in out for m in r[:2])

    def hm(m: int) -> str:
        return f"{m // 60:02d}" if whole else f"{m // 60:02d}:{m % 60:02d}"
    return " · ".join(f"{hm(a)}–{hm(b)} {soc}%{' ⚡' if charge else ''}" for a, b, soc, charge in out)


def log_line(day: date, today: date, report: Report, outcome: tuple[str, str], reasons: Sequence[str],
             chat: str) -> str:
    table = report.tables.get(day, report.table)
    kind, detail = outcome
    if tuple(table) == tuple(report.table):
        where = {"off": "a recommendation, writing is off", "already": "in the inverter", "written": "in the inverter",
                 "blocked": f"not in the inverter yet: {detail}", "failed": f"write failed: {detail}"}[kind]
    elif day > today and report.switch_at is not None:
        at = local(report.switch_at)
        where = f"takes over at {at:%H:%M}" if at.date() == today else "takes over after 00:00"
    else:
        where = "not in the inverter"
    parts = [f"table for {day:%d.%m}: {range_line(table)}", where]
    if report.fallback:
        parts.append(f"fallback: {report.fallback}" + (f" (plan of {local(report.kept_from):%H:%M} kept)"
                                                      if report.kept_from is not None else ""))
    parts += [f"Причина: {'; '.join(reasons)}" if reasons else "Причина: —", f"chat: {chat}"]
    return "; ".join(parts)


QUIET = ["power_on"] * 24
SUN_STEP = 0.3          # kWh a day: less is noise of a new forecast
LOAD_STEP = 0.3         # kWh a day
SOC_STEP = 5.0


def change_reasons(then: dict, ctx: dict, today: date, soc: Optional[float], night_over: bool = False,
                   unpublished: Optional[date] = None, restarted: bool = False,
                   expected_soc: Optional[float] = None, generic: bool = True) -> list[str]:
    if ctx.get("fallback"):
        return ["немає даних для плану"]
    out = []
    if then.get("fallback"):
        out.append("дані для плану знову є")
    if "schedule" in then and "schedule" in ctx:
        new = {date.fromisoformat(d): tuple(s) for d, s in ctx["schedule"].items()}
        for d in changed_days(then["schedule"], new, today):
            old_slots, new_slots = then["schedule"].get(d.isoformat(), QUIET), list(new.get(d, QUIET))
            if old_slots == QUIET:
                out.append(f"опубліковано графік на {d:%d.%m}")
            elif new_slots == QUIET:
                out.append(f"скасовано відключення на {d:%d.%m}")
            else:
                out.append(f"змінився графік на {d:%d.%m}")
    if unpublished is not None:
        out.append(f"графік на {unpublished:%d.%m} ще не опубліковано: план без відключень")
    if then.get("calibration") is False and ctx.get("calibration"):
        out.append("калібрувальний заряд до 100%")
    elif then.get("calibration") and ctx.get("calibration") is False:
        out.append("батарея зарядилась до 100%: калібрування вже не потрібне" if soc is not None and soc >= 99
                   else "калібрування вже не потрібне")
    if night_over:
        out.append("нічний заряд позаду: нічні слоти тепер на наступну ніч")
    sun_new = then.get("forecast_at") and ctx.get("forecast_at") and then["forecast_at"] != ctx["forecast_at"]
    if sun_new:
        for d, (p50, low) in sorted(ctx.get("sun", {}).items()):
            old = then.get("sun", {}).get(d)
            if old and (abs(p50 - old[0]) >= SUN_STEP or abs(low - old[1]) >= SUN_STEP):
                out.append(f"прогноз сонця на {date.fromisoformat(d):%d.%m}: {old[0]:.1f} → {p50:.1f} кВт·год "
                           f"(песимістично {old[1]:.1f} → {low:.1f})")
    if then.get("load_at") and ctx.get("load_at") and then["load_at"] != ctx["load_at"] and \
            abs(ctx["load_kwh"] - then["load_kwh"]) >= LOAD_STEP:
        out.append(f"споживання будинку: {then['load_kwh']:.1f} → {ctx['load_kwh']:.1f} кВт·год на добу")
    if then.get("reserve") and ctx.get("reserve") and then["reserve"][0] != ctx["reserve"][0]:
        out.append(f"запас {then['reserve'][0]}% → {ctx['reserve'][0]}%. {ctx['reserve'][1]}")
    if soc is not None and expected_soc is not None and abs(soc - expected_soc) >= SOC_STEP:
        out.append(f"заряд {soc:.0f}% замість очікуваних {expected_soc:.0f}%")
    if not out and generic:
        if sun_new:
            out.append("оновився прогноз сонця")
        elif restarted:
            out.append("перезапуск сервісу")
        else:
            out.append(f"перерахунок за поточним зарядом {soc:.0f}%" if soc is not None else "перерахунок плану")
    return out


def night_line(ctx: dict, day: date) -> str:
    sun = ctx.get("sun", {}).get(day.isoformat())
    if not sun:
        return f"ніч під {day:%d.%m}"
    return f"ніч під {day:%d.%m}: прогноз сонця {sun[0]:.1f} кВт·год (песимістично {sun[1]:.1f})"


def render_charge(samples: Sequence[list], params) -> str:
    first, last = datetime.fromisoformat(samples[0][0]), datetime.fromisoformat(samples[-1][0])

    def mean(i: int) -> float:
        return sum(s[i] for s in samples) / len(samples) / 1000
    peak = max(s[2] for s in samples) / 1000
    limit = params.grid_limit_kw
    lines = ["⚡ <b>Заряд від мережі з новими налаштуваннями</b>",
             f"Grid Charge 80 А, Peak Shaving {limit:.1f} кВт; {local(first):%H:%M}–{local(last):%H:%M}:",
             f"Імпорт із мережі: {mean(2):.2f} кВт у середньому, найбільше {peak:.2f}",
             f"Заряд батареї: {mean(1):.2f} кВт ({samples[0][4]:.0f} → {samples[-1][4]:.0f}%)",
             f"Будинок: {mean(3):.2f} кВт"]
    lines.append(f"✅ Peak Shaving тримає імпорт у межах {limit:.1f} кВт" if peak <= limit + 0.1
                 else f"⚠️ Імпорт доходив до {peak:.2f} кВт — більше за {limit:.1f}")
    if mean(1) < 3.0 and mean(2) < limit - 0.5:
        lines.append("Заряд помітно менший за 80 А (~4.2 кВт), хоча до ліміту імпорту є запас: "
                     "схоже, обмежує BMS батареї")
    return "\n".join(lines)


def render_alarm(table: Sequence[Slot], detail: str) -> str:
    lines = ["🚨 <b>Запис TOU не вдався</b>", escape(detail), "Планувалось:", table_block(table)]
    return "\n".join(lines)
