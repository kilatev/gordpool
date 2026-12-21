# SolaX history MCP

An independent **stdio** MCP sidecar. It reads the SolaXCloud **Energy Analysis** charts in a temporary tab of an already authenticated local Chromium session. It does not install a listener, ask for a cloud API token, automate login, change the inverter, or import Gordpool's control code. No new public or Tailscale endpoint is needed.

## Run

Use a separate virtual environment: the MCP SDK needs Pydantic 2, whereas the planner uses Pydantic 1.

    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt
    .venv/bin/python server.py

For a local MCP client, use the absolute path to this environment's Python as the command and the absolute path to server.py as its sole argument. Allow a tool timeout of 90 seconds. By default it connects to http://127.0.0.1:39222; use SOLAX_HISTORY_CDP_URL to configure a different trusted local browser. Do not expose the browser's debugging port. The browser needs exactly one distinct signed-in SolaXCloud plant Overview.

Example tool arguments:

- {"period":"day","date":"2026-12-09","metrics":["home_consumption_w","soc_pct","grid_signed_w"]}
- {"period":"month","date":"2026-11"}
- {"period":"year","date":"2025"}

Dates and chart labels use Europe/Riga, the plant's local zone. Omitting date selects the current period. Day uses the portal's native power and SOC samples and also returns native daily kWh from the selected month's chart (not power integrated over time). Month and year use the daily and monthly kWh buckets provided by SolaX. Battery charge and discharge kWh are present in daily totals and the monthly view when available; the yearly view may omit them. These are plant telemetry, not billing-grade readings. Null marks unavailable or future points. The portal may turn missing data into zero, so a zero does not establish coverage. Chart layout changes or expired sign-in can make the read fail rather than return another date or site.

Pure-data regression test:

    .venv/bin/python -m unittest -v test_server.py

For a live smoke test, call the tool from an MCP client for a historical date, another month, and a past year. Check date, bucket counts, and daily totals against Energy Analysis.
