from datetime import date

from app.dtek.models import Outage, OutageKind
from app.engine.events import OutageChange, OutageEvent, ScheduleChange, ScheduleEvent
from app.notify.messages import (
    next_outage_text, render_days, render_outage, render_power, render_schedule, scheduled_end,
)
from app.power.state import PowerStatus, PowerTransition
from tests.conftest import day, emergency, kyiv, one, slots, snapshot

OCT1, OCT2 = date(2026, 10, 1), date(2026, 10, 2)


def test_tomorrow_published_lists_periods():
    tomorrow = one(OCT2, [8, 9, 20])
    text = render_schedule(ScheduleEvent(OCT2, ScheduleChange.PUBLISHED, tomorrow, None),
                           snapshot([one(OCT1), tomorrow]), kyiv(2026, 10, 1, 20), "uk")
    assert text == "📅 <b>Графік на завтра опубліковано</b> (02.10)\n\n🔴 08:00 – 10:00\n🔴 20:00 – 21:00"


def test_today_update_shows_only_what_is_left():
    today = one(OCT1, [9, 17, 18])
    text = render_schedule(ScheduleEvent(OCT1, ScheduleChange.CHANGED, today, None),
                           snapshot([today]), kyiv(2026, 10, 1, 12), "en")
    assert text == "📅 <b>Today's schedule updated</b> (01.10)\n\n🔴 17:00 – 19:00"


def test_today_cleared():
    text = render_schedule(ScheduleEvent(OCT1, ScheduleChange.CLEARED, one(OCT1), one(OCT1, [16])),
                           snapshot([one(OCT1)]), kyiv(2026, 10, 1, 6, 51), "en")
    assert text == ("📅 <b>Today's schedule updated</b> (01.10)\n\n"
                    "⏭ Next outage: 16:00 – 17:00 → <b>—</b>\n\n✅ No more outages today")


def test_tomorrow_withdrawn():
    text = render_schedule(ScheduleEvent(OCT2, ScheduleChange.CLEARED, None, one(OCT2, [8])),
                           snapshot([one(OCT1)]), kyiv(2026, 10, 1, 21), "uk")
    assert text == ("📅 <b>Відключення на завтра скасовано</b> (02.10)\n\n"
                    "⏭ Наступне відключення: завтра 08:00 – 09:00 → <b>—</b>\n\n✅ Відключень не заплановано")


def test_two_lines_are_listed_separately():
    tomorrow = day(OCT2, ("GPV3.1", slots([8])), ("GPV2.2", slots()))
    text = render_schedule(ScheduleEvent(OCT2, ScheduleChange.PUBLISHED, tomorrow, None),
                           snapshot([tomorrow]), kyiv(2026, 10, 1, 20), "uk")
    assert text == ("📅 <b>Графік на завтра опубліковано</b> (02.10)\n\n"
                    "<b>Лінія 1</b> · Черга 3.1\n🔴 08:00 – 09:00\n\n"
                    "<b>Лінія 2</b> · Черга 2.2\n✅ Відключень не заплановано")


def test_period_running_past_midnight():
    today, tomorrow = one(OCT1, [22, 23]), one(OCT2, [0, 1])
    text = render_schedule(ScheduleEvent(OCT1, ScheduleChange.CHANGED, today, None),
                           snapshot([today, tomorrow]), kyiv(2026, 10, 1, 20), "en")
    assert "🔴 22:00 – 02:00 (tomorrow)" in text


def test_restoration_moved_is_said_apart_from_the_list():
    # 30.11.2026 11:21, kem in the 08:00-12:00 outage: the list alone did not show that 12:00 became 13:00.
    old = one(OCT1, [8, 9, 10, 11, 18, 19, 20, 21])
    new = one(OCT1, [8, 9, 10, 11, 12, 18, 19, 20, 21])
    text = render_schedule(ScheduleEvent(OCT1, ScheduleChange.CHANGED, new, old), snapshot([new]),
                           kyiv(2026, 10, 1, 11, 21), "en")
    assert text == ("📅 <b>Today's schedule updated</b> (01.10)\n\n🕐 Restoration: 12:00 → <b>13:00</b>\n\n"
                    "🔴 08:00 – 13:00\n🔴 18:00 – 22:00")


def test_outage_over_by_the_old_schedule_still_moves():
    old, new = one(OCT1, [8, 9, 10, 11]), one(OCT1, [8, 9, 10, 11, 12])
    text = render_schedule(ScheduleEvent(OCT1, ScheduleChange.CHANGED, new, old), snapshot([new]),
                           kyiv(2026, 10, 1, 12, 5), "en")
    assert "\n\n🕐 Restoration: 12:00 → <b>13:00</b>\n\n" in text
    assert "Next outage" not in text


