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
                                                     to Ah and then scaled
                                                     by PV_TO_BATTERY_EFF
                                                     -- only ~89% of what
                                                     the panels make
                                                     reaches the pack;
                                                     baseline_load_ah:
                                                     the inverter/house's own
                                                     steady draw over the
                                                     DAYLIGHT hours only, not
                                                     the whole window -- see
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


def active_window_index(windows_today: list[tuple[dtime, dtime]], from_t: dtime) -> int | None:
    """Which window a recompute at `from_t` belongs to: the one containing
    from_t, else the next one still ahead, else the last (from_t is past
    them all). None only for an empty list. Windows are in config order,
    which is chronological -- index 0 is "Window 1", 1 is "Window 2"."""
    if not windows_today:
        return None
    for i, (start, end) in enumerate(windows_today):
        if from_t < end:
            return i
    return len(windows_today) - 1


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


def usage_fraction_remaining(from_t: dtime, u_start: dtime, u_end: dtime) -> float:
    """How much of usage_window's ESTIMATED draw is still ahead of
    `from_t`, as a fraction of the full estimate -- 1.0 before the window
    starts (none of it has happened yet, so the whole estimate still
    applies), 0.0 at/after it ends (all of it has, real drain already
    showing up in remaining_ah -- see the recompute-slot 0 case this
    replaces at the window's exact end), linear in between.

    Without this, usage_ah stayed the FULL estimate for the entire window
    (e.g. still 33.82 Ah at 06:30, thirty minutes into a 06:00-10:00
    window), double-weighting the portion that has already drained --
    that portion is simultaneously counted here AND already reflected in
    the live remaining_ah the deficit is computed from. Scaling it down
    continuously as the window plays out keeps only the NOT-YET-HAPPENED
    portion in the forecast term, the same principle recompute's hard cut
    to 0 uses, just gradual instead of a single step at the window's end."""
    if u_end <= u_start or from_t <= u_start:
        return 1.0
    if from_t >= u_end:
        return 0.0
    base = date(2000, 1, 1)
    total = (datetime.combine(base, u_end) - datetime.combine(base, u_start)).total_seconds()
    remaining = (datetime.combine(base, u_end) - datetime.combine(base, from_t)).total_seconds()
    return remaining / total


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


def solar_hours_for_windows(series: list[dict], today: date, windows_today: list[tuple[dtime, dtime]],
                             from_t: dtime, zone: tzinfo_t) -> float:
    """Hours in `series` with nonzero forecast production (w > 0 --
    forecast.py's own GTI_FLOOR already zeroes out negligible low-sun
    hours, so this is "hours the model considers daylight", not literally
    any nonzero float) that fall within today's charge windows, clipped to
    at/after from_t -- same window-clipping as solar_kwh_for_windows.

    Pro-rated per hour, same overlap math as forecast.kwh_between, NOT a
    plain count of matching hourly buckets -- from_t ticks forward
    continuously between recompute anchors (see _charge_plan_loop), so it
    routinely lands mid-hour; counting that hour as either a full 1.0 or a
    flat 0 (depending on which side of the bucket's own timestamp from_t
    happened to fall) is wrong either way and was the reason this used to
    always read as a whole number even mid-hour, one bucket short or long
    of the truth. A daylight hour split by from_t now contributes exactly
    the fraction of it still ahead, matching what solar_kwh_for_windows
    already counts as available production for that same fraction --
    keeping the two figures (Ah gross and the baseline-load hours it's
    divided against) consistent with each other.

    This is what baseline_load_w gets multiplied by in compute(), NOT
    hours_remaining -- a charge window commonly spans nighttime hours
    (00:00-06:00, or a weekend's full 00:00-14:00) where solar produces
    nothing at all, and the inverter's baseline draw during those hours
    obviously didn't come from solar it never had. Scaling the baseline
    subtraction by the full window duration over-subtracts by roughly the
    ratio of nighttime to daylight hours in that window -- on a 14-hour
    weekend window with ~7 daylight hours, that's 2x too much, wiping out
    most or all of the solar credit instead of just the amount solar
    actually would have covered for that draw."""
    total = 0.0
    for start, end in windows_today:
        s = max(start, from_t)
        if end <= s:
            continue
        s_dt, e_dt = datetime.combine(today, s, zone), datetime.combine(today, end, zone)
        for p in series:
            if p["w"] <= 0:
                continue
            p_start, p_end = p["dt"] - timedelta(hours=1), p["dt"]
            overlap_s = (min(p_end, e_dt) - max(p_start, s_dt)).total_seconds()
            if overlap_s > 0:
                total += overlap_s / 3600
    return round(total, 2)


