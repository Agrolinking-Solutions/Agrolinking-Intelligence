"""
Simple, fast, backtestable forecasters shared by 13_select_forecaster.py
(which scores them) and 05_forecast.py (which applies the winner).

All of them project from the LAST KNOWN price:

  price(target) = last * exp(g * weeks_ahead + seasonal_shift)

  naive        g = 0
  infl@k       g = k * ln(1 + food_inflation_yoy/100) / 52
               (naira prices drift up with inflation; k damps it)
  trend@k      g = k * trailing 26-week log change / 26   (clipped to ±1.5%/wk;
               partner prices and the weeks filled in between them only)
  mix          average of infl@0.5 and trend@0.5
  season@k     g = 0, seasonal_shift = k * (index[target month] - index[origin month])
  season+infl  season@0.5 plus infl@0.5

The seasonal index is each commodity's typical log-price deviation by
calendar month, learned only from its REAL prices (Agricome/WFP/primary) up to
the forecast origin, so the backtest never sees the future. It needs at least
MIN_SEASON_YEARS of monthly real data with every month covered; otherwise the
season candidates fall back to naive (and can't win).

They exist because the 12_backtest.py run showed the full ML ensemble loses
to naive on real data; these are the bar any model must clear.
"""

import os

import numpy as np
import pandas as pd

CANDIDATES = ["naive", "infl@0.5", "infl@1.0", "trend@0.5", "mix",
              "season@0.5", "season@1.0", "season+infl"]
MAX_WEEKLY_G = 0.015
from config.settings import PARTNER_SOURCES as REAL_SOURCES   # partner data only, no web prices
from config.settings import PUBLICATION_LAG_DAYS
MIN_SEASON_YEARS = 3
# Rows that did not exist yet at a past forecast date once the latest real
# price known then is passed: prices interpolated towards the NEXT real price,
# and the platform's own model rows.
NOT_KNOWN_YET = {"Interpolated", "Agrolinking_validated"}

_season_cache = {}


def arrival_dates(df):
    """Date each row reached the pipeline: real prices PUBLICATION_LAG_DAYS after their date."""
    lag = df["data_source"].map(PUBLICATION_LAG_DAYS).fillna(0)
    return df["date"] + pd.to_timedelta(lag, unit="D")


def known_at(df, origin):
    """
    What a forecast made on `origin` could have used, and the date of the latest
    real price among it (None if none). df needs an "arrived" column
    (arrival_dates). Real prices count only once they had arrived; filled-in
    and model rows only up to that latest real price.
    """
    hist = df[(df["date"] <= origin) & (df["arrived"] <= origin)]
    real = hist.loc[hist["data_source"].isin(REAL_SOURCES), "date"]
    if real.empty:
        return hist, None
    last_real = real.max()
    return hist[~(hist["data_source"].isin(NOT_KNOWN_YET) & (hist["date"] > last_real))], last_real


def _infl_g(hist, k):
    if "food_inflation_yoy" not in hist.columns:
        return 0.0
    v = hist["food_inflation_yoy"].dropna()
    if v.empty:
        return 0.0
    return k * np.log1p(float(v.iloc[-1]) / 100.0) / 52.0


# Rows a trend is measured on: partner prices and the weeks filled in between
# them. The 26-week window used to reach back into the World Bank x FX
# estimates for ~20% of the Agricome crops' test forecasts (44% sesame) in
# the last two years, so Cocoa's trend@0.5 was partly scored on estimate-made
# slopes (Nov 2026).
TREND_SOURCES = REAL_SOURCES | {"Interpolated"}


def _trend_g(hist, k, lookback=26):
    if {"date", "data_source"} <= set(hist.columns):
        t = hist.tail(lookback + 1)
        t = t[t["data_source"].isin(TREND_SOURCES) & (t["date"] >= t["date"].iloc[-1] - pd.Timedelta(weeks=lookback))]
        t = t.dropna(subset=["price_ngn_mt"])
        if len(t) < 8:
            return 0.0
        n = (t["date"].iloc[-1] - t["date"].iloc[0]).days / 7.0
        a, b = float(t["price_ngn_mt"].iloc[0]), float(t["price_ngn_mt"].iloc[-1])
    else:
        p = hist["price_ngn_mt"].dropna()
        if len(p) < 8:
            return 0.0
        n = min(lookback, len(p) - 1)
        a, b = float(p.iloc[-1 - n]), float(p.iloc[-1])
    if a <= 0 or b <= 0 or n <= 0:
        return 0.0
    return float(np.clip(k * np.log(b / a) / n, -MAX_WEEKLY_G, MAX_WEEKLY_G))


