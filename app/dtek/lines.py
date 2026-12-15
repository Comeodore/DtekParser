"""Every line of a house watched, while its source shows only some of them (<SOURCE>_GROUPS).

DTEK may give a house two lines while only one of them really cuts its power (krem since 11.12.2026: GPV2.2 and
GPV4.1, the inverter going by GPV4.1). The chats then get the chosen line alone, and the others are kept here, to be
compared with the real power later: each change of a line's schedule for today or tomorrow, and each change of the
groups DTEK gives the house, is logged (the lines not shown in words) and appended to data/lines-<source>.jsonl,
which a deploy keeps while it wipes the container's log. One JSON object a line:

    {"at": "2026-12-16T10:00:05+02:00", "groups": ["GPV2.2", "GPV4.1"], "shown": ["GPV4.1"]}
    {"at": "2026-12-16T10:00:05+02:00", "day": "2026-12-16", "group": "GPV2.2", "shown": false,
     "slots": ["power_on", ..., "power_off_first_30", ...]}     # 24 hours, app.dtek.models.Slot values
"""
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
    """08:00–12:30, 18:00–24:00, or "no outages"."""
    hm = lambda m: f"{m // 60:02d}:{m % 60:02d}"
    return ", ".join(f"{hm(a)}–{hm(b)}" for a, b in outage_periods(slots)) or "no outages"


class LineJournal:
    def __init__(self, source: str, path: str):
        self.source = source
        self.path = path
        self._slots: dict[tuple[str, str], list[str]] = {}     # (day, group) -> the slots last kept
        self._groups: Optional[list[str]] = None
        self._load()

    def _load(self) -> None:
        """Go on from the file, so a restart does not keep the same schedules again."""
        try:
            with open(self.path, encoding="utf-8") as f:
                for raw in f:
                    try:
                        row = json.loads(raw)
                        if "slots" in row:
                            self._slots[(row["day"], row["group"])] = row["slots"]
                        elif "groups" in row:
                            self._groups = row["groups"]
                    except (ValueError, KeyError, TypeError):
                        continue
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning(f"[{self.source}] {self.path} unreadable, starting afresh: {e}")

    def observe(self, house: House, fact: Fact, names: Mapping[str, str], wanted: Iterable[str],
                now: datetime) -> None:
        """One good cycle's data: keep what changed since the last one."""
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

        today = now.astimezone(KYIV_TZ).date()
        for day in (today, today + timedelta(days=1)):
            for group in house.groups[:MAX_LINES]:
                slots = fact.days.get(day, {}).get(group)
                if slots is None:
                    continue
                values = [s.value for s in slots]
                key = (day.isoformat(), group)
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
