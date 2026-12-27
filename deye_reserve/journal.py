from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


class Journal:
    def __init__(self, directory: Path):
        self.dir = directory

    def add(self, kind: str, at: datetime, **fields) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            with (self.dir / f"journal-{at:%Y-%m}.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps({"at": at.isoformat(), "kind": kind, **fields}, ensure_ascii=False) + "\n")
        except OSError as e:
            logger.warning(f"journal not written: {e}")

    def read(self, since: Optional[datetime] = None, until: Optional[datetime] = None) -> list[dict]:
        rows = []
        for path in sorted(self.dir.glob("journal-*.jsonl")):
            month = path.stem.removeprefix("journal-")
            if (since and month < f"{since:%Y-%m}") or (until and month > f"{until:%Y-%m}"):
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                    at = datetime.fromisoformat(row["at"])
                except (ValueError, KeyError):
                    continue
                if (since is None or at >= since) and (until is None or at < until):
                    rows.append(row)
        return rows
