"""Solar forecast -- Open-Meteo GTI -> expected PV watts.

Ported from nodered/flows.json's "04 forecast fetch" + "05 forecast model"
(removed, along with the rest of Node-RED). One thing was fixed, not
preserved, during the port:

BUG FIXED: Open-Meteo returns hourly timestamps as local wall-clock strings
for the requested timezone ("2026-08-17T14:00", no UTC offset) when a
`timezone` param is passed. The original JS parsed these with `new
Date(str)` -- and a date-time string with no timezone designator is parsed
by JS as being in the RUNTIME's OWN system timezone, not the site's.
Verified directly: `new Date("2026-08-17T14:00")` on a machine whose own
system TZ is America/Los_Angeles parses to 21:00 UTC (correct, but only
because the two timezones happened to match); on a machine set to UTC (the
default for basically every Docker base image, and nothing in this project
ever set the container's TZ) the same string parses to 14:00 UTC -- silently
wrong by however many hours the site's timezone differs from the
container's. This touched "today"/"tomorrow" bucketing, "remaining today",
and the current/next-hour lookup used for the dashboard's headline numbers.
Fixed here by parsing every Open-Meteo timestamp explicitly against the
site's own tz via zoneinfo, independent of whatever timezone the container
itself happens to be running in.
"""

import math
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp

# Panel geometry -- AS INSTALLED, not the pvlib-optimal values. Not part of
# the web-managed config (unlike site coordinates): a physical fact about
# the array, changed only if the array itself is reconfigured.
#   (60 deg was the modelled best fixed tilt for the 4-9pm peak window; the
#   ground mount is actually at 20.)
#
# BOTH VALUES ARE CONFIRMED AGAINST MEASURED PRODUCTION -- don't "fix" them.
# Swept 66 tilt/azimuth combinations against 26 days of clear-sky output
# (Sep 20 - Oct 16 2026): due west at 20 deg reproduces the measured shape
# to within 6% every hour from 10:00 to 15:00. Note the trap that makes it
# look wrong: Open-Meteo's hourly solar values are means over the PRECEDING
# hour, so comparing the row stamped 10:00 against measured 10:00-11:00
# lags the forecast by an hour and makes a west-facing array look like it
# should be facing south-southeast. It should not. kwh_between() below
# handles the convention correctly; ad-hoc analysis must too.
ARRAY = {
    "stc_w": 800,              # 8 x ECO-WORTHY 100 W in series
    "tilt_deg": 20,
    "azimuth_north_deg": 270,  # 270 = due west, north-referenced
}

# Horizon (shading) profile -- this array does NOT see a clear horizon, and
# pretending it does cost the charge planner real money (see EFF below).
# Fitted from the same 26 days: below these solar elevations the measured
# output collapses to roughly the diffuse fraction, and above them the
# unmasked model is already right to within a few percent.
#
# Keyed on SOLAR ELEVATION, not hour of day, deliberately: the obstruction
# is fixed in space, so an elevation threshold stays correct as the sun's
# path moves through the year. An hour-of-day correction table would fit
# this month and silently rot by the next solstice.
#
# East and west differ because they are different obstructions -- the
# morning side blocks nearly twice as high as the evening side. Only
# Sep/Oct sun paths are represented so far, so the elevations are best
# determined for the ~19-55 deg band; refit when a full year has
# accumulated. `diffuse_frac` is what still gets through when the direct
# beam is blocked, measured, not assumed.
HORIZON = {
    "east": {"deg": 34.0, "ramp_deg": 4.0, "diffuse_frac": 0.20},
    "west": {"deg": 19.0, "ramp_deg": 8.0, "diffuse_frac": 0.20},
}

HOURS = 48

# NOCT cell-temperature derate model:
#   T_cell = T_air + (GTI / 800) * (NOCT - 20)
#   P = P_stc * (GTI / 1000) * (1 + GAMMA * (T_cell - 25)) * EFF
GAMMA = -0.0038   # module temp coefficient of Pmax, per deg C (typical mono/poly)
NOCT = 45         # nominal operating cell temperature, deg C
# System efficiency -- the one number to tune. Absorbs MPPT efficiency,
# wiring/connector losses, soiling, module mismatch, and whatever the
# transposition model gets wrong at this site. Fit against CLEAR days
# only, comparing against pv_total_w_corrected (derive.py) -- never the
# inverter's own *_today_kwh, which overstates by ~20% and would bias this
# up by the same amount. A residual that varies by TIME OF DAY rather than
# by amount means the tilt/azimuth don't match the real installation, or
# that something is shading the array -- fix the geometry or HORIZON
# before touching this.
#
# 1.178 is a least-squares fit over 147 clear, uncurtailed hours with the
# HORIZON mask applied, and it replaces a long-standing 0.88. The old
# value made the forecast just 73% of measured output across the 10:00-14:00
# charge window, so the planner kept buying grid amps for a deficit that
# solar was about to cover -- the bank would hit 100% around 12:30 against
# a 14:00 target. With this and HORIZON the window lands at 98% of actual.
#
# Above 1.0 is not "negative losses": it means the 800 W nameplate
# understates what this array delivers against Open-Meteo's GTI here
# (isotropic transposition at 20 deg tilt, an assumed albedo, and panels
# that evidently beat their rating). Only the product matters to the
# model, and stc_w x EFF = 942 W is what fits. If the array is ever
# re-rated or re-stringed, refit rather than carrying this number over.
EFF = 1.178
GTI_FLOOR = 15  # below this the model is noise: low sun, MPPT not started


