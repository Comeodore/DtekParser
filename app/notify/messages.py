"""Telegram texts (HTML parse mode). Everything coming from DTEK is escaped."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from html import escape
from typing import Iterable, Optional

from app.dtek.models import DaySchedule, Line, Outage, OutageKind, Snapshot
from app.engine.emergency import LEFT, RIGHT, News
from app.engine.events import OutageChange, OutageEvent, ScheduleChange, ScheduleEvent
from app.engine.periods import (
    Period, continues_into, current_period, next_period, outage_periods, upcoming_periods,
)
from app.power.state import PowerStatus, PowerTransition
from app.timeutil import (
    KYIV_TZ, MINUTES_IN_DAY, format_duration, format_moment, hhmm, minute_of_day, parse_dtek_datetime,
)

TEXT = {
    "en": {
        "today_published": "Today's schedule published",
        "today_changed": "Today's schedule updated",
        "tomorrow_published": "Tomorrow's schedule published",
        "tomorrow_changed": "Tomorrow's schedule updated",
        "tomorrow_cleared": "Tomorrow's outages cancelled",
        "today_schedule": "Today's schedule",
        "tomorrow_schedule": "Tomorrow's schedule",
        "no_more_today": "✅ No more outages today",
        "no_outages": "✅ No outages planned",
        "line": "Line",
        "tomorrow_suffix": "tomorrow",
        "emergency": "Emergency outage",
        "planned": "Planned outage",
        "other": "Outage at the address",
        "updated": "Outage details updated",
        "restoration_changed": "Restoration time changed",
        "ended": "DTEK no longer reports an outage at the address",
        "reason": "Reason",
        "since": "Since",
        "restoration": "Restoration",
        "until": "until",
        "suspended": "⚠️ Hourly schedules don't apply right now, the restoration time may change.",
        "next_outage": "Next outage",
        "power_off": "POWER OUTAGE",
        "power_on": "POWER RESTORED",
        "uptime": "Uptime",
        "duration": "Outage duration",
        "battery": "Battery",
        "scheduled_end": "⚡ Scheduled\n🕐 Restoration: {at}",
        "at": "",
        "unscheduled": "⚠️ Unscheduled outage",
        "dtek": "DTEK",
        "emergency_city": "Emergency shutdowns in Kyiv",
        "emergency_parts": "Emergency shutdowns in parts of Kyiv",
        "emergency_over": "Emergency shutdowns in Kyiv are over",
        "schedules_suspended": "⚠️ DTEK has suspended the hourly schedules",
        "latest_schedule": "Latest schedule",
    },
    "uk": {
        "today_published": "Графік на сьогодні опубліковано",
        "today_changed": "Графік на сьогодні оновлено",
        "tomorrow_published": "Графік на завтра опубліковано",
        "tomorrow_changed": "Графік на завтра оновлено",
        "tomorrow_cleared": "Відключення на завтра скасовано",
        "today_schedule": "Графік на сьогодні",
        "tomorrow_schedule": "Графік на завтра",
        "no_more_today": "✅ Більше відключень сьогодні не заплановано",
        "no_outages": "✅ Відключень не заплановано",
        "line": "Лінія",
        "tomorrow_suffix": "завтра",
        "emergency": "Аварійне відключення",
        "planned": "Планове відключення",
        "other": "Відключення за адресою",
        "updated": "Оновлено інформацію про відключення",
        "restoration_changed": "Змінився час відновлення",
        "ended": "ДТЕК більше не повідомляє про відключення за адресою",
        "reason": "Причина",
        "since": "Початок",
        "restoration": "Відновлення",
        "until": "до",
        "suspended": "⚠️ Графіки погодинних відключень зараз не діють, час відновлення може змінюватися.",
        "next_outage": "Наступне відключення",
        "power_off": "Світло зникло",
        "power_on": "Світло з'явилося",
        "uptime": "Було світло",
        "duration": "Не було світла",
        "battery": "Батарея",
        "scheduled_end": "⚡ За графіком, відновлення {at}",
        "at": "о ",
        "unscheduled": "⚠️ Поза графіком",
        "dtek": "ДТЕК",
        "emergency_city": "Екстрені відключення в Києві",
        "emergency_parts": "Екстрені відключення в частині Києва",
        "emergency_over": "Екстрені відключення в Києві скасовано",
        "schedules_suspended": "⚠️ ДТЕК призупинив графіки погодинних відключень",
        "latest_schedule": "Останній графік",
    },
}

# In English a part's name is its key.
PLACES_UK = {
    "Darnytskyi": "Дарницький", "Desnianskyi": "Деснянський", "Dniprovskyi": "Дніпровський",
    "Holosiivskyi": "Голосіївський", "Obolonskyi": "Оболонський", "Pecherskyi": "Печерський",
    "Podilskyi": "Подільський", "Shevchenkivskyi": "Шевченківський", "Solomianskyi": "Солом'янський",
    "Sviatoshynskyi": "Святошинський", RIGHT: "правий берег", LEFT: "лівий берег",
}

OUTAGE_ICONS = {OutageKind.EMERGENCY: "🚨", OutageKind.PLANNED: "🛠", OutageKind.OTHER: "⚡"}


def _t(lang: str, key: str) -> str:
    return TEXT[lang][key]


def _today(now: datetime) -> date:
    return now.astimezone(KYIV_TZ).date()


def _line_header(lang: str, index: int, line: Line) -> str:
    return f"<b>{_t(lang, 'line')} {index + 1}</b> · {escape(line.name)}"


def _period_text(lang: str, period: Period, line: Line, next_day: Optional[DaySchedule]) -> str:
    start, end = period
    following = _same_line(next_day, line)
    tail = continues_into(line.slots, following.slots if following else None, period)
    if tail is not None:
        return f"🔴 {hhmm(start)} – {hhmm(tail)} ({_t(lang, 'tomorrow_suffix')})"
    return f"🔴 {hhmm(start)} – {hhmm(end)}"


def _same_line(day: Optional[DaySchedule], line: Line) -> Optional[Line]:
    if day is None:
        return None
    return next((l for l in day.lines if l.group == line.group), None)


def _day_body(lang: str, day: DaySchedule, from_minute: int, next_day: Optional[DaySchedule], empty_key: str) -> str:
    blocks = []
    multi = len(day.lines) > 1
    for i, line in enumerate(day.lines):
        periods = upcoming_periods(line.slots, from_minute)
        rows = [_period_text(lang, p, line, next_day) for p in periods] or [_t(lang, empty_key)]
        if multi:
            rows.insert(0, _line_header(lang, i, line))
        blocks.append("\n".join(rows))
    return "\n\n".join(blocks)


def render_schedule(event: ScheduleEvent, snapshot: Snapshot, now: datetime, lang: str) -> str:
    today = _today(now)
    is_today = event.day == today
    when = "today" if is_today else "tomorrow"
    label = event.day.strftime("%d.%m")
    from_minute = minute_of_day(now) if is_today else 0
    empty_key = "no_more_today" if is_today else "no_outages"
    next_day = snapshot.day(event.day + timedelta(days=1))

    if event.change is ScheduleChange.CLEARED:
        title = _t(lang, "today_changed" if is_today else "tomorrow_cleared")
        body = _t(lang, empty_key)
    else:
        title = _t(lang, f"{when}_{'published' if event.change is ScheduleChange.PUBLISHED else 'changed'}")
        body = _day_body(lang, event.schedule, from_minute, next_day, empty_key)
    parts = [f"📅 <b>{title}</b> ({label})", "\n".join(_moved(event, snapshot, now, lang)), body]
    return "\n\n".join(p for p in parts if p)


def _timeline(today: Optional[Line], tomorrow: Optional[Line]) -> list[Period]:
    """In minutes from today's midnight; an outage over midnight is one."""
    periods = outage_periods(today.slots) if today else []
    for start, end in outage_periods(tomorrow.slots) if tomorrow else ():
        start, end = start + MINUTES_IN_DAY, end + MINUTES_IN_DAY
        if periods and periods[-1][1] == start:
            periods[-1] = (periods[-1][0], end)
        else:
            periods.append((start, end))
    return periods


