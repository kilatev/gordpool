"""Apply the optimizer's best contiguous charge and discharge windows to SolaX."""
import html
import logging
import os
import subprocess
import sys
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from math import sqrt
from pathlib import Path
from zoneinfo import ZoneInfo

from .optimizer import Battery, UTC, optimize_periods
from .periods import PeriodLimits
from .solax_soc import read_soc
from .solax_charge import read_periods


def best_periods(plan, timezone="Europe/Riga", period_number=1):
    if period_number not in (1, 2):
        raise ValueError("Period number must be 1 or 2")
    zone = ZoneInfo(timezone)
    def period(action):
        windows = sorted((w for w in plan["windows"] if w["action"] == action), key=lambda w: w["start"])
        if len(windows) > 2:
            raise ValueError("SolaX supports at most two windows per action")
        window = windows[period_number - 1] if len(windows) >= period_number else None
        if not window:
            return ("00:00", "00:00")
        return tuple(datetime.fromisoformat(window[key]).astimezone(zone).strftime("%H:%M")
                     for key in ("start", "end"))

    return period("CHARGE"), period("DISCHARGE")


def record(message):
    logging.info(message)
    report = Path("state/report.html")
    if report.exists():
        stamp = datetime.now(ZoneInfo("Europe/Riga")).strftime("%Y-%m-%d %H:%M:%S %Z")
        entry = f"<article><time>{stamp}</time><p>{html.escape(message)}</p></article>\n"
        try:
            content = report.read_text()
            position = content.rfind("</html>")
            report.write_text(content[:position] + entry + content[position:])
        except OSError:
            logging.exception("Could not append to state/report.html")


def _local_time(day: date, value: str, zone: ZoneInfo) -> datetime:
    wall_time = datetime.combine(day, time.fromisoformat(value))
    candidates = {}
    for fold in (0, 1):
        candidate = wall_time.replace(tzinfo=zone, fold=fold)
        utc = candidate.astimezone(UTC)
        if utc.astimezone(zone).replace(tzinfo=None) == wall_time:
            candidates[utc] = candidate
    if len(candidates) != 1:
        raise ValueError(f"Saved SolaX time {value} is ambiguous or invalid in {zone.key}")
    return next(iter(candidates.values()))


def _scheduled_windows(periods, start: datetime, end: datetime, timezone: str):
    zone = ZoneInfo(timezone)
    first = start.astimezone(zone).date() - timedelta(days=1)
    last = end.astimezone(zone).date() + timedelta(days=1)
    windows, day = [], first
    saved = [periods]
    if periods.get("period2", {}).get("enabled", False):
        saved.append(periods["period2"])
    while day <= last:
        for action, (start_time, end_time) in ((action, period[action])
                for period in saved for action in ("charge", "discharge")):
            if start_time == end_time:
                continue
            local_start = _local_time(day, start_time, zone)
            local_end_day = day + timedelta(days=end_time < start_time)
            local_end = _local_time(local_end_day, end_time, zone)
            window_start, window_end = local_start.astimezone(UTC), local_end.astimezone(UTC)
            if window_end > start and window_start < end:
                windows.append((action, window_start, window_end))
        day += timedelta(days=1)
    windows.sort(key=lambda item: item[1])
    for previous, current in zip(windows, windows[1:]):
        if previous[2] > current[1]:
            raise ValueError("Saved SolaX charge/discharge windows overlap")
    return windows


def forecast_soc(measured_soc: float, periods, start: datetime, end: datetime,
                 battery: Battery, timezone="Europe/Riga"):
    """Project the measured SOC through saved windows before a new window starts."""
    if not start.tzinfo or not end.tzinfo or not 0 <= measured_soc <= 100:
        raise ValueError("Forecast requires a zoned time range and SOC in [0, 100]")
    if end <= start:
        return measured_soc, []
    windows = _scheduled_windows(periods, start, end, timezone)
    boundaries = {start.astimezone(UTC), end.astimezone(UTC)}
    for _, window_start, window_end in windows:
        boundaries.add(max(window_start, start.astimezone(UTC)))
        boundaries.add(min(window_end, end.astimezone(UTC)))
    boundaries = sorted(boundaries)
    soc = measured_soc
    eta = sqrt(battery.round_trip_efficiency)
    rates = {"charge": min(battery.max_charge_kw, 6 * eta),
             "discharge": battery.max_discharge_kw}
    for left, right in zip(boundaries, boundaries[1:]):
        if right <= left:
            continue
        active = [action for action, window_start, window_end in windows
                  if window_start <= left and window_end >= right]
        if len(active) > 1:
            raise ValueError("Cannot forecast overlapping SolaX charge/discharge periods")
        if active:
            hours = (right - left).total_seconds() / 3600
            delta = rates[active[0]] * hours * 100 / battery.capacity_kwh
            soc += delta if active[0] == "charge" else -delta
            soc = min(100, max(0, soc))
    considered = [{"action": action, "start": max(window_start, start.astimezone(UTC)).isoformat(),
                  "end": min(window_end, end.astimezone(UTC)).isoformat()}
                 for action, window_start, window_end in windows]
    return soc, considered


