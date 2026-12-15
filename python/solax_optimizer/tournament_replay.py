"""Replay the same measured household across the five read-only HTTP endpoints."""
import argparse
from datetime import datetime, timedelta, timezone
from math import isfinite
import json
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

import httpx

from .periods import RIGA_WINTER_IMPORT
from .solax_control import _scheduled_windows
from .tournament import power_trace

METHODS = ("rolling", "simplex", "milp", "dynamic", "valleys")
RIGA = ZoneInfo("Europe/Riga")
QUARTER = timedelta(minutes=15)
EMPTY = {"charge": ["00:00", "00:00"], "discharge": ["00:00", "00:00"]}
INITIAL = {**EMPTY, "period2": {"enabled": False, **EMPTY}}


def load_rows(path):
    raw = json.loads(Path(path).read_text())
    rows, times, price_tail = [], [], False
    for r in raw:
        t = datetime.fromisoformat(r["start"])
        if t.utcoffset() is None:
            raise ValueError("Timestamps must be zoned")
        t = t.astimezone(timezone.utc)
        if t.minute % 15 or t.second or t.microsecond or (times and t-times[-1] != QUARTER):
            raise ValueError("History must be contiguous, in order and quarter-hour aligned")
        only_price = r.get("price_only") is True
        if price_tail and not only_price:
            raise ValueError("Price-only slots are permitted only as a trailing price tape")
        price_tail = only_price
        values = [r["spot_eur_mwh"], *( [0., 0.] if only_price else
                    [r["net_load_kwh"], r["pv_surplus_kwh"]])]
        if not all(map(isfinite, values)) or min(values[1:]) < 0 or min(values[1:]) > 1e-8:
            raise ValueError("Bad price/load or PV input")
        rate = RIGA_WINTER_IMPORT.import_rate(values[0])
        if rate < 0:
            raise ValueError("Negative all-in rates are not supported by the existing simplex endpoint")
        rows.append({**r, "start": t.isoformat(), "minutes": 15, "hours": .25, "import_eur_kwh": rate})
        times.append(t)
    return rows, times


def saved_mode(saved, t):
    for action, left, right in _scheduled_windows(saved, t, t+QUARTER, RIGA.key):
        if left <= t and t+QUARTER <= right:
            return action.upper()
    return "HOLD"


def forecast(next_rows, next_times, seen, now, first_seen):
    # Causal: previous three matching quarters; simple last-hour fallback with no matches.
    result = []
    for r, t in zip(next_rows, next_times, strict=True):
        history = [seen[t-timedelta(days=d)] for d in (1, 2, 3) if t-timedelta(days=d) in seen]
        if not history:
            history = [seen[now-h*QUARTER] for h in range(1,5) if now-h*QUARTER in seen] or [first_seen]
        estimate = median(x["net_load_kwh"]-x["pv_surplus_kwh"] for x in history)
        result.append(dict(start=r["start"], minutes=15, import_eur_kwh=r["import_eur_kwh"],
                           net_load_kwh=max(0., estimate), pv_surplus_kwh=max(0., -estimate)))
    return result