def _ongoing(periods: list[Period], minute: int) -> Optional[Period]:
    return next((p for p in periods if p[0] <= minute < p[1]), None)


def _begun_over(periods: list[Period], minute: int, other: Optional[Period]) -> Optional[Period]:
    """08-12 moved to 08-13, at 12:05: over in the old version, yet it is the one that moved."""
    if other is None:
        return None
    return next((p for p in periods if p[0] <= minute and p[0] < other[1] and other[0] < p[1]), None)


def _end_text(lang: str, end: int) -> str:
    return f"{_t(lang, 'tomorrow_suffix')} {hhmm(end)}" if end > MINUTES_IN_DAY else hhmm(end)


def _span_text(lang: str, period: Period) -> str:
    start, end = period
    if start >= MINUTES_IN_DAY:
        return f"{_t(lang, 'tomorrow_suffix')} {hhmm(start)} – {hhmm(end)}"
    if end > MINUTES_IN_DAY:
        return f"{hhmm(start)} – {hhmm(end)} ({_t(lang, 'tomorrow_suffix')})"
    return f"{hhmm(start)} – {hhmm(end)}"


def _moved(event: ScheduleEvent, snapshot: Snapshot, now: datetime, lang: str) -> list[str]:
    """By the schedule, not the power really there: the reserve must send the same text."""
    today = _today(now)
    tomorrow = today + timedelta(days=1)
    minute = minute_of_day(now)

    def periods(version: Optional[DaySchedule], line: Line) -> list[Period]:
        days = {today: snapshot.day(today), tomorrow: snapshot.day(tomorrow), event.day: version}
        return _timeline(_same_line(days[today], line), _same_line(days[tomorrow], line))

    rows = []
    lines = event.schedule.lines
    for i, line in enumerate(lines):
        suffix = f" ({_t(lang, 'line')} {i + 1})" if len(lines) > 1 else ""
        old, new = periods(event.previous, line), periods(event.schedule, line)
        now_old, now_new = _ongoing(old, minute), _ongoing(new, minute)
        end_old = (now_old or _begun_over(old, minute, now_new) or (None, None))[1]
        end_new = (now_new or _begun_over(new, minute, now_old) or (None, None))[1]
        next_old = next((p for p in old if p[0] > minute), None)
        next_new = next((p for p in new if p[0] > minute), None)
        moves = [
            (f"🕐 {_t(lang, 'restoration')}{suffix}",
             None if end_old is None else _end_text(lang, end_old),
             None if end_new is None else _end_text(lang, end_new)),
            (f"⏭ {_t(lang, 'next_outage')}{suffix}",
             next_old and _span_text(lang, next_old),
             next_new and _span_text(lang, next_new)),
        ]
        moves = [m for m in moves if m[1] != m[2]]
        if any(before is not None for _, before, _ in moves):
            # Both, once one is said: "Next outage: 12:00 – 14:00 → 18:00 – 22:00" needs "Restoration: 14:00".
            rows.extend(f"{label}: <b>{after}</b>" if before is None else f"{label}: {before} → <b>{after or '—'}</b>"
                        for label, before, after in moves)
    return rows


