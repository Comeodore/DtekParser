from datetime import date, timedelta

import pytest

from app import brain
from app.config import load_settings
from app.inverter.sun import SunForecast, daily, hourly
from deye_reserve.config import load_config
from deye_reserve.inputs import combine_forecast
from tests.conftest import BASE_ENV, fixture, kyiv
from tests.test_inverter import DEYE_ENV, device

PLACE = {"DEYE_RESERVE_LATITUDE": "10.0", "DEYE_RESERVE_LONGITUDE": "20.0"}
CONFIG = load_settings({**BASE_ENV, **DEYE_ENV, **PLACE}).sun


def three_models():
    answer = fixture("openmeteo_gti_models_20261019.json")
    kept = {k: v for k, v in answer["hourly"].items() if k == "time" or any(m in k for m in CONFIG.models)}
    assert len(kept) == 4
    return {"hourly": kept}


def test_it_is_deye_reserves_forecast():
    now = kyiv(2026, 10, 19, 6)
    theirs = combine_forecast(three_models(), None, CONFIG.pv_per_gti, now, CONFIG.models)
    ours = hourly(three_models(), CONFIG.pv_per_gti)
    assert ours == pytest.approx({f"{d}T{h:02d}": w for (d, h), w in theirs.p50.items()})
    assert daily(ours) == {d.isoformat(): round(theirs.total_kwh(d), 2) for d in theirs.models}
    assert len(daily(ours)) >= 2 and all(kwh > 0 for kwh in daily(ours).values())


def test_the_panels_are_where_deye_reserve_has_them():
    from tests.test_reserve_hook import RESERVE_ENV
    theirs = load_config({k: v for k, v in {**RESERVE_ENV, **PLACE}.items() if k != "DEYE_RESERVE_PV_PER_GTI"})
    assert (CONFIG.tilt, CONFIG.azimuth, CONFIG.pv_per_gti, CONFIG.models) == (
        theirs.tilt, theirs.azimuth, theirs.pv_per_gti, theirs.sun_models)
    assert load_settings({**BASE_ENV, **DEYE_ENV}).sun is None


async def test_it_asks_twice_a_day_and_keeps_the_hours_already_over(tmp_path):
    clock, changes, answers = {"now": kyiv(2026, 10, 19, 5, 40)}, [], [three_models()]

    async def fetch():
        if isinstance(answers[0], Exception):
            raise answers[0]
        return answers[0]

    def forecast():
        return SunForecast(CONFIG, str(tmp_path / "sun.json"), lambda: changes.append(1), lambda: clock["now"], fetch)
    sun = forecast()
    assert sun.due(clock["now"]) == clock["now"] and await sun.refresh(clock["now"])
    assert changes == [1] and sun.due(clock["now"]) == kyiv(2026, 10, 19, 22, 0)
    today = sun.of(date(2026, 10, 19))
    answers[0] = three_models()
    for name, values in answers[0]["hourly"].items():
        if name != "time":
            values[:] = [v and v * 2 for v in values]
    clock["now"] = kyiv(2026, 10, 19, 22, 0)
    tomorrow = sun.of(date(2026, 10, 20))
    sun = forecast()
    assert await sun.refresh(clock["now"])
    assert sun.of(date(2026, 10, 19)) == today and sun.of(date(2026, 10, 20)) == pytest.approx(2 * tomorrow, abs=0.01)
    assert sun.due(clock["now"]) == kyiv(2026, 10, 20, 5, 30)
    answers[0] = RuntimeError("HTTP 502")
    assert not await sun.refresh(clock["now"] + timedelta(hours=8)) and sun.of(date(2026, 10, 19)) == today
    answers[0] = {"hourly": {}}
    assert not await sun.refresh(clock["now"] + timedelta(hours=8))


def test_the_reserve_counts_its_own_read_the_same():
    now = kyiv(2026, 10, 19, 12, 0)
    item = device()
    item.update(deviceSn="K", collectionTime=str(int(now.timestamp())))
    deye = {"items": [item], "main": "K", "min_grid_voltage": 100}
    pushed = {"sun": {"2026-10-19": 99.0, "2026-10-25": 1.0}}
    own = {"at": 1, "hourly": three_models()["hourly"], "pv_per_gti": CONFIG.pv_per_gti}
    shown = brain.inverter_now(deye, now, pushed, None, own)["pv_forecast_kwh"]
    assert shown == daily(hourly(three_models(), CONFIG.pv_per_gti))["2026-10-19"]
    assert brain.inverter_now(deye, now, pushed, None, None)["pv_forecast_kwh"] == 99.0
