from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from app.dtek.models import Snapshot
from app.power.verdict import Actual, power_status
from app.timeutil import KYIV_TZ


def page_payload(snapshot: Optional[Snapshot], now: datetime, lang: str, healthy: bool,
                 updated_at: Optional[datetime], inverter: Optional[dict] = None,
                 batteries: Optional[list[dict]] = None, actual: Optional[Actual] = None) -> dict:
    payload = {
        "power": power_status(actual, snapshot, now, lang),
        "inverter": inverter,
        "batteries": batteries or [],
        "lang": lang,
        "healthy": healthy,
        "updated_at": updated_at.isoformat() if updated_at else None,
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