def plan_from_forecast(rows, soc, periods, now, timezone="Europe/Riga"):
    battery = Battery()
    # Consider both periods even if the device currently has Period2 disabled.
    # The optimizer's tie-break favours fewer windows when the economics tie.
    limits = PeriodLimits(max_charge_windows=2, max_discharge_windows=2)
    plan_now = now
    forecast, considered = soc, []
    for _ in range(96):
        forecast, considered = forecast_soc(soc, periods, now, plan_now, battery, timezone)
        plan = optimize_periods(rows, replace(battery, initial_soc_percent=forecast), plan_now, limits)
        actions = sorted((w for w in plan["windows"] if w["action"] in ("CHARGE", "DISCHARGE")),
                         key=lambda w: w["start"])
        if not actions:
            break
        next_start = datetime.fromisoformat(actions[0]["start"]).astimezone(UTC)
        if next_start <= plan_now:
            break
        # Existing SolaX periods remain the best available forecast until this
        # first new action; recalculate the remaining horizon from its SOC.
        plan_now = next_start
    else:
        raise ValueError("SOC forecast did not converge to the next planned window")

    plan["soc_forecast"] = {
        "measured_soc_percent": soc,
        "projected_soc_percent": forecast,
        "at": plan_now.isoformat(),
        "saved_periods": periods,
        "considered_periods": considered,
        "power_assumption": "Battery charge/discharge limits; actual power may be lower",
    }
    return plan


def apply_best_plan(rows, serial, cdp_url="http://127.0.0.1:9222", timezone="Europe/Riga"):
    now = datetime.now(UTC)
    try:
        soc = read_soc(cdp_url, serial)
        periods = read_periods(cdp_url, serial)
        plan = plan_from_forecast(rows, soc, periods, now, timezone)
    except Exception as error:
        record(f"Plan skipped: could not read SOC/schedule or calculate forecast ({type(error).__name__})")
        raise
    forecast = plan["soc_forecast"]
    at = datetime.fromisoformat(forecast["at"]).astimezone(ZoneInfo(timezone))
    record(f"SOC forecast: measured {forecast['measured_soc_percent']:.1f}%, "
           f"projected {forecast['projected_soc_percent']:.1f}% at {at:%Y-%m-%d %H:%M %Z}; "
           f"saved periods considered={forecast['considered_periods']}; "
           f"all saved periods={periods}; {forecast['power_assumption']}")
    charge, discharge = best_periods(plan, timezone)
    second = best_periods(plan, timezone, 2)
    second_enabled = any(start != end for start, end in second)
    record("Period2: Enable — optimizer selected a second economic window" if second_enabled
           else "Period2: Disable and clear — no second economic window selected")
    for window in plan["windows"]:
        slots = [s for s in plan["slots"] if s["start"] >= window["start"] and s["end"] <= window["end"]]
        prices = [s["price_eur_mwh"] for s in slots]
        local_start = datetime.fromisoformat(window["start"]).astimezone(ZoneInfo(timezone))
        local_end = datetime.fromisoformat(window["end"]).astimezone(ZoneInfo(timezone))
        slot_prices = ", ".join(
            f"{datetime.fromisoformat(s['start']).astimezone(ZoneInfo(timezone)):%H:%M}="
            f"{s['price_eur_mwh']:.2f}"
            for s in slots
        )
        record(f"Plan {window['action']}: {local_start:%Y-%m-%d %H:%M}–{local_end:%Y-%m-%d %H:%M} {timezone}; "
               f"price EUR/MWh min/avg/max={min(prices):.2f}/{sum(prices)/len(prices):.2f}/{max(prices):.2f}; "
               f"SOC {window['soc_start_percent']}%→{window['soc_end_percent']}%; "
               f"slot prices={slot_prices}")
    record(f"Applying SolaX schedule for {serial}: charge {charge[0]}–{charge[1]}, "
           f"discharge {discharge[0]}–{discharge[1]}")
    requested = [dict(charge=charge, discharge=discharge),
                 dict(charge=second[0], discharge=second[1])]
    # Validate combined daily windows before the first write.
    combined = {**requested[0], "period2": {"enabled": second_enabled, **requested[1]}}
    _scheduled_windows(combined, now, now + timedelta(hours=24), timezone)
    for number, target in enumerate(requested, 1):
        c, d = target["charge"], target["discharge"]
        command = [sys.executable, "-m", "solax_optimizer.solax_charge",
                   "--login", "--cdp-url", cdp_url, "--serial", serial, "--period", str(number),
                   "--start", c[0], "--end", c[1],
                   "--discharge-start", d[0], "--discharge-end", d[1]]
        record(f"Applying SolaX period {number}: charge {c}, discharge {d}")
        subprocess.run(command, cwd=Path(__file__).resolve().parents[1], check=True, timeout=180)
    actual = read_periods(cdp_url, serial)
    for number, target in enumerate(requested, 1):
        saved = actual if number == 1 else actual["period2"]
        if number == 2 and saved["enabled"] != second_enabled:
            raise RuntimeError("Period2 Function differs from requested state")
        if any(tuple(saved[action]) != tuple(target[action]) for action in ("charge", "discharge")):
            raise RuntimeError(f"Period {number} final readback differs from requested schedule")
    record(f"SolaX schedule verified for {serial}: charge {charge[0]}–{charge[1]}, "
           f"discharge {discharge[0]}–{discharge[1]}")
    return plan, charge, discharge


def configured():
    if os.getenv("SOLAX_CONTROL_ENABLED") != "1":
        return None
    serial = os.getenv("SOLAX_SERIAL")
    if not serial:
        raise ValueError("SOLAX_SERIAL is required when SOLAX_CONTROL_ENABLED=1")
    timezone = os.getenv("SOLAX_TIMEZONE", "Europe/Riga")
    ZoneInfo(timezone)
    return serial, os.getenv("SOLAX_CDP_URL", "http://127.0.0.1:9222"), timezone
