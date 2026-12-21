"""Private, read-only MCP for the SolaXCloud Energy Analysis view."""
import asyncio
import math
import os
import re
from calendar import monthrange
from datetime import date, datetime
from threading import Lock
from typing import Literal
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from playwright.sync_api import Error as BrowserError, expect, sync_playwright

RIGA = ZoneInfo("Europe/Riga")
BROWSER = "http://127.0.0.1:39222"
Period = Literal["day", "month", "year"]
FORMATS = {"day": "%Y-%m-%d", "month": "%Y-%m", "year": "%Y"}
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sept Oct Nov Dec".split()
FIELDS = {
    "Solar": "solar", "Inverter": "inverter", "EPS Power": "eps", "EPS Yield": "eps",
    "Battery Charging": "battery_signed", "Battery SOC": "soc_pct",
    "Battery charge(+)": "battery_charge", "Battery discharge(-)": "battery_discharge",
    "Import(-)": "grid_import", "Export(+)": "grid_export", "Export": "grid_signed",
    "Consumption": "home_consumption",
}
PIES = {
    "System to Home": "system_to_home", "System to Grid": "system_to_grid",
    "From System": "home_from_system", "From Grid": "home_from_grid",
}
READ_LOCK = Lock()
mcp = FastMCP("solax_history")

# Only read chart options already rendered by SolaX's authenticated Energy Analysis
# view. This does not read tokens, replay private requests, or access settings.
INSTALL_READER = """() => {
  window.__gordpoolEnergy = () => {
    const area = document.querySelector('.energy-analysis');
    const seen = new Set(), pies = {};
    let chart = null;
    function walk(v) {
      if (!v || typeof v !== 'object' || seen.has(v) || seen.size >= 12000) return;
      seen.add(v);
      if (v.component) {
        const c = v.component, el = c.subTree?.el, p = c.props;
        if (el instanceof Element && area?.contains(el) && !p?.loading) {
          const o = p?.options;
          if (el.classList.contains('chart') && Array.isArray(o?.xAxis?.[0]?.data ?? o?.xAxis?.data))
            chart = o;
          if (el.classList.contains('pie-chart'))
            for (const s of o?.series ?? [])
              for (const d of s.data ?? [])
                if (typeof d.name === 'string') pies[d.name] = d.value;
        }
        walk(c.subTree);
      }
      if (Array.isArray(v.children)) v.children.forEach(walk);
    }
    walk(document.querySelector('[data-v-app]')?._vnode);
    return {chart, pies};
  };
}"""

SNAPSHOT = """() => {
  const {chart, pies} = window.__gordpoolEnergy();
  const axis = chart.xAxis[0] ?? chart.xAxis;
  return {labels: axis.data, pies, series: chart.series.map(s => [
    s.name, s.data.map(v => v && typeof v === 'object' ? v.value : v)
  ])};
}"""


def period_date(period: Period, value: str | None, today: date) -> date:
    fmt = FORMATS[period]
    target = today if value is None else datetime.strptime(value, fmt).date()
    if value is not None and target.strftime(fmt) != value:
        raise ValueError(f"Use {fmt.replace('%Y', 'YYYY').replace('%m', 'MM').replace('%d', 'DD')}.")
    if target.strftime(fmt) > today.strftime(fmt) or target.year < 2020:
        raise ValueError("Choose a non-future period from 2020 onward.")
    return target


def number(value):
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError, OverflowError):
        return None


