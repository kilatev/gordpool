"""One-day local Gordpool controller. Report-only service stays untouched."""
import argparse
import asyncio
import fcntl
import json
import logging
import os
import re
import subprocess
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from solax_optimizer.optimizer import Battery, optimize_periods
from solax_optimizer.periods import PeriodLimits, RIGA_WINTER_IMPORT
from solax_optimizer.service import PriceStore
from solax_optimizer.solax_charge import open_user_settings, apply_period, read_periods
from solax_optimizer.solax_control import best_periods, _scheduled_windows
from solax_optimizer.solax_soc import read_soc

ZONE = ZoneInfo("Europe/Riga")
START = datetime(2026, 12, 6, tzinfo=ZONE)
END = datetime(2026, 12, 7, tzinfo=ZONE)
CDP = "http://127.0.0.1:39222"
STATE = Path("pilot-state.json")
PAUSE = Path("PAUSE_NEW_WRITES")
EMPTY = ("00:00", "00:00")
ACTIONS = ("charge", "discharge")

def normalized(p):
    p2 = p["period2"]
    return {**{k: list(p[k]) for k in ACTIONS},
            "period2": {"enabled": p2["enabled"],
                        **{k: list(p2[k]) for k in ACTIONS}}}

def restorable(p):
    p2 = p["period2"]
    return (any(tuple(p2[k]) != EMPTY for k in ACTIONS)
            if p2["enabled"] else all(tuple(p2[k]) == EMPTY for k in ACTIONS))

def active(p, now, seconds=0):
    hhmm = now.astimezone(ZONE).strftime("%H:%M")
    def at(tm):
        for period in (p, p["period2"]):
            if period is p["period2"] and not period["enabled"]:
                continue
            for key in ACTIONS:
                a, b = period[key]
                if a < b and a <= tm < b or a > b and (tm >= a or tm < b):
                    return True
        return False
    return at(hhmm) or any(at((now + timedelta(seconds=i)).astimezone(ZONE).strftime("%H:%M"))
                            for i in range(60, seconds + 1, 60))

def dormant_window_active(live, now):
    if live["period2"]["enabled"]:
        return False
    return active({"charge": EMPTY, "discharge": EMPTY,
                   "period2": {**live["period2"], "enabled": True}}, now, 300)

def read_saved(serial):
    return normalized(read_periods(CDP, serial))

def persist(s):
    tmp = STATE.with_suffix(".tmp")
    with tmp.open("w") as f:
        json.dump(s, f)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(STATE)

def write_saved(serial, expected, target):
    from playwright.sync_api import sync_playwright
    if read_saved(serial) != expected:
        raise RuntimeError("unexpected external schedule change")
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP, timeout=15000)
        page = open_user_settings(browser, serial)
        for n, period, old in ((1, target, expected), (2, target["period2"], expected["period2"])):
            if all(period[k] == old[k] for k in ACTIONS) and (n == 1 or period["enabled"] == old["enabled"]):
                continue
            if n == 2 and period["enabled"] and dormant_window_active(expected, datetime.now(ZONE)):
                raise RuntimeError("Old Period 2 window became active or imminent")
            apply_period(page, serial, *period["charge"], *period["discharge"], period_number=n)
    if read_saved(serial) != target:
        raise RuntimeError("final SolaX readback does not match")

def proposal(rows, now, soc):
    # Leave enough lead time to write and verify both periods; never install
    # a window that extends past the local test day.
    earliest = now + timedelta(minutes=5)
    earliest = next((p.start for p in rows if p.start >= earliest), END)
    selected = [p for p in rows if p.start >= earliest and p.end <= END]
    if not selected or earliest >= END:
        return None
    battery = replace(Battery(), initial_soc_percent=soc, stored_energy_value_eur_kwh=0)
    plan = optimize_periods(selected, battery, earliest, PeriodLimits(import_tariff=RIGA_WINTER_IMPORT))
    (c1,d1),(c2,d2)=best_periods(plan, ZONE.key, 1),best_periods(plan, ZONE.key, 2)
    target = normalized({"charge":c1,"discharge":d1,"period2":{
        "enabled": c2 != EMPTY or d2 != EMPTY, "charge":c2,"discharge":d2}})
    _scheduled_windows(target, now, END, ZONE.key)
    return target

def pause(reason):
    try:
        with PAUSE.open("x") as f:
            print(reason, file=f)
        logging.error("Gordpool paused new schedule writes: %s", reason)
    except FileExistsError:
        pass

def known_partial(live, previous, target):
    return target is not None and (
        {k: live[k] for k in ACTIONS} in
        [{k: p[k] for k in ACTIONS} for p in (previous, target)]
        and live["period2"] in (previous["period2"], target["period2"])
    )

def restore(serial, s, allow_partial=False):
    if Path("NO_AUTOMATIC_ROLLBACK").is_file():
        logging.info("No restore: automatic rollback cancelled at owner request")
        return False
    live = read_saved(serial)
    if live == s["original"]:
        logging.info("Restored: original schedule already matches")
    elif live != s.get("last") and not (
        allow_partial and known_partial(live, s["last"], s.get("pending_target"))
    ):
        logging.error("Restore blocked: detected a schedule edited outside Gordpool")
        return False
    else:
        write_saved(serial, live, s["original"])
        logging.info("Restored: original schedule verified")
    s.pop("pending_target", None)
    s.update(restored=True, pending=False)
    persist(s)
    return True

