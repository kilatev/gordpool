"""Pure constrained planning. No browser, credentials or equipment access."""
from collections import defaultdict, deque
from dataclasses import dataclass
from math import ceil, floor, isfinite


def prefer(candidate, incumbent):
    # Treat sub-pico-euro roundoff as a tie, never as a reason for an extra cycle.
    delta = candidate[0] - incumbent[0]
    return delta < -1e-12 or (abs(delta) <= 1e-12 and candidate[1:] < incumbent[1:])


@dataclass(frozen=True)
class HomeImportTariff:
    spot_multiplier: float
    delivery_eur_kwh: float
    vat_multiplier: float
    minimum_margin_eur_kwh: float
    discharge_bridge_dip_eur_kwh: float | None = None

    def import_rate(self, spot_eur_mwh):
        """Marginal household import price, excluding fixed monthly fees."""
        return (spot_eur_mwh / 1000 * self.spot_multiplier + self.delivery_eur_kwh) * self.vat_multiplier


RIGA_WINTER_IMPORT = HomeImportTariff(0.995, 0.03962, 1.21, 0.01,
                                     discharge_bridge_dip_eur_kwh=0.05)


def self_consumption_rates(spot_eur_mwh, tariff, eta, wear_eur_kwh):
    """Charge cost and avoided import net of wear, per battery-side kWh.

    The margin is a decision hurdle per kWh eventually delivered to the house,
    charged only to grid charging. Discharging existing energy has no hurdle.
    """
    rate = tariff.import_rate(spot_eur_mwh) if tariff else spot_eur_mwh / 1000
    hurdle = tariff.minimum_margin_eur_kwh * eta if tariff else 0
    return rate / eta + hurdle, rate * eta - wear_eur_kwh


@dataclass(frozen=True)
class PeriodLimits:
    horizon_hours: float = 24
    max_charge_windows: int = 2
    max_discharge_windows: int = 2
    max_grid_charge_kw: float = 6
    import_tariff: HomeImportTariff | None = None
    rolling: bool = False

    def validate(self):
        horizon_max = 48 if self.rolling else 24
        if not isfinite(self.horizon_hours) or not 0 < self.horizon_hours <= horizon_max:
            raise ValueError(f"Period horizon must be in (0, {horizon_max}] hours")
        for count in (self.max_charge_windows, self.max_discharge_windows):
            if type(count) is not int or not 0 <= count <= 2:
                raise ValueError("Window counts must be integers in [0, 2]")
        dip = self.import_tariff.discharge_bridge_dip_eur_kwh if self.import_tariff else None
        if dip is not None and (not isfinite(dip) or dip <= 0):
            raise ValueError("Discharge bridge dip must be positive and finite")
        charge_max = 6.5 if self.rolling else 6
        if not isfinite(self.max_grid_charge_kw) or not 0 <= self.max_grid_charge_kw <= charge_max:
            raise ValueError(f"Grid charge power must be in [0, {charge_max:g}] kW")


