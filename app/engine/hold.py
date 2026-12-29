"""DTEK at times answers for minutes or hours without a day, the house's group or its notice, and then with them
again unchanged: a gap never means that there are no outages. Runs before `detect`."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Union

from app.dtek.models import Availability, Snapshot
from app.engine.detector import Baseline, watched_days


def hold(read: Snapshot, known: Union[Baseline, Snapshot, None], now: datetime) -> Snapshot:
    """`read` with its gaps filled from what was `known` before it."""
    if known is None or read.availability not in (Availability.OK, Availability.NO_GROUP):
        return read
    missing = [day for d in watched_days(now) if read.day(d) is None and (day := known.day(d)) is not None]
    outage = read.outage
    if read.availability is Availability.NO_GROUP:
        outage = outage or known.outage
    if not missing and outage is read.outage:
        return read
    days = tuple(sorted((*read.days, *missing), key=lambda day: day.date))
    return replace(read, days=days, outage=outage, availability=Availability.OK)


def held_parts(read: Snapshot, held: Snapshot) -> str:
    """For the log; empty when nothing is held."""
    if held.availability is not read.availability:
        return "the house's group" + (" and its notice" if held.outage != read.outage else "")
    return ", ".join(f"{day.date:%d.%m}" for day in held.days if read.day(day.date) is None)