def _r(x, n):
    # float() before round(): round() on a plain int input returns an int,
    # not a rounded float -- and these values come from Open-Meteo's raw
    # JSON, where a whole-number reading (very common: cloud cover, night-
    # time irradiance) parses as a Python int. A field that's an int this
    # hour and a float the next is exactly what trips InfluxDB's per-field
    # type lock (see remaining_ah/temperatures_c's identical bug in
    # app/eg4ll.py).
    return None if x is None else round(float(x), n)


def _f(x):
    """Same float-safety as _r(), for fields that pass straight through
    from Open-Meteo with no rounding of their own (ghi/dni/dhi/cloud/t_air)."""
    return None if x is None else float(x)


def _sun_position(dt: datetime, lat: float, lon: float) -> tuple[float, float]:
    """Solar elevation and north-referenced azimuth in degrees.

    NOAA's low-precision algorithm -- accurate to well under a degree,
    which is far finer than the slop in a horizon profile fitted from
    hourly production. `dt` must be timezone-aware; only its absolute
    instant is used, so the site's zone vs UTC cannot matter here.
    """
    # Days from J2000.0 (2000-01-01 12:00 UTC). The Unix epoch is
    # JD 2440587.5 and J2000 is JD 2451545.0, hence the 10957.5.
    n = dt.timestamp() / 86400.0 - 10957.5
    mean_long = math.radians((280.460 + 0.9856474 * n) % 360)
    mean_anom = math.radians((357.528 + 0.9856003 * n) % 360)
    ecl_long = (mean_long + math.radians(1.915) * math.sin(mean_anom)
                + math.radians(0.020) * math.sin(2 * mean_anom))
    obliq = math.radians(23.439 - 4e-7 * n)
    decl = math.asin(math.sin(obliq) * math.sin(ecl_long))
    right_asc = math.atan2(math.cos(obliq) * math.sin(ecl_long), math.cos(ecl_long))
    gmst_h = (18.697375 + 24.065709824279 * n) % 24
    hour_angle = math.radians((gmst_h * 15 + lon) % 360) - right_asc
    lat_r = math.radians(lat)
    elev = math.asin(math.sin(lat_r) * math.sin(decl)
                     + math.cos(lat_r) * math.cos(decl) * math.cos(hour_angle))
    # atan2 form is referenced from SOUTH and increases westward; +180
    # converts to the usual north-referenced compass bearing.
    azim = math.atan2(math.sin(hour_angle),
                      math.cos(hour_angle) * math.sin(lat_r)
                      - math.tan(decl) * math.cos(lat_r))
    return math.degrees(elev), (math.degrees(azim) + 180) % 360


def horizon_transmission(elev_deg: float, azim_deg: float) -> float:
    """Fraction of modelled output that actually reaches the array, given
    where the sun is -- 1.0 in the clear, `diffuse_frac` behind the
    obstruction, ramped linearly between so a forecast doesn't step by a
    factor of five between two adjacent hours.

    See ARRAY/HORIZON above for how the profile was measured. Picking the
    side by azimuth (east of due north-south vs west of it) is what makes
    the asymmetry possible; a single threshold under-forecasts the whole
    afternoon to fix the morning.
    """
    h = HORIZON["east"] if azim_deg < 180 else HORIZON["west"]
    clear = max(0.0, min(1.0, (elev_deg - h["deg"]) / h["ramp_deg"]))
    return h["diffuse_frac"] + (1.0 - h["diffuse_frac"]) * clear


def kwh_between(series: list[dict], start: datetime, end: datetime) -> float:
    """Sum of forecast energy (kWh) for `series` within [start, end), pro-
    rated for an entry whose backward-hour span (p["dt"] - 1h, p["dt"]] --
    see model()'s docstring) only partly overlaps the range -- a window
    boundary falling mid-hour (e.g. `from_t` ticking forward continuously
    between recompute anchors, see _charge_plan_loop) counts only the
    fraction of that hour actually still ahead of it, not the whole hour
    or none of it. `start`/`end` must be timezone-aware and in the same
    zone `series` was built with (model()'s own `zone`), or the overlap
    math silently means nothing."""
    total = 0.0
    for p in series:
        p_start, p_end = p["dt"] - timedelta(hours=1), p["dt"]
        overlap_s = (min(p_end, end) - max(p_start, start)).total_seconds()
        if overlap_s > 0:
            total += p["w"] / 1000 * (overlap_s / 3600)
    return round(total, 4)


