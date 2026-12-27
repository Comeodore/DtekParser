import bisect
from datetime import date, datetime

from dataclasses import replace

import pytest

from deye_reserve.inputs import combine_forecast, load_profile
from deye_reserve.planner import Inputs, Params, Planner, Slot, local, plain_table, simulate, table_now, window
from deye_reserve.timeutil import KYIV_TZ
from tests.conftest import fixture

P = Params()
HISTORY = fixture("deye_history_power_20261009_17.json")["stationDataItems"]


def T(day, hour, minute=0):
    return datetime(2026, 10, day, hour, minute, tzinfo=KYIV_TZ)


def day_ahead(name="openmeteo_previous_day1_best_match_20261013_18.json"):
    """Open-Meteo keeps no ensemble of its previous runs."""
    return combine_forecast(fixture(name), None, 5.35, T(13, 0))


def plan_for(now, soc, outages, profile_days, forecast=None, params=P, **kw):
    load = load_profile(HISTORY, date(2026, 10, profile_days[0]), date(2026, 10, profile_days[1]), now)
    forecast = forecast or day_ahead()
    inputs = Inputs(now, soc, tuple(outages), load.mean, load.p80, forecast.p50, forecast.pess, **kw)
    return Planner(params).plan(inputs)


def actual(day):
    points = sorted((datetime.fromtimestamp(i["timeStamp"], KYIV_TZ), i) for i in HISTORY)
    times = [t for t, _ in points]

    def field(name):
        def at(t):
            i = max(0, bisect.bisect_right(times, t) - 1)
            return points[i][1].get(name) or 0
        return at
    return field("consumptionPower"), field("generationPower")


def lowest_in_outages(plan):
    return min(plan.pessimistic.min_by.get(k, 100) for k, (a, _) in enumerate(plan.outages) if a >= plan.start)


def day_charges(table):
    out = []
    for i, s in enumerate(table):
        end = table[i + 1].start if i + 1 < len(table) else 1440
        if s.grid_charge and s.soc > P.day_floor and not (s.start >= 23 * 60 or end <= 7 * 60):
            out.append((s.time, f"{end // 60:02d}:{end % 60:02d}", s.soc))
    return out


def test_cloudy_16_10_charges_the_night_high_and_would_have_held():
    outages = [(T(15, 23), T(16, 4)), (T(16, 9, 30), T(16, 11, 30)), (T(16, 18), T(16, 22))]
    plan = plan_for(T(15, 23), 66, outages, (9, 15))
    assert plan.night >= 80 and plan.safe
    assert plan.table[0] == Slot(0, plan.night, True) and plan.table[-1] == Slot(23 * 60, plan.night, True)
    assert lowest_in_outages(plan) >= P.outage_min_soc
    real = [(T(15, 23), T(16, 4)), (T(16, 9, 5), T(16, 15)), (T(16, 18, 23), T(16, 22, 27))]
    load, pv = actual(16)
    sim = simulate(plan.table, T(15, 23), T(16, 23), 66, load, pv, real, P)
    assert sim.unserved == 0 and min(sim.min_by.values()) >= 35


def test_cloudy_16_10_on_the_seven_models_median():
    outages = [(T(15, 23), T(16, 4)), (T(16, 9, 30), T(16, 11, 30)), (T(16, 18), T(16, 22))]
    models = day_ahead("openmeteo_previous_day1_models_20261013_17.json")
    assert models.total_kwh(date(2026, 10, 16)) == pytest.approx(2.4, abs=0.1)
    plan = plan_for(T(15, 23), 66, outages, (9, 15), forecast=models)
    assert plan.night >= 70 and plan.safe and lowest_in_outages(plan) >= P.outage_min_soc


def test_sunny_14_10_leaves_room_for_the_sun():
    plan = plan_for(T(13, 23), 75, [], (9, 13))
    assert plan.night <= 50 and plan.safe
    assert plan.table == plain_table(P, plan.night)
    assert plan.expected.cost_adj < plan.baseline.expected.cost_adj - 5