def weekly_growth(method, hist):
    """Constant weekly log-growth part of a method. hist ends at the forecast origin."""
    if method in ("naive", "season@0.5", "season@1.0"):
        return 0.0
    if method == "season+infl":
        return _infl_g(hist, 0.5)
    kind, _, k = method.partition("@")
    if kind == "infl":
        return _infl_g(hist, float(k))
    if kind == "trend":
        return _trend_g(hist, float(k))
    if kind == "mix":
        return 0.5 * _infl_g(hist, 0.5) + 0.5 * _trend_g(hist, 0.5)
    raise ValueError(f"unknown method {method}")


def seasonal_index(hist):
    """
    Typical log deviation of price by calendar month (Series indexed 1..12,
    mean 0), from real prices in hist only. None if there isn't enough data.
    """
    if "data_source" not in hist.columns:
        return None
    real = hist[hist["data_source"].isin(REAL_SOURCES) & (hist["price_ngn_mt"] > 0)]
    if real.empty:
        return None
    key = (real["date"].max(), len(real), round(float(real["price_ngn_mt"].sum()), 2))
    if key in _season_cache:
        return _season_cache[key]
    monthly = np.log(real.set_index("date")["price_ngn_mt"]).resample("MS").mean()
    monthly = monthly.interpolate(limit=2, limit_area="inside")
    result = None
    if monthly.notna().sum() >= 12 * MIN_SEASON_YEARS:
        # deviation from a centred 12-month average removes trend/inflation
        dev = (monthly - monthly.rolling(12, center=True, min_periods=12).mean()).dropna()
        by_month = dev.groupby(dev.index.month)
        if len(by_month) == 12 and by_month.size().min() >= MIN_SEASON_YEARS:
            idx = by_month.mean()
            result = idx - idx.mean()
    _season_cache[key] = result
    return result


_UNSET = object()


# ── THE PUBLISHED LINE (Dec 2026) ───────────────────────────────────────────
# John (14 Dec 2026): a flat line gives no decision; show when prices are
# likely to rise and fall over the next 6 months. The published methods:
#
#   trend+season  the recent real-price trend (trend@0.5) for up to
#                 SHAPE_TREND_WEEKS, then held, plus SHAPE_SEASON_K x the
#                 commodity's usual seasonal pattern
#   infl+season   half of food inflation (infl@0.5) plus the same seasonal part
#
# Replayed on the last 2 years (11 commodities with a real seasonal pattern),
# trend for 13 weeks + half the season beat holding the price at every
# horizon: 1 week 92.2 vs 91.8%, 1 month 90.3 vs 89.5, 3 months 83.4 vs 81.9,
# 6 months 72.3 vs 71.7.
#
# The seasonal pattern is a smooth curve (two yearly harmonics fitted to the
# 12 monthly values), not month steps (audit F2: white beans flat for weeks,
# then +10.5% in one week). It comes from, in order:
#   own   the commodity's own real prices (seasonal_index, 3+ years)
#   eu    the EU's monthly import prices from Nigeria (Eurostat, in euros so
#         naira devaluations don't distort it; 2015-), for export crops with
#         under 3 years of their own real prices
#   calendar  an ESTIMATE: the Agrolinking crop calendar (config
#         HARVEST_MONTHS) puts the low at harvest, with the typical swing of
#         the crops that have their own pattern (CALENDAR_SWING_PCT)
# None of these and the line follows the trend part only.
SHAPE_METHODS = ["trend+season", "infl+season"]
SHAPE_TREND_WEEKS = 13
SHAPE_SEASON_K = 0.5
EU_LAG_DAYS = 70            # Eurostat publishes ~10 weeks after the month
# Months with less traded than this are samples, not trade: soybeans' median
# month is 0.3 t (a 50% "seasonal swing" from noise), ginger's 10th percentile
# 0.2 t. Cocoa ~15,000 t, sesame ~1,700 t, cashew ~60 t a month (Dec 2026).
EU_MIN_TONNES = 10.0
# Median low-to-high swing of the 8 crops with their own real pattern
# (sorghum 18, white beans 25, red beans 19, white/yellow maize 17/23, local/
# imported rice 10/8, dried fish 19; 14 Dec 2026).
CALENDAR_SWING_PCT = 18.0
PATTERN_SOURCE_WORDS = {
    "own": "its own real prices",
    "eu": "EU import prices from Nigeria (Eurostat)",
    "calendar": "the crop calendar (estimated)",
}
_pattern_cache = {}
_eu_cache = {}


