"""Read-only, load-aware battery benchmark using dual simplex."""
from math import isfinite, sqrt

from scipy.optimize import linprog
from scipy.sparse import lil_matrix


def optimize(slots, cfg):
    """Minimize grid purchases plus wear, with fixed initial and final stored kWh."""
    cap, low, high, start, end, charge_kw, discharge_kw, efficiency, wear = (
        float(cfg[k]) for k in ("capacity_kwh", "min_pct", "max_pct", "start_pct", "end_pct",
                              "charge_kw", "discharge_kw", "round_trip_efficiency", "wear_eur_kwh")
    )
    if not all(map(isfinite, (cap, low, high, start, end, charge_kw, discharge_kw, efficiency, wear))):
        raise ValueError("Non-finite battery setting")
    if not (cap > 0 and 0 <= low < high <= 100 and low <= start <= high and low <= end <= high
            and min(charge_kw, discharge_kw, wear) >= 0 and 0 < efficiency <= 1):
        raise ValueError("Invalid battery settings")
    if not slots:
        raise ValueError("No intervals")
    eta = sqrt(efficiency)
    lo, hi, initial, final = (cap * p / 100 for p in (low, high, start, end))
    n = len(slots)
    # Per interval: grid charge, surplus PV charge, discharge to load (AC),
    # and end-of-slot battery energy (DC). No discharge to the grid.
    carry, charge_cap = lil_matrix((n, 4*n)), lil_matrix((n, 4*n))
    rhs, max_charge, objective, bounds = [0.0]*n, [], [], []
    rhs[0] = initial
    baseline = 0.0
    for i, slot in enumerate(slots):
        dt, price, net_load, surplus = (float(slot[k]) for k in
            ("hours", "import_eur_kwh", "net_load_kwh", "pv_surplus_kwh"))
        if not all(map(isfinite, (dt, price, net_load, surplus))) or not (
                0 < dt <= 1 and price >= 0 and min(net_load, surplus) >= 0):
            raise ValueError("Expected finite non-negative tariff/load/PV and a valid interval")
        k = 4*i
        carry[i, k:k+4] = [-eta, -eta, 1/eta, 1]
        if i:
            carry[i, k-1] = -1
        charge_cap[i, k:k+2] = [1, 1]
        max_charge.append(charge_kw * dt)
        bounds.extend([(0, charge_kw*dt), (0, min(surplus, charge_kw*dt)),
                       (0, min(net_load, discharge_kw*dt)),
                       (final, final) if i == n-1 else (lo, hi)])
        # A tiny tie-break discourages zero-price energy loops.
        objective.extend([price + 1e-8, 1e-8, wear - price + 1e-8, 0])
        baseline += net_load * price
    lp = linprog(objective, A_eq=carry.tocsr(), b_eq=rhs, A_ub=charge_cap.tocsr(),
                 b_ub=max_charge, bounds=bounds, method="highs-ds")
    if not lp.success:
        raise ValueError(f"No feasible benchmark: {lp.message}")
    plan, grid_eur, wear_eur = [], 0.0, 0.0
    for slot, (c, pv, d, state) in zip(slots, lp.x.reshape(n, 4)):
        imp = max(0, slot["net_load_kwh"] + c - d)
        grid_eur += imp * slot["import_eur_kwh"]
        wear_eur += d * wear
        plan.append(dict(start=slot.get("start"), grid_charge_kwh=float(c), pv_charge_kwh=float(pv),
                         discharge_to_home_kwh=float(d), grid_import_kwh=float(imp),
                         end_soc_pct=float(state*100/cap)))
    return dict(cost_eur=grid_eur+wear_eur, grid_eur=grid_eur, wear_eur=wear_eur,
                no_battery_eur=baseline, slots=plan)

