import json
import re
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import brain
from app.api import create_app
from app.channel import ChannelError, ChannelMonitor
from app.config import ConfigError, load_settings
from app.engine.emergency import DISTRICTS, LEFT, RIGHT, News, cut, follow, read_post
from app.notify.messages import render_emergency
from app.notify.router import Router
from app.page import page_payload
from app.service import Service
from app.storage.memory import MemoryStore
from tests.conftest import BASE_ENV, FIXTURES, emergency, fixture, kyiv, one, snapshot
from tests.test_edge import FakeEdge, ms, worker

# What DTEK really posted: id -> [time, text].
CHANNEL = fixture("dtek_channel.json")
PAGE = (FIXTURES / "dtek_channel_page.html").read_text(encoding="utf-8")

CITY = ""
DARN, DESN, DNIP, HOLO = "Darnytskyi", "Desnianskyi", "Dniprovskyi", "Holosiivskyi"
OBOL, PECH, PODI, SHEV, SOLO, SVIA = (
    "Obolonskyi", "Pecherskyi", "Podilskyi", "Shevchenkivskyi", "Solomianskyi", "Sviatoshynskyi")
MOST_OF_THE_RIGHT_BANK = f"{OBOL}, {PODI}, {SHEV}, {SOLO}, {SVIA}"
INTRODUCED = {
    **dict.fromkeys((82, 1787, 2181, 3699, 3734), CITY), 583: f"{SHEV}, {SVIA}, {SOLO}, {HOLO}, {PODI}", 4037: DESN,
    **dict.fromkeys((4581, 4596, 4600, 4619, 4634, 4677, 4736, 4738, 4750, 4773, 4796, 4914, 4918, 4988, 5002), CITY),
    4586: RIGHT, 4618: f"{DARN}, {DNIP}, {PECH}, {SOLO}, {HOLO}", 4660: f"{OBOL}, {SHEV}, {SVIA}", 4668: HOLO,
    4717: RIGHT, 4724: f"{OBOL}, {DARN}, {DESN}, {PODI}", 4785: f"{SVIA}, {SHEV}, {PODI}", 4946: DESN,
}
STILL = {
    **dict.fromkeys((3846, 4004), CITY), 3701: f"{LEFT}, {PECH}, {HOLO}",
    **dict.fromkeys((3707, 3718), f"{PECH}, {HOLO}, {LEFT}"),
    **dict.fromkeys((4620, 4755, 4767, 4814, 4821, 4865, 4989, 4991, 4996, 4999, 5005, 5013, 5019), CITY),
}
OVER = {
    **dict.fromkeys((374, 586, 1916, 2307, 2717, 2760, 3894), CITY), 3700: MOST_OF_THE_RIGHT_BANK,
    **dict.fromkeys((4587, 4601, 4623, 4661, 4670, 4742, 4770, 4869, 4870, 4873, 4906, 4922, 5001, 5020), CITY),
}
MIXED = {
    368: [("over", CITY), ("still", f"{HOLO}, {SOLO}, {SVIA}")],
    3565: [("still", LEFT), ("over", RIGHT)],
    3696: [("still", f"{LEFT}, {HOLO}, {PECH}"), ("over", MOST_OF_THE_RIGHT_BANK)],
    **dict.fromkeys((4684, 4712), [("on", f"{HOLO}, {SOLO}"), ("over", f"{HOLO}, {SOLO}")]),
}


def says(text):
    """Each thing once: a title and its text often say the same."""
    return list(dict.fromkeys(
        ("over" if post.over else "still" if post.still else "on", ", ".join(post.places)) for post in read_post(text)))


def test_every_real_post_says_what_it_says():
    said = {int(number): says(text) for number, (_, text) in CHANNEL.items()}
    once = {n: [(kind, places)] for kind, posts in (("on", INTRODUCED), ("still", STILL), ("over", OVER))
            for n, places in posts.items()}
    assert {n: what for n, what in said.items() if what} == {**once, **MIXED}


def test_spaces_of_any_kind_read_alike():
    for _, text in CHANNEL.values():
        assert says(text.replace(" ", "&nbsp; ")) == says(text)


