"""
Forecast dates count from the run date (12 Dec 2026 audit, F1 and F10).

The curve used to start on the Monday of the week: on Saturday 12 Dec the
"daily" forecast was dated 8 Dec, "1 week" 14 Dec and "1 month" 25 days
ahead, and live accuracy scored those shorter forecasts as 1 week / 1 month.
"""
import importlib.util
import os
import sys
from datetime import datetime

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def load(step):
    spec = importlib.util.spec_from_file_location(step, os.path.join(ROOT, "pipeline", f"{step}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def day(d, n=0):
    return str((pd.Timestamp(d) + pd.Timedelta(days=n)).date())


def test_horizons_end_at_run_date_plus_horizon():
    f = load("05_forecast")
    # the published forecast is the champion; the old ML models only slow this down
    f.forecast_arima = f.forecast_prophet = f.forecast_xgboost = lambda *a, **k: None
    # A Saturday after Hibiscus' latest weekly price. A fixed date (it was 12
    # Dec) breaks as soon as a newer week reaches the master: a run can't be
    # dated before the prices it reads (the Tests step failed 19-21 Dec).
    master = pd.read_csv(os.path.join(ROOT, "data", "processed", "agrolinking_master.csv"),
                         usecols=["commodity", "date", "data_source"])
    real = master[(master.commodity == "Hibiscus") & (master.data_source == "Agricome")]
    last = pd.Timestamp(real["date"].max())
    run = (last + pd.Timedelta(days=(5 - last.weekday()) % 7)).to_pydatetime().replace(hour=5)
    fc = f.forecast_commodity("Hibiscus", run)
    assert fc["last_known_date"] == day(run)        # today's price on the curve
    for name, n in f.HORIZONS.items():
        h = fc["horizons"][name]
        assert h["dates"][0] == day(run, 1), name
        assert h["forecast_end"]["date"] == day(run, n), name
        assert len(h["dates"]) == n
    assert fc["daily_series"]["dates"][0] == day(run, 1)


def test_live_accuracy_scores_at_publication_date_plus_horizon():
    t = load("15_track_accuracy")
    # an old file: curve from Monday 7 Dec, published Saturday 12 Dec
    dates = [day("2026-12-07", i) for i in range(1, 183)]
    vals = [100.0 + i for i in range(1, 183)]
    fc = {"last_known_date": "2026-12-07", "last_known_price": 100.0,
          "horizons": {"6_months": {"dates": dates[:180], "ensemble": {"values": vals[:180],
                                     "lower_ci": [v - 5 for v in vals[:180]], "upper_ci": [v + 5 for v in vals[:180]]}},
                       "weekly": {"dates": dates[:7], "ensemble": {"values": vals[:7]}}}}
    pts = t.daily_points(fc)
    target, price, lo, hi = t.scored_point(fc, "weekly", "2026-12-12", pts)
    assert target == "2026-12-19" and price == 112.0 and (lo, hi) == (107.0, 117.0)
    assert t.scored_point(fc, "monthly", "2026-12-12", pts)[0] == "2027-01-11"
    assert t.anchor_of(fc, "2026-12-12", pts) == 105.0      # the price published that day
    # 6 months from a Saturday is past an old Monday-based curve: not scored
    assert t.scored_point(fc, "6_months", "2026-12-12", pts) is None


def test_weekly_point_files_keep_their_end_point():
    t = load("15_track_accuracy")
    fc = {"last_known_price": 100.0,
          "horizons": {"weekly": {"dates": ["2026-05-11"], "ensemble": {"values": [101.0]},
                                  "forecast_end": {"date": "2026-05-11", "price": 101.0}}}}
    assert t.daily_points(fc) == {}
    assert t.scored_point(fc, "weekly", "2026-05-06", {})[:2] == ("2026-05-11", 101.0)


def test_alert_and_daily_row_use_todays_price():
    v = load("06_validate")
    fc = {"last_known_price": 500.0, "horizons": {"daily": {"ensemble": {"values": [505.0]}}}}
    assert v.today_value(fc) == 500.0          # not tomorrow's forecast
    assert v.today_value({"horizons": {"daily": {"ensemble": {"values": [505.0]}}}}) == 505.0