async def fetch_raw(session: aiohttp.ClientSession, lat: float, lon: float, tz: str) -> dict:
    """Raw Open-Meteo response. Raises on network/HTTP failure."""
    # AZIMUTH CONVENTION -- the usual trap. Open-Meteo is SOUTH-referenced
    # (0=south, -90=east, +90=west), not the north-referenced 0-360 used by
    # pvlib, HA, and most compass apps.
    om_az = ARRAY["azimuth_north_deg"] - 180
    params = {
        "latitude": lat, "longitude": lon, "timezone": tz,
        "forecast_days": math.ceil(HOURS / 24) + 1,
        "tilt": ARRAY["tilt_deg"], "azimuth": om_az,
        "hourly": ",".join([
            "global_tilted_irradiance",   # plane-of-array, what drives output
            "shortwave_radiation",        # horizontal GHI, for sanity checking
            "direct_normal_irradiance",
            "diffuse_radiation",
            "cloud_cover",
            "temperature_2m",             # for the cell-temperature derate
            "wind_speed_10m",             # panels run cooler in wind
        ]),
    }
    async with session.get(
        "https://api.open-meteo.com/v1/forecast", params=params,
        timeout=aiohttp.ClientTimeout(total=15),
    ) as resp:
        resp.raise_for_status()
        return await resp.json()


