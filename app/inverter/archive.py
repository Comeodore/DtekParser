"""Kept for good: "at" is the logger's collectionTime (s), every other value as device/latest gives it."""
from __future__ import annotations

import gzip
import json
import logging
import os
from datetime import datetime
from pathlib import Path

from app.timeutil import KYIV_TZ

logger = logging.getLogger(__name__)


def _value(raw: object) -> object:
    try:
        number = float(raw)     # type: ignore[arg-type]
    except (TypeError, ValueError):
        return raw
    return int(number) if number.is_integer() else number


class ReadingArchive:
    def __init__(self, directory: str):
        self._dir = Path(directory)
        self._open: str = ""

    def add(self, item: dict) -> None:
        """Never raises: an archive that cannot be written must not cost the reading."""
        try:
            at = int(float(item["collectionTime"]))
            day = datetime.fromtimestamp(at, KYIV_TZ).date().isoformat()
            name = f"{item['deviceSn']}-{day}.jsonl"
            row = {"at": at, **{p["key"]: _value(p.get("value")) for p in item.get("dataList") or [] if p.get("key")}}
            self._dir.mkdir(parents=True, exist_ok=True)
            with open(self._dir / name, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            if name != self._open:
                self._open = name
                self._pack(name)
        except (OSError, KeyError, TypeError, ValueError) as e:
            logger.warning(f"Deye reading not archived: {type(e).__name__}: {e}")

    def _pack(self, current: str) -> None:
        for path in sorted(self._dir.glob("*.jsonl")):
            if path.name == current:
                continue
            with gzip.open(f"{path}.gz", "ab") as out:
                out.write(path.read_bytes())
            os.remove(path)
