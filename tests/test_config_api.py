import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.config import ConfigError, load_settings
from app.service import Service
from app.storage.memory import MemoryStore
from app.wol import magic_packet
from tests.conftest import BASE_ENV, emergency, kyiv, one, snapshot


def test_lines_shown_by_group():
    krem = load_settings({**BASE_ENV, "KREM_GROUPS": " GPV4.1 , "}).source("krem")
    assert krem.groups == ("GPV4.1",)
    plain = load_settings(dict(BASE_ENV)).source("krem")
    assert krem.fingerprint != plain.fingerprint
    assert plain.fingerprint == load_settings({**BASE_ENV, "KREM_GROUPS": ""}).source("krem").fingerprint


@pytest.mark.parametrize("change, message", [
    ({"SOURCES": ""}, "SOURCES is required"),
    ({"KEM_BOT": "nobot"}, "BOT_NOBOT_TOKEN is not set"),
    ({"KREM_PORT": "9999"}, "its own"),
    ({"KEM_LANG": "de"}, "KEM_LANG"),
    ({"KREM_NOTIFY_OUTAGES": "maybe"}, "not a boolean"),
])
def test_bad_settings(change, message):
    with pytest.raises(ConfigError, match=message):
        load_settings({**BASE_ENV, **change})


def test_magic_packet():
    packet = magic_packet("02:AB:CD:EF:12:34")
    assert len(packet) == 102 and packet[:6] == b"\xff" * 6 and packet[6:12] == bytes.fromhex("02ABCDEF1234")
    with pytest.raises(ValueError):
        magic_packet("not-a-mac")


@pytest.fixture
def client(settings):
    service = Service(settings, store=MemoryStore(), gateway=object())
    now = kyiv(2026, 10, 1, 12)
    service.collectors["kem"].latest = snapshot([one(now.date(), [16, 17, 18])], outage=emergency())
    service.collectors["kem"].last_success = now
    # No `with`: it would start the lifespan (browser, loops).
    return TestClient(create_app(service)), service


def test_schedule_for_explicit_source(client, monkeypatch):
    http, _ = client
    monkeypatch.setattr("app.api.now_kyiv", lambda: kyiv(2026, 10, 1, 12, 1))
    body = http.get("/api/v1/schedule?source=kem").json()
    assert body["lang"] == "en" and body["updated_at"].startswith("2026-10-01T12:00") and body["reserve"] is False
    assert body["outage"]["kind"] == "emergency"
    line = body["days"][0]["lines"][0]
    assert line["name"] == "Черга 4.1"
    assert [h for h, s in enumerate(line["slots"]) if s != "power_on"] == [16, 17, 18]
    assert "address" not in body


ROOT = Path(__file__).resolve().parents[1]


def page_of(name):
    page = (ROOT / "app" / "static" / "page.html").read_text(encoding="utf-8")
    assert page.count('data-source=""') == 1
    return page.replace('data-source=""', f'data-source="{name}"')


@pytest.mark.parametrize("name, port", [("kem", 9999), ("krem", 9998)])
def test_each_port_serves_its_own_page_which_asks_for_its_own_source(client, name, port):
    http = TestClient(client[0].app, base_url=f"http://testserver:{port}")
    page = http.get("/")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert page.headers["cache-control"].startswith("no-cache") and page.headers["x-app-version"]
    assert page.text == page_of(name)
    asked = set(re.findall(r"/api/v1/[^`'\"]*|workers\.dev/page/[^`'\"]*", page.text))
    assert asked and all(url.endswith("${SOURCE}") for url in asked), asked
    # deye-reserve asks krem's port without a source.
    assert http.get("/api/v1/schedule").json() == http.get(f"/api/v1/schedule?source={name}").json()


@pytest.mark.parametrize("port", [9999, 9998])
def test_every_port_serves_each_page_by_its_name(client, port):
    http = TestClient(client[0].app, base_url=f"http://testserver:{port}")
    for name in ("kem", "krem"):
        page = http.get(f"/{name}")
        assert page.status_code == 200 and page.headers["cache-control"].startswith("no-cache")
        assert page.text == page_of(name)
    assert http.get("/nope").status_code == 404
    assert "<html" not in http.get("/metrics").text


def test_the_reserve_serves_the_same_page():
    worker = (ROOT / "edge" / "worker.js").read_text(encoding="utf-8")
    assert re.findall(r'from "\.\./(app/static/.+)";', worker) == ["app/static/page.html"]
    assert """PAGE_HTML.replace('data-source=""', `data-source="${source}"`)""" in worker


def test_source_without_data_yet(client):
    http, _ = client
    body = http.get("/api/v1/schedule?source=krem").json()
    assert body["outage"] is None and body["days"] == [] and body["updated_at"] is None
    assert http.get("/api/v1/schedule?source=nope").status_code == 404


def test_health_reports_degraded_source(client, monkeypatch):
    http, _ = client
    monkeypatch.setattr("app.api.now_kyiv", lambda: kyiv(2026, 10, 1, 12, 1))
    response = http.get("/api/v1/health")
    assert response.status_code == 503
    assert response.json()["sources"]["kem"]["healthy"] is True
    assert response.json()["sources"]["krem"]["healthy"] is False


def test_wol_endpoint(client, monkeypatch):
    http, _ = client
    sent = []
    monkeypatch.setattr("app.api.send_magic_packet", lambda mac, bcast: sent.append((mac, bcast)))
    assert http.post("/api/v1/wol").json() == {"status": "ok"}
    assert sent == [("02:AB:CD:EF:12:34", "255.255.255.255")]


def test_problems_name_each_failing_check(client):
    _, service = client
    now = kyiv(2026, 10, 1, 12, 1)
    service.collectors["krem"].first_error = "fetch: Error: getHomeNum HTTP 502: <html>"
    service.collectors["krem"].last_error = "fetch: TimeoutError: page did not load"
    problems = service.problems(now)
    assert problems == [
        "krem: no DTEK data since the start (HTTP 502): fetch: TimeoutError: page did not load",
        "power: Home Assistant not connected since the start",
        "outbox: Telegram delivery loop is not cycling",
    ]
    service.collectors["krem"].last_success = now
    service.power.connected = True
    service.outbox.last_cycle = time.monotonic()
    assert service.problems(now) == []


def test_metrics_label_each_failing_check_with_its_reason(client, monkeypatch):
    http, service = client
    monkeypatch.setattr("app.service.now_kyiv", lambda: kyiv(2026, 10, 1, 12, 5))
    service.collectors["kem"].first_error = "fetch: Error: getHomeNum HTTP 502: <html>"
    service.collectors["kem"].last_error = 'fetch: TimeoutError: "quoted"'
    service.collectors["krem"].last_success = kyiv(2026, 10, 1, 12, 4)
    service.outbox.last_cycle = time.monotonic()
    service.power.connected = True
    lines = [line for line in http.get("/metrics").text.splitlines() if line.startswith("dtek_service_problem")]
    assert lines == ['dtek_service_problem{check="kem",reason="no DTEK data since 01.10 12:00 (HTTP 502)"} 1']
    service.collectors["kem"].last_success = kyiv(2026, 10, 1, 12, 4)
    assert "dtek_service_problem" not in http.get("/metrics").text