def _harmonics(dates):
    """Design matrix of two yearly harmonics for dates."""
    d = pd.DatetimeIndex(pd.to_datetime(dates))
    th = 2 * np.pi * (d.dayofyear.values - 0.5) / np.where(d.is_leap_year, 366.0, 365.0)
    return np.column_stack([np.cos(th), np.sin(th), np.cos(2 * th), np.sin(2 * th)])


def _fit_harmonics(idx):
    """Smooth curve through a monthly index (Series 1..12): 4 coefficients."""
    th = 2 * np.pi * (np.arange(1, 13) - 0.5) / 12
    X = np.column_stack([np.cos(th), np.sin(th), np.cos(2 * th), np.sin(2 * th)])
    y = idx.loc[list(range(1, 13))].values.astype(float)
    coef, *_ = np.linalg.lstsq(X, y - y.mean(), rcond=None)
    return coef


def _monthly_index(log_monthly, min_years=MIN_SEASON_YEARS, how="mean"):
    """Typical deviation from a centred 12-month average by calendar month, or None."""
    log_monthly = log_monthly.interpolate(limit=2, limit_area="inside")
    if log_monthly.notna().sum() < 12 * min_years:
        return None
    dev = (log_monthly - log_monthly.rolling(12, center=True, min_periods=12).mean()).dropna()
    by_month = dev.groupby(dev.index.month)
    if len(by_month) != 12 or by_month.size().min() < min_years:
        return None
    idx = by_month.median() if how == "median" else by_month.mean()
    return idx - idx.mean()


def _eu_prices(commodity):
    if commodity not in _eu_cache:
        s = None
        try:
            from config.settings import PATHS
            path = os.path.join(os.path.dirname(os.path.dirname(PATHS["master"])), "raw", "export_prices.csv")
            d = pd.read_csv(path, parse_dates=["period"])
            d = d[(d["region"] == "EU") & (d["commodity"] == commodity) & (d["price_local_t"] > 0)
                  & (d["quantity_t"] >= EU_MIN_TONNES)]
            if len(d):
                s = np.log(d.groupby("period")["price_local_t"].median()).sort_index()
        except (FileNotFoundError, KeyError, ValueError):
            s = None
        _eu_cache[commodity] = s
    return _eu_cache[commodity]


def _eu_index(commodity, upto):
    s = _eu_prices(commodity)
    if s is None:
        return None
    s = s[s.index + pd.Timedelta(days=EU_LAG_DAYS) <= pd.Timestamp(upto)]
    if s.empty:
        return None
    return _monthly_index(s.resample("MS").mean(), how="median")


def _calendar_coef(commodity):
    """ESTIMATE: low at the middle of harvest, high half a year later."""
    from config.settings import HARVEST_MONTHS
    months = HARVEST_MONTHS.get(commodity)
    if not months:
        return None
    ang = 2 * np.pi * (np.asarray(months, dtype=float) - 0.5) / 12
    low = np.arctan2(np.sin(ang).mean(), np.cos(ang).mean())     # circular mean
    amp = np.log1p(CALENDAR_SWING_PCT / 100) / 2
    # -amp * cos(theta - low) = -amp*cos(low)*cos(theta) - amp*sin(low)*sin(theta)
    return np.array([-amp * np.cos(low), -amp * np.sin(low), 0.0, 0.0])


def seasonal_pattern(hist, commodity=None, season_idx=_UNSET):
    """(4 harmonic coefficients, source) for the published line, or (None, None).
    season_idx: a precomputed seasonal_index(hist)."""
    idx = seasonal_index(hist) if season_idx is _UNSET else season_idx
    if idx is not None:
        key = ("own", tuple(np.round(idx.values, 12)))
        if key not in _pattern_cache:
            _pattern_cache[key] = (_fit_harmonics(idx), "own")
        return _pattern_cache[key]
    last = hist["date"].max() if "date" in hist.columns and len(hist) else None
    if not commodity or last is None:
        return (None, None)
    key = (commodity, pd.Timestamp(last).to_period("M"))      # EU data is monthly
    if key not in _pattern_cache:
        out = (None, None)
        if (e := _eu_index(commodity, pd.Timestamp(last).to_period("M").start_time)) is not None:
            out = (_fit_harmonics(e), "eu")
        elif (c := _calendar_coef(commodity)) is not None:
            out = (c, "calendar")
        _pattern_cache[key] = out
    return _pattern_cache[key]


