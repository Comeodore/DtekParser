from datetime import date

import pytest

from app.dtek.models import Availability, OutageKind, Slot
from app.dtek.protocol import ProtocolError, build_snapshot, parse_fact, parse_house
from tests.conftest import fixture, kyiv

HOURS = {str(h): "yes" for h in range(1, 25)}


def test_page_fact_matches_what_the_site_showed():
    page = fixture("kem_page_20261001_0116.json")
    fact = parse_fact(page["fact"])
    assert fact.update == "30.09.2026 23:18"
    assert list(fact.days) == [date(2026, 10, 1)]
    gpv41 = fact.days[date(2026, 10, 1)]["GPV4.1"]
    assert [h for h, s in enumerate(gpv41) if s.is_outage] == [16, 17, 18]
    assert gpv41[16] is Slot.OFF
    assert fact.days[date(2026, 10, 1)]["GPV5.1"][18] is Slot.SECOND_HALF_OFF


def test_house_with_one_group():
    house = parse_house(fixture("kem_gethomenum.json"), "7")
    assert house.groups == ("GPV4.1",)
    assert house.outage is None
    assert house.availability is Availability.OK
    assert house.outage_updated == "12:33 01.10.2026"


@pytest.mark.parametrize("sample, kind", [("planned", OutageKind.PLANNED), ("emergency", OutageKind.EMERGENCY)])
def test_outage_notice(sample, kind):
    answer = {"result": True, "updateTimestamp": "12:50 01.10.2026",
              "data": {"5": fixture("outage_entries_20261001.json")[sample]}}
    outage = parse_house(answer, "5").outage
    assert outage.kind is kind
    assert outage.end_at == kyiv(2026, 10, 1, 15, 0 if sample == "planned" else 4)
    assert not outage.schedules_suspended


def test_national_emergency_suspends_schedules():
    entry = dict(fixture("outage_entries_20261001.json")["emergency"],
                 sub_type="Екстренні відключення (Аварійне без застосування графіку погодинних відключень)")
    outage = parse_house({"result": True, "data": {"5": entry}}, "5").outage
    assert outage.kind is OutageKind.EMERGENCY
    assert outage.schedules_suspended


BOTH_LINES = [("GPV3.1", "Черга 3.1"), ("GPV2.2", "Черга 2.2")]


@pytest.mark.parametrize("shown, lines", [
    ((), BOTH_LINES),
    (("GPV2.2",), [("GPV2.2", "Черга 2.2")]),
    (("GPV4.1",), BOTH_LINES),
], ids=["no-choice", "chosen-line", "chosen-line-gone"])
def test_lines_shown_of_a_house_on_two_lines(shown, lines):
    house = parse_house(fixture("krem_gethomenum.json"), "2")
    fact = parse_fact(fixture("krem_fact_20261001_0636.json"))
    snap = build_snapshot("krem", house, fact, dict(BOTH_LINES), kyiv(2026, 10, 1, 13), shown)
    assert [(line.group, line.name) for line in snap.day(date(2026, 10, 1)).lines] == lines
    assert snap.groups == ("GPV3.1", "GPV2.2")


def test_building_managed_house_has_no_schedule():
    entry = dict(fixture("kem_gethomenum.json")["data"]["7"], voluntarily=True)
    house = parse_house({"result": True, "data": {"7": entry}}, "7")
    page = fixture("kem_page_20261001_0116.json")
    snap = build_snapshot("kem", house, parse_fact(page["fact"]), page["names"], kyiv(2026, 10, 1, 1))
    assert house.availability is Availability.BUILDING_MANAGED
    assert snap.days == ()


def test_empty_fact_data_is_php_empty_array():
    assert parse_fact({"update": "x", "data": []}).days == {}


@pytest.mark.parametrize("answer, building, message", [
    ({"result": False}, "7", "result=False"),
    ({"result": True, "data": []}, "7", "data is list"),
    ({"result": True, "data": {"5": {}}}, "7", "'7' is not in the answer"),
])
def test_bad_answers_fail_loudly(answer, building, message):
    with pytest.raises(ProtocolError, match=message):
        parse_house(answer, building)


@pytest.mark.parametrize("day_key, hours, message", [
    ("1790802000", {**HOURS, "5": "probably"}, "unknown slot value 'probably'"),
    ("1790802000", {str(h): "yes" for h in range(1, 24)}, "unexpected hour keys"),
    ("1790805600", HOURS, "not a Kyiv midnight"),
], ids=["unknown-slot-value", "missing-hour", "day-key-not-midnight"])
def test_bad_facts_fail_loudly(day_key, hours, message):
    with pytest.raises(ProtocolError, match=message):
        parse_fact({"update": "x", "data": {day_key: {"GPV4.1": hours}}})