@pytest.mark.parametrize("number, what", [
    (1351, [("on", CITY)]), (1371, [("over", CITY)]), (3763, []), (3811, [("still", CITY)]), (3829, [("still", CITY)]),
])
def test_what_dtek_wrote_of_other_regions_would_read_of_kyiv(number, what):
    regions = r"(Дніпропетровськ|Одеськ)\w+ област\w+|Дніпропетровщин\w|Одещин\w|Київщин\w|області"
    assert says(re.sub(regions, "Київ", CHANNEL[str(number)][1])) == what


def test_joint_posts_with_dnipros_own_district_are_of_the_whole_city():
    text = CHANNEL["4750"][1].replace("Дніпропетровська область", "область, Дніпро та Дніпровський район")
    assert text != CHANNEL["4750"][1] and says(text) == [("on", CITY)]


def post(number, text=None, at=None):
    when = at or datetime.fromisoformat(CHANNEL[str(number)][0])
    return [number, ms(when), CHANNEL[str(number)][1] if text is None else text]


def before_edit(number):
    return CHANNEL[str(number)][1].partition("\nUPD")[0]


def start(district=SHEV, number=4580, now=kyiv(2026, 10, 8, 12)):
    state, news = follow(None, [[number, ms(now), "Київ"]], now, district)
    assert news is None
    return state


class Reader:
    """Reads the page as it was at `now`; the state goes through JSON as it does between home and the reserve."""

    def __init__(self, district=SHEV, **first):
        self.district, self.posts, self.told = district, [], []
        self.state = start(district, **first)

    def read(self, now, *posts):
        for new in posts:
            self.posts = [p for p in self.posts if p[0] != new[0]] + [new]
        state = json.loads(json.dumps(self.state))
        self.state, news = follow(state, sorted(self.posts)[-20:], now, self.district)
        if news:
            self.told.append((news.post, "over" if news.over else ", ".join(news.places)))
        return news


COMMON = [
    *((n, CITY) for n in (82, 1787, 2181, 3699, 3734, 3846, 4004)), *((n, "over") for n in (1916, 2307, 3894)),
    (4581, CITY), (4587, "over"), (4596, CITY), (4600, CITY), (4601, "over"), (4619, CITY), (4623, "over"),
    (4634, CITY), (4661, "over"), (4677, CITY), (4736, CITY), (4738, CITY), (4742, "over"), (4750, CITY),
    (4770, "over"), (4773, CITY), (4796, CITY), (4821, CITY), (4865, CITY), (4869, "over"), (4914, CITY),
    (4918, CITY), (4922, "over"), (4988, CITY), (5001, "over"), (5002, CITY), (5020, "over")]
OF_THE_DISTRICT = {
    DARN: [(n, INTRODUCED[n]) for n in (4618, 4724)] + [
        (368, "over"), (3565, LEFT), (3696, f"{LEFT}, {HOLO}, {PECH}")],
    DESN: [(n, INTRODUCED[n]) for n in (4037, 4724, 4946)] + [
        (368, "over"), (3565, LEFT), (3696, f"{LEFT}, {HOLO}, {PECH}")],
    SHEV: [(n, INTRODUCED[n]) for n in (583, 4586, 4660, 4717, 4785)] + [(n, "over") for n in (368, 586, 3700)],
    HOLO: [(n, INTRODUCED[n]) for n in (583, 4586, 4618, 4668, 4717)] + [
        (368, f"{HOLO}, {SOLO}, {SVIA}"), (374, "over"), (586, "over"), (3696, f"{LEFT}, {HOLO}, {PECH}"),
        (4670, "over"), (4684, f"{HOLO}, {SOLO}"), (4684, "over"), (4712, f"{HOLO}, {SOLO}"), (4712, "over")],
}


@pytest.mark.parametrize("district", OF_THE_DISTRICT)
def test_the_real_posts_read_as_they_came(district):
    reader = Reader(district, number=81, now=kyiv(2022, 12, 16))
    for number, (time, text) in CHANNEL.items():
        at = datetime.fromisoformat(time)
        reader.read(at + timedelta(minutes=4), post(int(number), before_edit(number)))
        if "\nUPD" in text:
            reader.read(at + timedelta(minutes=34), post(int(number)))
    expected = sorted(COMMON + OF_THE_DISTRICT[district], key=lambda told: (told[0], told[1] == "over"))
    assert reader.told == expected


