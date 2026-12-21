# Gordpool live controller backup

This snapshot preserves the running local controller separately from the report API. It is not a deploy instruction: the controller can change SolaX register windows when explicitly configured to do so. No service is installed by this branch.

`continuous.py` imports helper functions from adjacent `pilot.py`, uses a trusted local Chromium session and the planner in the parent directory. The planner needs SciPy in addition to the Python package's browser extra. The host's systemd units, portal credentials, SolaX serial, browser state, energy measurements, and price/state caches are not bundled. Read the planner and local service configuration before any operational use.

The live planner reads the operator's private `simplex_load_profile.json` next to `simplex_live.py`. This is a JSON object with all 96 quarter-hour keys `HH:MM` (Riga local time), containing expected net household kWh per quarter. Keep the actual profile out of Git. The tests use a synthetic flat profile.

The deployment's recorded upstream starting point was #15 (commit `566bb77`). The report API still uses its own unchanged entry point and defaults. This branch does not alter any local service or inverter permission.