def test_two_outages_in_a_row_are_carried_by_the_night_charge():
    plan = plan_for(T(15, 23), 66, [(T(16, 9), T(16, 15)), (T(16, 18), T(17, 0))], (9, 15))
    assert plan.safe and lowest_in_outages(plan) >= P.outage_min_soc
    assert plan.night >= 85 and day_charges(plan.table) == []


def test_a_charge_for_tomorrow_is_in_tomorrows_table_only():
    plan = plan_for(T(15, 23), 66, [(T(16, 9), T(16, 15)), (T(16, 18), T(17, 0))], (9, 15),
                    params=replace(P, night_max=60))
    assert plan.safe and lowest_in_outages(plan) >= P.outage_min_soc
    today, tomorrow = plan.tables[date(2026, 10, 15)], plan.tables[date(2026, 10, 16)]
    assert day_charges(today) == []
    (start, end, soc), = day_charges(tomorrow)
    assert end == "18:00" and "15:00" <= start < "18:00" and soc > P.day_floor
    assert all(len(t) == 6 and t[0].start == 0 for t in plan.tables.values())
    assert plan.switch_at == T(15, 18) and plan.table == tomorrow


def test_tomorrows_table_waits_until_it_changes_nothing_today():
    # The inverter's table has no date: a charge written now for tomorrow would also run today.
    plan = plan_for(T(16, 10), 60, [(T(17, 17), T(18, 0))], (9, 15), params=replace(P, night_max=60))
    tomorrow = plan.tables[date(2026, 10, 17)]
    (start, end, soc), = day_charges(tomorrow)
    assert end == "17:00" and plan.table == plan.tables[date(2026, 10, 16)] and day_charges(plan.table) == []
    assert plan.switch_at == T(16, 17)
    assert table_now(plan.tables, T(16, 16, 59))[0] != tomorrow and table_now(plan.tables, T(16, 17))[0] == tomorrow


def test_the_simulation_takes_each_days_table():
    today, tomorrow = plain_table(P, 60), plain_table(P, 60)[:3] + (Slot(900, 90, True),) + plain_table(P, 90)[4:]
    load = lambda t: 300                                                   # noqa: E731
    one = simulate({date(2026, 10, 16): today, date(2026, 10, 17): tomorrow}, T(16, 14), T(17, 18), 60, load,
                   lambda t: 0, [], P)
    assert one.soc_at[T(16, 22)] == pytest.approx(P.day_floor, abs=0.5)
    assert one.soc_end > 85


def test_outage_from_23_00_is_charged_for_before_the_night_tariff():
    plan = plan_for(T(15, 20), 50, [(T(15, 23), T(16, 4))], (9, 15))
    assert plan.safe and lowest_in_outages(plan) >= P.outage_min_soc
    assert [end for _, end, _ in day_charges(plan.table)] == ["23:00"]


def test_night_outage_after_midnight_is_covered_by_the_night_target():
    plan = plan_for(T(16, 23), 50, [(T(17, 1), T(17, 5))], (10, 16))
    assert plan.safe and lowest_in_outages(plan) >= P.outage_min_soc
    assert day_charges(plan.table) == []
    assert plan.night > P.night_min


def test_calibration_night_goes_to_100():
    plan = plan_for(T(13, 23), 75, [], (9, 13), calibrate=True)
    assert plan.night == 100 and plan.calibration and plan.table[0] == Slot(0, 100, True)


def test_an_outage_under_way_does_not_make_the_rest_unsafe():
    plan = plan_for(T(16, 10), 30, [(T(16, 9), T(16, 15)), (T(16, 18), T(17, 0))], (9, 15))
    assert plan.pessimistic.min_by[0] < P.outage_min_soc
    assert plan.safe and plan.pessimistic.min_by[1] >= P.outage_min_soc
    (start, end, soc), = day_charges(plan.table)
    assert end == "18:00" and soc >= 55