def test_the_first_read_tells_nothing_and_sets_the_state():
    now = kyiv(2026, 12, 29, 12, 5)
    state, news = follow(None, [post(5002), post(5005)], now, SHEV)
    assert news is None
    assert state == {"version": 1, "district": SHEV, "read_at": ms(now), "posts": {"5002": "on", "5005": "on"},
                     "on": {"at": post(5005)[1], "told": None, "parts": False, "places": []}}
    state, news = follow(state, [post(5002), post(5005), post(5013)], kyiv(2026, 12, 30, 9, 35), SHEV)
    assert news is None
    assert follow(state, [post(5013), post(5020)], kyiv(2026, 12, 30, 23, 55), SHEV)[1] is None


@pytest.mark.parametrize("hours, city, told", [(2, True, False), (7, True, True), (2, False, False), (7, False, True)])
def test_a_repost_within_hours_is_not_told_again(hours, city, told):
    first = post(4600 if city else 4785)
    reader, at = Reader(), datetime.fromtimestamp(first[1] / 1000).astimezone()
    reader.read(at, first)
    again = at + timedelta(hours=hours)
    assert bool(reader.read(again, [first[0] + 1, ms(again), first[2]])) is told


def test_parts_grown_to_the_whole_city_are_told_and_the_reverse_is_not():
    reader = Reader(HOLO)
    reader.read(kyiv(2026, 10, 14, 7, 25), post(4618))
    reader.read(kyiv(2026, 10, 14, 13, 15), post(4619))
    parts = post(4620, CHANNEL["4618"][1], kyiv(2026, 10, 14, 15))
    reader.read(kyiv(2026, 10, 14, 15), parts)
    assert [number for number, _ in reader.told] == [4618, 4619]


@pytest.mark.parametrize("gap_h, told", [(47, False), (49, True)])
def test_still_on_is_told_only_when_last_mentioned_long_ago(gap_h, told):
    reader, at = Reader(), kyiv(2026, 11, 8, 10, 35)
    reader.read(at, post(4814))
    assert reader.told == [(4814, CITY)]
    later = at + timedelta(hours=gap_h)
    assert bool(reader.read(later, post(4821, at=later))) is told


def test_over_is_told_once_and_only_after_an_introduction():
    reader = Reader()
    reader.read(kyiv(2026, 10, 9, 11, 16), post(4587))
    reader.read(kyiv(2026, 11, 20, 7, 58), post(4865))
    reader.read(kyiv(2026, 11, 20, 13, 42), post(4869))
    reader.read(kyiv(2026, 11, 20, 14, 31), post(4870))
    assert reader.told == [(4865, CITY), (4869, "over")]


def test_an_old_post_only_sets_the_state():
    reader = Reader()
    assert reader.read(kyiv(2026, 10, 9, 7), post(4581)) is None
    assert reader.state["on"] == {"at": post(4581)[1], "told": None, "parts": False, "places": []}
    assert reader.read(kyiv(2026, 10, 9, 11, 16), post(4587)) is None


def test_after_a_gap_only_the_latest_is_told():
    reader = Reader()
    reader.read(kyiv(2026, 11, 3, 7, 20), post(4750))
    reader.read(kyiv(2026, 11, 4, 15, 20), post(4767), post(4770), post(4773))
    assert reader.told == [(4750, CITY), (4773, CITY)]
    unseen = Reader()
    unseen.read(kyiv(2026, 10, 11, 11), post(4600), post(4601))
    assert unseen.told == [] and unseen.state["on"] is None
    told = Reader()
    told.read(kyiv(2026, 11, 3, 7, 20), post(4750))
    told.read(kyiv(2026, 11, 4, 18), post(4770), post(4773), post(4774, CHANNEL["4770"][1], kyiv(2026, 11, 4, 17)))
    assert told.told == [(4750, CITY), (4774, "over")]


def edited(reader, now, number=4684):
    return reader.read(now, post(number))


