"""`history` lines overlap by a day, so a timeStamp may come twice: the later line is the better one."""
from __future__ import annotations

import gzip
import json
import logging
import zlib
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

logger = logging.getLogger(__name__)

MEMBER = b"\x1f\x8b\x08"


class Archive:
    def __init__(self, directory: Path):
        self.dir = directory

    def add(self, kind: str, at: datetime, **fields) -> bool:
        line = json.dumps({"at": at.isoformat(), **fields}, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            with gzip.open(self.dir / f"{kind}-{at:%Y-%m}.jsonl.gz", "ab") as f:
                f.write(line.encode())
            return True
        except OSError as e:
            logger.warning(f"{kind} not archived: {e}")
            return False

    def read(self, kind: str, since: Optional[datetime] = None) -> Iterator[dict]:
        """`since` picks whole months: earlier lines of its month come too."""
        for path in sorted(self.dir.glob(f"{kind}-*.jsonl.gz")):
            if since is not None and path.name < f"{kind}-{since:%Y-%m}":
                continue
            data, at = path.read_bytes(), 0
            while at < len(data):
                member = zlib.decompressobj(31)
                try:
                    lines = [json.loads(line) for line in member.decompress(data[at:]).splitlines()]
                    whole = member.eof
                except (zlib.error, ValueError):
                    whole = False
                if whole:
                    yield from lines
                    at = len(data) - len(member.unused_data)
                else:
                    logger.warning(f"{path.name}: a line cut off at byte {at}, skipped")
                    at = data.find(MEMBER, at + 1)
                    if at < 0:
                        break