def render_days(days: Iterable[DaySchedule], snapshot: Snapshot, now: datetime, lang: str) -> str:
    today = _today(now)
    blocks = []
    for day in days:
        is_today = day.date == today
        title = _t(lang, "today_schedule" if is_today else "tomorrow_schedule")
        body = _day_body(lang, day, minute_of_day(now) if is_today else 0, snapshot.day(day.date + timedelta(days=1)),
                         "no_more_today" if is_today else "no_outages")
        blocks.append(f"📅 <b>{title}</b> ({day.date.strftime('%d.%m')})\n\n{body}")
    return "\n\n".join(blocks)


def next_outage_text(snapshot: Optional[Snapshot], now: datetime, lang: str) -> Optional[str]:
    if snapshot is None or snapshot.schedules_suspended:
        return None
    today = _today(now)
    today_day = snapshot.day(today)
    tomorrow_day = snapshot.day(today + timedelta(days=1))
    minute = minute_of_day(now)
    lines = today_day.lines if today_day else (tomorrow_day.lines if tomorrow_day else ())
    found = []
    for i, line in enumerate(lines):
        text = _next_for_line(lang, line, today_day, tomorrow_day, minute)
        if text and len(lines) > 1:
            text = f"{_t(lang, 'line')} {i + 1}: {text}"
        if text:
            found.append(text)
    return "; ".join(found) or None