def test_an_edit_ends_it():
    reader = Reader(HOLO)
    reader.read(kyiv(2026, 10, 24, 10, 35), post(4684, before_edit(4684)))
    for hour in (16, 22):
        assert reader.read(kyiv(2026, 10, 24, hour)) is None
    # The post is over 12 h old, the edit is not.
    assert edited(reader, kyiv(2026, 10, 25, 1)).over
    assert reader.read(kyiv(2026, 10, 25, 1, 5)) is None
    # A page from before the edit changes nothing.
    assert reader.read(kyiv(2026, 10, 25, 1, 10), post(4684, before_edit(4684))) is None
    assert edited(reader, kyiv(2026, 10, 25, 1, 15)) is None


def test_an_edit_of_unknown_time_is_not_told():
    reader = Reader(HOLO)
    reader.read(kyiv(2026, 10, 24, 10, 35), post(4684, before_edit(4684)))
    assert edited(reader, kyiv(2026, 10, 24, 23)) is None
    assert reader.state["on"] is None


def test_an_edit_below_a_newer_word_or_of_other_parts_ends_nothing():
    reader = Reader(HOLO)
    reader.read(kyiv(2026, 10, 24, 10, 35), post(4684, before_edit(4684)))
    newer = post(4690, CHANNEL["4677"][1], kyiv(2026, 10, 24, 20))
    reader.read(kyiv(2026, 10, 24, 20), newer)
    assert edited(reader, kyiv(2026, 10, 24, 20, 30)) is None
    other = Reader(DARN)
    other.read(kyiv(2026, 10, 23, 10, 47), post(4677))
    other.read(kyiv(2026, 10, 24, 10, 35), post(4684, before_edit(4684)))
    assert edited(other, kyiv(2026, 10, 24, 11)) is None
    assert other.told == [(4677, CITY)] and other.state["on"]["told"]


def test_an_edit_that_adds_the_district_is_told_as_an_introduction():
    reader = Reader(HOLO)
    reader.read(kyiv(2026, 11, 5, 9, 31), post(4785))
    more = CHANNEL["4785"][1].replace("та Подільського", "Подільського та Голосіївського")
    assert reader.read(kyiv(2026, 11, 5, 10), post(4785, more)).places == (SVIA, SHEV, PODI, HOLO)


def test_an_older_post_shown_for_a_deleted_one_changes_nothing():
    reader = Reader(number=4599, now=kyiv(2026, 10, 11, 9))
    reader.read(kyiv(2026, 10, 11, 10, 2), post(4600))
    state = reader.state
    assert reader.read(kyiv(2026, 10, 11, 10, 7), post(4587)) is None
    assert reader.state["on"] == state["on"] and "4587" not in reader.state["posts"]


def test_another_district_or_an_unknown_state_starts_anew():
    state = start(SHEV)
    now = kyiv(2026, 10, 11, 10, 2)
    for known, district in ((state, DARN), ({**state, "version": 2}, SHEV), ({}, SHEV)):
        again, news = follow(known, [post(4600)], now, district)
        assert news is None and (again["district"], again["version"]) == (district, 1)


TODAY, TOMORROW = date(2026, 10, 11), date(2026, 10, 12)
NOW = kyiv(2026, 10, 11, 6, 10)
HEADS = {
    "en": ("🏙 <b>Emergency shutdowns in Kyiv</b>\n⚠️ DTEK has suspended the hourly schedules",
           "🏙 <b>Emergency shutdowns in parts of Kyiv</b>\n📍 Sviatoshynskyi, <b>Shevchenkivskyi</b>, <b>right bank</b>",
           "✅ <b>Emergency shutdowns in Kyiv are over</b>", "Next outage", "tomorrow"),
    "uk": ("🏙 <b>Екстрені відключення в Києві</b>\n⚠️ ДТЕК призупинив графіки погодинних відключень",
           "🏙 <b>Екстрені відключення в частині Києва</b>\n📍 Святошинський, <b>Шевченківський</b>, <b>правий берег</b>",
           "✅ <b>Екстрені відключення в Києві скасовано</b>", "Наступне відключення", "завтра"),
}


