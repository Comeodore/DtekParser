"""Emergency shutdowns in Kyiv ("екстрені відключення", when the hourly schedules do not apply) by the posts of DTEK's
Telegram channel. The rules are fitted to what it really posted: try a change on tests/fixtures/dtek_channel.json.
DTEK often never says that they are over, so nothing here may claim that they still last."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from html import unescape
from typing import Optional, Sequence

STATE_VERSION = 1
HOUR_MS = 3600_000
OLD_MS = 12 * HOUR_MS
REPOST_MS = 6 * HOUR_MS
# "Тривають" this long after the last mention is told as new: what was between is not known.
KNOWN_MS = 48 * HOUR_MS

RIGHT, LEFT = "right bank", "left bank"
DISTRICTS = {
    "Darnytskyi": LEFT,
    "Desnianskyi": LEFT,
    "Dniprovskyi": LEFT,
    "Holosiivskyi": RIGHT,
    "Obolonskyi": RIGHT,
    "Pecherskyi": RIGHT,
    "Podilskyi": RIGHT,
    "Shevchenkivskyi": RIGHT,
    "Solomianskyi": RIGHT,
    "Sviatoshynskyi": RIGHT,
}
# With DTEK's own misspellings.
PARTS = {name: re.compile(stem) for name, stem in {
    "Darnytskyi": "дарницьк",
    "Desnianskyi": "деснянс",
    "Dniprovskyi": "дніпровськ",
    "Holosiivskyi": "голосі[їє]вськ",
    "Obolonskyi": "оболонськ",
    "Pecherskyi": "печерськ",
    "Podilskyi": "под[іо]льськ",
    "Shevchenkivskyi": "шевченківськ",
    "Solomianskyi": "солом.?янськ",
    "Sviatoshynskyi": "святошинськ",
    RIGHT: r"прав\w+ бере[гз]",
    LEFT: r"лів\w+ бере[гз]",
}.items()}

CITY = re.compile(r"\bки[їє]в(?:а|і|у|ом)?\b|столиц")
AWAY = ("elsewhere",)
# The regions DTEK serves; a district that is none of PARTS is one of theirs.
ELSEWHERE = re.compile(r"київщин|област|одес|одещин|донеч|крив(?:ий|ом)|павлоград|нікопол|марган|ськ\w+ район")
# Dnipro has banks and a Дніпровський district around it too.
DNIPRO = re.compile(r"дніпр[оаіу]\b|дніпропетр")
EXCEPT = "крім "
THE_REST = re.compile(r"інш\w+ (?:район|частин)|\bрешт")

EMERGENCY = re.compile(r"екстрен\w+ відключен")
INTRODUCED = re.compile(r"(?<!не )\b(?:застосован|застосовують|застосовуватимут|запроваджен|запровадили|введен|вводять"
                        r"|вводить|відбувають)|(?:переходимо|перейшли) на екстрен")
LASTING = re.compile(r"(?<!не )\b(?:діють|тривають|продовжують)")
SUSPENDED = re.compile(r"\bграфіки\b.*\bне (?:діють|працюють)\b")
GOES_ON = re.compile("тривають|продовжу|звичні графіки")
KNOWN = "нагад"
# A cancelled schedule is an emergency as likely as an end: only cancelled shutdowns count.
CANCELLED = re.compile(r"(?<!графіки )відключен.*(?<!будуть )(?<!буде )(?<!не )скасов(?:ан|у[єю]тьс)(?!\w* до \d)"
                       r"|скасован\w+ (?:екстрен|стабілізаційн)"
                       r"|(?:поверта(?:ємо|єть|ють)|поверну(?:в|ла|ли))с[ья] до (?:\w+ )?графік"
                       r"|переход(?:имо|ить)\b.* (?:до|на) (?!екстрен)(?:\w+ ){0,3}графік")
APPLY_AGAIN = re.compile("діють(?<!не діють)(?<!чи діють)(?<!коли діють) графіки")
# "Частина родин повертається до графіків": not all of the place.
SOME = re.compile(r"\bчастина\b")
# These speak of emergencies in general.
REMINDER = re.compile(r"під час екстрен|стабілізаційн\w+ (?:та|або) екстрен")
# A title may introduce them without a verb.
BARE = re.compile(r"(?<!скасували )екстрені відключення(?: світла| електроенергії)?[.!]?$")


@dataclass(frozen=True)
class Post:
    over: bool
    places: tuple[str, ...]     # empty: the whole city
    still: bool = False         # speaks of it as already known


@dataclass(frozen=True)
class News:
    post: int
    over: bool
    places: tuple[str, ...]


def cut(page: str) -> list[list]:
    """[id, ms, text as HTML] of each post. As readChannel in edge/worker.js: change both together."""
    posts = []
    for part in page.split('data-post="')[1:]:
        number = re.match(r'[^"/]+/(\d+)"', part)
        at = re.search(r'datetime="([^"]+)"', part)
        if not number or not at:
            continue
        start = part.find('js-message_text"')
        text = part[part.index(">", start) + 1:part.index("</div>", start)] if start >= 0 else ""
        posts.append([int(number[1]), int(datetime.fromisoformat(at[1]).timestamp() * 1000), text])
    if not any(text for _, _, text in posts):
        raise ValueError("no post on the page")
    return posts


def read_post(html: str) -> list[Post]:
    """What the post says of emergency shutdowns in Kyiv, in its order: over in one part, they may go on in another."""
    text = unescape(re.sub(r"<[^>]*>", "", re.sub(r"<br\s*/?>", "\n", html))).lower()
    lines = (" ".join(line.split()) for line in text.split("\n"))
    text = "\n".join(filter(None, lines)).replace(":\n", ": ")
    if not any(rule.search(text) for rule in (EMERGENCY, CANCELLED, APPLY_AGAIN, SUSPENDED)):
        return []
    sentences = re.findall(r"[^\n.!?]+[.!?]?", text)
    named = [_where(sentence) for sentence in sentences]
    # A sentence that names no place is of the last one named, or of the first; a post that names none is of them all.
    first = places = next((where for where in named if where is not None), ())
    if not CITY.search(text) and any(where is not None for where in named):
        return []
    found: list[Post] = []
    for sentence, where in zip(sentences, named):
        places = places if where is None else where
        if places == AWAY or REMINDER.search(sentence):
            continue
        emergency, rest = EMERGENCY.search(sentence), THE_REST.search(sentence)
        on = [post for post in found if not post.over]
        # Emergencies in the other districts too are of the whole city.
        wide = () if rest and not where else places
        if CANCELLED.search(sentence):
            if rest:
                of = tuple(d for d in DISTRICTS if on and not any(_covers(post.places, d) for post in on)) or AWAY
            else:
                of = AWAY if SOME.search(sentence) else places
            found.append(Post(True, of))
        elif APPLY_AGAIN.search(sentence) and places == () and not rest:
            found.append(Post(True, ()))
        elif emergency and INTRODUCED.search(sentence):
            found.append(Post(False, wide, still=KNOWN in sentence))
        elif emergency and LASTING.search(sentence):
            found.append(Post(False, wide, still=True))
        elif SUSPENDED.search(sentence):
            found.append(Post(False, places, still=bool(GOES_ON.search(text))))
    title = text.partition("\n")[0]
    if not found and BARE.search(title):
        found.append(Post(False, first if (where := _where(title)) is None else where))
    return [post for post in found if post.places != AWAY]


def _where(sentence: str) -> Optional[tuple[str, ...]]:
    """The parts of Kyiv it speaks of, empty for the whole city; AWAY if it is not Kyiv, None if it names no place."""
    city, dnipro = CITY.search(sentence), DNIPRO.search(sentence)
    if city and THE_REST.search(sentence):
        return ()
    if dnipro and not city:
        return AWAY
    named, _, but = sentence.partition(EXCEPT)
    places, left_out = _parts(named), but and _parts(but)
    if dnipro:
        places = tuple(name for name in places if name != "Dniprovskyi")
    if left_out and (places or city):
        return tuple(d for d in DISTRICTS if _covers(places, d) and not _covers(left_out, d)) or AWAY
    if places or city:
        return places
    return AWAY if ELSEWHERE.search(sentence) else None


def _parts(text: str) -> tuple[str, ...]:
    at = {name: match.start() for name, part in PARTS.items() if (match := part.search(text))}
    return tuple(sorted(at, key=at.__getitem__))


def _covers(places: tuple[str, ...], district: str) -> bool:
    return not places or district in places or DISTRICTS[district] in places


def _of_house(said: list[Post], district: str) -> Optional[Post]:
    here = [post for post in said if _covers(post.places, district)]
    if not here or here[-1].over:
        return here[-1] if here else None
    on = [post for post in said if not post.over]
    everywhere = any(not post.places for post in on)
    return Post(False, () if everywhere else tuple(dict.fromkeys(p for post in on for p in post.places)),
                all(post.still for post in here if not post.over))


RANK = {None: 0, "on": 1, "over": 2}


def follow(state: Optional[dict], posts: Sequence[Sequence], now: datetime,
           district: str) -> tuple[dict, Optional[News]]:
    """`posts` as from `cut`. The state is JSON and goes between home and the reserve; `posts` in it is what each post
    of the page says of the house, `on` the last emergency known there: when it was last mentioned and told, whether what
    was told was of `parts` only, and the `places` of the last mention, empty for the whole city."""
    now_ms = int(now.timestamp() * 1000)
    if not state or (state.get("version"), state.get("district")) != (STATE_VERSION, district):
        state = None
    known = state["posts"] if state else {}
    on = state["on"] if state else None
    told = bool(on and on["told"])
    last = max(map(int, known), default=0)
    newest_said = max((int(number) for number, said in known.items() if said), default=0)
    seen, news = dict(known), None

    for number, at, html in sorted(posts):
        post = _of_house(read_post(html), district)
        said = ("over" if post.over else "on") if post else None
        if number <= last:
            # A state kept without `places`, as an older home or reserve gives it.
            if on and "places" not in on and said == "on" and at == on["at"]:
                on = {**on, "places": list(post.places)}
            # An edit can only add to what was said; an older post than the page had has come up for a deleted one.
            if str(number) not in known or RANK[said] <= RANK[known[str(number)]]:
                continue
            at = state["read_at"]
        seen[str(number)] = said
        if said is None or number < newest_said:
            continue
        fresh = state is not None and now_ms - at <= OLD_MS
        if post.over:
            on, news = None, News(number, True, post.places) if fresh and told else None
            continue
        if on is None:
            new = True
        elif post.still:
            new = at - on["at"] >= KNOWN_MS
        else:
            new = not on["told"] or at - on["told"] >= REPOST_MS or (on["parts"] and not post.places)
        tell = new and fresh
        on = {"at": at, "told": at if tell else on and on["told"],
              "parts": bool(post.places) if tell or not on else on["parts"], "places": list(post.places)}
        if tell:
            news = News(number, False, post.places)

    oldest = min(number for number, _, _ in posts)
    return {"version": STATE_VERSION, "district": district, "read_at": now_ms, "on": on,
            "posts": {number: said for number, said in seen.items() if int(number) >= oldest}}, news
