"""MILP for executable SolaX permission windows, on forecasts supplied by the caller."""
from math import inf, isfinite, sqrt

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix


MODES = ("HOLD", "CHARGE", "DISCHARGE")


def solve(rows, cfg, prefix=(), initial_mode="HOLD", *, with_status=False):
    n = len(rows)
    if not n:
        return []
    if len(prefix) > n or any(m not in MODES for m in (*prefix, initial_mode)):
        raise ValueError("Invalid locked mode prefix")
    eta = sqrt(cfg["round_trip_efficiency"])
    cap = cfg["capacity_kwh"]
    low, high, initial, target = (
        cap * cfg[k] / 100 for k in ("min_pct", "max_pct", "start_pct", "end_pct")
    )
    if not low <= initial <= high or not low <= target <= high:
        raise ValueError("Initial and final SOC must be within the battery range")
    horizon = min(n, cfg.get("window_horizon_slots", 96))
    windows = cfg.get("max_windows", 2)
    # A and D are energy moved on the battery/DC side. Grid draw is on the AC side.
    # Three binary branch selectors enforce exact clipping, even at negative prices.
    C, X, CS, XS, A, D, G, E, SAT_A, SAT_D, HAS_GRID = range(11)
    width = 11
    last = width * n
    lower, upper = np.zeros(last + 1), np.full(last + 1, inf)
    integer, objective = np.zeros(last + 1), np.zeros(last + 1)
    row_ind, col_ind, vals, lows, highs = [], [], [], [], []

    def export(terms, lo=-inf, hi=inf):
        for j, v in terms.items():
            row_ind.append(len(lows))
            col_ind.append(j)
            vals.append(v)
        lows.append(lo)
        highs.append(hi)

    charge_starts, discharge_starts = {}, {}
    for i, row in enumerate(rows):
        dt, price, load, pv = (
            float(row[k]) for k in ("hours", "import_eur_kwh", "net_load_kwh", "pv_surplus_kwh")
        )
        if not all(map(isfinite, (dt, price, load, pv))) or not (0 < dt <= 1 and min(load, pv) >= 0):
            raise ValueError("Invalid forecast row")
        c, x, cs, xs, a, d, g, e, sa, sd, hg = (width*i + j for j in range(width))
        for j in (c, x, cs, xs, sa, sd, hg):
            upper[j], integer[j] = 1, 1
        lower[e], upper[e] = low, high
        if i < len(prefix):
            lower[c] = upper[c] = int(prefix[i] == "CHARGE")
            lower[x] = upper[x] = int(prefix[i] == "DISCHARGE")
        export({c: 1, x: 1}, hi=1)
        for enabled, start, previous, mode, starts in (
            (c, cs, c-width, "CHARGE", charge_starts),
            (x, xs, x-width, "DISCHARGE", discharge_starts),
        ):
            if i:
                export({enabled: 1, previous: -1, start: -1}, hi=0)
                export({start: 1, enabled: -1}, hi=0)
                export({start: 1, previous: 1}, hi=1)
            else:
                export({enabled: 1, start: -1}, lo=0, hi=0)
            if i < horizon:
                starts[start] = 1
            objective[start] = 1e-8 + cfg.get("switch_eur", 0) * (i > 0 or mode != initial_mode)

        # PV is used before grid; grid makes up the rest of the charge permission.
        p = min(pv, cfg["charge_kw"] * dt)
        grid_max = max(0, cfg["charge_kw"] * dt - p)
        upper[a], upper[d], upper[g] = (p+grid_max)*eta, min(load, cfg["discharge_kw"]*dt)/eta, grid_max
        prev = {e-width: 1} if i else {}
        e0 = 0 if i else initial
        export({e: 1, a: -1, d: 1, **{j: -v for j, v in prev.items()}}, lo=e0, hi=e0)

        # a = min(available AC input * eta, battery room); no passive charge in discharge mode.
        avail = {a: 1, c: -grid_max*eta, x: p*eta}
        room = {a: 1, **prev}
        room_hi = high-e0
        export(avail, hi=p*eta)
        export(room, hi=room_hi)
        export({**avail, sa: upper[a]}, lo=p*eta)
        export({**room, sa: -(high-low)}, lo=room_hi-(high-low))

        # d = min(load requested by discharge permission, stored energy above floor).
        requested = {d: 1, x: -upper[d]}
        stock = {d: 1, **{j: -v for j, v in prev.items()}}
        stock_hi = e0-low
        export(requested, hi=0)
        export(stock, hi=stock_hi)
        export({**requested, sd: upper[d]}, lo=0)
        export({**stock, sd: -(high-low)}, lo=stock_hi-(high-low))

        # g = max(0, a/eta - available PV).
        export({g: 1, a: -1/eta}, lo=-p)
        export({g: 1, a: -1/eta, hg: p}, hi=0)
        export({g: 1, hg: -grid_max}, hi=0)
        objective[g], objective[d] = price, (cfg["wear_eur_kwh"] - price)*eta

    for starts in (charge_starts, discharge_starts):
        export(starts, hi=windows)
    energy_index = width*(n-1)+E
    export({energy_index: -1, last: -1}, hi=-target)
    objective[last] = cfg.get("terminal_eur_kwh", .20)
    cons = LinearConstraint(coo_matrix((vals, (row_ind, col_ind)), shape=(len(lows), last+1)).tocsc(), lows, highs)
    result = milp(objective, integrality=integer, bounds=Bounds(lower, upper), constraints=cons,
                  options={"time_limit": cfg.get("milp_seconds", 1.0), "mip_rel_gap": .001})
    if result.x is None:
        raise ValueError("MILP found no feasible schedule within its time limit or constraints")
    raw = result.x.reshape(-1)[:last].reshape(n, width)
    flags = raw[:, [C, X]]
    if np.max(abs(flags - np.rint(flags))) > 1e-5 or np.any(flags.sum(axis=1) > 1.00001):
        raise ValueError("MILP did not return valid mode choices")
    modes = [MODES[1] if c > .5 else MODES[2] if x > .5 else MODES[0] for c, x in flags]
    if modes[:len(prefix)] != list(prefix) or any(
        sum(m == mode and (i == 0 or modes[i-1] != m) for i, m in enumerate(modes[:horizon])) > windows
        for mode in MODES[1:]
    ):
        raise ValueError("MILP returned an invalid locked prefix or window count")
    if with_status:
        gap = getattr(result, "mip_gap", None)
        return modes, {"solver_status": "converged" if result.success else "incumbent",
                       "solver_gap": float(gap) if gap is not None and isfinite(gap) else None}
    return modes