@pytest.mark.parametrize("lang", HEADS)
def test_messages(lang):
    city, parts, over, upcoming, tomorrow = HEADS[lang]
    intro, in_parts, ended = News(1, False, ()), News(1, False, (SVIA, SHEV, RIGHT)), News(2, True, ())

    def text(news, *days, **kw):
        return render_emergency(news, SHEV, snapshot(days, **kw), NOW, lang)

    done = one(TODAY, [1, 2])
    later = one(TOMORROW, range(7, 14), second=[14])
    suspended = emergency(end="", reason="Екстренні <відключення>", suspended=True)
    for news, expected in ((intro, city), (in_parts, parts)):
        assert text(news, done, later) == text(news, outage=suspended) == expected
        assert render_emergency(news, SHEV, None, NOW, lang) == expected
    assert text(ended, done, later) == f"{over}\n📅 {upcoming}: <b>{tomorrow} 07:00 – 14:00</b>"
    assert text(ended) == render_emergency(ended, SHEV, None, NOW, lang) == over
    assert text(ended, done, later, outage=suspended) == (
        f"{over}\n🚨 {'DTEK' if lang == 'en' else 'ДТЕК'}: Екстренні &lt;відключення&gt;")


@pytest.mark.parametrize("places, line", [
    ((SVIA, SHEV, PODI), "Sviatoshynskyi, <b>Shevchenkivskyi</b>, Podilskyi"),
    ((RIGHT, DARN), "<b>right bank</b>, Darnytskyi"),
    ((LEFT, SHEV, RIGHT), "left bank, <b>Shevchenkivskyi</b>, <b>right bank</b>"),
])
def test_the_houses_own_part_is_bold(places, line):
    assert render_emergency(News(1, False, places), SHEV, None, NOW, "en").split("📍 ")[1] == line


def test_the_district_is_checked_at_the_start():
    assert load_settings(dict(BASE_ENV)).source("kem").district is None
    for district in DISTRICTS:
        configured = load_settings({**BASE_ENV, "KEM_DISTRICT": district})
        assert configured.source("kem").district == district and configured.source("krem").district is None
    assert configured.source("kem").fingerprint == load_settings(dict(BASE_ENV)).source("kem").fingerprint
    with pytest.raises(ConfigError, match="KEM_DISTRICT must be one of Darnytskyi, ") as error:
        load_settings({**BASE_ENV, "KEM_DISTRICT": "Shevchenko"})
    assert "Shevchenko" not in str(error.value)
    assert set(DISTRICTS.values()) == {LEFT, RIGHT}


@pytest.fixture
def home():
    """The channel's page, the clock and the store around a monitor; `again` is the same after a restart."""
    class Home:
        def __init__(self):
            self.settings = load_settings({**BASE_ENV, "KEM_DISTRICT": SHEV})
            self.store, self.edge, self.now = MemoryStore(), FakeEdge(), kyiv(2026, 10, 11, 9)
            self.posts, self.error = [[4599, ms(self.now), "Київ"]], None
            self.again()

        def again(self):
            self.monitor = ChannelMonitor(
                self.settings.source("kem"), self.store, Router(self.settings), lambda: None, edge=self.edge,
                fetch=self.page, clock=lambda: self.now)

        async def page(self):
            if self.error:
                raise self.error
            return "".join(f'data-post="dtek_ua/{number}" <div class="js-message_text">{text}</div><time datetime='
                           f'"{datetime.fromtimestamp(at / 1000).astimezone().isoformat()}">' for number, at, text in self.posts)

        async def read(self, now, *posts):
            self.now = now
            self.posts += posts
            return await self.monitor.cycle()

        def queued(self):
            return [(m.bot, m.chat_id, m.text.split("</b>")[0]) for m in self.store.queued()]
    return Home()


async def test_home_and_the_reserve_word_the_parts_alike(home):
    now, said = kyiv(2026, 11, 5, 9, 31), post(4785)
    await home.read(kyiv(2026, 11, 5, 9))
    reply = brain.emergency({"source": "kem", "now": ms(now), "lang": "en", "baseline": None, "state": home.monitor.state,
                             "posts": home.posts + [said]})
    await home.read(now, said)
    assert [m.text for m in home.store.queued()] == reply["texts"] * 2
    assert reply["texts"][0].endswith("\n📍 Sviatoshynskyi, <b>Shevchenkivskyi</b>, Podilskyi")


