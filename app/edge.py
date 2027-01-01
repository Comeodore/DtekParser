"""A failed call to the reserve leaves the service working as without it: rather repeat a message than lose one."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Iterable, Mapping, Optional

import aiohttp

from app.config import SourceConfig
from app.energy import EnergyReading
from app.power.state import PowerState, PowerStatus
from app.storage.store import Store
from app.timeutil import KYIV_TZ

logger = logging.getLogger(__name__)

AWAY_AFTER = timedelta(minutes=3)
# Well below the reserve's 5-min lease, or it starts watching the power while this service keeps it.
ALIVE_EVERY = timedelta(seconds=60)
TIMEOUT = aiohttp.ClientTimeout(total=5)


async def _nothing(source: str) -> Optional[dict]:
    return None


def power_body(state: Optional[PowerState]) -> Optional[dict]:
    if state is None:
        return None
    return {"on": state.status is PowerStatus.ON, "since": int(state.since.timestamp() * 1000)}


class Edge:
    def __init__(self, url: str, key: str, bots: Mapping[str, str]):
        self.url = url.rstrip("/")
        self._key = key
        self._bots = dict(bots)
        self._session: Optional[aiohttp.ClientSession] = None
        self._pushed: dict[str, datetime] = {}
        self._heard: dict[str, datetime] = {}
        self._lapsed: set[str] = set()
        self._errors: dict[str, str] = {}
        self._troubles: dict[str, list[dict]] = {}
        self.deye: Callable[[str], Optional[dict]] = lambda source: None
        self.power: Callable[[str], Optional[PowerState]] = lambda source: None
        self.inverter: Callable[[str], Awaitable[Optional[dict]]] = _nothing
        self.readings: Callable[[str], dict] = lambda source: {}
        self.grid_marks: Callable[[str, dict], None] = lambda source, marks: None

    def _take_marks(self, source: str, answer: Optional[dict]) -> None:
        marks = answer.get("grid_day") if answer else None
        if not marks:
            return
        try:
            self.grid_marks(source, marks)
        except Exception as e:
            logger.warning(f"[{source}] the reserve's grid marks not taken: {type(e).__name__}: {e}")

    def away(self, source: str, now: datetime) -> bool:
        last = self._pushed.get(source)
        return last is None or now - last > AWAY_AFTER

    def troubles(self) -> list[tuple[str, str, str]]:
        found = []
        for source, troubles in self._troubles.items():
            for trouble in troubles:
                since = datetime.fromtimestamp(trouble["since"] / 1000, KYIV_TZ)
                what = {"power": f"{source}'s power", "channel": "DTEK's Telegram channel"}.get(
                    trouble["what"], f"DTEK for {source}")
                found.append(("reserve", f"cannot read {what} since {since:%d.%m %H:%M} ({trouble['error']})", ""))
        return found

    def _hear(self, source: str, now: datetime) -> None:
        if self._silent(source, now):
            self._lapsed.add(source)
        self._heard[source] = now

    def _silent(self, source: str, now: datetime) -> bool:
        last = self._heard.get(source)
        return last is None or now - last > AWAY_AFTER

    async def emergency_left(self, source: str, now: datetime) -> Optional[dict]:
        """The reserve's state of the channel, when it may have read it since the last call: it does once it has heard
        nothing of home for its lease. The call itself is a sign of life, and one that an older reserve takes too."""
        if source not in self._lapsed and not self._silent(source, now):
            return None
        answer = await self._post(source, "home", {"alive": True, "ask": "emergency"})
        if answer is None:
            return None
        self._heard[source] = now
        self._lapsed.discard(source)
        return answer.get("emergency")

    async def claim(self, source: str) -> Optional[dict]:
        answer = await self._post(source, "claim", {})
        self._take_marks(source, answer)
        baseline = answer.get("baseline") if answer else None
        if baseline:
            logger.warning(f"[{source}] back from the reserve, which queued {answer.get('queued') or 0} messages "
                           f"meanwhile; going on from its baseline")
        return baseline

    async def _extras(self, source: str) -> dict:
        body: dict = {}
        power = power_body(self.power(source))
        if power is not None:
            body["power"] = power
        try:
            inverter = await self.inverter(source)
        except Exception as e:
            logger.warning(f"[{source}] the inverter's day not pushed: {type(e).__name__}: {e}")
            inverter = None
        if inverter is not None:
            body["inverter"] = inverter
        try:
            body.update({k: v for k, v in self.readings(source).items() if v is not None})
        except Exception as e:
            logger.warning(f"[{source}] readings not pushed: {type(e).__name__}: {e}")
        return body

    async def push(self, config: SourceConfig, baseline: dict, now: datetime,
                   snapshot: Optional[dict] = None) -> None:
        body = {
            "baseline": baseline,
            "fingerprint": config.fingerprint,
            "lang": config.lang,
            "notify_outages": config.notify_outages,
            "groups": list(config.groups),
            "chat_ids": list(config.chat_ids),
            "token": self._bots.get(config.bot, ""),
        }
        if snapshot is not None:
            body["snapshot"] = snapshot
        deye = self.deye(config.name)
        if deye is not None:
            body["deye"] = deye
        body.update(await self._extras(config.name))
        answer = await self._post(config.name, "home", body)
        if answer is not None:
            self._troubles[config.name] = answer.get("troubles") or []
            self._pushed[config.name] = now
            self._hear(config.name, now)

    async def alive(self, config: SourceConfig, now: datetime, known: Optional[datetime] = None) -> Optional[dict]:
        last = self._heard.get(config.name)
        if last is not None and now - last < ALIVE_EVERY:
            return None
        body: dict = {"alive": True, **await self._extras(config.name)}
        if known is not None:
            body["known"] = int(known.timestamp() * 1000)
        answer = await self._post(config.name, "home", body)
        if answer is None:
            return None
        self._hear(config.name, now)
        return answer.get("read") or None

    async def claim_power(self, source: str) -> Optional[PowerState]:
        """The call itself stops the reserve watching the power, whatever it answers."""
        answer = await self._post(source, "claim", {"power": True})
        self._take_marks(source, answer)
        state = answer.get("power") if answer else None
        if not state:
            return None
        status = PowerStatus.ON if state["on"] else PowerStatus.OFF
        since = datetime.fromtimestamp(state["since"] / 1000, KYIV_TZ)
        logger.warning(f"[{source}] the reserve watched the power while this service was away; going on from "
                       f"{status.name} since {since:%d.%m %H:%M:%S}")
        return PowerState(status, since)

    async def take_back_power(self, store: Store, slots: Iterable[tuple[str, int]],
                              energy_slot: Optional[int] = None) -> None:
        """Call on a start before the power is watched again, or what the reserve reported is reported again."""
        for source, slot in slots:
            state = await self.claim_power(source)
            if state is None:
                continue
            async with store.transaction() as tx:
                if slot == energy_slot:
                    stored = await tx.load_power_state(slot)
                    if stored is None or stored.status != state.status:
                        await tx.enqueue_energy([EnergyReading(state.status is PowerStatus.ON, None, state.since)])
                await tx.save_power_state(state, slot)

    async def _post(self, source: str, action: str, body: dict) -> Optional[dict]:
        try:
            if self._session is None:
                self._session = aiohttp.ClientSession(timeout=TIMEOUT)
            async with self._session.post(f"{self.url}/{action}/{source}", json=body,
                                          headers={"authorization": f"Bearer {self._key}"}) as response:
                if response.status != 200:
                    raise RuntimeError(f"HTTP {response.status}: {(await response.text())[:120]}")
                answer = await response.json()
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            if self._errors.get(source) != error:
                logger.warning(f"[{source}] reserve {action} failed: {error}")
            self._errors[source] = error
            return None
        if self._errors.pop(source, None) is not None:
            logger.info(f"[{source}] reserve reachable again")
        return answer

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