# Delivery correction for the EG4 6000XP's AC charge current.
#
# What this register asks for is not what reaches the battery. Fitted
# against 985 five-minute samples of real overnight grid charging across 19
# distinct settings from 11 A to 56 A (R2 0.9956, RMSE 0.75 A, every
# setting's median within 0.3 A):
#
#     delivered = 0.9437 x requested - 1.4754
#
# So a request for 54 A puts 49.5 A into the bank -- a proportional loss of
# about 5.6% plus a fixed ~1.5 A, which is the shape of conversion
# efficiency plus standby draw. Same character as the PV current offset
# this project already corrects for, and measured the same way rather than
# assumed.
#
# It matters because the planner's whole job is "put this many amp-hours in
# by this time". On 2026-10-07 it needed 53.35 A average, requested 54, got
# 49.5, and finished at 05:25 against an 05:00 target -- the deficit was
# achievable (58 A was within max_a 60) but it asked for what it wanted
# instead of what would produce it.
#
# Samples were restricted to pack_count == 3. A pack missing from the bank
# sum under-reports current and would fit the inverter to a monitoring gap:
# the first pass at this caught four hours of lls_1 being offline on
# 2026-10-05 and read it as the inverter delivering 34 A when it was
# actually delivering 51 A to a bank that was only counting two thirds of
# itself.
#
# Re-fit if the inverter, the battery bank voltage, or the AC supply
# changes materially.
DELIVERY_SLOPE = 0.9437
DELIVERY_INTERCEPT = -1.4754

# Fraction of PV input power that actually reaches the battery. The solar
# forecast predicts power at the PV terminals (app/forecast.py's EFF is
# fitted against pv_total_w_corrected), but MPPT and conversion take their
# cut before any of it becomes amp-hours in the pack, so crediting forecast
# kWh straight into the bank over-counts by this much.
#
# Measured, not assumed. Regressed over 2708 clean five-minute samples
# (Sep 25 - Oct 16 2026: all three packs reporting so the bank sum is
# honest, loads bypassed, net charging), against the BMS shunts rather than
# the inverter's own battery_charge_w -- which is no use here, because the
# inverter DERIVES it as pv + ac_charge and so reports the overhead as
# zero by construction:
#
#   bank_charge_W = 0.8876 x pv_W + 0.9469 x ac_charge_W - 56.5
#                                               RMSE 7.7 W
#
# Three distinct overheads, and worth knowing which lives where:
#   - 0.9469 on the grid path is DELIVERY_SLOPE above, independently
#     refound (0.9437 from 985 overnight samples). Same hardware.
#   - the 56.5 W fixed term is standby and fans, and is carried by
#     DELIVERY_INTERCEPT (-1.4754 A = 76 W at 51.2 V), which the overnight
#     fit folded in. So it is already accounted for in any plan that asks
#     for grid amps at all -- adding it here too would double-count it.
#   - 0.8876 on the PV path is this constant, and it was accounted for
#     NOWHERE until now. It is a bigger loss than the grid path's, which
#     is the opposite of what one might guess.
#
# The one gap left: a window whose plan lands at exactly 0 grid amps gets
# no intercept, so the 57 W fixed overhead goes unmodelled for those hours
# -- about 4.5 Ah across a 4-hour window. The hourly recomputes absorb it,
# since each one re-reads the real remaining_ah and sees the shortfall as a
# larger deficit. Deliberately not modelled twice to chase it.
PV_TO_BATTERY_EFF = 0.8876


def request_for(delivered_a: float) -> float:
    """The register value whose RESULT is `delivered_a` amps at the battery.

    Returns 0 for a non-positive target rather than inverting the fit --
    the intercept alone would otherwise turn "charge at 0 A" into a request
    for 1.6 A, i.e. asking the inverter to charge when the plan says not
    to."""
    if delivered_a <= 0:
        return 0.0
    return (delivered_a - DELIVERY_INTERCEPT) / DELIVERY_SLOPE


def delivered_for(requested_a: float) -> float:
    """What the battery actually receives when the register is set to
    `requested_a` -- the fit applied forwards, for reporting what a plan
    will really do."""
    return max(0.0, DELIVERY_SLOPE * requested_a + DELIVERY_INTERCEPT)