INTRO = [("lightbot", chat, "🏙 <b>Emergency shutdowns in Kyiv") for chat in ("111", "222")]


async def test_home_tells_kems_chats_once_over_a_restart(home):
    assert await home.read(kyiv(2026, 10, 11, 9, 55))
    assert await home.read(kyiv(2026, 10, 11, 10, 2), post(4600))
    assert home.queued() == INTRO
    assert {m.expires_at for m in home.store.queued()} == {kyiv(2026, 10, 11, 10, 17)}
    home.again()
    await home.monitor.restore()
    assert home.monitor.state == home.store.data.sources["kem:emergency"].baseline
    await home.read(kyiv(2026, 10, 11, 10, 7))
    assert home.queued() == INTRO


async def test_a_failed_commit_neither_loses_nor_doubles_the_message(home):
    await home.read(kyiv(2026, 10, 11, 9, 55))
    before = home.monitor.state
    home.store.fail_next_commit = True
    assert not await home.read(kyiv(2026, 10, 11, 10, 2), post(4600))
    assert home.queued() == [] and home.monitor.state == before
    assert await home.read(kyiv(2026, 10, 11, 10, 7))
    assert home.queued() == INTRO


async def test_what_the_reserve_told_meanwhile_is_not_told_again(home):
    await home.read(kyiv(2026, 10, 11, 9, 55))
    reply = brain.emergency({"source": "kem", "now": ms(kyiv(2026, 10, 11, 10, 2)), "lang": "en", "baseline": None,
                             "state": home.monitor.state, "posts": home.posts + [post(4600)]})
    assert reply["texts"] == ["🏙 <b>Emergency shutdowns in Kyiv</b>\n⚠️ DTEK has suspended the hourly schedules"]
    home.edge.emergency = json.loads(json.dumps(reply["state"]))
    await home.read(kyiv(2026, 10, 11, 10, 30), post(4600))
    assert home.queued() == [] and home.monitor.state["on"]["told"]
    home.edge.emergency = None
    await home.read(kyiv(2026, 10, 11, 10, 59), post(4601))
    assert [text for _, _, text in home.queued()] == ["✅ <b>Emergency shutdowns in Kyiv are over"] * 2


@pytest.mark.parametrize("up", [True, False], ids=["an-older-reserve", "unreachable"])
async def test_home_goes_on_from_its_own_state_when_the_reserve_has_none(home, up):
    await home.read(kyiv(2026, 10, 11, 9, 55))
    home.edge.up = up
    await home.read(kyiv(2026, 10, 11, 10, 2), post(4600))
    assert home.queued() == INTRO


async def test_the_reserve_is_asked_only_after_it_may_have_read(home):
    kem, edge = home.settings.source("kem"), home.edge
    asks = lambda: [body for _, _, body in edge.calls if body.get("ask")]  # noqa: E731
    at = kyiv(2026, 10, 11, 9)
    edge.up = False
    assert await edge.emergency_left("kem", at) is None
    edge.up = True
    await edge.emergency_left("kem", at)
    assert asks() == [{"alive": True, "ask": "emergency"}] * 2
    for minute in range(1, 8):
        await edge.push(kem, {}, at + timedelta(minutes=minute))
        await edge.emergency_left("kem", at + timedelta(minutes=minute))
    assert len(asks()) == 2
    # A push may have been the first to get through again.
    await edge.push(kem, {}, at + timedelta(minutes=12))
    await edge.emergency_left("kem", at + timedelta(minutes=12))
    await edge.emergency_left("kem", at + timedelta(minutes=13))
    assert len(asks()) == 3


