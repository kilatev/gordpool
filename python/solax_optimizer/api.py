from dataclasses import fields
from datetime import datetime
from pathlib import Path
import os
from typing import Tuple

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, Response, JSONResponse
from pydantic import BaseModel, Field, constr, validator

from .optimizer import Battery, Price, UTC, optimize, optimize_periods
from .rolling import rolling_schedule
from .service import PriceStore


class PriceInput(BaseModel):
    start: datetime
    end: datetime
    eur_mwh: float


class BatteryInput(BaseModel):
    capacity_kwh: float = 10
    max_charge_kw: float = 5
    max_discharge_kw: float = 5
    initial_soc_percent: float = 10
    min_soc_percent: float = 10
    max_soc_percent: float = 90
    round_trip_efficiency: float = .85
    degradation_eur_kwh: float = .03
    stored_energy_value_eur_kwh: float | None = None
    max_cycles_per_day: float = 0


class PlanInput(BaseModel):
    prices: list[PriceInput] | None = None
    battery: BatteryInput = Field(default_factory=BatteryInput)
    now: datetime | None = None


class PeriodPlanInput(PlanInput):
    battery: BatteryInput = Field(default_factory=lambda: BatteryInput(max_charge_kw=6))


ClockTime = constr(regex=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
Window = Tuple[ClockTime, ClockTime]


class RegisterPair(BaseModel):
    charge: Window
    discharge: Window


class SecondRegisterPair(RegisterPair):
    enabled: bool


class RigaSchedule(RegisterPair):
    period2: SecondRegisterPair


class RollingPlanInput(BaseModel):
    now: datetime
    soc: float = Field(ge=0, le=100)
    live_riga: RigaSchedule
    prices: list[PriceInput] | None = None

    @validator("now")
    def require_offset(cls, stamp):
        if stamp.utcoffset() is None:
            raise ValueError("now must include a timezone offset")
        return stamp


def allowed_report_users():
    raw = os.environ.get("REPORT_ALLOWED_USERS")
    if raw is None:
        return None  # Local development; the container runner requires an allowlist.
    users = frozenset(user.strip().casefold() for user in raw.split(",") if user.strip())
    if not users or any("@" not in user or "*" in user for user in users):
        raise ValueError("REPORT_ALLOWED_USERS must list explicit Tailscale login emails")
    return users


def create_app(path: Path = Path("state/prices.json")):
    app = FastAPI(title="SolaX price opportunities", version="0.1.0")
    allowed = allowed_report_users()
    if allowed is not None:
        # Trust this identity only behind Tailscale Serve on the shared loopback.
        # Serve removes client-supplied identity headers before adding its own.
        @app.middleware("http")
        async def tailnet_user(request, call_next):
            login = request.headers.get("Tailscale-User-Login", "").casefold()
            if request.url.path != "/healthz" and login not in allowed:
                return JSONResponse({"detail": "Tailscale user is not allowed"}, status_code=403)
            return await call_next(request)
    store = PriceStore(path)
    app.state.store = store
    static = Path(__file__).parent / "static"
    index = (static / "index.html").read_text()
    assets = {
        "report.js": ((static / "report.js").read_text(), "text/javascript"),
        "report.css": ((static / "report.css").read_text(), "text/css"),
    }

    @app.get("/", include_in_schema=False)
    async def report():
        return HTMLResponse(index)

    @app.get("/assets/{name}", include_in_schema=False)
    async def report_asset(name: str):
        if name not in assets:
            raise HTTPException(404, "Unknown report asset")
        content, media_type = assets[name]
        return Response(content, media_type=media_type)

    @app.get("/healthz")
    async def health():
        return {"status":"ok", "equipment_control":False}

    @app.get("/v1/prices")
    async def prices():
        try:
            _, data = store.read()
            return data
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise HTTPException(503, "No valid price snapshot; run scheduler or refresh") from exc

    @app.post("/v1/prices/refresh")
    async def refresh():
        try:
            return await store.refresh()
        except (OSError, ValueError) as exc:
            raise HTTPException(503, "Price refresh failed; previous snapshot retained") from exc

    def read_prices(supplied):
        if supplied is None:
            return store.read()
        return [Price(p.start, p.end, p.eur_mwh) for p in supplied], {
            "source": "request", "warnings": []}

    async def build_plan(request: PlanInput, planner):
        try:
            rows, meta = read_prices(request.prices)
            b = Battery(**{f.name:getattr(request.battery, f.name) for f in fields(Battery)})
            result = planner(rows, b, request.now or datetime.now(UTC))
            result["price_source"] = {k:v for k,v in meta.items() if k != "prices"}
            return result
        except OSError as exc:
            raise HTTPException(503, "No price snapshot") from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/v1/plan")
    async def plan(request: PlanInput):
        return await build_plan(request, optimize)

    @app.post("/v1/plan/periods")
    async def period_plan(request: PeriodPlanInput):
        return await build_plan(request, optimize_periods)

    @app.post("/v1/plan/rolling")
    def rolling(request: RollingPlanInput):
        """Preview the same register schedule as the running controller; never write it."""
        try:
            rows, meta = read_prices(request.prices)
            windows = rolling_schedule(rows, request.now, request.soc, request.live_riga.dict())
        except OSError as exc:
            raise HTTPException(503, "No price snapshot") from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        if windows is None:
            raise HTTPException(409, "No safe rolling schedule for these inputs")
        return {"kind": "rolling_preview", "executable": False, "now": request.now,
                "soc": request.soc, "schedule_riga": windows,
                "price_source": {k: v for k, v in meta.items() if k != "prices"}}

    return app


app = create_app()
