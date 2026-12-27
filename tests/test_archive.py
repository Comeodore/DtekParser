import gzip
import json
from datetime import timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.api import create_app
from app.config import load_settings
from app.dtek.lines import LineJournal
from app.dtek.protocol import Fact
from app.inverter.archive import ReadingArchive
from app.inverter.deye import Fetch, InverterMonitor
from app.inverter.reading import parse_device_latest
from app.service import Service
from app.storage.memory import MemoryStore
from tests.conftest import BASE_ENV, emergency, kyiv, slots
from tests.test_inverter import DEYE_ENV, device


def item(at, **points):
    found = device(**points)
    found.update(deviceSn="K", collectionTime=str(int(at.timestamp())))
    return found


async def test_every_new_reading_is_kept_with_all_its_fields(tmp_path):
    now = {"at": kyiv(2026, 10, 16, 23, 59)}
    monitor = InverterMonitor(load_settings({**BASE_ENV, **DEYE_ENV}).deye, clock=lambda: now["at"],
                              archive=ReadingArchive(str(tmp_path / "deye")))

    class Cloud:
        async def latest(self):
            found = item(now["at"], SOC="81")
            return Fetch(parse_device_latest(found, 100), {}, {"K": found}, "K")
    await monitor.poll(Cloud())
    await monitor.poll(Cloud())
    day = tmp_path / "deye" / "K-2026-10-16.jsonl"
    row, = map(json.loads, day.read_text().splitlines())
    assert row["at"] == int(now["at"].timestamp()) and row["SOC"] == 81
    assert set(row) == {"at", *(p["key"] for p in item(now["at"])["dataList"])}
    now["at"] += timedelta(minutes=2)
    await monitor.poll(Cloud())
    assert sorted(p.name for p in day.parent.iterdir()) == ["K-2026-10-16.jsonl.gz", "K-2026-10-17.jsonl"]
    with gzip.open(f"{day}.gz", "rt") as f:
        assert json.loads(f.read()) == row


def test_an_archive_that_cannot_be_written_costs_nothing(tmp_path):
    (tmp_path / "deye").write_text("a file, not a directory")
    ReadingArchive(str(tmp_path / "deye")).add(item(kyiv(2026, 10, 16, 12)))
    ReadingArchive(str(tmp_path / "x")).add({"deviceSn": "K"})


def test_withdrawn_schedules_and_notices_are_kept_too(tmp_path):
    path = tmp_path / "lines.jsonl"
    now = kyiv(2026, 10, 1, 12)

    def observe(journal, days, outage=None):
        journal.observe(SimpleNamespace(groups=("GPV4.1",), outage=outage), Fact("x", days), {}, ("GPV4.1",), now)
        return [json.loads(line) for line in path.read_text().splitlines()]
    today, tomorrow = {"GPV4.1": slots(off=[12])}, {"GPV4.1": slots(off=[3])}
    days = {now.date(): today, now.date() + timedelta(days=1): tomorrow}
    journal = LineJournal("krem", str(path))
    assert len(observe(journal, days)) == 3
    rows = observe(journal, {now.date(): today}, emergency())
    assert rows[3]["notice"]["kind"] == "emergency" and rows[3]["notice"]["suspended"] is False
    assert (rows[4]["day"], rows[4]["slots"]) == ("2026-10-02", None) and len(rows) == 5
    assert len(observe(LineJournal("krem", str(path)), {now.date(): today}, emergency())) == 5
    rows = observe(LineJournal("krem", str(path)), days)
    assert rows[5] == {"at": rows[5]["at"], "notice": None} and rows[6]["slots"][3] == "power_off" and len(rows) == 7


def test_metrics_tell_when_collecting_stopped(monkeypatch, tmp_path):
    service = Service(load_settings({**BASE_ENV, **DEYE_ENV, "STATE_DIR": str(tmp_path),
                                     "DEYE_RESERVE_URL": "http://127.0.0.1:9997"}),
                      store=MemoryStore(), gateway=object())
    monkeypatch.setattr("app.service.now_kyiv", lambda: kyiv(2026, 10, 16, 23, 0))
    service.inverter.latest = parse_device_latest(device(), 100)
    stopped = []

    async def collecting():
        return stopped
    service.reserve.collecting = collecting
    http = TestClient(create_app(service))

    def told():
        return [line for line in http.get("/metrics").text.splitlines() if line.startswith("dtek_service_problem")
                and ("inverter" in line or "deye-reserve" in line)]
    assert told() == []
    stopped.append("no Deye history since 15.10 00:20")
    monkeypatch.setattr("app.service.now_kyiv", lambda: kyiv(2026, 10, 16, 23, 30))
    assert told() == ['dtek_service_problem{check="inverter",reason="no reading of krem\'s since 16.10 17:22"} 1',
                      'dtek_service_problem{check="deye-reserve",reason="no Deye history since 15.10 00:20"} 1']
    assert not any(check in ("inverter", "deye-reserve") for check, _, _ in service.failing())
