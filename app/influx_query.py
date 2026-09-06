"""Minimal async InfluxDB 2.x (Flux) reader -- the read-side sibling of
influx_write.py. Hand-rolled for the same reason that one is: a single
point-lookup query is genuinely simple, and pulling in the full
influxdb-client SDK for one function would be a lot of dependency for a
little bit of HTTP + CSV parsing.

The only thing this project needs to read back (so far) is "what did field
X read at approximately time T" -- app/charge_planner.py's historical
usage estimate. Nothing here is a general Flux client; it's one query
shape, done properly.
"""

from datetime import datetime, timedelta

import aiohttp


def _rfc3339(dt: datetime) -> str:
    """Flux wants full RFC3339 -- isoformat() already produces this for a
    timezone-aware datetime, including the numeric offset. A naive
    datetime here is a caller bug (see value_near's docstring), not
    something to silently coerce."""
    if dt.tzinfo is None:
        raise ValueError("value_near() requires a timezone-aware datetime")
    return dt.isoformat()


def _parse_last_value(csv_text: str) -> float | None:
    """Pull `_value` from the LAST data row of an InfluxDB annotated-CSV
    response. Annotated CSV starts with #-prefixed metadata lines, then one
    header row, then data rows -- blank lines separate multiple tables, and
    an empty result is just the annotations with no data rows at all.
    first()/last() in the query itself already narrow to at most one row
    per table, so "the last non-empty, non-comment, non-header line" is
    the value we want without needing a real CSV parser."""
    header_cols: list[str] | None = None
    value_idx = None
    last_value = None
    for line in csv_text.splitlines():
        if not line or line.startswith("#"):
            continue
        cols = line.split(",")
        if header_cols is None and "_value" in cols:
            header_cols = cols
            value_idx = cols.index("_value")
            continue
        if header_cols is not None and value_idx is not None and len(cols) > value_idx:
            try:
                last_value = float(cols[value_idx])
            except ValueError:
                continue
    return last_value


async def value_near(session: aiohttp.ClientSession, url: str, token: str, org: str,
                      bucket: str, measurement: str, tags: dict, field: str,
                      at: datetime, window_s: int = 900) -> float | None:
    """The value of `field` at the first point at or after `at`, within
    `window_s` seconds -- None if nothing was written in that window (a
    device offline, a gap in history, or a date before this project's own
    history begins). `at` MUST be timezone-aware, in whatever zone the
    caller's clock comparisons are meant in (the site's own tz, not the
    container's -- same rule as everywhere else timestamps cross a
    boundary in this project).

    A window rather than an exact instant because nothing polls on a
    perfectly aligned clock tick -- the point nearest 06:00:00 might
    actually be timestamped 06:00:03."""
    stop = at + timedelta(seconds=window_s)
    tag_filter = "".join(f' and r["{k}"] == "{v}"' for k, v in tags.items())
    flux = (
        f'from(bucket: "{bucket}")\n'
        f"  |> range(start: {_rfc3339(at)}, stop: {_rfc3339(stop)})\n"
        f'  |> filter(fn: (r) => r._measurement == "{measurement}" and r._field == "{field}"{tag_filter})\n'
        f"  |> first()\n"
    )
    headers = {
        "Authorization": f"Token {token}",
        "Content-Type": "application/vnd.flux",
        "Accept": "application/csv",
    }
    async with session.post(
        f"{url}/api/v2/query", params={"org": org}, headers=headers, data=flux,
        timeout=aiohttp.ClientTimeout(total=10),
    ) as resp:
        if resp.status >= 300:
            text = await resp.text()
            raise RuntimeError(f"influx query {resp.status}: {text[:200]}")
        text = await resp.text()
    return _parse_last_value(text)