def season_curve(coef, dates):
    """Smooth seasonal log-deviation on each date (zeros without a pattern)."""
    if coef is None:
        return np.zeros(len(pd.DatetimeIndex(pd.to_datetime(dates))))
    return _harmonics(dates) @ coef


def _shape(method, t5, i5, coef, last_date, target_dates):
    target_dates = pd.DatetimeIndex(pd.to_datetime(target_dates))
    last_date = pd.Timestamp(last_date)
    weeks = np.maximum((target_dates - last_date).days.values / 7.0, 0)
    seas = SHAPE_SEASON_K * (season_curve(coef, target_dates) - season_curve(coef, [last_date])[0])
    if method == "trend+season":
        return t5 * np.minimum(weeks, SHAPE_TREND_WEEKS) + seas
    if method == "infl+season":
        return i5 * weeks + seas
    raise ValueError(f"unknown method {method}")


def _season_one(coef, d):
    if coef is None:
        return 0.0
    th = 2 * np.pi * (d.dayofyear - 0.5) / (366.0 if d.is_leap_year else 365.0)
    return float(coef[0] * np.cos(th) + coef[1] * np.sin(th) + coef[2] * np.cos(2 * th) + coef[3] * np.sin(2 * th))


def _shape_one(method, t5, i5, coef, last_date, target_date, weeks):
    """_shape for one target date without pandas (the backtest's ~100k calls)."""
    seas = SHAPE_SEASON_K * (_season_one(coef, target_date) - _season_one(coef, last_date))
    if method == "trend+season":
        return t5 * min(weeks, SHAPE_TREND_WEEKS) + seas
    if method == "infl+season":
        return i5 * weeks + seas
    raise ValueError(f"unknown method {method}")


def shape_log_shift(method, hist, last_date, target_dates, commodity=None):
    """Log change from last_date to each target date for a SHAPE_METHODS method."""
    coef, _ = seasonal_pattern(hist, commodity)
    return _shape(method, _trend_g(hist, 0.5), _infl_g(hist, 0.5), coef, last_date, target_dates)


def forecast_path(method, hist, last_price, last_date, target_dates, season_idx=_UNSET, commodity=None):
    """
    Forecast prices for each target date from last_price at last_date.
    season_idx: pass a precomputed seasonal_index(hist) to skip recomputing it
    (the backtest calls this ~60k times). commodity: for the SHAPE_METHODS'
    pattern when the commodity has too little real history of its own.
    """
    if method in SHAPE_METHODS:
        return float(last_price) * np.exp(shape_log_shift(method, hist, last_date, target_dates, commodity))
    target_dates = pd.to_datetime(pd.Series(target_dates)).reset_index(drop=True)
    last_date = pd.Timestamp(last_date)
    weeks = np.maximum((target_dates - last_date).dt.days.values / 7.0, 0)
    log_shift = weekly_growth(method, hist) * weeks
    if method.startswith("season"):
        idx = seasonal_index(hist) if season_idx is _UNSET else season_idx
        if idx is not None:
            k = 0.5 if method == "season+infl" else float(method.split("@")[1])
            log_shift = log_shift + k * (idx.loc[target_dates.dt.month].values
                                         - float(idx.loc[last_date.month]))
    return float(last_price) * np.exp(log_shift)


# Long-range blend: some methods win near term and others at 6 months
# (white maize, Oct 2026: "price holds" 5.0% error at 1 month vs seasonal
# 7.8%, but 31.5% vs 26.2% at 6 months). The forecast follows the short-range
# champion up to BLEND_FROM_WEEKS, then moves linearly to the long-range one
# by BLEND_TO_WEEKS, so measured accuracy at 4/8/13 weeks is the short
# method's and at 26 weeks the long method's.
BLEND_FROM_WEEKS = 13
BLEND_TO_WEEKS = 26


def blend_weight(weeks):
    """0 up to BLEND_FROM_WEEKS, 1 from BLEND_TO_WEEKS, linear in between."""
    w = (np.asarray(weeks, dtype=float) - BLEND_FROM_WEEKS) / (BLEND_TO_WEEKS - BLEND_FROM_WEEKS)
    return np.clip(w, 0.0, 1.0)


def blended_path(short_method, long_method, hist, last_price, last_date, target_dates, commodity=None):
    """Short-range champion near term, long-range champion from 6 months; one path if no long method."""
    short = forecast_path(short_method, hist, last_price, last_date, target_dates, commodity=commodity)
    if not long_method or long_method == short_method:
        return short
    longp = forecast_path(long_method, hist, last_price, last_date, target_dates, commodity=commodity)
    weeks = np.maximum((pd.to_datetime(pd.Series(target_dates)).reset_index(drop=True)
                        - pd.Timestamp(last_date)).dt.days.values / 7.0, 0)
    w = blend_weight(weeks)
    return (1 - w) * short + w * longp