def _next_for_line(lang: str, line: Line, today_day: Optional[DaySchedule],
                   tomorrow_day: Optional[DaySchedule], minute: int) -> Optional[str]:
    today_line = _same_line(today_day, line)
    tomorrow_line = _same_line(tomorrow_day, line)
    if today_line is not None:
        period = next_period(today_line.slots, minute)
        if period:
            return _period_text(lang, period, today_line, tomorrow_day).removeprefix("🔴 ")
    if tomorrow_line is not None:
        period = next_period(tomorrow_line.slots, -1)
        if period:
            return f"{_t(lang, 'tomorrow_suffix')} {hhmm(period[0])} – {hhmm(period[1])}"
    return None


def _moment(raw: str, now: datetime, lang: str) -> str:
    parsed = parse_dtek_datetime(raw)
    return escape(format_moment(parsed, _today(now), lang) if parsed else raw)


def _outage_body(outage: Outage, now: datetime, lang: str) -> str:
    rows = []
    if outage.reason:
        rows.append(f"{_t(lang, 'reason')}: {escape(outage.reason)}")
    if outage.start:
        rows.append(f"{_t(lang, 'since')}: {_moment(outage.start, now, lang)}")
    if outage.end:
        rows.append(f"{_t(lang, 'restoration')}: <b>{_t(lang, 'until')} {_moment(outage.end, now, lang)}</b>")
    if outage.schedules_suspended:
        rows.append("")
        rows.append(_t(lang, "suspended"))
    return "\n".join(rows)


def render_outage(event: OutageEvent, snapshot: Snapshot, now: datetime, lang: str) -> str:
    if event.change is OutageChange.ENDED:
        text = f"✅ <b>{_t(lang, 'ended')}</b>"
        upcoming = next_outage_text(snapshot, now, lang)
        if upcoming:
            text += f"\n\n📅 {_t(lang, 'next_outage')}: <b>{upcoming}</b>"
        return text

    outage = event.outage
    assert outage is not None
    if event.change is OutageChange.RESTORATION_CHANGED and event.previous is not None:
        old = _moment(event.previous.end, now, lang) if event.previous.end else "—"
        new = _moment(outage.end, now, lang) if outage.end else "—"
        return (
            f"🕐 <b>{_t(lang, 'restoration_changed')}</b>\n\n"
            f"{old} → <b>{_t(lang, 'until')} {new}</b>\n\n{_outage_body(outage, now, lang)}"
        )

    icon = OUTAGE_ICONS[outage.kind]
    title = _t(lang, "updated") if event.change is OutageChange.UPDATED else _t(lang, outage.kind.value)
    return f"{icon} <b>{title}</b>\n\n{_outage_body(outage, now, lang)}"


def scheduled_end(snapshot: Optional[Snapshot], at: datetime, lang: str) -> Optional[str]:
    if snapshot is None:
        return None
    today = _today(at)
    day = snapshot.day(today)
    if day is None:
        return None
    minute = minute_of_day(at)
    ends = []
    for line in day.lines:
        period = current_period(line.slots, minute)
        if period is None:
            continue
        following = _same_line(snapshot.day(today + timedelta(days=1)), line)
        tail = continues_into(line.slots, following.slots if following else None, period)
        ends.append(f"{_t(lang, 'tomorrow_suffix')} {hhmm(tail)}" if tail is not None else hhmm(period[1]))
    return " / ".join(dict.fromkeys(ends)) or None


