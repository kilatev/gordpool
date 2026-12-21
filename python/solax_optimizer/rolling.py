"""Plan ahead, programming only the nearest windows a daily timer can represent."""
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .optimizer import Battery, QUARTER, optimize_periods, utc, validate_prices
from .periods import PeriodLimits, RIGA_WINTER_IMPORT
from .solax_control import _scheduled_windows

WRITE_LEAD = timedelta(minutes=5)
EMPTY = ("00:00", "00:00")
# Observed SolaX input is up to about 6.5 kW over a charge slot.
LIMITS = PeriodLimits(horizon_hours=48, max_grid_charge_kw=6.5,
                      import_tariff=RIGA_WINTER_IMPORT, rolling=True)
BATTERY = Battery(max_charge_kw=LIMITS.max_grid_charge_kw)


def published_slots(rows, now):
    """Use only the contiguous published curve starting at the first writable slot."""
    earliest = utc(now) + WRITE_LEAD
    slots = sorted((p for p in rows if utc(p.start) > earliest), key=lambda p: utc(p.start))
    if not slots or utc(slots[0].start) > earliest + QUARTER:
        return None
    contiguous = [slots[0]]
    for slot in slots[1:]:
        if utc(slot.start) != utc(contiguous[-1].end):
            break
        contiguous.append(slot)
    # Validate granularity even though we deliberately stop at the first gap.
    return validate_prices(contiguous)


def rolling_plan(rows, now, soc):
    prices = published_slots(rows, now)
    if not prices:
        return None
    battery = replace(BATTERY, initial_soc_percent=soc, stored_energy_value_eur_kwh=0)
    return optimize_periods(prices, battery, prices[0].start, LIMITS)


def rolling_schedule(rows, now, soc, live_riga, timezone="Europe/Riga", *, planner=rolling_plan):
    """Build two register pairs per action; keep unchanged pairs in place."""
    plan = planner(rows, now, soc)
    if plan is None:
        return None
    now = utc(now)
    zone = ZoneInfo(timezone)
    # Hour/minute registers repeat every day. Never install a window intended
    # for its second occurrence, or one whose wall time would run early.
    end = now + timedelta(hours=24)
    through = end.replace(minute=end.minute // 15 * 15, second=0, microsecond=0)
    wanted = {"charge": [], "discharge": []}
    expected = []
    for window in plan["windows"]:
        action = window["action"].lower()
        if action not in wanted or len(wanted[action]) == 2:
            continue
        left, right = map(datetime.fromisoformat,
                          (window["start"], window["end"]))
        if left >= end:
            break
        right = min(right, through)
        if left >= right:
            continue
        wanted[action].append(tuple(t.astimezone(zone).strftime("%H:%M") for t in (left, right)))
        expected.append((action, left, right))

    target = {}
    second = {}
    for action, windows in wanted.items():
        saved = [tuple(live_riga[action]), (tuple(live_riga["period2"][action])
                 if live_riga["period2"]["enabled"] else EMPTY)]
        pairs = [w if w in windows else None for w in saved]
        pending = iter(w for w in windows if w not in pairs)
        first, later = (w if w is not None else next(pending, EMPTY) for w in pairs)
        target[action], second[action] = list(first), list(later)
    target["period2"] = {"enabled": any(tuple(w) != EMPTY for w in second.values()), **second}
    try:
        actual = _scheduled_windows(target, now, end, zone.key)
    except ValueError:  # an ambiguous/missing wall time near a DST change
        return None
    return target if actual == sorted(expected, key=lambda w: w[1]) else None