def test_previous_table_stays_unless_clearly_beaten():
    first = plan_for(T(13, 23), 75, [], (9, 13))
    load = load_profile(HISTORY, date(2026, 10, 9), date(2026, 10, 13), T(13, 23))
    fc = day_ahead()
    nearly = plain_table(P, first.night + 5)
    again = Planner(P).plan(Inputs(T(13, 23, 30), 74, (), load.mean, load.p80, fc.p50, fc.pess), previous=nearly)
    assert again.table == nearly and again.kept_previous
    old = Planner(P).plan(Inputs(T(13, 23, 30), 74, (), load.mean, load.p80, fc.p50, fc.pess), previous=plain_table(P, 90))
    assert old.night <= first.night and not old.kept_previous


def test_window_runs_to_23_00_of_the_coming_nights_day():
    assert [local(t) for t in window(T(17, 15, 3), P)] == [T(17, 15, 0), T(18, 23)]
    assert [local(t) for t in window(T(17, 2, 0), P)] == [T(17, 2, 0), T(17, 23)]
    assert [local(t) for t in window(T(17, 23, 30), P)] == [T(17, 23, 30), T(18, 23)]


def test_peak_shaving_leaves_the_charger_what_the_house_does_not_take():
    table = plain_table(P, 95)
    light = simulate(table, T(16, 23), T(17, 0), 20, lambda t: 200, lambda t: 0, [], P)
    heavy = simulate(table, T(16, 23), T(17, 0), 20, lambda t: 1000, lambda t: 0, [], P)
    assert light.buy_night == pytest.approx(4.5) and heavy.buy_night == pytest.approx(4.5)
    per_kwh = P.charge_efficiency / P.capacity_kwh * 100
    assert light.soc_end == pytest.approx(20 + 4.3 * per_kwh) and heavy.soc_end == pytest.approx(20 + 3.5 * per_kwh)
    old = simulate(table, T(16, 23), T(17, 0), 20, lambda t: 200, lambda t: 0, [], replace(P, charge_kw=2.7))
    assert old.soc_end == pytest.approx(20 + 2.7 * per_kwh)


def test_simulation_keeps_the_floor_while_the_grid_is_there():
    table = plain_table(P, 60)
    sim = simulate(table, T(16, 23), T(17, 7), 50, lambda t: 500, lambda t: 0, [], P)
    assert sim.soc_end == pytest.approx(60, abs=0.5)
    day = simulate(table, T(17, 7), T(17, 12), 60, lambda t: 500, lambda t: 0, [], P)
    assert day.soc_end == pytest.approx(P.day_floor, abs=0.5) and day.buy_day > 0
    out = simulate(table, T(17, 7), T(17, 12), 60, lambda t: 500, lambda t: 0, [(T(17, 7), T(17, 12))], P)
    assert out.soc_end < 45 and out.buy_day == 0


def test_an_outage_gives_the_reserve_back_by_day():
    sim = simulate(plain_table(P, 60), T(17, 7), T(17, 20), 60, lambda t: 500, lambda t: 0, [(T(17, 9), T(17, 14))], P)
    assert sim.soc_at[T(17, 14)] < 40 and sim.soc_at[T(17, 16)] == pytest.approx(P.day_floor, abs=0.5)
    assert sim.soc_end == pytest.approx(P.day_floor, abs=0.5) and sim.lowest == pytest.approx(sim.min_by[0])


def test_load_profile_from_deye_history():
    load = load_profile(HISTORY, date(2026, 10, 9), date(2026, 10, 15), T(16, 0))
    assert load.days == 7 and set(load.mean) == set(range(24))
    assert 7 < sum(load.mean.values()) / 1000 < 10
    assert sum(load.p80.values()) > sum(load.mean.values())
    assert load.last_full == date(2026, 10, 14)
