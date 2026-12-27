import asyncio

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.power.monitor import SUBSCRIPTION_ID
from app.service import Service
from app.storage.memory import MemoryStore
from tests.conftest import kyiv, one, snapshot


@pytest.fixture
def service(settings):
    service = Service(settings, store=MemoryStore(), gateway=object())
    now = kyiv(2026, 10, 1, 12)
    for name in ("kem", "krem"):
        service.collectors[name].latest = snapshot([one(now.date(), [16])], source=name)
    service.power.battery_soc, service.power.battery_w, service.power.connected = 86.0, -673.0, True
    return service


async def noop():
    pass


@pytest.fixture
def http(service, monkeypatch):
    monkeypatch.setattr(service, "start", noop)
    monkeypatch.setattr(service, "stop", noop)
    monkeypatch.setattr("app.live.Live._to_next_minute", lambda self: 60)
    monkeypatch.setattr("app.api.now_kyiv", lambda: kyiv(2026, 10, 1, 12, 1))
    with TestClient(create_app(service)) as http:
        yield http


def heard(service, value):
    entity = service.settings.power.battery_power_entity
    return service.power._handle({"id": SUBSCRIPTION_ID, "type": "event", "event": {"c": {entity: {"+": {"s": value}}}}})


def test_all_of_the_page_first_then_what_changed(http, service):
    with http.websocket_connect("/api/v1/live?source=kem") as ws:
        assert ws.receive_json() == http.get("/api/v1/schedule?source=kem").json()
        http.portal.call(heard, service, "-512")
        news = ws.receive_json()
        assert list(news) == ["batteries"] and news["batteries"][0]["battery_w"] == -512.0
        http.portal.call(heard, service, "-512")
        http.portal.call(asyncio.sleep, 0.3)
        ws.send_text("ping")
        assert ws.receive_text() == "pong"


def test_a_source_hears_of_itself_alone(http, service):
    with http.websocket_connect("/api/v1/live?source=krem") as krem:
        assert krem.receive_json() == http.get("/api/v1/schedule?source=krem").json()
        service.collectors["krem"].latest = None
        http.portal.call(service.on_change, "kem")
        http.portal.call(asyncio.sleep, 0.3)
        krem.send_text("ping")
        assert krem.receive_text() == "pong"
        http.portal.call(service.on_change, "krem")
        assert krem.receive_json()["days"] == []
