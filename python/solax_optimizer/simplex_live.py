"""Use the dual-simplex plan in the existing two-window SolaX writer."""
from itertools import groupby
from pathlib import Path
from zoneinfo import ZoneInfo
import json

from .rolling import LIMITS, published_slots
from .simplex import optimize

CAPACITY, CHARGE, DISCHARGE, RTE, WEAR = 14., 6.5, 5., .85, .03
FLOOR = 10.
ZONE = ZoneInfo("Europe/Riga")
PROFILE = Path(__file__).with_name("simplex_load_profile.json")


def simplex_plan(rows, now, soc, sample=None):
    prices = published_slots(rows, now)
    if not prices:
        return None
    tariff = LIMITS.import_tariff
    rates = [tariff.import_rate(p.eur_mwh) for p in prices]
    if min(rates) < 0:
        return None  # The existing simplex does not support negative all-in tariffs.
    profile = json.loads(PROFILE.read_text())
    enabled = [False]*len(rates)
    later_max = 0.
    for i in reversed(range(len(rates))):
        enabled[i] = rates[i]/RTE + WEAR + tariff.minimum_margin_eur_kwh < later_max
        later_max = max(later_max, rates[i])
    # A cheap valley must justify recharging against a later expensive slot,
    # even after losses and wear; the lowest quarter is the initial cheap band.
    cutoff = sorted(rates)[(len(rates)-1)//4]
    # Value the terminal stock against the full already-published curve, not
    # only the shrinking writable horizon. Otherwise the end of cheap overnight
    # hours artificially raises the opportunity cost of discharging at a peak.
    day_start = now.astimezone(ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    reference_rates = sorted(tariff.import_rate(p.eur_mwh) for p in rows
                             if day_start <= p.start <= prices[-1].start)
    reference_cutoff = max(0., reference_rates[(len(reference_rates)-1)//4]) if reference_rates else cutoff
    candidates = []
    for cheap, indexes in groupby(range(len(rates)), lambda i: enabled[i] and rates[i] <= cutoff):
        group = list(indexes)
        if cheap:
            reachable = min(100., soc + len(group)*CHARGE*.25*RTE**.5/CAPACITY*100)
            candidates.append((reachable, -group[-1], group))
    floors, selected = {}, []
    if candidates:
        target, _, selected = max(candidates)
        floors[selected[-1]] = target
        if soc < 100:
            for i in range(selected[0]):
                enabled[i] = False
        if soc < FLOOR <= target:
            floors.update({i: FLOOR for i in range(selected[-1]+1, len(prices))})
    # Until a below-reserve battery can be charged, allow holding but never discharge it.
    load = [profile[p.start.astimezone(ZONE).strftime("%H:%M")] if soc >= FLOOR or
            (selected and i > selected[-1] and target >= FLOOR) else 0.
            for i,p in enumerate(prices)]
    slots = [dict(start=p.start.isoformat(), hours=.25, import_eur_kwh=rate,
                  net_load_kwh=use, pv_surplus_kwh=0.)
             for p,rate,use in zip(prices,rates,load,strict=True)]
    result = optimize(slots, dict(capacity_kwh=CAPACITY, min_pct=min(FLOOR,soc),
                     max_pct=100., start_pct=soc, end_pct=None, charge_kw=CHARGE,
                     discharge_kw=DISCHARGE, round_trip_efficiency=RTE,
                     wear_eur_kwh=WEAR), charge_enabled=enabled, soc_floor=floors,
                     terminal_value=reference_cutoff/RTE**.5)
    actions = ["CHARGE" if x["grid_charge_kwh"] > 1e-5 else
               "DISCHARGE" if x["discharge_to_home_kwh"] > 1e-5 else "HOLD"
               for x in result["slots"]]
    if selected and soc < 100:
        # Keep the cheap refill contiguous: charge permission stays on through
        # the valley, so the real inverter can cover forecast/C-rate error.
        for i in selected:
            actions[i] = "CHARGE"
    windows = []
    for action, indexes in groupby(range(len(actions)), actions.__getitem__):
        group = list(indexes)
        if action != "HOLD":
            windows.append(dict(action=action, start=prices[group[0]].start.isoformat(),
                                end=prices[group[-1]].end.isoformat()))
    if sample is not None and selected:
        sample["cheap_refill"] = {"start": prices[selected[0]].start.isoformat(),
                                  "end": prices[selected[-1]].end.isoformat(),
                                  "target_percent": round(target, 1)}
    return {"windows": windows}