# Forecast ranges, calibrated on the fair backtest (scripts/research/
# forecast_audit.py, 16 Oct 2026, ~2,300 fresh-data forecasts per horizon) so
# the range holds the real price about 80% of the time. Half-width =
#   fresh data (latest real price <= 4 weeks old): error measured on
#     fresh-data test forecasts x RANGE_K(horizon)          -> held 78-80%
#   older data: error on all test forecasts x RANGE_K x DATA_AGE
#     (pooled over horizons: ~210 test forecasts per band)  -> held 68-87%
# With the old 1.6 x error at every horizon, 6-month ranges held the real
# price only 69% of the time.
# Re-checked 9 Nov 2026 with each test forecast starting only from prices
# that had arrived (config PUBLICATION_LAG_DAYS) and 1 week added: held
# 82 / 82 / 83 / 81 / 78% at 1 / 4 / 8 / 13 / 26 weeks with these same
# constants (1 week takes the 4-week K). Published 1-week ranges had held
# 39%: their error was measured as if prices arrived instantly, and the
# 1-week error was guessed as half the 1-month one; both now come measured
# from 13_select_forecaster.
RANGE_K = ((4, 1.69), (8, 1.86), (13, 1.97), (26, 2.35))
DATA_AGE = {            # extra width by age of the latest real price, at 4/8/13/26 weeks ahead
    "fresh":  (1.0, 1.0, 1.0, 1.0),           # <= 4 weeks old
    "recent": (1.26, 1.26, 1.26, 1.26),       # 5-12 weeks old
    "old":    (3.15, 3.15, 3.15, 3.15),       # > 12 weeks old
}
RANGE_MAX = 0.8


def range_halfwidth(error_pct, weeks, data_age_weeks=0.0):
    """Fractional half-width of the forecast range (0.15 = +/-15%)."""
    weeks = np.asarray(weeks, dtype=float)
    hs = [h for h, _ in RANGE_K]
    k = np.interp(weeks, hs, [v for _, v in RANGE_K])
    band = "fresh" if data_age_weeks <= 4 else ("recent" if data_age_weeks <= 12 else "old")
    age = np.interp(weeks, hs, DATA_AGE[band])
    hw = np.clip(np.maximum(np.asarray(error_pct, dtype=float), 2.0) / 100 * k * age, 0, RANGE_MAX)
    if hw.ndim:
        # never narrower further out: the old-data widening is largest at short
        # horizons, which made Wheat's 6-month range (16%) narrower than its 1-month (20%)
        order = np.argsort(weeks, kind="stable")
        hw[order] = np.maximum.accumulate(hw[order])
    return hw


def project(last_price, g, weeks):
    """Constant-growth projection (kept for callers that only need the trend part)."""
    weeks = np.asarray(weeks, dtype=float)
    return float(last_price) * np.exp(g * weeks)


def point_forecasts(hist, last_price, last_date, target_date, season_idx=_UNSET, commodity=None):
    """
    All CANDIDATES for one target date at once (scalar maths, no pandas per
    candidate) - same results as forecast_path, ~10x faster for the backtest.
    """
    last_date, target_date = pd.Timestamp(last_date), pd.Timestamp(target_date)
    w = max((target_date - last_date).days / 7.0, 0.0)
    i5, i10, t5 = _infl_g(hist, 0.5), _infl_g(hist, 1.0), _trend_g(hist, 0.5)
    idx = seasonal_index(hist) if season_idx is _UNSET else season_idx
    s = 0.0 if idx is None else float(idx.loc[target_date.month] - idx.loc[last_date.month])
    coef, _ = seasonal_pattern(hist, commodity, season_idx=idx)
    p = float(last_price)
    return {
        "naive":       p,
        "infl@0.5":    p * np.exp(i5 * w),
        "infl@1.0":    p * np.exp(i10 * w),
        "trend@0.5":   p * np.exp(t5 * w),
        "mix":         p * np.exp((0.5 * i5 + 0.5 * t5) * w),
        "season@0.5":  p * np.exp(0.5 * s),
        "season@1.0":  p * np.exp(s),
        "season+infl": p * np.exp(i5 * w + 0.5 * s),
        **{m: p * float(np.exp(_shape_one(m, t5, i5, coef, last_date, target_date, w))) for m in SHAPE_METHODS},
    }
