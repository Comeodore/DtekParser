"""data/lines-<source>.jsonl is kept for good: "slots" are 24 app.dtek.models.Slot values, null once DTEK drops
the line."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Iterable, Mapping, Optional, Sequence

from app.dtek.models import Slot
from app.dtek.protocol import MAX_LINES, Fact, House, chosen_groups
from app.engine.periods import outage_periods
from app.timeutil import KYIV_TZ

logger = logging.getLogger(__name__)


def periods_text(slots: Sequence[Slot]) -> str:
    hm = lambda m: f"{m // 60:02d}:{m % 60:02d}"
    return ", ".join(f"{hm(a)}–{hm(b)}" for a, b in outage_periods(slots)) or "no outages"


class LineJournal:
    def __init__(self, source: str, path: str):
        self.source = source
        self.path = path
        self._slots: dict[tuple[str, str], Optional[list[str]]] = {}
        self._groups: Optional[list[str]] = None
        self._notice: Optional[dict] = None
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as f:
                for raw in f:
                    try:
                        row = json.loads(raw)
                        if "slots" in row:
                            self._slots[(row["day"], row["group"])] = row["slots"]
                        elif "groups" in row:
                            self._groups = row["groups"]
                        elif "notice" in row:
                            self._notice = row["notice"]
                    except (ValueError, KeyError, TypeError):
                        continue
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning(f"[{self.source}] {self.path} unreadable, starting afresh: {e}")

    def observe(self, house: House, fact: Fact, names: Mapping[str, str], wanted: Iterable[str],
                now: datetime) -> None:
        at = now.isoformat(timespec="seconds")
        wanted = tuple(wanted)
        shown = chosen_groups(house.groups, wanted)
        rows = []

        groups = list(house.groups)
        if groups != self._groups:
            self._groups = groups
            rows.append({"at": at, "groups": groups, "shown": list(shown)})
            if groups and not set(groups) & set(wanted):
                logger.warning(f"[{self.source}] DTEK gives the house {', '.join(groups)}, none of "
                               f"{', '.join(wanted)}: showing them all")
            else:
                logger.info(f"[{self.source}] DTEK gives the house {', '.join(groups) or 'no group'}; "
                            f"shown: {', '.join(shown) or 'none'}")

        o = house.outage
        notice = o and {"kind": o.kind.value, "reason": o.reason, "start": o.start, "end": o.end,
                        "suspended": o.schedules_suspended}
        if notice != self._notice:
            self._notice = notice
            rows.append({"at": at, "notice": notice})

        today = now.astimezone(KYIV_TZ).date()
        for day in (today, today + timedelta(days=1)):
            for group in house.groups[:MAX_LINES]:
                slots = fact.days.get(day, {}).get(group)
                key = (day.isoformat(), group)
                if slots is None:
                    if self._slots.get(key) is not None:
                        self._slots[key] = None
                        rows.append({"at": at, "day": key[0], "group": group, "shown": group in shown, "slots": None})
                    continue
                values = [s.value for s in slots]
                if self._slots.get(key) == values:
                    continue
                self._slots[key] = values
                visible = group in shown
                rows.append({"at": at, "day": key[0], "group": group, "shown": visible, "slots": values})
                if not visible:
                    logger.info(f"[{self.source}] hidden line {names.get(group, group)} ({group}), "
                                f"{day:%d.%m}: {periods_text(slots)}")

        cutoff = (today - timedelta(days=1)).isoformat()
        self._slots = {k: v for k, v in self._slots.items() if k[0] >= cutoff}
        if rows:
            with open(self.path, "a", encoding="utf-8") as f:
                f.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
