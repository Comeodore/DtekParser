from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.requests import HTTPConnection
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from app.collector import SourceCollector
from app.inverter.metrics import exposition
from app.live import Live
from app.page import page_payload
from app.power.verdict import Actual
from app.reserve_hook import charge_table
from app.service import Service
from app.timeutil import now_kyiv
from app.webapp_auth import webapp_user
from app.wol import send_magic_packet

logger = logging.getLogger(__name__)

APP_VERSION = "3.0.0"
PAGE = Path(__file__).parent / "static" / "page.html"
NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}


def problem_exposition(failing: list[tuple[str, str, str]]) -> str:
    """Nothing while all is well: the series go stale and Grafana's alert resolves."""
    if not failing:
        return ""

    def label(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

    lines = ["# HELP dtek_service_problem 1 while this check keeps the service from working fully",
             "# TYPE dtek_service_problem gauge"]
    lines += [f'dtek_service_problem{{check="{label(check)}",reason="{label(reason)}"}} 1'
              for check, reason, _ in failing]
    return "\n".join(lines) + "\n"


def create_app(service: Service) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await service.start()
        try:
            yield
        finally:
            await service.stop()

    app = FastAPI(lifespan=lifespan, openapi_url=None)
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["*"])
    by_port = {c.config.port: c for c in service.collectors.values()}

    def resolve(request: HTTPConnection, source: Optional[str]) -> SourceCollector:
        if source:
            collector = service.collectors.get(source)
            if collector is None:
                raise HTTPException(404, f"unknown source {source!r}")
            return collector
        server = request.scope.get("server") or (None, None)
        return by_port.get(server[1]) or next(iter(service.collectors.values()))

    def batteries_for(name: str, now: datetime) -> list[dict]:
        rows = []
        power = service.power
        if power is not None and power.source == name and power.battery_payload() is not None:
            rows.append(power.battery_payload())
        monitor = service.inverter
        if monitor is not None and monitor.config.batteries_source == name:
            rows += monitor.batteries_payload(now)
        return rows

    def actual_for(name: str, now: datetime) -> Optional[Actual]:
        found = None
        power, monitor = service.power, service.inverter
        if power is not None and power.source == name:
            found = power.actual(now)
        if found is None and monitor is not None and monitor.config.batteries_source == name:
            found = monitor.batteries_actual(now)
        if found is None and monitor is not None and monitor.source == name:
            found = monitor.actual(now)
        return found

    async def page_for(name: str) -> dict:
        collector, now = service.collectors[name], now_kyiv()
        monitor = service.inverter
        inverter = monitor.payload(now) if monitor is not None and monitor.source == collector.name else None
        if inverter is not None and service.sun is not None:
            forecast = service.sun.of(now.date())
            if forecast is not None:
                inverter["pv_forecast_kwh"] = forecast
        channel = service.channels.get(name)
        snapshot, at, reserve = collector.shown()
        return page_payload(snapshot, now, collector.config.lang, at, reserve, inverter, batteries_for(name, now),
                            actual_for(name, now), channel.state if channel is not None else None)

    live = Live(page_for)
    service.on_change = live.changed

    @app.get("/api/v1/schedule")
    async def schedule(request: Request, source: Optional[str] = Query(None)):
        return JSONResponse(await page_for(resolve(request, source).name), headers=NO_CACHE)

    @app.websocket("/api/v1/live")
    async def pushed(ws: WebSocket, source: Optional[str] = Query(None)):
        """The same data for an open mini app, sent as it changes (app/live.py)."""
        await live.serve(ws, resolve(ws, source).name)

    @app.get("/api/v1/reserve/table")
    async def reserve_table(request: Request, source: Optional[str] = Query(None)):
        """deye-reserve's TOU tables, for the owner only; no page shows them. Who asks comes from the Telegram
        initData sent with the request (X-Telegram-Init-Data), checked against the source's bot token."""
        collector, now = resolve(request, source), now_kyiv()
        settings = service.settings
        if settings.deye is None or collector.name != settings.deye.source or settings.owner_id is None \
                or not service.reserve.url:
            raise HTTPException(404, "no TOU table here")
        user = webapp_user(request.headers.get("X-Telegram-Init-Data", ""), settings.bots[collector.config.bot], now)
        if user is None or user["id"] != settings.owner_id:
            raise HTTPException(403, "the owner's only")
        plan = await service.reserve.plan()
        if plan is None:
            raise HTTPException(503, "deye-reserve has no plan")
        return JSONResponse(charge_table(plan, now), headers=NO_CACHE)

    @app.get("/api/v1/inverter/sun")
    async def inverter_sun(request: Request):
        """The sun forecast as Open-Meteo gave it, for deye-reserve; not through the Cloudflare tunnel."""
        body = service.sun.payload() if service.sun is not None else None
        if body is None or request.headers.get("cf-connecting-ip"):
            raise HTTPException(404, "Not Found")
        return JSONResponse(body, headers=NO_CACHE)

    @app.get("/api/v1/inverter/latest")
    async def inverter_latest():
        """The last Deye reading and the grid state, for deye-reserve (same data as the mini app's)."""
        monitor = service.inverter
        if monitor is None:
            raise HTTPException(404, "the inverter is not configured")
        now = now_kyiv()
        grid = monitor.grid
        return JSONResponse({
            "source": monitor.source,
            "reading": monitor.payload(now),
            "last_success": monitor.last_success.isoformat() if monitor.last_success else None,
            "last_error": monitor.last_error or None,
            "grid": {"status": grid.status.name, "since": grid.since.isoformat()} if grid else None,
        }, headers=NO_CACHE)

    @app.get("/metrics")
    async def metrics(request: Request):
        """The inverter's last reading and what is failing, for VictoriaMetrics, on the LAN only: not through the
        Cloudflare tunnel."""
        if request.headers.get("cf-connecting-ip"):
            raise HTTPException(404, "Not Found")
        text = exposition(service.inverter) + problem_exposition(service.failing() + await service.troubles())
        if service.energy is not None:
            text += service.energy.exposition()
        return PlainTextResponse(text, media_type="text/plain; version=0.0.4")

    @app.get("/api/v1/health")
    async def health():
        now = now_kyiv()
        sources = {
            name: {
                "healthy": c.healthy(now),
                "last_success": c.last_success.isoformat() if c.last_success else None,
                "failures": c.failures,
                "last_error": c.last_error or None,
            }
            for name, c in service.collectors.items()
        }
        power = None
        if service.power is not None:
            state = service.power.state
            power = {
                "connected": service.power.connected,
                "status": state.status.name if state else None,
                "since": state.since.isoformat() if state else None,
            }
        inverter = None
        if service.inverter is not None:
            m = service.inverter
            inverter = {
                "source": m.source,
                "last_success": m.last_success.isoformat() if m.last_success else None,
                "collected_at": m.latest.at.isoformat() if m.latest else None,
                "failures": m.failures,
                "last_error": m.last_error or None,
                "cadence_s": m.cadence,
                "last_lag_s": m.last_lag_s,
                "calls_per_reading": round(m.calls / m.readings, 2) if m.readings else None,
            }
        problems = service.problems(now)
        ok = not problems
        body = {"status": "ok" if ok else "degraded", "version": APP_VERSION, "problems": problems,
                "sources": sources, "power": power, "inverter": inverter,
                "energy": service.energy.status() if service.energy is not None else None}
        return JSONResponse(body, status_code=200 if ok else 503)

    @app.post("/api/v1/wol")
    async def wake_on_lan(request: Request):
        mac = service.settings.wol_mac
        if not mac:
            raise HTTPException(404, "Wake-on-LAN is not configured")
        client = request.client.host if request.client else "?"
        via = "cloudflare" if request.headers.get("cf-connecting-ip") else "direct"
        try:
            await asyncio.to_thread(send_magic_packet, mac, service.settings.wol_broadcast)
        except OSError as e:
            logger.error(f"WoL to {mac} failed (requested by {client}, {via}): {e}")
            return {"status": "error", "detail": str(e)}
        logger.info(f"WoL packet sent to {mac} (requested by {client}, {via})")
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    # Stays the last route: it catches any one-segment path registered after it.
    @app.get("/{source}", response_class=HTMLResponse)
    async def webapp(request: Request, source: Optional[str] = None):
        """A source's mini app: by its name on any port, at / the port's. One page for all of them, told whose it
        is (`data-source`); it draws the cards the source has data for."""
        name = resolve(request, source).config.name
        page = PAGE.read_text(encoding="utf-8").replace('data-source=""', f'data-source="{name}"', 1)
        return HTMLResponse(page, headers={**NO_CACHE, "X-App-Version": APP_VERSION})

    return app
