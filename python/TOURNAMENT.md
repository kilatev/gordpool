# Battery planner tournament (offline experiment)

New read-only POST routes: `/v1/plan/milp`, `/v1/plan/dynamic`, `/v1/plan/valleys`.
The original `/v1/plan/rolling` and `/v1/plan/simplex` remain unchanged.
There are no controller writes or production scheduling changes.

The three routes take the same body as simplex, with contiguous 15-minute slots (up to 48h),
plus optional top-level `initial_mode` and `locked_modes` (already committed prefix).
Modes: `HOLD`, `CHARGE`, `DISCHARGE`. Battery options add `switch_eur` (default 0.04 per
active-mode start, a planner penalty, not a billed cost) and `max_windows` (1 or 2 per
action in the first 24h; the remaining horizon is advisory). Terminal SOC is a soft
reserve for these planners, not an instruction to force-charge. The simulator allows
full power until the battery limit, discharges only against net home load, and never
exports battery energy. Model wear is charged per AC kWh delivered, consistent with simplex.
The MILP may return a feasible incumbent at its one-second time limit; inspect solver status
and gap. The DP interpolates on a finite SOC grid; replay always uses unrounded energy.
The valleys heuristic evaluates contiguous candidates from a three-quarter median of price,
but scores every candidate on raw quarter-hour tariffs.

## Reproduce

From `python/`, install the pinned project/test environment and run:

```sh
uv sync --extra test --frozen
uv run --no-sync pytest -q
uv run --no-sync python -m solax_optimizer.tournament_replay history.json --out tournament.json
```

By default, the harness invokes all five ASGI HTTP paths on the local code, with the rolling
baseline from this checkout. `--api BASE_URL` instead targets a separate read-only deployment
that has all five routes. Do not send private measurements to a public service.

History JSON is an ordered array of contiguous quarter-hour objects:
`start` (offset ISO timestamp), `spot_eur_mwh`, `net_load_kwh`, `pv_surplus_kwh`.
Load and PV surplus are the positive and negative parts of the underlying net home load,
without battery charge/discharge. Put measured `soc` at each scored day start, and include
at least one preceding day for causal forecast warm-up. `--start-hour 17` allows 17-to-17
report-day windows. Calibration/startup errors and missed writes are not inferred from power data.

Predictions use only previous observed matching quarters, falling back to the last hour.
The approximate next-day publication gate is 14:30 Riga; replace with observed publication
timestamps if available for a billing-grade replay. Prices for scoring are not smoothed.
Each method sees the same actual load for settlement, with at least one-slot command lead:
the current mode is locked until the next quarter. Rolling consumes the unchanged register
API response rather than a reimplementation. Simplex's continuous plan is projected to
charge/discharge permissions for this replay; this is **not** the ideal clairvoyant simplex
bound. Solar modeling is simplified at quarter-hour resolution. There is no simulation of
SolaX browser timeouts or the full live-controller register-write lifecycle.

Compare grid spend plus wear, expensive-quartile purchased kWh, number of active-mode starts,
and end-of-day SOC. `settled_eur` books the SOC difference versus the common starting inventory
at three common replacement values (EUR/kWh stored). This is an accounting adjustment,
not a claim that final SOC was physically identical. A winner should be stable across these
values, across days, and sensitive to API failures or time-limited solve quality. No raw or
chart-derived home telemetry is checked into this repository.

### Continuous multi-day comparison

The default daily-reset mode answers an isolated day question: each day's methods start at
that day's measured SOC. Do not use the sum of those daily results to rank long-run control.
For the longitudinal experiment, enable `--state-out ending.json`. This starts a new
block at one shared measured SOC. Subsequent contiguous days in the same invocation carry
each method's own SOC, most recent mode, pending action, and (rolling) saved registers.
In a separate invocation, continue with `--state-in ending-previous.json --state-out ending.json`.
This requires a matching boundary and identical settings. Missing full telemetry breaks
the continuous block unless filled before replay proceeds; start any later block explicitly
and label the break. Include today's published price curve beyond the last measured quarter,
when available, as contiguous trailing objects `{"start": "...", "spot_eur_mwh": 123.0,
"price_only": true}`. They inform forecasts but cannot be scored as measured intervals.

For each continuous block, sum each method's raw cost and then add the common terminal
inventory adjustment at the plotted point (block starting minus current ending stored kWh
times the same replacement rate for everyone). Report cumulative modeled € difference
against rolling; negative means cheaper. Do not splice a reset series or a period with
missing points into a line purporting to run uninterrupted.
