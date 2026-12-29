from dataclasses import replace
from datetime import date, timedelta

import pytest

from app.dtek.models import Availability
from app.engine.detector import CLEAR_CONFIRMATIONS, Baseline, detect
from app.engine.events import OutageChange, ScheduleChange
from app.engine.hold import held_parts, hold
from tests.conftest import day, emergency, kyiv, one, slots, snapshot

FP = "address"
OCT1, OCT2, OCT3 = date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)


def run(baseline, snap, now):
    result = detect(baseline, snap, now, FP)
    assert Baseline.from_dict(result.baseline.to_dict()) == result.baseline
    return result


def changes(result):
    return [(e.day, e.change) for e in result.events if hasattr(e, "day")]


def test_first_run_is_silent():
    result = run(None, snapshot([one(OCT1, [16, 17])]), kyiv(2026, 10, 1, 10))
    assert result.initialized and result.events == []
    assert result.baseline.days[OCT1].has_outages()


def test_address_change_reinitialises_silently():
    base = run(None, snapshot([one(OCT1, [16])]), kyiv(2026, 10, 1, 10)).baseline
    result = detect(base, snapshot([one(OCT1, [9])]), kyiv(2026, 10, 1, 10), "other address")
    assert result.initialized and result.events == []


def test_tomorrow_published_once():
    base = run(None, snapshot([one(OCT1)]), kyiv(2026, 10, 1, 18)).baseline
    result = run(base, snapshot([one(OCT1), one(OCT2, [8, 9])]), kyiv(2026, 10, 1, 20))
    assert changes(result) == [(OCT2, ScheduleChange.PUBLISHED)]
    again = run(result.baseline, snapshot([one(OCT1), one(OCT2, [8, 9])]), kyiv(2026, 10, 1, 20, 1))
    assert again.events == []


def test_midnight_needs_no_special_casing():
    base = run(None, snapshot([one(OCT1, [10]), one(OCT2, [8, 9])]), kyiv(2026, 10, 1, 23, 59)).baseline
    result = run(base, snapshot([one(OCT1, [10]), one(OCT2, [8, 9])]), kyiv(2026, 10, 2, 0, 1))
    assert result.events == []
    assert set(result.baseline.days) == {OCT2}


def test_todays_schedule_first_seen_after_a_blank_night_is_reported():
    base = run(None, snapshot([one(date(2026, 9, 30), [9])]), kyiv(2026, 9, 30, 19, 39)).baseline
    result = run(base, snapshot([one(OCT1, [16, 17, 18])]), kyiv(2026, 10, 1, 1, 35))
    assert changes(result) == [(OCT1, ScheduleChange.PUBLISHED)]


def test_change_in_remaining_hours_is_reported():
    base = run(None, snapshot([one(OCT1, [16, 17, 18])]), kyiv(2026, 10, 1, 6)).baseline
    result = run(base, snapshot([one(OCT1, [17, 18, 19])]), kyiv(2026, 10, 1, 6, 50))
    assert changes(result) == [(OCT1, ScheduleChange.CHANGED)]


def test_change_in_past_hours_is_not_news():
    base = run(None, snapshot([one(OCT1, [8, 16])]), kyiv(2026, 10, 1, 12)).baseline
    result = run(base, snapshot([one(OCT1, [9, 16])]), kyiv(2026, 10, 1, 12, 1))
    assert result.events == []
    assert result.baseline.days[OCT1].lines[0].slots == slots([9, 16])


@pytest.mark.parametrize("before, after, first, second, cleared", [
    ([one(OCT1, [16, 17, 18])], [one(OCT1)], kyiv(2026, 10, 1, 1, 35), kyiv(2026, 10, 1, 6, 51), OCT1),
    ([one(OCT1), one(OCT2, [8])], [one(OCT1), one(OCT2)], kyiv(2026, 10, 1, 20), kyiv(2026, 10, 1, 21), OCT2),
], ids=["today", "tomorrow"])
def test_outages_cancelled(before, after, first, second, cleared):
    base = run(None, snapshot(before), first).baseline
    result = run(base, snapshot(after), second)
    assert changes(result) == [(cleared, ScheduleChange.CLEARED)]


def answers(base, snap, first, minutes):
    """The same answer every minute, held and detected from as a cycle does."""
    for minute in range(minutes):
        now = first + timedelta(minutes=minute)
        held = hold(snap, base, now)
        result = run(base, held, now)
        assert result.events == []
        base = result.baseline
    return base, held


