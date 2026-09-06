"""Grid-charge-current planner -- computes how many amps set_ac_charge_current
should be set to so the battery bank reaches (close to) 100% by the end of
today's super-off-peak schedule, while leaving room for solar to do as much
of the work as possible instead of grid.

The formula (worked out by hand first, this just automates it):

    deficit_ah  = nominal_ah - remaining_ah        (how much is left to add)
    solar_ah    = max(0, gross_solar_ah - baseline_load_ah)
                                                    (gross_solar_ah: the
                                                     forecast's raw PV
                                                     production, converted
                                                     to Ah; baseline_load_ah:
                                                     the inverter/house's own
                                                     steady draw over the
                                                     same hours, served from
                                                     that solar FIRST -- see
                                                     compute()'s docstring)
    needed_ah   = deficit_ah + usage_ah - solar_ah  (usage: expected/actual
                                                      draw in the protected
                                                      morning window)
    amps        = needed_ah / hours_remaining       (spread across the
                                                      off-peak grid hours
                                                      still ahead today)

Run by app/poller.py's Runner (see _charge_plan_loop there): once at
midnight, with an ESTIMATED usage_ah (the same weekday/weekend gap from
the most recent comparable day, via app/influx_query.py) and a same-day
forecast; then again at each of `recompute_times` (10:00/11:00/12:00/13:00
in the worked example), with a freshly-fetched forecast for just the
remaining window each time -- so an early over/under-estimate in the
SOLAR side corrects itself through the window. usage_ah itself drops to
0 at every recompute, deliberately -- by then the usage_window has
already happened, and its effect is already baked into remaining_ah (a
real measurement), so adding it again would double-count that exact
drain on top of the deficit that already reflects it. Everything here is
a pure function -- no I/O, no clock reads -- so the arithmetic can be
tested and reasoned about on its
own; poller.py's job is only to gather the inputs and call compute().
"""

from __future__ import annotations

import math
from datetime import date, datetime, time as dtime, timedelta, tzinfo as tzinfo_t

from automation import day_kind
from forecast import kwh_between


def parse_hhmm(s: str) -> dtime:
    hh, mm = s.split(":")
    return dtime(int(hh), int(mm))


def windows_for_kind(windows_cfg: dict, kind: str) -> list[tuple[dtime, dtime]]:
    """windows_cfg is charge_plan.windows from config.yaml: {"weekday": [[start,end],...],
    "weekend_or_holiday": [[start,end],...]}. Returns that kind's list as
    parsed time objects, or [] if it has no entry (nothing scheduled)."""
    raw = windows_cfg.get(kind) or []
    return [(parse_hhmm(s), parse_hhmm(e)) for s, e in raw]


def windows_for_day(windows_cfg: dict, today: date, holidays: set[date]) -> list[tuple[dtime, dtime]]:
    """windows_for_kind() for today's own kind."""
    return windows_for_kind(windows_cfg, day_kind(today, holidays))


def hours_remaining_from(windows_today: list[tuple[dtime, dtime]], from_t: dtime) -> float:
    """Total hours across `windows_today` that fall at/after `from_t`. A
    window entirely before from_t contributes 0; one straddling it
    contributes only its remaining portion (this is what makes the same
    windows config serve the midnight run, where every window counts in
    full, and every recompute run, where only windows at/after that
    recompute's own anchor time do)."""
    total = 0.0
    base = date(2000, 1, 1)   # arbitrary -- only used to subtract two times
    for start, end in windows_today:
        s = max(start, from_t)
        if end > s:
            total += (datetime.combine(base, end) - datetime.combine(base, s)).total_seconds() / 3600
    return total


def previous_day_of_kind(today: date, kind: str, holidays: set[date], max_lookback: int = 14) -> date | None:
    """The most recent day before `today` that's the given kind (weekday or
    weekend_or_holiday) -- explicit `kind` rather than "same as today", so
    a config-page preview can ask "what would a weekday estimate look like"
    even on a weekend, and vice versa. None if nothing matches within
    max_lookback days (only likely if holidays is badly misconfigured,
    e.g. every day marked a holiday)."""
    d = today
    for _ in range(max_lookback):
        d = d - timedelta(days=1)
        if day_kind(d, holidays) == kind:
            return d
    return None


