"""
The published forecast line rises and falls (John, 14 Dec 2026): recent
real-price trend + the usual seasonal pattern (pipeline/drift_models.py
SHAPE_METHODS), described as phases with an expected high and low
(pipeline/outlook.py), and history as candles built only from observed prices
(api /history/{commodity}/candles).
"""
import numpy as np
import pandas as pd
import pytest

import pipeline.drift_models as dm
from pipeline.outlook import phases, turning_points, outlook


def seasonal_hist(years=6, swing=0.20, start="2018-01-01", source="WFP"):
    """Weekly real prices with a yearly cycle: low in December, high in June."""
    d = pd.date_range(start, periods=52 * years, freq="W-MON")
    th = 2 * np.pi * (d.dayofyear.values - 0.5) / 365.0
    price = 500_000 * np.exp(-swing / 2 * np.cos(th - 2 * np.pi * (350 / 365)))
    return pd.DataFrame({"date": d, "price_ngn_mt": price, "data_source": source, "food_inflation_yoy": 20.0})


def test_own_pattern_gives_a_line_that_rises_and_falls():
    hist = seasonal_hist()
    coef, src = dm.seasonal_pattern(hist, "Beans (white)")
    assert src == "own"
    last = hist["date"].iloc[-1]
    targets = pd.date_range(last + pd.Timedelta(days=1), periods=365, freq="D")
    path = dm.forecast_path("trend+season", hist, 100.0, last, targets, commodity="Beans (white)")
    assert path.max() / path.min() > 1.05, "not a flat line"
    hi, lo = targets[path.argmax()], targets[path.argmin()]
    assert hi.month in (5, 6, 7) and lo.month in (11, 12, 1)
    # half the usual swing: the published line is damped (SHAPE_SEASON_K)
    assert path.max() / path.min() < 1 + 0.20


def test_point_forecasts_match_the_published_path():
    hist = seasonal_hist()
    last = hist["date"].iloc[-1]
    for weeks in (1, 4, 13, 26):
        t = last + pd.Timedelta(weeks=weeks)
        p = dm.point_forecasts(hist, 100.0, last, t, commodity="Beans (white)")
        for m in dm.SHAPE_METHODS:
            assert p[m] == pytest.approx(dm.forecast_path(m, hist, 100.0, last, [t], commodity="Beans (white)")[0])


def test_trend_part_stops_after_three_months():
    hist = seasonal_hist(swing=0.0)
    hist["price_ngn_mt"] = 500_000 * 1.01 ** np.arange(len(hist))       # +1% a week, no season
    last = hist["date"].iloc[-1]
    p13 = dm.forecast_path("trend+season", hist, 100.0, last, [last + pd.Timedelta(weeks=13)])[0]
    p26 = dm.forecast_path("trend+season", hist, 100.0, last, [last + pd.Timedelta(weeks=26)])[0]
    assert p13 > 104 and p26 == pytest.approx(p13, rel=1e-4)


def test_short_history_falls_back_to_the_crop_calendar_estimate():
    hist = seasonal_hist(years=1, source="Agricome")
    coef, src = dm.seasonal_pattern(hist, "Hibiscus")       # no EU series for hibiscus
    assert src == "calendar" and coef is not None
    curve = dm.season_curve(coef, pd.date_range("2027-01-01", "2027-12-31"))
    low_month = pd.date_range("2027-01-01", "2027-12-31")[curve.argmin()].month
    assert low_month in (10, 11, 12), "low at harvest (config HARVEST_MONTHS: Oct-Dec)"
    assert dm.seasonal_pattern(hist, "Wheat") == (None, None)


def test_phases_and_turning_points():
    dates = [str(d.date()) for d in pd.date_range("2026-12-15", periods=182)]
    i = np.arange(182)
    vals = 100 * np.exp(0.05 * np.sin(2 * np.pi * (i - 40) / 365))     # peak at day 131
    assert turning_points(vals) == [131]
    ph = phases(dates, vals, "2026-12-14", 100.0)
    assert [p["direction"] for p in ph] == ["up", "down"]
    assert ph[0]["to"] == dates[131] and ph[0]["label"].startswith("Bullish")
    assert phases(dates, np.full(182, 100.0), "2026-12-14", 100.0)[0]["direction"] == "flat"


def test_outlook_of_a_forecast_record():
    dates = [str(d.date()) for d in pd.date_range("2026-12-15", periods=182)]
    vals = list(100 - 5 * np.sin(np.pi * np.arange(182) / 181))          # falls, then recovers
    o = outlook({"daily_series": {"dates": dates, "values": vals},
                 "last_known_price": 100.0, "last_known_date": "2026-12-14"}, "its own real prices")
    assert o["now"]["direction"] == "down" and o["expected_low"]["date"] == dates[90]
    assert o["overall_direction"] == "flat" and o["pattern_from"] == "its own real prices"
    assert outlook({}) is None


def test_candles_use_observed_prices_only(monkeypatch):
    import api
    from fastapi.testclient import TestClient
    rows = pd.DataFrame({
        "date": pd.to_datetime(["2026-11-02", "2026-11-04", "2026-11-09", "2026-11-11", "2026-11-23"]),
        "price_ngn_mt": [100.0, 999.0, 110.0, 105.0, 120.0],
        "data_source": ["Agricome", "Interpolated", "Agricome", "Agricome", "Agricome"],
    })
    monkeypatch.setattr(api, "load_master_history", lambda **k: rows.copy())
    j = TestClient(api.app).get("/history/Sesame/candles", params={"period": "week"}).json()
    c = j["candles"]
    assert len(c) == 3, "no candle for the week without a price"
    assert all(x["high"] < 999 for x in c), "the filled-in price is not in any candle"
    assert (c[1]["open"], c[1]["high"], c[1]["low"], c[1]["close"]) == (100, 110, 100, 105)
    assert c[2]["open"] == 105 and c[2]["gap_before"] is True and c[2]["direction"] == "up"