@pytest.mark.parametrize("back, change", [
    ([8, 9], None), ([8], ScheduleChange.CHANGED), ([], ScheduleChange.CLEARED),
], ids=["unchanged", "changed", "no-outages"])
def test_a_missing_day_is_held_until_dtek_gives_it_again(back, change):
    base = run(None, snapshot([one(OCT1, [10]), one(OCT2, [8, 9])]), kyiv(2026, 10, 1, 20)).baseline
    base, held = answers(base, snapshot([one(OCT1, [10])]), kyiv(2026, 10, 1, 20, 1), 239)
    assert [day.date for day in held.days] == [OCT1, OCT2]
    base, held = answers(base, snapshot([]), kyiv(2026, 10, 2, 0, 0), 60)
    assert held.days == (one(OCT2, [8, 9]),)
    result = run(base, hold(snapshot([one(OCT2, back)]), base, kyiv(2026, 10, 2, 1)), kyiv(2026, 10, 2, 1))
    assert changes(result) == ([(OCT2, change)] if change else [])


def without_group(outage=None):
    return replace(snapshot([], outage=outage), availability=Availability.NO_GROUP)


def test_a_house_given_blank_for_ten_minutes_is_as_it_was():
    whole = snapshot([one(OCT1, [16, 17])], outage=emergency())
    base = run(None, whole, kyiv(2026, 10, 1, 12)).baseline
    base, held = answers(base, without_group(), kyiv(2026, 10, 1, 12, 1), 10)
    assert held == whole
    answers(base, whole, kyiv(2026, 10, 1, 12, 11), 3)


def test_a_notice_given_without_the_group_is_believed():
    base = run(None, snapshot([one(OCT1, [16])], outage=emergency()), kyiv(2026, 10, 1, 12)).baseline
    later = emergency(end="17:30 01.10.2026")
    held = hold(without_group(later), base, kyiv(2026, 10, 1, 12, 1))
    assert (held.days, held.outage, held.availability) == ((one(OCT1, [16]),), later, Availability.OK)
    result = run(base, held, kyiv(2026, 10, 1, 12, 1))
    assert [e.change for e in result.events] == [OutageChange.RESTORATION_CHANGED]


def test_a_notice_is_held_over_midnight_though_no_day_is():
    notice = emergency(end="09:00 02.10.2026")
    base = run(None, snapshot([one(OCT1, [16])], outage=notice), kyiv(2026, 10, 1, 23, 49)).baseline
    base, held = answers(base, without_group(), kyiv(2026, 10, 1, 23, 50), 20)
    assert (held.days, held.outage, held.availability) == ((), notice, Availability.OK)
    assert held_parts(without_group(), held) == "the house's group and its notice"
    base, _ = answers(base, snapshot([one(OCT2)], outage=notice), kyiv(2026, 10, 2, 0, 10), 3)
    base, _ = answers(base, snapshot([one(OCT2)]), kyiv(2026, 10, 2, 0, 13), CLEAR_CONFIRMATIONS - 1)
    now = kyiv(2026, 10, 2, 0, 20)
    result = run(base, hold(snapshot([one(OCT2)]), base, now), now)
    assert [e.change for e in result.events] == [OutageChange.ENDED]


def test_nothing_is_held_when_nothing_is_known_or_dtek_says_whose_the_house_is():
    now = kyiv(2026, 10, 1, 12)
    old = run(None, snapshot([one(date(2026, 9, 30), [9])]), kyiv(2026, 9, 30, 12)).baseline
    for known in (None, old):
        assert hold(without_group(), known, now) == without_group()
    base = run(None, snapshot([one(OCT1, [16])], outage=emergency()), now).baseline
    managed = replace(snapshot([]), availability=Availability.BUILDING_MANAGED)
    assert hold(managed, base, now) == managed
    assert run(base, managed, now).events == []


def test_a_stored_baseline_that_counts_absent_days_still_loads():
    base = run(None, snapshot([one(OCT1, [16])]), kyiv(2026, 10, 1, 12)).baseline
    stored = {**base.to_dict(), "absent": {"2026-10-01": 2}}
    assert Baseline.from_dict(stored) == Baseline.from_dict(stored, FP) == base
    assert Baseline.from_dict(stored, "other address") is None


