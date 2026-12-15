"""Experimental, read-only SolaX dispatch: model timed permissions, not arbitrary watts."""
from math import isfinite, sqrt
from statistics import median

import numpy as np

MODES = ("HOLD", "CHARGE", "DISCHARGE")
WRITABLE = 96  # SolaX registers repeat daily; later opportunities only inform the plan.


def limits(cfg):
    cap = cfg["capacity_kwh"]
    return cap, cap * cfg["min_pct"] / 100, cap * cfg["max_pct"] / 100, sqrt(cfg["round_trip_efficiency"])


def transition(energy, row, cfg, mode):
    _, lo, hi, eta = limits(cfg)
    min_of, max_of = (np.minimum, np.maximum) if isinstance(energy, np.ndarray) else (min, max)
    headroom = max_of(0, hi - energy) / eta
    duration = row["hours"]
    pv = min_of(min(row["pv_surplus_kwh"], cfg["charge_kw"] * duration), headroom)
    if mode == "DISCHARGE":
        pv = 0.
    charge = (min_of(cfg["charge_kw"] * duration - pv, headroom - pv)
              if mode == "CHARGE" else 0.)
    delivery = (min_of(min(row["net_load_kwh"], cfg["discharge_kw"] * duration),
                           max_of(0, energy - lo) * eta)
                if mode == "DISCHARGE" else 0.)
    new_energy = energy + (charge + pv) * eta - delivery / eta
    imported = row["net_load_kwh"] + charge - delivery
    wear = delivery * cfg["wear_eur_kwh"]
    return new_energy, charge, pv, delivery, imported, wear


def power_trace(rows, cfg, modes, initial_mode="HOLD"):
    cap, _, _, _ = limits(cfg)
    energy = cap * cfg["start_pct"] / 100
    slots, grid, wear, starts = [], 0., 0., 0
    for row, mode in zip(rows, modes, strict=True):
        energy, charge, pv, discharge, imported, spent = transition(energy, row, cfg, mode)
        grid += imported * row["import_eur_kwh"]
        wear += spent
        starts += mode != "HOLD" and mode != initial_mode
        initial_mode = mode
        slots.append(dict(start=row["start"], action=mode, grid_charge_kwh=float(charge),
                          pv_charge_kwh=float(pv), discharge_to_home_kwh=float(discharge),
                          grid_import_kwh=float(imported), end_soc_pct=float(energy / cap * 100)))
    return dict(slots=slots, grid_eur=float(grid), wear_eur=float(wear),
                cost_eur=float(grid + wear), mode_starts=int(starts),
                end_soc_pct=float(energy / cap * 100))


def terminal_rate(rows, cfg):
    return cfg.get("terminal_eur_kwh", median(r["import_eur_kwh"] for r in rows) / limits(cfg)[3])


def _objective(rows, cfg, modes, initial_mode):
    result = power_trace(rows, cfg, modes, initial_mode)
    missing = max(0., cfg["end_pct"] - result["end_soc_pct"]) * cfg["capacity_kwh"] / 100
    return (result["cost_eur"] + missing * terminal_rate(rows, cfg)
            + cfg["switch_eur"] * result["mode_starts"])


def window_counts(modes):
    prefix = ("HOLD", *modes[:WRITABLE])
    return tuple(sum(b == action and a != b for a, b in zip(prefix, prefix[1:]))
                 for action in MODES[1:])


def validate(rows, cfg, prefix, initial_mode):
    positive = ("capacity_kwh", "round_trip_efficiency")
    nonnegative = ("charge_kw", "discharge_kw", "wear_eur_kwh", "switch_eur")
    if (any(not isfinite(cfg[k]) or cfg[k] <= 0 for k in positive)
        or any(not isfinite(cfg[k]) or cfg[k] < 0 for k in nonnegative)
        or not 0 <= cfg["min_pct"] <= min(cfg["start_pct"], cfg["end_pct"])
        <= max(cfg["start_pct"], cfg["end_pct"]) <= cfg["max_pct"] <= 100
        or cfg["min_pct"] == cfg["max_pct"] or cfg["round_trip_efficiency"] > 1
        or not 1 <= cfg["max_windows"] <= 2):
        raise ValueError("Invalid battery or window settings")
    if (not 1 <= len(rows) <= 192 or len(prefix) > len(rows)
        or initial_mode not in MODES or any(m not in MODES for m in prefix)
        or max(window_counts(prefix)) > cfg["max_windows"]):
        raise ValueError("Invalid horizon or locked windows")
    for row in rows:
        net, pv, price = (row[k] for k in ("net_load_kwh", "pv_surplus_kwh", "import_eur_kwh"))
        if row["hours"] != .25 or not all(map(isfinite, (net, pv, price))) or min(net, pv, price) < 0:
            raise ValueError("Expected 15-minute slots with finite nonnegative load, PV and tariff")
        if min(net, pv) > 1e-8:
            raise ValueError("Net load and PV surplus must not coexist in a slot")