async def test_a_blind_channel_shows_in_metrics_and_clears(home, monkeypatch):
    service = Service(home.settings, store=home.store, gateway=object())
    monitor = service.channels["kem"] = home.monitor
    http = TestClient(create_app(service))
    clock = lambda: home.now  # noqa: E731
    monkeypatch.setattr("app.service.now_kyiv", clock)
    monkeypatch.setattr("app.api.now_kyiv", clock)
    await home.read(kyiv(2026, 10, 11, 9, 55))
    home.error = ChannelError("HTTP 503")
    assert not await home.read(kyiv(2026, 10, 11, 10))
    home.error, home.posts = None, []
    assert not await home.read(kyiv(2026, 10, 11, 12, 54))
    assert 'check="channel"' not in http.get("/metrics").text
    expected = 'dtek_service_problem{check="channel",reason="DTEK\'s Telegram channel not read since 11.10 09:55 (HTTP 503)"} 1'
    for minute in (55, 59):
        await home.read(kyiv(2026, 10, 11, 12, minute))
        assert expected in http.get("/metrics").text
    assert not any(check == "channel" for check, _, _ in service.failing(home.now))
    assert await home.read(kyiv(2026, 10, 11, 13, 5), post(4600))
    assert monitor.trouble(home.now) is None and 'check="channel"' not in http.get("/metrics").text


async def test_a_channel_never_read_is_blind_since_the_start(home):
    home.error = TimeoutError()
    await home.read(kyiv(2026, 10, 11, 9, 5))
    assert home.monitor.trouble(kyiv(2026, 10, 11, 11, 59)) is None
    assert home.monitor.trouble(kyiv(2026, 10, 11, 12)) == "DTEK's Telegram channel not read since 11.10 09:00 (TimeoutError)"


async def test_the_state_goes_with_home_and_only_with_a_district(home):
    service = Service(home.settings, store=home.store, gateway=object())
    assert list(service.channels) == ["kem"] and "emergency" not in service.reserve_readings("kem")
    await home.read(kyiv(2026, 10, 11, 9, 55))
    await service.channels["kem"].restore()
    assert service.reserve_readings("kem") == {"emergency": home.monitor.state}
    assert service.reserve_readings("krem") == {}
    assert Service(load_settings(dict(BASE_ENV)), store=home.store, gateway=object()).channels == {}


async def test_the_reserves_trouble_with_the_channel_is_named():
    edge = FakeEdge()
    since = ms(kyiv(2026, 10, 11, 9, 17))
    edge.troubles_there = [{"what": "channel", "since": since, "error": "HTTP 403"}]
    await edge.push(load_settings(dict(BASE_ENV)).source("kem"), {}, kyiv(2026, 10, 11, 12))
    assert edge.troubles() == [("reserve", "cannot read DTEK's Telegram channel since 11.10 09:17 (HTTP 403)", "")]


def test_the_page_is_cut_alike_here_and_in_the_worker():
    posts = cut(PAGE)
    assert [(number, read_post(text)) for number, _, text in posts] == [
        (4584, []), (4712, read_post(CHANNEL["4712"][1])), (5021, [])]
    assert [at for _, at, _ in posts] == [ms(datetime.fromisoformat(t)) for t in (
        "2026-10-08T18:34:19+00:00", CHANNEL["4712"][0], CHANNEL["5021"][0])]
    assert worker("w.readChannel(...a)", PAGE)["value"] == posts
    seen = PAGE.replace("167K", "168K").replace('data-view="x"', 'data-view="y"')
    assert seen != PAGE and cut(seen) == posts
    for empty in ("", "<html>", PAGE.replace("js-message_text", "js-message_words")):
        with pytest.raises(ValueError, match="no post on the page"):
            cut(empty)
        assert worker("w.readChannel(...a)", empty) == {"error": "no post on the page"}


def card(state, now, lang="en"):
    """What the page shows of it from home and from the reserve, which must be the same."""
    shown = page_payload(None, now, lang, now, False, emergency=state)["emergency"]
    request = {"source": "kem", "now": ms(now), "read_at": ms(now), "lang": lang, "snapshot": snapshot().to_dict()}
    assert brain.page({**request, "emergency": state})["emergency"] == shown
    return shown


