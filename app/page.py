from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from app.dtek.models import Snapshot
from app.engine.emergency import STATE_VERSION
from app.notify.messages import place_name
from app.power.verdict import Actual, power_status
from app.timeutil import KYIV_TZ

# DTEK often never announces the end.
EMERGENCY_SHOWN = timedelta(hours=30)


def _emergency(state: Optional[dict], now: datetime, lang: str) -> Optional[dict]:
    """`state` as `follow` keeps it. The house's district stays out of it: a page is open to anyone with its link."""
    on = state["on"] if state and state.get("version") == STATE_VERSION else None
    if on is None:
        return None
    at = datetime.fromtimestamp(on["at"] // 60_000 * 60, timezone.utc)
    until = at + EMERGENCY_SHOWN
    if now >= until:
        return None
    places = on.get("places")
    in_parts = on["parts"] if places is None else bool(places)
    return {
        "at": at.astimezone(KYIV_TZ).isoformat(),
        "until": until.astimezone(KYIV_TZ).isoformat(),
        # None: the whole city; empty: parts of it that the state does not name.
        "parts": [place_name(place, lang) for place in places or ()] if in_parts else None,
    }


def page_payload(snapshot: Optional[Snapshot], now: datetime, lang: str, updated_at: Optional[datetime],
                 reserve: bool, inverter: Optional[dict] = None, batteries: Optional[list[dict]] = None,
                 actual: Optional[Actual] = None, emergency: Optional[dict] = None) -> dict:
    """`reserve`: what is shown comes through the reserve. `emergency`: the channel's state."""
    payload = {
        "power": power_status(actual, snapshot, now, lang),
        "inverter": inverter,
        "batteries": batteries or [],
        "emergency": _emergency(emergency, now, lang),
        "lang": lang,
        "updated_at": updated_at.isoformat() if updated_at else None,
        "reserve": reserve,
        "outage": None,
        "days": [],
        "schedule_updated": "",
        "outage_updated": "",
        "availability": None,
        "schedules_suspended": False,
    }
    if snapshot is None:
        return payload
    today = now.astimezone(KYIV_TZ).date()
    outage = snapshot.outage
    payload.update(
        outage={"kind": outage.kind.value, "start": outage.start, "end": outage.end} if outage else None,
        days=[
            {"date": d.date.isoformat(), "is_today": d.date == today, "lines": [line.to_dict() for line in d.lines]}
            for d in snapshot.days
            if today <= d.date <= today + timedelta(days=1)
        ],
        schedule_updated=snapshot.schedule_updated,
        outage_updated=snapshot.outage_updated,
        availability=snapshot.availability.value,
        schedules_suspended=snapshot.schedules_suspended,
    )
    return payload