def normalize(raw: dict, period: Period, target: date, now: datetime) -> dict:
    key = target.strftime(FORMATS[period])
    maximum = monthrange(target.year, target.month)[1] if period == "month" else 12
    labels = [str(x) for x in raw["labels"]]
    if period == "day":
        if not labels or any(not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", x) for x in labels):
            raise ValueError("Unexpected SolaX time axis.")
        # Keep local chart labels as received; no invented UTC offsets on DST days.
        times = [f"{key}T{x}:00" for x in labels]
        visible = [t <= now.strftime("%Y-%m-%dT%H:%M:%S") for t in times]
    else:
        if labels != list(map(str, range(1, maximum + 1))):
            raise ValueError("Unexpected SolaX calendar axis.")
        times = [f"{key}-{int(x):02d}" for x in labels]
        visible = [t <= now.strftime("%Y-%m-%d" if period == "month" else "%Y-%m") for t in times]
    suffix = "_w" if period == "day" else "_kwh"
    series = {}
    for label, values in raw["series"]:
        name = FIELDS.get(label)
        if name is None:
            continue
        if len(values) != len(labels):
            raise ValueError("Mismatched SolaX chart data.")
        if label in ("Battery discharge(-)", "Import(-)"):
            values = [abs(n) if (n := number(v)) is not None else None for v in values]
        series[name if name == "soc_pct" else name + suffix] = [
            number(v) if present else None for v, present in zip(values, visible)
        ]
    if "home_consumption" + suffix not in series or "solar" + suffix not in series:
        raise ValueError("SolaX did not return the expected energy series.")
    return {
        "source": "SolaXCloud Energy Analysis (plant, not utility meter)",
        "timezone": str(RIGA), "period": period, "date": key,
        "as_of": now.isoformat(), "current_period": key == now.strftime(FORMATS[period]),
        "timestamps_local": times, "series": series,
        "portal_energy_breakdown_kwh": {
            name: number(raw["pies"].get(label)) for label, name in PIES.items()
        },
        "notes": [
            "Null means unavailable or future. A source zero does not prove telemetry was received.",
            "Day: power in W, state of charge in %. Negative grid power is import; positive is export.",
            "Month/year: buckets are kWh. Grid import and battery discharge are positive magnitudes here.",
            "Missing metrics are omitted. SolaX's yearly chart may not show battery energy.",
        ],
    }


def is_overview(url: str) -> str | None:
    u = urlsplit(url)
    route, _, query = u.fragment.partition("?")
    if (u.scheme, u.netloc) != ("https", "global.solaxcloud.com") or u.path not in ("/blue/", "/green/"):
        return None
    if route == "/overview":
        return next(iter(parse_qs(query).get("siteId", [])), None)
    return None


def is_energy(response) -> bool:
    u = urlsplit(response.url)
    return (u.scheme == "https" and u.hostname in ("euapi.solaxcloud.com", "api.solaxcloud.com")
            and u.path == "/zeus/v1/overview/energyInfo"
            and response.request.method == "POST" and response.ok)


def choose_date(page, field, target: date, period: Period, current: date) -> None:
    field.evaluate("e => e.click()")
    panel = page.locator(".arco-picker-panel-wrapper").filter(visible=True)
    cells = panel.locator(".arco-picker-cell-in-view:not(.arco-picker-cell-disabled)")
    def step(direction, double):
        icon = ("double-" if double else "") + ("left" if direction < 0 else "right")
        panel.locator(f".arco-picker-header-icon:has(.arco-icon-{icon})").evaluate("e => e.click()")
    def steps(delta, double):
        for _ in range(abs(delta)):
            step(delta, double)
    if period == "year":
        cell = cells.filter(has_text=re.compile(f"^{target.year}$"))
        for _ in range(10):
            if cell.count():
                break
            step(target.year - current.year, True)
    elif period == "month":
        steps(target.year - current.year, True)
        cell = cells.filter(has_text=re.compile(f"^{MONTHS[target.month - 1]}$"))
    else:
        steps(target.year - current.year, True)
        steps(target.month - current.month, False)
        cell = cells.filter(has_text=re.compile(f"^{target.day}$"))
    cell.evaluate("e => e.querySelector('.arco-picker-date-value').click()")


def load_chart(page, target: date, period: Period, current_mode: Period) -> dict:
    area = page.locator(".energy-analysis")
    field = area.locator("input")
    if period != current_mode:
        page.evaluate("() => {window.__gordpoolOld = window.__gordpoolEnergy().chart}")
        with page.expect_response(is_energy, timeout=16000):
            area.get_by_text(period.title(), exact=True).evaluate("e => e.click()")
        page.wait_for_function(
            "() => {const c=window.__gordpoolEnergy().chart; return c && c!==window.__gordpoolOld}",
            timeout=10000, polling=100,
        )
    current = datetime.strptime(field.input_value(), FORMATS[period]).date()
    wanted = target.strftime(FORMATS[period])
    if current.strftime(FORMATS[period]) != wanted:
        page.evaluate("() => {window.__gordpoolOld = window.__gordpoolEnergy().chart}")
        with page.expect_response(is_energy, timeout=16000):
            choose_date(page, field, target, period, current)
        expect(field).to_have_value(wanted, timeout=5000)
        page.wait_for_function(
            "() => {const c=window.__gordpoolEnergy().chart; return c && c!==window.__gordpoolOld}",
            timeout=10000, polling=100,
        )
    return page.evaluate(SNAPSHOT)


def read_history(period: Period, target: date, now: datetime) -> dict:
    with READ_LOCK, sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(os.getenv("SOLAX_HISTORY_CDP_URL", BROWSER), timeout=6000)
        sites = {}
        for context in browser.contexts:
            for tab in context.pages:
                if site := is_overview(tab.url):
                    sites[site] = tab
        if len(sites) != 1:
            raise ValueError("Expected one signed-in SolaXCloud plant Overview in the local browser.")
        base = next(iter(sites.values()))
        page = base.context.new_page()
        page.set_viewport_size({"width": 1440, "height": 1000})
        page.set_default_timeout(6500)
        try:
            with page.expect_response(is_energy, timeout=22000):
                page.goto(base.url, wait_until="domcontentloaded", timeout=20000)
            page.evaluate(INSTALL_READER)
            page.wait_for_function("() => window.__gordpoolEnergy().chart", timeout=12000, polling=100)
            raw = load_chart(page, target, period, "day")
            result = normalize(raw, period, target, now)
            if period == "day":
                # The daily chart is instantaneous power; use the portal's
                # daily kWh bucket in the monthly chart rather than integrating W.
                monthly = normalize(load_chart(page, target, "month", "day"), "month", target, now)
                result["daily_kwh"] = {
                    metric: values[target.day - 1] for metric, values in monthly["series"].items()
                }
            return result
        finally:
            page.close()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                      idempotentHint=True, openWorldHint=True))
async def solax_history(period: Period, date: str | None = None,
                  metrics: list[str] | None = None) -> dict:
    """Read SolaXCloud history for a day (YYYY-MM-DD), month (YYYY-MM), or year (YYYY).

    Omit date for the current period in Europe/Riga. Day returns W/% and native
    daily kWh totals; month/year return daily/monthly kWh. Optional metrics
    selects exact series keys (e.g. home_consumption_w, soc_pct, grid_import_kwh).
    Does not change the inverter or Gordpool. Requires its local signed-in browser.
    """
    now = datetime.now(RIGA)
    try:
        target = period_date(period, date, now.date())
    except ValueError:
        raise ValueError(f"Invalid {period} date; use {FORMATS[period]} (2020 through today).") from None
    try:
        result = await asyncio.to_thread(read_history, period, target, now)
    except BrowserError:
        raise RuntimeError("Could not read the SolaXCloud graph. Check the local browser session and page layout.") from None
    if metrics is not None:
        selected = set(metrics)
        result["unavailable_series"] = sorted(selected - result["series"].keys())
        result["series"] = {key: value for key, value in result["series"].items() if key in selected}
    return result


if __name__ == "__main__":
    mcp.run(transport="stdio")