def test_the_page_shows_the_last_emergency_told_or_not():
    now = kyiv(2026, 12, 29, 12, 5)
    state, news = follow(None, [post(5002), post(5005)], now, SHEV)
    at, until = "2026-12-29T12:00:00+02:00", "2026-12-30T18:00:00+02:00"
    assert news is None and card(state, now) == card(state, now, "uk") == {"at": at, "until": until, "parts": None}
    state, _ = follow(state, [post(5005), post(5013), post(5020)], kyiv(2026, 12, 30, 23, 55), SHEV)
    assert state["on"] is None and card(state, now) is None
    assert card(None, now) is None and card({**start(SHEV), "version": 2}, now) is None


def test_the_page_names_the_parts_of_the_last_mention_and_marks_none():
    reader = Reader()
    reader.read(kyiv(2026, 11, 5, 9, 31), post(4785))
    assert card(reader.state, kyiv(2026, 11, 5, 9, 31))["parts"] == [SVIA, SHEV, PODI]
    assert card(reader.state, kyiv(2026, 11, 5, 9, 31), "uk")["parts"] == ["Святошинський", "Шевченківський", "Подільський"]
    later = kyiv(2026, 11, 5, 13)
    assert reader.read(later, post(4786, CHANNEL["4717"][1], later)) is None
    assert card(reader.state, later) == {"at": later.isoformat(), "until": "2026-11-06T19:00:00+02:00", "parts": [RIGHT]}
    everywhere = kyiv(2026, 11, 5, 14)
    reader.read(everywhere, post(4787, CHANNEL["4796"][1], everywhere))
    assert card(reader.state, everywhere)["parts"] is None


@pytest.mark.parametrize("at, until", [
    (kyiv(2026, 12, 29, 12, 0, 59), kyiv(2026, 12, 30, 18)),
    (kyiv(2026, 10, 24, 12, 0, 1), kyiv(2026, 10, 25, 17)),     # 25 hours that day
])
def test_the_page_shows_it_for_thirty_hours(at, until):
    state = {**start(SHEV), "on": {"at": ms(at), "told": None, "parts": False, "places": []}}
    assert card(state, until - timedelta(seconds=1))["until"] == until.isoformat()
    assert card(state, until) is None


@pytest.mark.parametrize("number, unnamed, named", [(4785, [], [SVIA, SHEV, PODI]), (4796, None, None)])
def test_a_state_without_the_places_is_shown_and_gets_them_from_the_page_read_next(number, unnamed, named):
    reader, now = Reader(), datetime.fromtimestamp(post(number)[1] / 1000).astimezone()
    reader.read(now, post(number))
    whole = reader.state
    reader.state = {**whole, "on": {k: v for k, v in whole["on"].items() if k != "places"}}
    assert card(reader.state, now)["parts"] == unnamed
    assert reader.read(now) is None
    assert reader.state["on"] == whole["on"] and card(reader.state, now)["parts"] == named
    assert [told for told, _ in reader.told] == [number]


async def test_open_pages_of_the_source_alone_hear_of_it(home, monkeypatch):
    service = Service(home.settings, store=home.store, gateway=object())
    channel = service.channels["kem"]
    monkeypatch.setattr(channel, "_fetch", home.page)
    monkeypatch.setattr(channel, "_clock", lambda: home.now)
    monkeypatch.setattr("app.api.now_kyiv", lambda: home.now)
    http = TestClient(create_app(service))
    told = []
    monkeypatch.setattr(service, "on_change", told.append)
    for now, posts in ((kyiv(2026, 11, 5, 9), []), (kyiv(2026, 11, 5, 9, 31), [post(4785)])):
        home.now, home.posts = now, home.posts + posts
        assert await channel.cycle()
    assert told == ["kem"] * 2
    body = http.get("/api/v1/schedule?source=kem").json()
    assert body["emergency"]["parts"] == [SVIA, SHEV, PODI]
    assert http.get("/api/v1/schedule?source=krem").json()["emergency"] is None


def test_the_reserves_page_takes_the_later_state_while_home_has_one():
    old, new = {"read_at": 1}, {"read_at": 2}
    for own, pushed, taken in ((old, new, new), (new, old, new), (None, old, old), (new, None, None), (None, None, None)):
        assert worker("w.newerEmergency(...a)", own, pushed)["value"] == taken
