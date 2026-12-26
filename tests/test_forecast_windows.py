"""Forecast rows are stamped with the END of the hour they cover.

Open-Meteo documents its radiation variables as "preceding hour mean", so the
14:00 row is the sun between 13:00 and 14:00. Pure arithmetic only: no network
and no devices.
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

import charge_planner
import forecast

# Aliased because tools/check_secrets.py reads a dotted name after an "@" as a
# hostname.
parametrize = pytest.mark.parametrize

ZONE = ZoneInfo("America/Los_Angeles")
DAY = date(2026, 6, 15)

# Average watts by the hour's START, e.g. 10 -> production 10:00-11:00.
# All distinct, so a shifted window can't give the right sum by accident.
WATTS = {7: 50.0, 8: 100.0, 9: 200.0, 10: 300.0, 11: 450.0, 12: 600.0,
         13: 650.0, 14: 550.0, 15: 400.0, 16: 250.0, 17: 120.0}


def at(hh, mm=0, day=DAY):
    return datetime.combine(day, time(hh, mm), ZONE)


def make_series(watts=WATTS, day=DAY):
    """24 rows for `day`, each stamped at the end of its hour (01:00 .. 00:00)."""
    midnight = datetime.combine(day, time(0))
    return [{"dt": (midnight + timedelta(hours=h + 1)).replace(tzinfo=ZONE),
             "w": watts.get(h, 0.0)} for h in range(24)]


# --- kwh_between -----------------------------------------------------------

def test_window_sums_the_sun_inside_it():
    # 300 + 450 + 600 + 650, not the 9:00-13:00 sum of 1550.
    assert forecast.kwh_between(make_series(), at(10), at(14)) == 2.0


def test_single_hour_uses_the_row_stamped_at_its_end():
    series = [{"dt": at(14), "w": 500.0}]
    assert forecast.kwh_between(series, at(13), at(14)) == 0.5
    assert forecast.kwh_between(series, at(14), at(15)) == 0.0


@parametrize("start, end, wh", [
    ((10, 30), (12, 0), 150 + 450),          # partial first hour
    ((10, 0), (11, 15), 300 + 112.5),        # partial last hour
    ((10, 30), (12, 15), 150 + 450 + 150),   # both ends
    ((12, 15), (12, 45), 300),               # inside one hour
])
def test_partial_hours_are_pro_rata(start, end, wh):
    assert forecast.kwh_between(make_series(), at(*start), at(*end)) == pytest.approx(wh / 1000)


def test_adjacent_windows_add_up_to_the_whole():
    s = make_series()
    parts = forecast.kwh_between(s, at(8), at(11, 20)) + forecast.kwh_between(s, at(11, 20), at(16))
    assert parts == pytest.approx(forecast.kwh_between(s, at(8), at(16)), abs=1e-4)


def test_empty_window_is_zero():
    assert forecast.kwh_between(make_series(), at(12), at(12)) == 0.0


def test_day_boundary_rows_belong_to_the_day_that_ended():
    next_day = DAY + timedelta(days=1)
    series = [
        {"dt": at(0), "w": 1000.0},                    # 23:00-00:00 the day before
        {"dt": at(1), "w": 10.0},                      # first hour of DAY
        {"dt": at(0, day=next_day), "w": 100.0},       # last hour of DAY
        {"dt": at(1, day=next_day), "w": 2000.0},      # first hour of the next day
    ]
    assert forecast.kwh_between(series, at(0), at(0, day=next_day)) == pytest.approx(0.11)
    assert forecast.kwh_between(series, at(23), at(0, day=next_day)) == pytest.approx(0.1)


@parametrize("day, elapsed_hours", [
    (date(2026, 3, 8), 23), (date(2026, 11, 1), 25)])
def test_dst_change_days_use_elapsed_time(day, elapsed_hours):
    utc = ZoneInfo("UTC")
    first = at(0, day=day).astimezone(utc)
    series = [{"dt": (first + timedelta(hours=h + 1)).astimezone(ZONE), "w": 1000.0}
              for h in range(30)]
    total = forecast.kwh_between(series, at(0, day=day), at(0, day=day + timedelta(days=1)))
    assert total == elapsed_hours


# --- charge planner windows ------------------------------------------------

def test_planner_kwh_and_hours_cover_the_same_sun():
    windows = [(time(0), time(6)), (time(10), time(14))]
    args = (make_series(), DAY, windows)
    assert charge_planner.solar_kwh_for_windows(*args, time(0), ZONE) == 2.0
    assert charge_planner.solar_hours_for_windows(*args, time(0), ZONE) == 4.0
    # The 12:00 recompute only counts what is left.
    assert charge_planner.solar_kwh_for_windows(*args, time(12), ZONE) == 1.25
    assert charge_planner.solar_hours_for_windows(*args, time(12), ZONE) == 2.0


def test_planner_hours_exclude_dark_hours_and_count_partial_ones():
    # Sun starts at 7:00, so 00:00-08:30 holds 1.5 productive hours.
    windows = [(time(0), time(8, 30))]
    hours = charge_planner.solar_hours_for_windows(make_series(), DAY, windows, time(0), ZONE)
    assert hours == 1.5
    dark = charge_planner.solar_hours_for_windows(make_series(), DAY, [(time(0), time(6))], time(0), ZONE)
    # Always a float: InfluxDB locks each field to its first type.
    assert dark == 0.0 and isinstance(dark, float)


# --- model()'s current and next hour ---------------------------------------

def model_at(monkeypatch, now):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(forecast, "datetime", FrozenDatetime)
    hours = range(48)
    raw = {"hourly": {
        "time": [(datetime.combine(DAY, time(0)) + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M")
                 for h in hours],
        "global_tilted_irradiance": [100 + h for h in hours],
        "shortwave_radiation": [200 + h for h in hours],
        "cloud_cover": list(hours),
        "temperature_2m": [10 + h for h in hours],
    }}
    return forecast.model(raw, "America/Los_Angeles")


@parametrize("now, row", [
    (at(13, 0), 14), (at(13, 30), 14), (at(13, 59), 14), (at(14, 0), 15),
    (at(0, 5), 1), (at(23, 30), 24)])
def test_now_is_the_row_that_ends_the_current_hour(monkeypatch, now, row):
    result = model_at(monkeypatch, now)
    fields, series = result["fields"], result["series"]
    assert fields["gti"] == 100 + row
    assert fields["ghi"] == 200 + row
    assert fields["forecast_w"] == series[row]["w"]
    assert fields["forecast_w_next"] == series[row + 1]["w"]
    # Instantaneous values: the latest row already reached.
    assert fields["cloud_cover"] == row - 1
    assert fields["t_air"] == 10 + row - 1


def test_now_outside_the_forecast_reports_zero(monkeypatch):
    fields = model_at(monkeypatch, at(12, day=DAY + timedelta(days=5)))["fields"]
    assert fields["forecast_w"] == 0.0 and fields["forecast_w_next"] == 0.0