def render_power(transition: PowerTransition, snapshot: Optional[Snapshot], now: datetime, lang: str) -> str:
    battery = escape(transition.battery)
    duration = format_duration(transition.duration_seconds, lang)

    if transition.status is PowerStatus.ON:
        text = (
            f"🟢 <b>{_t(lang, 'power_on')}</b>\n\n"
            f"⏱ {_t(lang, 'duration')}: <b>{duration}</b>\n"
            f"🔋 {_t(lang, 'battery')}: <b>{battery}</b>"
        )
        upcoming = next_outage_text(snapshot, now, lang)
        if upcoming:
            text += f"\n\n📅 {_t(lang, 'next_outage')}: <b>{upcoming}</b>"
        return text

    text = (
        f"🔴 <b>{_t(lang, 'power_off')}</b>\n\n"
        f"⏱ {_t(lang, 'uptime')}: <b>{duration}</b>\n"
        f"🔋 {_t(lang, 'battery')}: <b>{battery}</b>"
    )
    end = scheduled_end(snapshot, transition.at, lang)
    if end:
        # "о 21:00" but "завтра 02:00": the preposition only fits a bare time.
        at = (_t(lang, "at") if end[:1].isdigit() else "") + f"<b>{end}</b>"
        text += "\n\n" + _t(lang, "scheduled_end").format(at=at)
    else:
        text += f"\n\n{_t(lang, 'unscheduled')}"
    return text + _notice_row(snapshot, now, lang)


def _notice_row(snapshot: Optional[Snapshot], now: datetime, lang: str) -> str:
    outage = snapshot.outage if snapshot else None
    if outage is None:
        return ""
    detail = escape(outage.reason) if outage.reason else _t(lang, outage.kind.value)
    if outage.end:
        detail += f", {_t(lang, 'until')} {_moment(outage.end, now, lang)}"
    return f"\n{OUTAGE_ICONS[outage.kind]} {_t(lang, 'dtek')}: {detail}"


def latest_schedule_text(snapshot: Optional[Snapshot], now: datetime, lang: str) -> Optional[str]:
    """The outage going on and those still to come today; with none of them, tomorrow's."""
    if snapshot is None:
        return None
    today, tomorrow = (snapshot.day(_today(now) + timedelta(days=n)) for n in (0, 1))

    def spans(day: Optional[DaySchedule], from_minute: int, next_day: Optional[DaySchedule], when: str) -> str:
        found = []
        for i, line in enumerate(day.lines if day else ()):
            periods = [_period_text(lang, p, line, next_day).removeprefix("🔴 ")
                       for p in upcoming_periods(line.slots, from_minute)]
            if periods:
                label = f"{_t(lang, 'line')} {i + 1}: " if len(day.lines) > 1 else ""
                found.append(label + when + ", ".join(periods))
        return "; ".join(found)

    return (spans(today, minute_of_day(now), tomorrow, "")
            or spans(tomorrow, 0, None, _t(lang, "tomorrow_suffix") + " ") or None)


def render_emergency(news: News, snapshot: Optional[Snapshot], now: datetime, lang: str) -> str:
    if news.over:
        text = f"✅ <b>{_t(lang, 'emergency_over')}</b>"
        upcoming = next_outage_text(snapshot, now, lang)
        if upcoming:
            text += f"\n📅 {_t(lang, 'next_outage')}: <b>{upcoming}</b>"
        return text + _notice_row(snapshot, now, lang)

    if news.places:
        names = ", ".join(PLACES_UK[place] if lang == "uk" else place for place in news.places)
        text = f"🏙 <b>{_t(lang, 'emergency_parts')}</b>\n📍 {names}"
    else:
        text = f"🏙 <b>{_t(lang, 'emergency_city')}</b>\n{_t(lang, 'schedules_suspended')}"
    latest = latest_schedule_text(snapshot, now, lang)
    return text + (f"\n📅 {_t(lang, 'latest_schedule')}: <b>{latest}</b>" if latest else "")
