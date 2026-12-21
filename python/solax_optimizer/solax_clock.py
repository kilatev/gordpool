"""Translate schedule windows between Riga wall time and the inverter clock."""
from datetime import datetime, timedelta
import re

CLOCK_FORMAT = "%Y-%m-%d %H:%M"
CLOCK_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")


def read_clock(page):
    """Read the clock field on freshly reloaded User Settings, without saving."""
    from playwright.sync_api import expect

    title = page.get_by_text("Date Time", exact=True)
    expect(title).to_have_count(1, timeout=5000)
    if title.locator("../..").get_attribute("aria-expanded") != "true":
        title.click(timeout=5000)
    value = title.locator("../../..").locator("input:visible")
    expect(value).to_have_value(CLOCK_PATTERN, timeout=5000)
    return datetime.strptime(value.input_value(), CLOCK_FORMAT)


def observe_clock(device, local, previous):
    """Confirm a normal/DST-sized offset from two advancing, consistent reads."""
    if local.utcoffset() is None or device.tzinfo is not None:
        raise ValueError("Expected aware server time and naive inverter wall time")
    difference = (device - local.replace(tzinfo=None)).total_seconds()
    # The cloud field is minute-resolution and can be stale. Do not treat
    # a several-minute lag as a real offset or invent a partial DST shift.
    offset = next((minutes for minutes in (-60, 0, 60)
                   if abs(difference - minutes * 60) <= 120), None)
    if offset is None:
        return None, False
    current = {"offset_minutes": offset, "device": device.isoformat(), "local": local.isoformat()}
    if not previous or previous["offset_minutes"] != offset:
        return current, False
    device_elapsed = device - datetime.fromisoformat(previous["device"])
    server_elapsed = local - datetime.fromisoformat(previous["local"])
    confirmed = (timedelta(minutes=1) <= server_elapsed <= timedelta(minutes=45)
                 and device_elapsed > timedelta(0)
                 and abs(device_elapsed - server_elapsed) <= timedelta(minutes=2))
    return current, confirmed


def clock_slot(local):
    """The most recent of 00:00, 06:00, 12:00 and 18:00 in local time."""
    return local.replace(hour=(local.hour // 6) * 6, minute=0, second=0, microsecond=0, tzinfo=None).isoformat()


def shift_schedule(schedule, minutes):
    """Shift both endpoints, preserving the disabled-window representation."""
    def window(pair):
        if pair[0] == pair[1]:
            return list(pair)
        return [(datetime.strptime(value, "%H:%M") + timedelta(minutes=minutes)).strftime("%H:%M")
                for value in pair]

    def period(value):
        return {**value, **{key: window(value[key]) for key in ("charge", "discharge")}}

    return {**period(schedule), "period2": period(schedule["period2"])}
