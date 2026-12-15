from dataclasses import fields
from datetime import datetime, timedelta
from pathlib import Path
import os
from typing import Tuple

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, Response, JSONResponse
from pydantic import BaseModel, Field, constr, validator

from .optimizer import Battery, Price, UTC, optimize, optimize_periods
from .rolling import rolling_schedule
from .periods import RIGA_WINTER_IMPORT
from .simplex import optimize as optimize_simplex
from .service import PriceStore
from .tournament import plan as tournament_plan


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



class SimplexBatteryInput(BaseModel):
    capacity_kwh: float = Field(14, gt=0, le=1000)
    min_pct: float = Field(10, ge=0, lt=100)
    max_pct: float = Field(100, gt=0, le=100)
    start_pct: float = Field(ge=0, le=100)
    end_pct: float = Field(ge=0, le=100)
    charge_kw: float = Field(6.5, ge=0, le=1000)
    discharge_kw: float = Field(5, ge=0, le=1000)
    round_trip_efficiency: float = Field(.85, gt=0, le=1)
    wear_eur_kwh: float = Field(.03, ge=0, le=100)


class SimplexSlotInput(BaseModel):
    start: datetime
    minutes: int = 5
    net_load_kwh: float = Field(ge=0, le=1000)
    pv_surplus_kwh: float = Field(0, ge=0, le=1000)
    import_eur_kwh: float | None = Field(None, ge=0, le=1000)

    @validator("start")
    def require_offset(cls, stamp):
        if stamp.utcoffset() is None:
            raise ValueError("start must include a timezone offset")
        return stamp

    @validator("minutes")
    def supported_resolution(cls, value):
        if value not in (5, 15):
            raise ValueError("minutes must be 5 or 15")
        return value


class SimplexPlanInput(BaseModel):
    battery: SimplexBatteryInput
    slots: list[SimplexSlotInput] = Field(min_items=1, max_items=576)



class TournamentBatteryInput(SimplexBatteryInput):
    switch_eur: float = Field(.04, ge=0, le=10)
    max_windows: int = Field(2, ge=1, le=2)


class TournamentPlanInput(SimplexPlanInput):
    battery: TournamentBatteryInput
    slots: list[SimplexSlotInput] = Field(min_items=1, max_items=192)
    initial_mode: str = "HOLD"
    locked_modes: list[str] = Field(default_factory=list, max_items=96)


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

    def read_slot_rows(request):
        rows = []
        previous_end = None
        explicit = request.slots[0].import_eur_kwh is not None
        snapshot = {}
        if not explicit:
            try:
                price_rows, _ = store.read()
                snapshot = {p.start.astimezone(UTC): p for p in price_rows}
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise HTTPException(503, "No valid price snapshot") from exc
        for slot in request.slots:
            t = slot.start.astimezone(UTC)
            end = t + timedelta(minutes=slot.minutes)
            if t.minute % slot.minutes or t.second or t.microsecond or (
                    previous_end is not None and previous_end != t):
                raise HTTPException(422, "Slots must be aligned, ordered, and contiguous")
            if (slot.import_eur_kwh is not None) != explicit:
                raise HTTPException(422, "Supply the import rate for every slot or omit it for every slot")
            rate = slot.import_eur_kwh
            if rate is None:
                p = snapshot.get(t.replace(minute=t.minute//15*15))
                if p is None or end > p.end.astimezone(UTC):
                    raise HTTPException(422, "No published price for a requested slot")
                rate = RIGA_WINTER_IMPORT.import_rate(p.eur_mwh)
            rows.append(dict(start=slot.start.isoformat(), hours=slot.minutes/60,
                             import_eur_kwh=rate, net_load_kwh=slot.net_load_kwh,
                             pv_surplus_kwh=slot.pv_surplus_kwh))
            previous_end = end
        if previous_end - request.slots[0].start.astimezone(UTC) > timedelta(hours=48):
            raise HTTPException(422, "At most 48 hours")
        return rows, explicit

    @app.post("/v1/plan/simplex")
    def simplex(request: SimplexPlanInput):
        """Estimate costs from supplied load without changing the inverter or its schedule."""
        rows, explicit = read_slot_rows(request)
        try:
            result = optimize_simplex(rows, request.battery.dict())
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"kind": "simplex_benchmark", "executable": False, "solver": "highs-ds",
                "price_source": "request" if explicit else "gordpool_snapshot",
                "assumptions": ["Load supplied by the caller", "No discharge to grid",
                                "SolaX rolling register limits are not modeled"], **result}

    def experiment(kind: str, request: TournamentPlanInput):
        rows, explicit = read_slot_rows(request)
        try:
            if not all(s.start.minute % 15 == 0 and s.minutes == 15 for s in request.slots):
                raise ValueError("Experimental planners require whole 15-minute slots")
            result = tournament_plan(kind, rows, request.battery.dict(),
                                     request.locked_modes, request.initial_mode)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"price_source": "request" if explicit else "gordpool_snapshot", **result}

    @app.post("/v1/plan/milp")
    def milp(request: TournamentPlanInput):
        """Experimental timer-aware mixed-integer schedule. Does not write to SolaX."""
        return experiment("milp", request)

    @app.post("/v1/plan/dynamic")
    def dynamic(request: TournamentPlanInput):
        """Experimental timer-aware dynamic program. Does not write to SolaX."""
        return experiment("dynamic", request)

    @app.post("/v1/plan/valleys")
    def valleys(request: TournamentPlanInput):
        """Experimental contiguous valley/peak schedule. Does not write to SolaX."""
        return experiment("valleys", request)

    return app


app = create_app()