def test_change_on_second_line_is_reported():
    base = run(None, snapshot([day(OCT2, ("GPV3.1", slots([8])), ("GPV2.2", slots([12])))]),
               kyiv(2026, 10, 1, 20)).baseline
    result = run(base, snapshot([day(OCT2, ("GPV3.1", slots([8])), ("GPV2.2", slots([13])))]),
                 kyiv(2026, 10, 1, 21))
    assert changes(result) == [(OCT2, ScheduleChange.CHANGED)]


def test_group_reassignment_is_a_change():
    base = run(None, snapshot([one(OCT2, [8], group="GPV4.1")]), kyiv(2026, 10, 1, 20)).baseline
    result = run(base, snapshot([one(OCT2, [10], group="GPV5.1")]), kyiv(2026, 10, 1, 21))
    assert changes(result) == [(OCT2, ScheduleChange.CHANGED)]


def test_schedule_published_during_an_emergency_is_still_reported():
    base = run(None, snapshot([one(OCT1)], outage=emergency()), kyiv(2026, 10, 1, 19)).baseline
    result = run(base, snapshot([one(OCT1), one(OCT2, [8])], outage=emergency()), kyiv(2026, 10, 1, 20))
    assert changes(result) == [(OCT2, ScheduleChange.PUBLISHED)]


def test_schedule_changes_are_tracked_silently_while_schedules_are_suspended():
    suspended = emergency(suspended=True)
    base = run(None, snapshot([one(OCT1)], outage=suspended), kyiv(2026, 10, 1, 19)).baseline
    result = run(base, snapshot([one(OCT1), one(OCT2, [8])], outage=suspended), kyiv(2026, 10, 1, 20))
    assert changes(result) == []
    assert result.baseline.days[OCT2].has_outages()


def test_outage_lifecycle():
    base = run(None, snapshot([one(OCT1)]), kyiv(2026, 10, 1, 11)).baseline

    started = run(base, snapshot([one(OCT1)], outage=emergency()), kyiv(2026, 10, 1, 11, 5))
    assert [e.change for e in started.events] == [OutageChange.STARTED]

    same = run(started.baseline, snapshot([one(OCT1)], outage=emergency()), kyiv(2026, 10, 1, 11, 6))
    assert same.events == []

    moved = run(same.baseline, snapshot([one(OCT1)], outage=emergency(end="17:30 01.10.2026")),
                kyiv(2026, 10, 1, 13))
    assert [e.change for e in moved.events] == [OutageChange.RESTORATION_CHANGED]
    assert moved.events[0].previous.end == "15:04 01.10.2026"

    base = moved.baseline
    for i in range(CLEAR_CONFIRMATIONS - 1):
        pending = run(base, snapshot([one(OCT1)]), kyiv(2026, 10, 1, 17, 31 + i))
        assert pending.events == []
        base = pending.baseline
    ended = run(base, snapshot([one(OCT1)]), kyiv(2026, 10, 1, 17, 40))
    assert [e.change for e in ended.events] == [OutageChange.ENDED]
    assert ended.baseline.outage is None


def test_outage_flicker_is_silent():
    base = run(None, snapshot([one(OCT1)], outage=emergency()), kyiv(2026, 10, 1, 11)).baseline
    base = run(base, snapshot([one(OCT1)]), kyiv(2026, 10, 1, 11, 1)).baseline
    result = run(base, snapshot([one(OCT1)], outage=emergency()), kyiv(2026, 10, 1, 11, 2))
    assert result.events == []
    assert result.baseline.clear_streak == 0


def test_new_outage_replacing_the_old_one():
    base = run(None, snapshot([one(OCT1)], outage=emergency()), kyiv(2026, 10, 1, 11)).baseline
    result = run(base, snapshot([one(OCT1)], outage=emergency(start="16:00 01.10.2026")), kyiv(2026, 10, 1, 16))
    assert [e.change for e in result.events] == [OutageChange.STARTED]


def test_outage_reason_change():
    base = run(None, snapshot([one(OCT1)], outage=emergency()), kyiv(2026, 10, 1, 11)).baseline
    result = run(base, snapshot([one(OCT1)], outage=emergency(suspended=True)), kyiv(2026, 10, 1, 11, 1))
    assert [e.change for e in result.events] == [OutageChange.UPDATED]


def test_days_outside_today_and_tomorrow_are_ignored():
    base = run(None, snapshot([one(OCT1)]), kyiv(2026, 10, 1, 12)).baseline
    result = run(base, snapshot([one(OCT1), one(OCT3, [5])]), kyiv(2026, 10, 1, 12, 1))
    assert result.events == []
    assert set(result.baseline.days) == {OCT1}