def test_tomorrow_moving_tonights_restoration_and_the_next_outage():
    # 30.11.2026 23:52, krem in the 20:00-00:00 outage.
    today = one(OCT1, [20, 21, 22, 23])
    old, new = one(OCT2, [8, 9, 10, 11], first=[12]), one(OCT2, [0, 1, 8, 9, 10])
    text = render_schedule(ScheduleEvent(OCT2, ScheduleChange.CHANGED, new, old), snapshot([today, new]),
                           kyiv(2026, 10, 1, 23, 52), "uk")
    assert text.startswith("📅 <b>Графік на завтра оновлено</b> (02.10)\n\n"
                           "🕐 Відновлення: 00:00 → <b>завтра 02:00</b>\n"
                           "⏭ Наступне відключення: завтра 08:00 – 12:30 → <b>завтра 08:00 – 11:00</b>\n\n🔴 00:00")


def test_outage_begun_earlier_than_due():
    old, new = one(OCT1, [12, 13, 18]), one(OCT1, [11, 12, 13, 18])
    text = render_schedule(ScheduleEvent(OCT1, ScheduleChange.CHANGED, new, old), snapshot([new]),
                           kyiv(2026, 10, 1, 11, 21), "en")
    assert "\n\n🕐 Restoration: <b>14:00</b>\n⏭ Next outage: 12:00 – 14:00 → <b>18:00 – 19:00</b>\n\n" in text


def test_only_what_was_known_and_moved_is_said_apart():
    # A change later in the day, and an outage that is merely new, are only in the list.
    old, new = one(OCT1, [9, 15, 20]), one(OCT1, [9, 15, 20, 21])
    text = render_schedule(ScheduleEvent(OCT1, ScheduleChange.CHANGED, new, old), snapshot([new]),
                           kyiv(2026, 10, 1, 9, 30), "en")
    assert text == "📅 <b>Today's schedule updated</b> (01.10)\n\n🔴 09:00 – 10:00\n🔴 15:00 – 16:00\n🔴 20:00 – 22:00"
    today, tomorrow = one(OCT1, [18, 19]), one(OCT2, [6])
    text = render_schedule(ScheduleEvent(OCT2, ScheduleChange.PUBLISHED, tomorrow, None), snapshot([today, tomorrow]),
                           kyiv(2026, 10, 1, 18, 30), "en")
    assert text == "📅 <b>Tomorrow's schedule published</b> (02.10)\n\n🔴 06:00 – 07:00"


def test_moves_of_each_line_are_named():
    old = day(OCT1, ("GPV3.1", slots([8, 9])), ("GPV2.2", slots([8, 9])))
    new = day(OCT1, ("GPV3.1", slots([8, 9, 10])), ("GPV2.2", slots([8, 9])))
    text = render_schedule(ScheduleEvent(OCT1, ScheduleChange.CHANGED, new, old), snapshot([new]),
                           kyiv(2026, 10, 1, 9), "uk")
    assert "\n\n🕐 Відновлення (Лінія 1): 10:00 → <b>11:00</b>\n\n<b>Лінія 1</b>" in text


def test_days_as_they_are_today_from_now_and_tomorrow_whole():
    today, tomorrow = one(OCT1, [9, 17, 18]), one(OCT2)
    text = render_days([today, tomorrow], snapshot([today, tomorrow]), kyiv(2026, 10, 1, 12), "uk")
    assert text == ("📅 <b>Графік на сьогодні</b> (01.10)\n\n🔴 17:00 – 19:00\n\n"
                    "📅 <b>Графік на завтра</b> (02.10)\n\n✅ Відключень не заплановано")


def test_emergency_started_escapes_dtek_text():
    outage = Outage(OutageKind.EMERGENCY, "Ремонт <ПЛ> & *ТП_1*", "11:04 01.10.2026", "15:04 01.10.2026")
    text = render_outage(OutageEvent(OutageChange.STARTED, outage, None), snapshot(), kyiv(2026, 10, 1, 11, 5), "en")
    assert text == ("🚨 <b>Emergency outage</b>\n\n"
                    "Reason: Ремонт &lt;ПЛ&gt; &amp; *ТП_1*\n"
                    "Since: 11:04\n"
                    "Restoration: <b>until 15:04</b>")


