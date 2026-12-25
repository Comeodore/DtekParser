"""Configuration, read once from the environment (see .env.example).

Each address is a "source" named in SOURCES; its settings use the upper-cased
name as prefix, e.g. KEM_STREET. Telegram bots are declared as
BOT_<NAME>_TOKEN and referenced by name from sources.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Mapping, Optional

DEFAULT_URLS = {
    "kem": "https://www.dtek-kem.com.ua/ua/shutdowns",
    "krem": "https://www.dtek-krem.com.ua/ua/shutdowns",
}
LANGUAGES = ("en", "uk")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class SourceConfig:
    name: str
    url: str
    street: str
    building: str
    settlement: Optional[str]
    port: int               # the mini app / API for this address listens here
    schedule_id: int        # row in the legacy dtek_schedule table
    lang: str
    bot: str
    chat_ids: tuple[str, ...]
    notify_outages: bool    # send DTEK's "no power at your address" notices
    # The house's lines to show, by DTEK group (<SOURCE>_GROUPS=GPV4.1); empty: every line DTEK gives the house.
    # The others are still watched, in the log and data/lines-<source>.jsonl (app/dtek/lines.py).
    groups: tuple[str, ...] = ()

    @property
    def fingerprint(self) -> str:
        """Identity of the watched address and the lines shown; a change resets the detector baseline, so
        showing other lines is not reported as a schedule change."""
        parts = [self.url, self.settlement or "", self.street, self.building]
        if self.groups:
            parts.append(",".join(self.groups))
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class PowerConfig:
    ws_url: str
    token: str
    voltage_entity: str
    battery_entity: str
    battery_power_entity: str   # positive while charging; for the mini app's batteries row
    load_entity: str            # what the whole home takes, from the grid or the battery; for the same row
    source: str             # whose schedule and chats the power messages use
    min_voltage: float
    # The inverter's AC input as Venus reports it; a 0 V reading only counts as an outage once it says
    # NOT_CONNECTED (app/power/monitor.py). None: the voltage alone decides.
    input_source_entity: Optional[str] = None


@dataclass(frozen=True)
class DeyeConfig:
    app_id: str
    app_secret: str
    email: str
    password_sha256: str    # Deye's token call takes the account password hashed
    station_id: int
    device_sn: Optional[str]    # the station's first inverter when not set
    source: str             # whose mini app shows the inverter
    base_url: str
    interval: float
    min_grid_voltage: float
    notify_grid: bool = True    # message the source's chats when the inverter loses or regains the grid
    # Other inverters read in the same call, shown as batteries in another source's mini app.
    batteries: tuple[tuple[str, str], ...] = ()     # (name, device SN)
    batteries_source: Optional[str] = None
    # The night tariff, by which the mini app splits what the grid gave today; read from deye-reserve's
    # own DEYE_RESERVE_NIGHT_START/END, so the two agree.
    night_start_h: int = 23
    night_end_h: int = 7


@dataclass(frozen=True)
class Settings:
    database_url: str
    db_schema: str
    sources: tuple[SourceConfig, ...]
    bots: Mapping[str, str]
    power: Optional[PowerConfig]
    wol_mac: Optional[str]
    wol_broadcast: str
    fetch_interval: float
    dry_run: bool
    state_dir: str = "data"     # per-source browser cookies, kept across restarts
    deye: Optional[DeyeConfig] = None
    reserve_url: Optional[str] = None   # deye-reserve, told when the inverter's schedule or grid changes
    owner_id: Optional[int] = None      # the Telegram user who alone sees deye-reserve's table in the mini app
    # The reserve on Cloudflare (edge/), which messages the chats while this service is away; off when unset.
    edge_url: Optional[str] = None
    edge_key: Optional[str] = None

    def source(self, name: str) -> SourceConfig:
        return next(s for s in self.sources if s.name == name)


def _get(env: Mapping[str, str], key: str, default: Optional[str] = None) -> Optional[str]:
    value = env.get(key)
    if value is None or not value.strip():
        return default
    return value.strip()


def _input_source_entity(env: Mapping[str, str]) -> Optional[str]:
    entity = _get(env, "HA_INPUT_SOURCE_ENTITY", "sensor.victron_system_input_source")
    return None if entity.lower() == "none" else entity


def _require(env: Mapping[str, str], key: str) -> str:
    value = _get(env, key)
    if value is None:
        raise ConfigError(f"{key} is required")
    return value


def _bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    value = _get(env, key)
    if value is None:
        return default
    if value.lower() in ("1", "true", "yes", "on"):
        return True
    if value.lower() in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{key}={value!r} is not a boolean")


def _int(env: Mapping[str, str], key: str, default: Optional[int] = None) -> int:
    value = _get(env, key)
    if value is None:
        if default is None:
            raise ConfigError(f"{key} is required")
        return default
    try:
        return int(value)
    except ValueError as e:
        raise ConfigError(f"{key}={value!r} is not an integer") from e


def _chat_ids(env: Mapping[str, str], key: str) -> tuple[str, ...]:
    return tuple(c.strip() for c in (_get(env, key) or "").split(",") if c.strip())


def _batteries(env: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    """DEYE_BATTERIES=elevator:2407244424,water:2407244735 → (("elevator", "2407244424"), ...)."""
    pairs = []
    for entry in (_get(env, "DEYE_BATTERIES") or "").split(","):
        if not entry.strip():
            continue
        name, _, sn = entry.partition(":")
        if not name.strip() or not sn.strip():
            raise ConfigError(f"DEYE_BATTERIES entry {entry.strip()!r} is not name:serial")
        pairs.append((name.strip().lower(), sn.strip()))
    # device/latest takes up to 10 devices, one of them the main inverter.
    if len(pairs) > 9:
        raise ConfigError("DEYE_BATTERIES takes at most 9 inverters")
    return tuple(pairs)


def _source(env: Mapping[str, str], name: str, index: int) -> SourceConfig:
    p = name.upper() + "_"
    lang = _get(env, p + "LANG", "uk")
    if lang not in LANGUAGES:
        raise ConfigError(f"{p}LANG must be one of {LANGUAGES}")
    url = _get(env, p + "URL", DEFAULT_URLS.get(name))
    if not url:
        raise ConfigError(f"{p}URL is required for source {name!r}")
    return SourceConfig(
        name=name,
        url=url,
        street=_require(env, p + "STREET"),
        building=_require(env, p + "BUILDING"),
        settlement=_get(env, p + "SETTLEMENT"),
        port=_int(env, p + "PORT"),
        schedule_id=_int(env, p + "SCHEDULE_ID", index + 1),
        lang=lang,
        bot=_require(env, p + "BOT"),
        chat_ids=_chat_ids(env, p + "CHAT_IDS"),
        notify_outages=_bool(env, p + "NOTIFY_OUTAGES", True),
        groups=_chat_ids(env, p + "GROUPS"),
    )


def _owner(env: Mapping[str, str]) -> Optional[int]:
    """DEYE_RESERVE_OWNER_ID, else deye-reserve's own chat when it is a private one: its id is the user's."""
    if _get(env, "DEYE_RESERVE_OWNER_ID") is not None:
        owner = _int(env, "DEYE_RESERVE_OWNER_ID")
        if owner <= 0:
            raise ConfigError("DEYE_RESERVE_OWNER_ID must be a Telegram user id")
        return owner
    chat = _get(env, "DEYE_RESERVE_CHAT_ID") or ""
    return int(chat) if chat.isdigit() else None


def load_settings(env: Optional[Mapping[str, str]] = None) -> Settings:
    env = os.environ if env is None else env
    names = [n.strip().lower() for n in (_get(env, "SOURCES") or "").split(",") if n.strip()]
    if not names:
        raise ConfigError("SOURCES is required, e.g. SOURCES=kem,krem")
    if len(set(names)) != len(names):
        raise ConfigError("SOURCES has duplicates")
    sources = tuple(_source(env, name, i) for i, name in enumerate(names))

    bots = {
        key[len("BOT_"):-len("_TOKEN")].lower(): value.strip()
        for key, value in env.items()
        if key.startswith("BOT_") and key.endswith("_TOKEN") and value.strip()
    }
    for s in sources:
        if s.bot not in bots:
            raise ConfigError(f"{s.name.upper()}_BOT={s.bot!r} but BOT_{s.bot.upper()}_TOKEN is not set")
    if len({s.port for s in sources}) != len(sources):
        raise ConfigError("every source needs its own *_PORT")

    power = None
    if _get(env, "HA_WS_URL"):
        power_source = _get(env, "POWER_SOURCE", sources[0].name)
        if power_source not in names:
            raise ConfigError(f"POWER_SOURCE={power_source!r} is not in SOURCES")
        power = PowerConfig(
            ws_url=_require(env, "HA_WS_URL"),
            token=_require(env, "HA_TOKEN"),
            voltage_entity=_get(env, "HA_VOLTAGE_ENTITY", "sensor.victron_vebus_activein_l1_voltage_228"),
            battery_entity=_get(env, "HA_BATTERY_ENTITY", "sensor.victron_battery_soc"),
            battery_power_entity=_get(env, "HA_BATTERY_POWER_ENTITY", "sensor.victron_system_battery_power"),
            load_entity=_get(env, "HA_LOAD_ENTITY", "sensor.victron_system_consumption_l1"),
            source=power_source,
            min_voltage=float(_get(env, "POWER_MIN_VOLTAGE", "50")),
            input_source_entity=_input_source_entity(env),
        )

    deye = None
    if _get(env, "DEYE_APP_ID"):
        deye_source = _get(env, "DEYE_SOURCE", "krem")
        if deye_source not in names:
            raise ConfigError(f"DEYE_SOURCE={deye_source!r} is not in SOURCES")
        password = _require(env, "DEYE_PASSWORD_SHA256").lower()
        if len(password) != 64 or any(c not in "0123456789abcdef" for c in password):
            raise ConfigError("DEYE_PASSWORD_SHA256 must be the 64-character sha256 hex of the password")
        batteries = _batteries(env)
        batteries_source = _get(env, "DEYE_BATTERIES_SOURCE", sources[0].name) if batteries else None
        if batteries_source is not None and batteries_source not in names:
            raise ConfigError(f"DEYE_BATTERIES_SOURCE={batteries_source!r} is not in SOURCES")
        night_start, night_end = _int(env, "DEYE_RESERVE_NIGHT_START", 23), _int(env, "DEYE_RESERVE_NIGHT_END", 7)
        if not 0 <= night_end < night_start <= 23:
            raise ConfigError("DEYE_RESERVE_NIGHT_END must be before DEYE_RESERVE_NIGHT_START, both hours of the day")
        deye = DeyeConfig(
            app_id=_require(env, "DEYE_APP_ID"),
            app_secret=_require(env, "DEYE_APP_SECRET"),
            email=_require(env, "DEYE_EMAIL"),
            password_sha256=password,
            station_id=_int(env, "DEYE_STATION_ID"),
            device_sn=_get(env, "DEYE_DEVICE_SN"),
            source=deye_source,
            base_url=_get(env, "DEYE_BASE_URL", "https://eu1-developer.deyecloud.com").rstrip("/"),
            interval=float(_get(env, "DEYE_INTERVAL", "60")),
            min_grid_voltage=float(_get(env, "DEYE_MIN_GRID_VOLTAGE", "100")),
            notify_grid=_bool(env, "DEYE_NOTIFY_GRID", True),
            batteries=batteries,
            batteries_source=batteries_source,
            night_start_h=night_start,
            night_end_h=night_end,
        )

    edge_url, edge_key = _get(env, "EDGE_URL"), _get(env, "EDGE_KEY")
    if (edge_url is None) != (edge_key is None):
        raise ConfigError("EDGE_URL and EDGE_KEY go together")

    return Settings(
        database_url=_require(env, "DATABASE_URL"),
        db_schema=_get(env, "DB_SCHEMA", "public"),
        sources=sources,
        bots=bots,
        power=power,
        wol_mac=_get(env, "WOL_MAC"),
        wol_broadcast=_get(env, "WOL_BROADCAST", "255.255.255.255"),
        fetch_interval=float(_get(env, "FETCH_INTERVAL", "60")),
        dry_run=_bool(env, "NOTIFY_DRY_RUN", False),
        state_dir=_get(env, "STATE_DIR", "data"),
        deye=deye,
        reserve_url=_get(env, "DEYE_RESERVE_URL") if deye is not None else None,
        owner_id=_owner(env) if deye is not None and _get(env, "DEYE_RESERVE_URL") else None,
        edge_url=edge_url.rstrip("/") if edge_url else None,
        edge_key=edge_key,
    )