def compute(remaining_ah: float, nominal_ah: float, usage_ah: float, solar_kwh: float,
            nominal_voltage_v: float, hours_remaining: float,
            min_a: float, max_a: float, baseline_load_w: float = 0.0,
            solar_hours: float = 0.0) -> dict:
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
    contribution and undercharges by exactly that gap.

    THAT PREMISE DOES NOT HOLD ON THIS INVERTER, so the configured value
    should be 0 -- but read the rest of this before concluding the overhead
    it describes is being ignored, because it is NOT.

    The house-load part genuinely doesn't apply. While a charge window is
    active the 6000XP runs the loads on grid bypass: eps_power reads 0 W
    and the grid draw exceeds ac_charge_power by the house load, so solar
    is not serving the house and there is no house load to deduct from it.
    Outside a charge window PV does serve the loads first -- but
    solar_hours_for_windows() only ever counts in-window hours, so those
    hours never reach this calculation.

    The inverter's OWN overhead -- standby, fans, and the conversion losses
    on both the PV and the grid path -- is a different thing, it is real,
    and it is accounted for twice over elsewhere rather than here:
    PV_TO_BATTERY_EFF for the 11% lost between panel and pack, and
    DELIVERY_SLOPE/DELIVERY_INTERCEPT for the 5% plus ~76 W on the grid
    path. Putting it in this term as well would double-count it.

    One claim this docstring used to make, now retracted: that
    battery_charge_w matching pv_total_w_corrected + ac_charge_power to
    within 2% proved all of the PV reaches the battery. It proves nothing
    of the kind -- the inverter DERIVES battery_charge_w as pv + ac_charge,
    so that identity holds by construction and reports the overhead as
    zero no matter how large it is. Against the BMS shunts, which are
    independent, the bank actually receives about 82% of pv + ac_charge.
    Measure this sort of thing against the packs, never against the
    inverter's own arithmetic.

    Finally, the direction, since it is counter-intuitive: raising this
    CUTS the solar credit, so the plan requests MORE grid amps and the
    bank fills EARLIER. It is not a way to compensate for solar being
    under-forecast; for that, fix EFF/HORIZON in app/forecast.py. Subtracted as Ah
    over `solar_hours` -- the count of hours solar actually forecasts
    nonzero production (see charge_planner.solar_hours_for_windows), NOT
    hours_remaining. A charge window commonly spans nighttime hours where
    solar produces nothing at all; the baseline draw during THOSE hours
    obviously didn't come from solar it never had, so scaling by the full
    window duration over-subtracts by roughly the night/day ratio of that
    window -- badly enough on a 14-hour weekend window with ~7 daylight
    hours to wipe out most or all of the solar credit rather than just the
    portion solar would actually have covered. Floored at 0 either way --
    a baseline load bigger than the forecast solar just means solar
    contributes nothing to charging this window, not a negative
    contribution (that shortfall already shows up through usage_ah, which
    is measured Ah drawn from the battery, not derived from this load
    figure)."""
    deficit_ah = max(0.0, nominal_ah - remaining_ah)
    # Forecast kWh is production at the PANELS; only PV_TO_BATTERY_EFF of it
    # survives MPPT and conversion to become amp-hours in the pack.
    solar_ah_pv = (solar_kwh * 1000 / nominal_voltage_v) if nominal_voltage_v else 0.0
    solar_ah_gross = solar_ah_pv * PV_TO_BATTERY_EFF
    baseline_ah = ((baseline_load_w * solar_hours) / nominal_voltage_v) if nominal_voltage_v else 0.0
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
    # raw_a is what must reach the battery; the register has to be asked for
    # more than that. Ceiling AFTER the correction, so rounding up buys a
    # margin on the delivered figure rather than on the request.
    requested_a = request_for(raw_a)
    applied_a = min(max_a, max(min_a, math.ceil(requested_a)))
    return {
        "remaining_ah": round(remaining_ah, 2),
        "nominal_ah": round(nominal_ah, 2),
        "deficit_ah": round(deficit_ah, 2),
        "usage_ah": round(usage_ah, 2),
        "solar_kwh": round(solar_kwh, 3),
        "nominal_voltage_v": nominal_voltage_v,
        # Published as an int: the charge_plan column has held integers
        # since this field existed, and Influx rejects the WHOLE point on a
        # type change -- a configured 0 arriving as 0.0 silently dropped
        # every plan breakdown from 2026-10-16 until this was fixed.
        "baseline_load_w": int(round(baseline_load_w)),
        "solar_hours": solar_hours,
        "solar_ah_pv": round(solar_ah_pv, 2),
        "pv_to_battery_eff": PV_TO_BATTERY_EFF,
        "solar_ah_gross": round(solar_ah_gross, 2),
        "baseline_ah": round(baseline_ah, 2),
        "solar_ah": round(solar_ah, 2),
        "needed_ah": round(needed_ah, 2),
        "hours_remaining": round(hours_remaining, 2),
        "raw_a": round(raw_a, 2),
        "requested_a": round(requested_a, 2),
        "expected_delivered_a": round(delivered_for(applied_a), 2),
        "delivery_shortfall_a": round(raw_a - delivered_for(applied_a), 2),
        "min_a": min_a,
        "max_a": max_a,
        "applied_a": applied_a,
    }


def compute_target(remaining_ah: float, nominal_ah: float, target_pct: float,
                   solar_kwh: float, nominal_voltage_v: float, hours_remaining: float,
                   min_a: float, max_a: float, baseline_load_w: float = 0.0,
                   solar_hours: float = 0.0) -> dict:
    """Alternate to compute() for charge_plan.window1_target_pct and
    window2_target_pct -- targets a FIXED battery level by the end of ONE
    window, given that window's own hours/solar. Written for window 1
    (the rest of this docstring is in those terms); window2_target_pct
    reuses it unchanged for the recompute anchors, where the only
    difference is which window's hours and solar are passed in and that
    100% (compute()'s implicit target) is replaced by the configured %.
    Targets a level by the end of window 1 (the off-peak window
    ending right before usage_window starts) directly, instead of
    compute()'s deficit + an ESTIMATED usage_window draw blended across
    the whole day. The estimate (the same protected-window gap measured
    on the most recent comparable day) can be badly wrong when conditions
    actually change day to day -- e.g. a mild Friday underestimating a
    much hotter Monday's AC load -- and since window 1's own rate is the
    only thing the midnight write actually controls in practice (window 2
    always gets its own fresh rate at the first recompute anchor, before
    window 2 even starts, overriding whatever midnight set), blending in
    a shaky guess about window 2 never bought window 1 anything but risk.
    A fixed target sidesteps the guess entirely: charge at whatever rate
    gets the bank to target_pct% of nominal by window 1's end, full stop.

    deficit_ah = max(0, target_ah - remaining_ah)     (how far below target)
    solar_ah   = max(0, gross_solar_ah - baseline_load_ah)   (same as compute(),
                 restricted to window 1 -- usually ~0, since window 1 is
                 typically overnight, but not assumed to be)
    needed_ah  = deficit_ah - solar_ah
    amps       = needed_ah / hours_remaining           (window 1's own
                 hours only, not the whole day -- see hours_remaining_from
                 called with just [window 1] at the call site)

    No usage_ah term at all -- window 1 ends exactly where usage_window
    begins, so there is nothing of it to estimate or subtract here."""
    target_ah = nominal_ah * (target_pct / 100)
    deficit_ah = max(0.0, target_ah - remaining_ah)
    # Forecast kWh is production at the PANELS; only PV_TO_BATTERY_EFF of it
    # survives MPPT and conversion to become amp-hours in the pack.
    solar_ah_pv = (solar_kwh * 1000 / nominal_voltage_v) if nominal_voltage_v else 0.0
    solar_ah_gross = solar_ah_pv * PV_TO_BATTERY_EFF
    baseline_ah = ((baseline_load_w * solar_hours) / nominal_voltage_v) if nominal_voltage_v else 0.0
    solar_ah = max(0.0, solar_ah_gross - baseline_ah)
    needed_ah = deficit_ah - solar_ah
    raw_a = needed_ah / hours_remaining if hours_remaining > 0 else 0.0
    # Same delivery correction as compute() -- see request_for above.
    requested_a = request_for(raw_a)
    applied_a = min(max_a, max(min_a, math.ceil(requested_a)))
    return {
        "remaining_ah": round(remaining_ah, 2),
        "nominal_ah": round(nominal_ah, 2),
        "target_pct": target_pct,
        "target_ah": round(target_ah, 2),
        "deficit_ah": round(deficit_ah, 2),
        "solar_kwh": round(solar_kwh, 3),
        "nominal_voltage_v": nominal_voltage_v,
        # Published as an int: the charge_plan column has held integers
        # since this field existed, and Influx rejects the WHOLE point on a
        # type change -- a configured 0 arriving as 0.0 silently dropped
        # every plan breakdown from 2026-10-16 until this was fixed.
        "baseline_load_w": int(round(baseline_load_w)),
        "solar_hours": solar_hours,
        "solar_ah_pv": round(solar_ah_pv, 2),
        "pv_to_battery_eff": PV_TO_BATTERY_EFF,
        "solar_ah_gross": round(solar_ah_gross, 2),
        "baseline_ah": round(baseline_ah, 2),
        "solar_ah": round(solar_ah, 2),
        "needed_ah": round(needed_ah, 2),
        "hours_remaining": round(hours_remaining, 2),
        "raw_a": round(raw_a, 2),
        "requested_a": round(requested_a, 2),
        "expected_delivered_a": round(delivered_for(applied_a), 2),
        "delivery_shortfall_a": round(raw_a - delivered_for(applied_a), 2),
        "min_a": min_a,
        "max_a": max_a,
        "applied_a": applied_a,
    }