def choose_moves(prices, battery, start, lo, hi, terminal, cap, limits):
    """Exact DP on SOC, throughput, window counts and previous action.

    A window is a contiguous run of strictly positive or negative SOC moves.
    HOLD closes a run. Midnight does not close a UTC-contiguous window.
    Only reachable states are retained. Idle wins ties on energy throughput.
    """
    step = battery.capacity_kwh / 100
    eta = battery.round_trip_efficiency ** .5
    charge_power = min(battery.max_charge_kw, limits.max_grid_charge_kw * eta)
    if limits.rolling:
        return choose_permission_moves(prices, battery, start, lo, hi, terminal, cap,
                                       limits)
    # Each discharge window can traverse the SOC range only once.
    if cap is not None and cap >= limits.max_discharge_windows * (hi - lo):
        cap = None
    # state: SOC, discharged battery steps, charge windows, discharge windows, action
    initial = (start, 0, 0, 0, 0)
    costs = {initial: (0.0, 0, 0)}
    parents = []
    tariff = limits.import_tariff
    dip = tariff.discharge_bridge_dip_eur_kwh if tariff else None
    rates = [tariff.import_rate(p.eur_mwh) for p in prices] if dip is not None else []
    for i, price in enumerate(prices):
        hours = (price.end - price.start).total_seconds() / 3600
        up = min(100, floor(charge_power * hours / step + 1e-9))
        down = min(100, floor(battery.max_discharge_kw * hours / step + 1e-9))
        # SolaX receives a time window, not per-slot kWh limits. Do not let a
        # token discharge join two peaks across a sharp quarter-hour trough:
        # score either HOLD or a full discharge slot there.
        trough = (dip is not None and 0 < i < len(prices) - 1
                  and all((p.end - p.start).total_seconds() == 900 for p in prices[i-1:i+2])
                  and min(rates[i - 1], rates[i + 1]) - rates[i] >= dip)
        current, previous = {}, {}
        groups = {1: defaultdict(list), -1: defaultdict(list)}
        charge, discharge = self_consumption_rates(price.eur_mwh, limits.import_tariff, eta,
                                                   battery.degradation_eur_kwh)
        coefficients = {1: step * charge, -1: step * discharge}
        for state, value in costs.items():
            level, used, charges, discharges, action = state
            # HOLD closes an active window without moving energy.
            key = (level, used, charges, discharges, 0)
            if key not in current or prefer(value, current[key]):
                current[key], previous[key] = value, state
            for sign, bound in ((1, up), (-1, down)):
                nc = charges + (sign == 1 and action != 1)
                nd = discharges + (sign == -1 and action != -1)
                if not bound or nc > limits.max_charge_windows or nd > limits.max_discharge_windows:
                    continue
                # Discharge preserves SOC + used; charge preserves used.
                budget_axis = used + level if sign == -1 and cap is not None else used
                adjusted = (value[0] - coefficients[sign] * level,
                            value[1] - sign * level, value[2] + 1)
                groups[sign][budget_axis, nc, nd].append((sign * level, adjusted, state))

        # Move cost is linear in SOC change. A sliding minimum replaces the
        # quadratic scan over all start/end SOC pairs, including cycle budgets.
        for sign, bound in ((1, up), (-1, down)):
            minimum_move = bound if sign == -1 and trough else 1
            base_axis_lo, axis_hi = (lo, hi) if sign == 1 else (-hi, -lo)
            for (budget_axis, nc, nd), sources in groups[sign].items():
                sources.sort(key=lambda item: item[0])
                # An out-of-range starting SOC may only move toward the
                # configured window. Let those first moves progress in steps
                # until they enter it instead of requiring a one-slot jump.
                axis_lo = min(base_axis_lo, sources[0][0] + 1)
                candidates, cursor = deque(), 0
                begin = max(axis_lo, sources[0][0] + 1)
                finish = min(axis_hi, sources[-1][0] + bound)
                for position in range(begin, finish + 1):
                    while cursor < len(sources) and sources[cursor][0] <= position - minimum_move:
                        item = sources[cursor]
                        while candidates and prefer(item[1], candidates[-1][1]):
                            candidates.pop()
                        candidates.append(item)
                        cursor += 1
                    while candidates and candidates[0][0] < position - bound:
                        candidates.popleft()
                    if not candidates:
                        continue
                    level = sign * position
                    used = budget_axis - level if sign == -1 and cap is not None else budget_axis
                    if cap is not None and not 0 <= used <= cap:
                        continue
                    parent = candidates[0][2]
                    delta = level - parent[0]
                    value = (costs[parent][0] + coefficients[sign] * delta,
                             costs[parent][1] + abs(delta), costs[parent][2] + 1)
                    key = (level, used, nc, nd, sign)
                    current[key], previous[key] = value, parent
        costs = current
        parents.append(previous)
    state, best = None, None
    for key, (cost, throughput, active_slots) in costs.items():
        value = (cost - terminal * key[0] * step, throughput, key[2] + key[3], active_slots)
        if best is None or prefer(value, best):
            state, best = key, value
    return _reconstruct_moves(state, parents)


def rolling_charge_kwh(battery, limits, hours):
    """Grid energy reserved for an entire enabled SolaX interval."""
    return min(limits.max_grid_charge_kw,
               battery.max_charge_kw / battery.round_trip_efficiency ** .5) * hours


def choose_permission_moves(prices, battery, start, lo, hi, terminal, cap, limits):
    """Plan full slot permissions; never assume a register can stop charging at the software SOC ceiling."""
    step = battery.capacity_kwh / 100
    eta = battery.round_trip_efficiency ** .5
    initial = (start, 0, 0)
    costs, parents = {initial: (0.0, 0, 0)}, []
    for price in prices:
        hours = (price.end - price.start).total_seconds() / 3600
        charge_energy = rolling_charge_kwh(battery, limits, hours) * eta
        # Round headroom upward: the integer SOC grid must not hide a partial slot.
        up = ceil(charge_energy / step - 1e-9)
        down = floor(battery.max_discharge_kw * hours / step + 1e-9)
        charge, discharge = self_consumption_rates(price.eur_mwh, limits.import_tariff, eta,
                                                   battery.degradation_eur_kwh)
        current, previous = {}, {}
        for state, value in costs.items():
            level, used, action = state
            for move in dict.fromkeys((0, up if level + up <= hi else 0,
                                       -max(0, min(down, level - lo)))):
                sign = (move > 0) - (move < 0)
                next_used = used + max(0, -move) if cap is not None else 0
                if cap is not None and next_used > cap:
                    continue
                key = (level + move, next_used, sign)
                candidate = (value[0] + (charge_energy * charge if move > 0 else move * step * discharge),
                             value[1] + abs(move), value[2] + (sign != 0 and sign != action))
                if key not in current or prefer(candidate, current[key]):
                    current[key], previous[key] = candidate, state
        costs = current
        parents.append(previous)
    state, best = None, None
    for key, value in costs.items():
        candidate = (value[0] - terminal * key[0] * step, *value[1:])
        if best is None or prefer(candidate, best):
            state, best = key, candidate
    return _reconstruct_moves(state, parents)


def _reconstruct_moves(state, parents):
    moves = []
    for previous in reversed(parents):
        parent = previous[state]
        moves.append(state[0] - parent[0])
        state = parent
    return list(reversed(moves))