def previous_matching_day(today: date, holidays: set[date], max_lookback: int = 14) -> date | None:
    """previous_day_of_kind(), using today's OWN kind -- a Monday's
    estimate compared against the last weekday (Friday, typically), not
    literally "yesterday" (Sunday, a different kind of day entirely)."""
    return previous_day_of_kind(today, day_kind(today, holidays), holidays, max_lookback)


def solar_kwh_for_windows(series: list[dict], today: date, windows_today: list[tuple[dtime, dtime]],
                           from_t: dtime, zone: tzinfo_t) -> float:
    """Forecast solar (kWh) inside today's charge windows, restricted to
    the portion at/after from_t -- the same clipping hours_remaining_from
    does for hours, applied to forecast.kwh_between's datetime ranges
    instead of a plain duration. A window entirely before from_t
    contributes nothing (it's already in the past by the time this runs)."""
    total = 0.0
    for start, end in windows_today:
        s = max(start, from_t)
        if end <= s:
            continue
        total += kwh_between(series, datetime.combine(today, s, zone), datetime.combine(today, end, zone))
    return round(total, 4)


def compute(remaining_ah: float, nominal_ah: float, usage_ah: float, solar_kwh: float,
            nominal_voltage_v: float, hours_remaining: float,
            min_a: float, max_a: float, baseline_load_w: float = 0.0) -> dict:
    """The formula, plus every intermediate value -- returned, not just
    logged, so the caller (poller.py) can publish the full breakdown for
    the settings page to display verbatim. A user who can see
    "deficit 200 - solar 40 + usage 15 = 175, / 10h = 17.5A -> round up to
    18A, clamped to 45A max -> 18A" can sanity-check the automation the
    same way this project insists on sanity-checking a register decode -- not just trust
    a number appearing in a text box.

    `baseline_load_w` is the inverter/house's own steady draw, served from
    solar FIRST before any surplus reaches the battery -- the solar
    forecast is gross PV production, not what's left over for charging, so
    without this correction the plan always overestimates solar's
    contribution and undercharges by exactly that gap. Subtracted as Ah
    over `hours_remaining` (same conversion as solar_kwh's own), floored
    at 0 -- a baseline load bigger than the forecast solar just means
    solar contributes nothing to charging this window, not a negative
    contribution (that shortfall already shows up through usage_ah, which
    is measured Ah drawn from the battery, not derived from this load
    figure)."""
    deficit_ah = max(0.0, nominal_ah - remaining_ah)
    solar_ah_gross = (solar_kwh * 1000 / nominal_voltage_v) if nominal_voltage_v else 0.0
    baseline_ah = ((baseline_load_w * hours_remaining) / nominal_voltage_v) if nominal_voltage_v else 0.0
    solar_ah = max(0.0, solar_ah_gross - baseline_ah)
    needed_ah = deficit_ah + usage_ah - solar_ah
    raw_a = needed_ah / hours_remaining if hours_remaining > 0 else 0.0
    # set_ac_charge_current (register 168) has no fractional resolution --
    # it's a plain whole-amp register (scale=1). Round UP, not to nearest:
    # undershooting risks not reaching full by the target time (this
    # planner's whole point), while overshooting by less than 1 A is
    # negligible. Ceiling happens BEFORE the min/max clamp, so a value
    # that rounds up past max_a still gets pulled back down to the
    # configured ceiling rather than exceeding it.
    applied_a = min(max_a, max(min_a, math.ceil(raw_a)))
    return {
        "remaining_ah": round(remaining_ah, 2),
        "nominal_ah": round(nominal_ah, 2),
        "deficit_ah": round(deficit_ah, 2),
        "usage_ah": round(usage_ah, 2),
        "solar_kwh": round(solar_kwh, 3),
        "nominal_voltage_v": nominal_voltage_v,
        "baseline_load_w": baseline_load_w,
        "solar_ah_gross": round(solar_ah_gross, 2),
        "baseline_ah": round(baseline_ah, 2),
        "solar_ah": round(solar_ah, 2),
        "needed_ah": round(needed_ah, 2),
        "hours_remaining": round(hours_remaining, 2),
        "raw_a": round(raw_a, 2),
        "min_a": min_a,
        "max_a": max_a,
        "applied_a": applied_a,
    }