def dynamic(rows, cfg, prefix=(), initial_mode="HOLD"):
    """Backward DP on 1% SOC with linear value interpolation, modes and register counts."""
    cap, lo, hi, _ = limits(cfg)
    levels = np.linspace(lo, hi, 101)
    choices = []
    nwin = cfg["max_windows"] + 1
    terminal = np.maximum(0., cfg["end_pct"] * cap / 100 - levels) * terminal_rate(rows, cfg)
    values = np.broadcast_to(terminal, (3, nwin, nwin, len(levels))).copy()
    for i in reversed(range(len(rows))):
        row = rows[i]
        nxt = np.full_like(values, np.inf)
        decision = np.full(values.shape, -1, dtype=np.int8)
        allowed = (MODES.index(prefix[i]),) if i < len(prefix) else range(3)
        for action in allowed:
            new, _, _, _, bought, wear = transition(levels, row, cfg, MODES[action])
            expense = np.broadcast_to(bought * row["import_eur_kwh"] + wear, levels.shape)
            for last in range(3):
                counts = i < WRITABLE and action > 0 and (last != action or i == 0)
                c, d = int(counts and action == 1), int(counts and action == 2)
                penalty = cfg["switch_eur"] if action and action != last else 0.
                for nc in range(nwin-c):
                    for nd in range(nwin-d):
                        later = values[action, nc+c, nd+d]
                        candidate = np.interp(new, levels, later) + expense + penalty
                        better = candidate < nxt[last, nc, nd] - 1e-10
                        nxt[last, nc, nd, better] = candidate[better]
                        decision[last, nc, nd, better] = action
        values = nxt
        choices.append(decision)
    last, nc, nd, energy, modes = MODES.index(initial_mode), 0, 0, cfg["start_pct"] * cap / 100, []
    for i, decision in enumerate(reversed(choices)):
        level = int(np.rint((energy-lo)/(hi-lo)*100))
        action = int(decision[last, nc, nd, max(0, min(100, level))])
        if action < 0:
            raise ValueError("No feasible DP schedule")
        if i < WRITABLE and (last != action or i == 0):
            nc += action == 1
            nd += action == 2
        mode = MODES[action]
        modes.append(mode)
        energy = transition(energy, rows[i], cfg, mode)[0]
        last = action
    return modes


def _runs(mask):
    left = None
    for i, yes in enumerate([*mask, False]):
        if yes and left is None:
            left = i
        elif not yes and left is not None:
            yield left, i
            left = None


def valleys(rows, cfg, prefix=(), initial_mode="HOLD"):
    """Find contiguous blocks with a three-quarter median; score raw prices and real constraints."""
    n = len(rows)
    rates = np.array([r["import_eur_kwh"] for r in rows])
    smooth = np.array([median(rates[max(0, i-1):i+2]) for i in range(n)])
    candidates = {}
    for action, quantiles in (("CHARGE", (.2, .35, .50)), ("DISCHARGE", (.50, .65, .80))):
        windows = set()
        for q in quantiles:
            p = np.quantile(smooth, q)
            mask = (smooth <= p if action == "CHARGE" else smooth >= p)
            mask[:len(prefix)] = False
            for left, right in _runs(mask):
                windows.add((left, right))
        candidates[action] = sorted(windows,
            key=lambda v: np.mean(rates[slice(*v)]) * (1 if action == "CHARGE" else -1))[:8]

    modes = [*prefix, *(["HOLD"] * (n - len(prefix)))]
    best = _objective(rows, cfg, modes, initial_mode)
    # Try joint charge+discharge moves as well as either alone: neither may pay by itself.
    for _ in range(4):
        previous = best
        seed = modes
        for c in [None, *candidates["CHARGE"]]:
            for d in [None, *candidates["DISCHARGE"]]:
                if c is None and d is None:
                    continue
                trial = seed.copy()
                valid = True
                for bounds, action in ((c, "CHARGE"), (d, "DISCHARGE")):
                    if bounds is not None:
                        a, b = bounds
                        if any(m not in ("HOLD", action) for m in trial[a:b]):
                            valid = False
                            break
                        trial[a:b] = [action] * (b-a)
                if not valid or max(window_counts(trial)) > cfg["max_windows"]:
                    continue
                cost = _objective(rows, cfg, trial, initial_mode)
                if cost < best - 1e-8:
                    best, modes = cost, trial
        if best == previous:
            break
    return modes


def plan(kind, rows, cfg, prefix=(), initial_mode="HOLD"):
    validate(rows, cfg, prefix, initial_mode)
    cfg = {**cfg, "terminal_eur_kwh": terminal_rate(rows, cfg)}
    diagnostics = {}
    if kind == "milp":
        from .tournament_milp import solve
        modes, diagnostics = solve(rows, cfg, prefix, initial_mode, with_status=True)
    else:
        solve = {"dynamic": dynamic, "valleys": valleys}[kind]
        modes = solve(rows, cfg, prefix, initial_mode)
    if (len(modes) != len(rows) or list(modes[:len(prefix)]) != list(prefix)
        or max(window_counts(modes)) > cfg["max_windows"]):
        raise ValueError("Planner returned a non-executable register schedule")
    return dict(kind=kind, executable=False, objective_eur=_objective(rows, cfg, modes, initial_mode),
                **power_trace(rows, cfg, modes, initial_mode), **diagnostics)