def compare_day(client, rows, times, a, b, cfg, checkpoint=None):
    """Update an optional per-policy checkpoint in place; None preserves the reset diagnostic."""
    carried = checkpoint is not None and bool(checkpoint)
    block_soc = checkpoint["anchor_soc"] if carried else rows[a]["soc"]
    cfg = {**cfg, "start_pct": block_soc, "end_pct": block_soc}
    if not cfg["min_pct"] <= cfg["start_pct"] <= cfg["max_pct"]:
        raise ValueError("Measured day-start SOC violates replay battery bounds")
    states = {name: {"soc": cfg["start_pct"], "pending": "HOLD", "last": "HOLD",
                     "registers": INITIAL, "grid_eur": 0., "wear_eur": 0., "peak_kwh": 0.,
                     "starts": 0, "api_errors": 0, "rejected_writes": 0, "milp_incumbents": 0} for name in METHODS}
    if carried:
        if checkpoint["next_start"] != times[a].isoformat():
            raise ValueError("Replay checkpoint does not meet the start of this block")
        for method in METHODS:
            states[method].update(checkpoint["states"][method])
    starts = {method: state["soc"] for method,state in states.items()}
    seen = {t: r for t,r in zip(times[:a],rows[:a],strict=True)}
    price_threshold = sorted(r["import_eur_kwh"] for r in rows[a:b])[3*(b-a)//4]
    eta = cfg["round_trip_efficiency"]**.5
    settlement_rates = [.20, .27, .35] # same EUR per stored kWh for all methods
    for i in range(a,b):
        now = times[i]
        wall = now.astimezone(RIGA)
        published_through = wall.date() + timedelta(days=(wall.hour,wall.minute) >= (14,30))
        stop = i
        while stop < min(i+192, len(rows)) and times[stop].astimezone(RIGA).date() <= published_through:
            stop += 1
        future = forecast(rows[i:stop], times[i:stop], seen, now, rows[a-1])
        actual = rows[i]
        for name, state in states.items():
            settings = {**cfg, "start_pct": state["soc"]}
            action = saved_mode(state["registers"], now) if name == "rolling" else state["pending"]
            request = {"battery": settings, "slots": future}
            if name == "rolling":
                request = dict(now=now.isoformat(), soc=state["soc"], live_riga=state["registers"],
                    prices=[dict(start=r["start"], end=(t+QUARTER).isoformat(),
                                 eur_mwh=r["spot_eur_mwh"])
                            for t,r in zip(times[i:stop], rows[i:stop], strict=True)])
            elif name == "simplex":
                # Existing relaxed endpoint is kept unmodified. Anchor last-slot target to be
                # reachable as the horizon naturally shortens; realization below uses measured load.
                h = .25 * len(future)
                cap = settings["capacity_kwh"]
                most_discharge = sum(min(r["net_load_kwh"], settings["discharge_kw"]*.25) for r in future)
                low = max(settings["min_pct"],state["soc"] - most_discharge/eta*100/cap)
                high = min(settings["max_pct"],state["soc"] + settings["charge_kw"]*h*eta*100/cap)
                request["battery"] = dict(settings, end_pct=max(low,min(cfg["end_pct"],high)))
            else:
                request.update(locked_modes=[action], initial_mode=state["last"])
            response = client.post("/v1/plan/"+name, json=request) if len(future) > 1 else None
            if response is None:
                if name != "rolling":
                    state["pending"] = "HOLD"
            elif response.is_success and name == "rolling":
                new = response.json()["schedule_riga"]
                # Match the controller's imminent/active safety principle: keep an already
                # executing quarter and don't overwrite a window covering the 5-minute lead.
                try:
                    if any(saved_mode(new, t) != saved_mode(state["registers"],t) for t in (now,)):
                        state["rejected_writes"] += 1
                    else:
                        state["registers"] = new
                except ValueError:
                    state["rejected_writes"] += 1
            elif response.is_success and len(future) > 1:
                result = response.json()
                plan = result["slots"][1]
                state["milp_incumbents"] += name == "milp" and result.get("solver_status") == "incumbent"
                if name == "simplex":
                    # LP cannot emit register windows. Project its next-slot signal to an
                    # actual permission; full charge/discharge clipping applies like every method.
                    state["pending"] = ("CHARGE" if plan["grid_charge_kwh"] > 1e-6 else
                                        "DISCHARGE" if plan["discharge_to_home_kwh"] > 1e-6 else "HOLD")
                else:
                    state["pending"] = plan["action"]
            elif not response.is_success:
                state["api_errors"] += 1
            elif name != "rolling":
                state["pending"] = "HOLD"
            result = power_trace([actual], settings, [action], state["last"])
            state["soc"], state["last"] = result["end_soc_pct"], action
            state["grid_eur"] += result["grid_eur"]
            state["wear_eur"] += result["wear_eur"]
            state["starts"] += result["mode_starts"]
            if actual["import_eur_kwh"] >= price_threshold:
                state["peak_kwh"] += result["slots"][0]["grid_import_kwh"]
        seen[now] = actual
    summary = {}
    for name,state in states.items():
        raw = state["grid_eur"] + state["wear_eur"]
        missing = (starts[name]-state["soc"])*cfg["capacity_kwh"]/100
        summary[name] = {k: v for k,v in state.items() if k not in ("pending","last","registers")}
        summary[name].update(raw_cost_eur=raw, start_soc_pct=starts[name],
                             settled_eur={str(rate):raw+rate*missing for rate in settlement_rates})
    if checkpoint is not None:
        checkpoint.update(anchor_soc=block_soc, block_start=checkpoint.get("block_start", times[a].isoformat()),
                          next_start=(times[b-1]+QUARTER).isoformat(),
                          states={name: {k: state[k] for k in ("soc","pending","last","registers")}
                                  for name,state in states.items()})
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history")
    parser.add_argument("--api", help="Optional base URL of a read-only experimental deployment")
    parser.add_argument("--day", action="append", help="Limit to specific Riga dates YYYY-MM-DD")
    parser.add_argument("--start-hour", type=int, choices=range(24), default=0,
                        metavar="HOUR", help="Local hour at the start of each report day")
    parser.add_argument("--out", required=True)
    parser.add_argument("--state-in", help="Private JSON checkpoint from the preceding window")
    parser.add_argument("--state-out", help="Enable continuous replay and write its ending checkpoint")
    args = parser.parse_args()
    if args.state_in and not args.state_out:
        parser.error("--state-in requires --state-out")
    rows,times = load_rows(args.history)
    cfg = dict(capacity_kwh=14., min_pct=10., max_pct=100., charge_kw=6.5,
               discharge_kw=5., round_trip_efficiency=.85, wear_eur_kwh=.03,
               switch_eur=.04, max_windows=2)
    result = {}
    continuation = (json.loads(Path(args.state_in).read_text()) if args.state_in
                    else {} if args.state_out else None)
    if args.state_in and continuation.get("settings") != cfg:
        parser.error("Replay settings do not match previous checkpoint")
    if args.api:
        session = httpx.Client(base_url=args.api, timeout=30.)
    else:
        from fastapi.testclient import TestClient
        from .api import create_app
        session = TestClient(create_app())
    with session as client:
        client.get("/healthz").raise_for_status()
        for a,t in enumerate(times):
            wall=t.astimezone(RIGA)
            if a == 0 or wall.hour != args.start_hour or wall.minute:
                continue
            date=str(wall.date())
            if args.day and date not in args.day:
                continue
            if continuation and continuation["next_start"] != t.isoformat():
                if args.state_in and not result:
                    continue
                raise SystemExit("Continuity interrupted; start a new block explicitly")
            if not continuation and "soc" not in rows[a]:
                continue
            end=wall+timedelta(days=1)
            n=int((end.astimezone(timezone.utc)-t)/QUARTER)
            b=a+n
            if b>len(times) or any(row.get("price_only") is True for row in rows[a:b]):
                continue
            result[date]=compare_day(client,rows,times,a,b,cfg,continuation)
            Path(args.out).write_text(json.dumps(result,indent=2)+"\n")
            if continuation is not None:
                continuation["settings"] = cfg
                Path(args.state_out).write_text(json.dumps(continuation,indent=2)+"\n")
    if not result:
        raise SystemExit("No complete locally dated days with measured starting SOC and prior observations")
    for name in sorted(METHODS, key=lambda n:sum(d[n]["settled_eur"]["0.27"] for d in result.values())):
        print(name, round(sum(d[name]["settled_eur"]["0.27"] for d in result.values()),2),
              "EUR / errors", sum(d[name]["api_errors"] for d in result.values()))


if __name__ == "__main__":
    main()
