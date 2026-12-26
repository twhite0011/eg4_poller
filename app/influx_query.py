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


def _parse_ts(iso: str) -> float | None:
    """RFC3339 (with or without fractional seconds) -> epoch seconds."""
    iso = iso.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None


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


async def last_value(session: aiohttp.ClientSession, url: str, token: str, org: str,
                     bucket: str, measurement: str, tags: dict, field: str,
                     lookback_days: int = 21) -> float | None:
    """The most recent value of `field`, or None if nothing in the window.
    Used at startup for figures a device has not re-reported yet this
    process -- its nominal capacity, say, which does not change but is only
    known once the device has been polled."""
    tag_filter = "".join(f' and r["{k}"] == "{v}"' for k, v in tags.items())
    flux = (
        f'from(bucket: "{bucket}")\n'
        f"  |> range(start: -{lookback_days}d)\n"
        f'  |> filter(fn: (r) => r._measurement == "{measurement}" and r._field == "{field}"{tag_filter})\n'
        f"  |> last()\n"
    )
    headers = {
        "Authorization": f"Token {token}",
        "Content-Type": "application/vnd.flux",
        "Accept": "application/csv",
    }
    async with session.post(
        f"{url}/api/v2/query", params={"org": org}, headers=headers, data=flux,
        timeout=aiohttp.ClientTimeout(total=15),
    ) as resp:
        resp.raise_for_status()
        return _parse_last_value(await resp.text())


async def coulomb_since_anchor(session: aiohttp.ClientSession, url: str, token: str,
                               org: str, bucket: str, device: str, nominal_ah: float,
                               anchor_soc: float, anchor_cell_mv: float,
                               anchor_nominal_frac: float, max_gap_s: float,
                               lookback_days: int = 21) -> dict | None:
    """Rebuild a pack's amp-hour count from history: find its most recent
    full-charge anchor, then integrate its current from there to now.

    Exists because the live counter (app/derive.py DeriveState.coulomb_count)
    holds its accumulator in memory, so every process restart used to throw
    it away and leave the pack unusable until its next full charge -- which
    on a system that gets deployed to several times a day meant it was
    almost never usable. None of that information was actually lost: the
    current it needs has been written to InfluxDB at every poll all along,
    so the counter can simply be recomputed on startup instead of restarted.

    Integrates in Python rather than with Flux's integral(), which
    interpolates straight across gaps in the series. A gap is exactly what
    must NOT be interpolated here: it means the poller was not reading, so
    the current that flowed during it is unknown, and smoothing over it
    would silently invent charge. Gaps longer than max_gap_s are skipped and
    their duration returned as `gap_s` so the caller can decide whether the
    result is trustworthy.

    Returns None if no anchor exists in the lookback window (a pack that has
    not reached full charge recently enough to be sure of), otherwise
    {"ah", "anchor_ts", "gap_s", "samples"}.
    """
    headers = {
        "Authorization": f"Token {token}",
        "Content-Type": "application/vnd.flux",
        "Accept": "application/csv",
    }

    async def _query(flux: str) -> list[list[str]]:
        async with session.post(
            f"{url}/api/v2/query", params={"org": org}, headers=headers, data=flux,
            timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            resp.raise_for_status()
            text = await resp.text()
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith(",result"):
                continue
            rows.append(line.split(","))
        return rows

    # The anchor: the newest sample where this pack declared itself full.
    # Same two-sided test the live counter uses -- cell voltage high, OR the
    # pack's own remaining_ah having reached nominal -- because cell_max only
    # stays high while charge current is flowing.
    def _anchor_flux(days: int) -> str:
        return (
        f'from(bucket: "{bucket}")\n'
        f"  |> range(start: -{days}d)\n"
        f'  |> filter(fn: (r) => r._measurement == "battery" and r.device == "{device}")\n'
        f'  |> filter(fn: (r) => r._field == "soc" or r._field == "cell_max_mv" or r._field == "remaining_ah")\n'
        f'  |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")\n'
        f"  |> filter(fn: (r) => r.soc >= {anchor_soc} and "
        f"(r.cell_max_mv >= {anchor_cell_mv} or r.remaining_ah >= {nominal_ah * anchor_nominal_frac}))\n"
        f"  |> last(column: \"_time\")\n"
        f'  |> keep(columns: ["_time"])\n'
        )

    # Short window first. Pivoting three fields across weeks of 5-second
    # data is by far the most expensive part of this, and a healthy pack
    # reaches full most days -- so the usual case should not pay for the
    # worst one. Widen only if nothing turns up.
    rows = await _query(_anchor_flux(3))
    if not rows:
        rows = await _query(_anchor_flux(lookback_days))
    if not rows:
        return None
    anchor_iso = rows[-1][-1].strip()
    anchor_ts = _parse_ts(anchor_iso)
    if anchor_ts is None:
        return None

    # Mean current per 30 s. The MEAN over a window times that window's
    # length is the charge that actually flowed through it, so a coarser
    # window costs accuracy only across gaps -- which are handled explicitly
    # below -- while keeping a multi-day rebuild to a few thousand rows.
    series_flux = (
        f'from(bucket: "{bucket}")\n'
        f"  |> range(start: {anchor_iso})\n"
        f'  |> filter(fn: (r) => r._measurement == "battery" and r.device == "{device}" and r._field == "current")\n'
        f"  |> aggregateWindow(every: 30s, fn: mean, createEmpty: false)\n"
        f'  |> keep(columns: ["_time", "_value"])\n'
    )
    rows = await _query(series_flux)
    pts = []
    for r in rows:
        if len(r) < 2:
            continue
        ts, val = _parse_ts(r[-2].strip()), r[-1].strip()
        if ts is None or not val:
            continue
        try:
            pts.append((ts, float(val)))
        except ValueError:
            continue
    pts.sort()

    ah, gap_s = float(nominal_ah), 0.0
    for i in range(1, len(pts)):
        dt = pts[i][0] - pts[i - 1][0]
        if 0 < dt <= max_gap_s:
            ah += ((pts[i][1] + pts[i - 1][1]) / 2) * dt / 3600
        elif dt > max_gap_s:
            gap_s += dt
    return {"ah": min(max(ah, 0.0), float(nominal_ah)),
            "anchor_ts": anchor_ts, "gap_s": gap_s, "samples": len(pts)}