def tick(serial, armed, preflight):
    now = datetime.now(ZONE)
    s = json.loads(STATE.read_text()) if armed and STATE.exists() else None
    if not preflight and now >= END:
        if s and not s.get("restored"):
            return 0 if restore(serial, s, allow_partial=s.get("pending", False)) else 1
        return 0
    if not preflight and now < START:
        logging.info("No change: outside test day")
        return 0
    if s and s.get("pending"):
        pause("unverified write from previous tick")
        logging.error("Unverified write from previous tick; attempting guarded restore")
        return 0 if restore(serial, s, allow_partial=True) else 1
    if s and s.get("restored"):
        return 0

    if armed and PAUSE.exists():
        logging.info("No new write: watchdog pause is latched")
        return 0

    # Existing read_soc handles sign-in through the local session; no secrets
    # are emitted by this wrapper.
    soc = read_soc(CDP, serial)
    live = read_saved(serial)
    logging.info("Readback: SOC=%s%%; windows=%s", soc, live)
    if not Path("NO_AUTOMATIC_ROLLBACK").is_file() and not restorable(live):
        logging.error("Cannot exactly restore this Period 2 combination; no write")
        return 1
    if preflight:
        logging.info("Preflight passed; no write")
        return 0
    if s and live != s["last"]:
        pause("schedule changed outside Gordpool")
        logging.error("No change: detected an external schedule edit")
        return 1
    now = datetime.now(ZONE)
    if active(live, now, 300):
        logging.info("No change: active or imminent saved window")
        return 0
    if s and s.get("last_write") and datetime.now(timezone.utc) - datetime.fromisoformat(s["last_write"]) < timedelta(minutes=15):
        logging.info("No change: 15-minute cooldown")
        return 0
    store = PriceStore(Path("prices.json"))
    asyncio.run(store.refresh())
    rows, _ = store.read()
    now = datetime.now(ZONE)
    if not START <= now < END - timedelta(minutes=10) or active(live, now, 300):
        logging.info("No change: too close to a saved window or the end of the pilot")
        return 0
    target = proposal(rows, now, soc)
    if target is not None and not live["period2"]["enabled"]:
        if not target["period2"]["enabled"]:
            # The stored times are irrelevant while disabled; leave them alone.
            target["period2"] = live["period2"]
        elif dormant_window_active(live, datetime.now(ZONE)):
            logging.info("No change: enabling Period 2 would activate an old window")
            return 0
    if target is None or target == live:
        logging.info("No change: no better windows, or same target")
        return 0
    logging.info("Proposed windows=%s", target)
    if not armed:
        logging.info("Dry run: no write")
        return 0

    s = s or {"original": live, "last": live}
    s.update(pending=True, pending_target=target)
    persist(s)
    try:
        write_saved(serial, live, target)
    except Exception as exc:
        pause("write or readback failed")
        logging.error("Write/readback failed (%s)", type(exc).__name__)
        if not Path("NO_AUTOMATIC_ROLLBACK").is_file():
            logging.info("Attempting immediate restore")
            restore(serial, s, allow_partial=True)
        return 1
    s.pop("pending_target", None)
    s.update(last=target, last_write=datetime.now(timezone.utc).isoformat(), pending=False)
    persist(s)
    logging.info("Verified new windows; next review no sooner than %s", (datetime.now(ZONE)+timedelta(minutes=15)).isoformat())
    return 0

def watchdog():
    if not START <= datetime.now(ZONE) < END or PAUSE.exists():
        return 0
    deadline = time.monotonic() + 248  # Pilot's own systemd timeout is 240 s.
    while time.monotonic() < deadline:
        with Path("pilot.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass  # The pilot may still be verifying its write.
            else:
                try:
                    output = subprocess.check_output(
                        ["systemctl", "--user", "show", "gordpool-pilot.service",
                         "-p", "ActiveState", "-p", "Result"], text=True, timeout=5)
                    status = dict(line.split("=", 1) for line in output.splitlines())
                    active = status["ActiveState"]
                    result = status["Result"]
                    if active not in ("activating", "active", "deactivating", "reloading"):
                        state = json.loads(STATE.read_text())
                        if state.get("pending") is not False or not all(k in state for k in ("original", "last")):
                            pause("unverified SolaX write or incomplete controller state")
                        elif active == "failed" or result != "success":
                            pause("Gordpool run failed: " + result)
                        else:
                            logging.info("Watchdog: last run and saved state OK")
                        return 0
                except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                    pause("could not verify Gordpool status: " + type(exc).__name__)
                    return 1
        time.sleep(2)
    pause("Gordpool still busy beyond the verification deadline")
    return 1

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--watchdog", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.watchdog:
        return watchdog()
    serial = os.environ.get("SOLAX_SERIAL", "")
    if not re.fullmatch(r"[A-Z0-9]+", serial):
        raise SystemExit("Expected inverter serial is not configured")
    try:
        with Path("pilot.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return tick(serial, Path("ENABLE_LIVE_2026-12-06").is_file() and not args.preflight, args.preflight)
    except Exception as exc:
        logging.error("Gordpool check failed (%s); see outcomes above", type(exc).__name__)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