def model(raw: dict, tz: str) -> dict:
    """GTI -> expected watts, plus forecast-vs-actual bookkeeping.

    Returns {"fields", "hourly_points"}: fields is the current-conditions
    point (measurement "forecast") and the energy/derived/forecast MQTT
    payload; hourly_points is the full per-hour series (measurement
    "forecast_hourly"), one row per hour including future ones, so the
    dashboard's chart survives a restart instead of depending on a retained
    MQTT payload alone.
    """
    zone = ZoneInfo(tz)
    hourly = raw.get("hourly") or {}
    times = hourly.get("time") or []
    if not times:
        raise ValueError("Open-Meteo returned no hourly block")
    # Open-Meteo echoes back the grid point it actually served, which is up
    # to a few km from the configured site -- irrelevant for sun position,
    # and it saves plumbing the site config down here just for this.
    lat = float(raw.get("latitude"))
    lon = float(raw.get("longitude"))

    # GTI is a BACKWARD average over the preceding hour, assuming a fixed
    # 20% albedo and an isotropic sky -- the crude transposition model; at a
    # steep tilt and low sun it will differ from Perez by a few percent.
    series = []
    for i, t in enumerate(times):
        gti = (hourly.get("global_tilted_irradiance") or [None] * len(times))[i]
        if gti is None:
            continue
        # Open-Meteo's local-time string, explicitly parsed as the SITE's
        # timezone -- not the container's. See module docstring.
        local_dt = datetime.strptime(t, "%Y-%m-%dT%H:%M").replace(tzinfo=zone)
        t_air = (hourly.get("temperature_2m") or [None] * len(times))[i]

        w, t_cell, shade = 0.0, t_air, 1.0
        if gti >= GTI_FLOOR:
            t_cell = t_air + (gti / 800) * (NOCT - 20) if t_air is not None else None
            if t_cell is not None:
                w = ARRAY["stc_w"] * (gti / 1000) * (1 + GAMMA * (t_cell - 25)) * EFF
                # Shading, from where the sun actually is at the MIDDLE of
                # the hour this row describes -- which is local_dt minus 30
                # minutes, because the row is a backward average over
                # (local_dt - 1h, local_dt]. Using local_dt itself would
                # place the sun an entire half-hour late and smear the
                # horizon crossing into the wrong hour.
                elev, azim = _sun_position(local_dt - timedelta(minutes=30), lat, lon)
                shade = horizon_transmission(elev, azim)
                w *= shade
                # The array cannot make more than it is rated to, EFF and
                # all; also guards against a bad GTI value producing
                # nonsense. Scaled by EFF because that is what the fit says
                # this array actually delivers (see EFF) -- clamping at the
                # bare nameplate would quietly truncate every clear midday
                # hour in summer.
                w = max(0.0, min(w, ARRAY["stc_w"] * EFF))

        series.append({
            "dt": local_dt,
            "day": local_dt.date(),
            "gti": _r(gti, 1),
            # So a low forecast hour can be told apart as "overcast" vs
            # "behind the horizon" from the stored series alone.
            "shade": _r(shade, 3),
            "ghi": _f((hourly.get("shortwave_radiation") or [None] * len(times))[i]),
            "dni": _f((hourly.get("direct_normal_irradiance") or [None] * len(times))[i]),
            "dhi": _f((hourly.get("diffuse_radiation") or [None] * len(times))[i]),
            "cloud": _f((hourly.get("cloud_cover") or [None] * len(times))[i]),
            "t_air": _f(t_air),
            "t_cell": _r(t_cell, 1) if t_cell is not None else None,
            "w": _r(w, 1),
        })

    now = datetime.now(zone)
    today = now.date()
    tomorrow = today + timedelta(days=1)

    # Daily totals. GTI-derived watts is a backward-hour average, so
    # watts x 1h = Wh directly -- no integration needed.
    days_kwh: dict = {}
    for p in series:
        days_kwh[p["day"]] = days_kwh.get(p["day"], 0.0) + p["w"] / 1000

    # Current and next-hour values for the live dashboard. Open-Meteo's
    # 14:00 row is the average over 13:00-14:00, so "now" falls in the row
    # whose timestamp is the END of the current hour: the first one after
    # now. The next hour is the row after that.
    cur = nxt = None
    for i, p in enumerate(series):
        if p["dt"] > now:
            if p["dt"] - now <= timedelta(hours=1):
                cur = p
                nxt = series[i + 1] if i + 1 < len(series) else None
            break
    # Cloud cover and air temperature are instantaneous AT their timestamp,
    # not hourly means, so for those "now" is the latest row already reached.
    inst = next((p for p in reversed(series) if p["dt"] <= now), None)

    fields = {
        # 0.0, not 0 -- these are float fields once a current/next point
        # exists; falling back to a bare int here on the (rare) edge case
        # of no matching hour would be the same type flip _f()/_r() above
        # exist to prevent, just triggered by absence instead of a zero
        # reading.
        "forecast_w": cur["w"] if cur else 0.0,
        "forecast_w_next": nxt["w"] if nxt else 0.0,
        "gti": cur["gti"] if cur else 0.0,
        "ghi": cur["ghi"] if cur else 0.0,
        "cloud_cover": inst["cloud"] if inst else None,
        "t_air": inst["t_air"] if inst else None,
        "t_cell": cur["t_cell"] if cur else None,
        "forecast_today_kwh": _r(days_kwh.get(today, 0.0), 3),
        "hours": len(series),
    }

    # Remaining generation today -- the number that actually drives a
    # decision about whether to grid-charge before the peak window.
    remain = sum(p["w"] / 1000 for p in series if p["day"] == today and p["dt"] >= now)
    fields["forecast_remaining_kwh"] = _r(remain, 3)
    fields["forecast_tomorrow_kwh"] = _r(days_kwh.get(tomorrow, 0.0), 3)

    hourly_points = [{
        "measurement": "forecast_hourly",
        "timestamp": p["dt"],
        "tags": {"role": "forecast", "source": "open-meteo"},
        "fields": {
            # `or 0` would substitute a bare int 0 whenever the real value is
            # exactly 0.0 (falsy) -- cloud cover and nighttime irradiance are
            # both routinely exactly zero, so that pattern reintroduces the
            # same int/float type flip _f()/_r() above exist to prevent.
            "w": p["w"], "gti": p["gti"], "shade": p["shade"],
            "ghi": p["ghi"] if p["ghi"] is not None else 0.0,
            "cloud": p["cloud"] if p["cloud"] is not None else 0.0,
            "t_air": p["t_air"] if p["t_air"] is not None else 0.0,
            "t_cell": p["t_cell"] if p["t_cell"] is not None else 0.0,
        },
    } for p in series]

    return {
        "fields": fields,
        "tick_ts": now.timestamp(),
        "hourly_points": hourly_points,
        # Raw per-hour series with real datetime objects (as opposed to
        # hourly_points' Influx-point shape or series_for_mqtt's string
        # timestamps) -- for callers that need to filter by an arbitrary
        # local-time window rather than just "today"/"tomorrow"/"remaining".
        # See kwh_between() below; app/charge_planner.py is the first user.
        "series": series,
        # For the retained energy/derived/forecast MQTT payload -- unlike
        # live state topics, this one IS retained: it publishes only once an
        # hour, so a page loaded in between would otherwise see nothing, and
        # a slightly-old hourly forecast is still correct (unlike a stale
        # power reading, which would be a lie).
        "series_for_mqtt": [
            {"t": p["dt"].strftime("%Y-%m-%dT%H:%M"), "w": p["w"], "cloud": p["cloud"]}
            for p in series[:48]
        ],
    }