def test_restoration_moved_to_tomorrow():
    text = render_outage(
        OutageEvent(OutageChange.RESTORATION_CHANGED, emergency(end="02:00 02.10.2026"), emergency()),
        snapshot(), kyiv(2026, 10, 1, 14), "uk",
    )
    assert text.startswith("🕐 <b>Змінився час відновлення</b>\n\n15:04 → <b>до завтра 02:00</b>")


def test_suspended_schedules_warning():
    text = render_outage(OutageEvent(OutageChange.STARTED, emergency(suspended=True), None),
                         snapshot(), kyiv(2026, 10, 1, 11, 5), "uk")
    assert text.endswith("⚠️ Графіки погодинних відключень зараз не діють, час відновлення може змінюватися.")


def test_outage_ended_mentions_next_scheduled_outage():
    text = render_outage(OutageEvent(OutageChange.ENDED, None, emergency()),
                         snapshot([one(OCT1, [16, 17, 18])]), kyiv(2026, 10, 1, 12), "en")
    assert text == "✅ <b>DTEK no longer reports an outage at the address</b>\n\n📅 Next outage: <b>16:00 – 19:00</b>"


def test_next_outage_falls_back_to_tomorrow():
    snap = snapshot([one(OCT1, [9]), one(OCT2, [6, 7])])
    assert next_outage_text(snap, kyiv(2026, 10, 1, 12), "en") == "tomorrow 06:00 – 08:00"
    assert next_outage_text(snapshot([one(OCT1)]), kyiv(2026, 10, 1, 12), "en") is None


def test_power_outage_within_schedule():
    snap = snapshot([one(OCT1, [16, 17, 18])])
    transition = PowerTransition(PowerStatus.OFF, kyiv(2026, 10, 1, 16, 2), kyiv(2026, 9, 29, 2, 50), "100%")
    text = render_power(transition, snap, kyiv(2026, 10, 1, 16, 2), "en")
    assert text == ("🔴 <b>POWER OUTAGE</b>\n\n⏱ Uptime: <b>2d 13h 12m</b>\n🔋 Battery: <b>100%</b>\n\n"
                    "⚡ Scheduled\n🕐 Restoration: <b>19:00</b>")


def test_midnight_reads_00_00_not_24_00():
    today = one(OCT1, [22, 23])
    snap = snapshot([today])
    transition = PowerTransition(PowerStatus.OFF, kyiv(2026, 10, 1, 22, 15), kyiv(2026, 10, 1, 15, 4), "100%")
    assert render_power(transition, snap, kyiv(2026, 10, 1, 22, 15), "en").endswith(
        "⚡ Scheduled\n🕐 Restoration: <b>00:00</b>")
    assert render_power(transition, snap, kyiv(2026, 10, 1, 22, 15), "uk").endswith(
        "⚡ За графіком, відновлення о <b>00:00</b>")
    text = render_schedule(ScheduleEvent(OCT1, ScheduleChange.CHANGED, today, None), snap, kyiv(2026, 10, 1, 20), "en")
    assert text.endswith("🔴 22:00 – 00:00")
    tomorrow = snapshot([one(OCT1), one(OCT2, [20, 21, 22, 23])])
    assert next_outage_text(tomorrow, kyiv(2026, 10, 1, 12), "en") == "tomorrow 20:00 – 00:00"


def test_power_outage_outside_schedule_with_dtek_notice():
    snap = snapshot([one(OCT1, [16])], outage=emergency())
    transition = PowerTransition(PowerStatus.OFF, kyiv(2026, 10, 1, 11, 3), kyiv(2026, 10, 1, 9), "98%")
    text = render_power(transition, snap, kyiv(2026, 10, 1, 11, 10), "en")
    assert text.endswith("⚠️ Unscheduled outage\n🚨 DTEK: Аварійні ремонтні роботи, until 15:04")


def test_power_restored():
    snap = snapshot([one(OCT1, [9, 20])])
    transition = PowerTransition(PowerStatus.ON, kyiv(2026, 10, 1, 10, 54), kyiv(2026, 10, 1, 9), "87%")
    assert render_power(transition, snap, kyiv(2026, 10, 1, 10, 54), "en") == (
        "🟢 <b>POWER RESTORED</b>\n\n⏱ Outage duration: <b>1h 54m</b>\n🔋 Battery: <b>87%</b>\n\n"
        "📅 Next outage: <b>20:00 – 21:00</b>"
    )


def test_scheduled_end_across_midnight():
    snap = snapshot([one(OCT1, [23]), one(OCT2, [0])])
    assert scheduled_end(snap, kyiv(2026, 10, 1, 23, 10), "en") == "tomorrow 01:00"
