"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
Pipeline Step 5: Forecasting Engine
─────────────────────────────────────────────────────────────
Generates forecasts for all 11 commodities across 6 horizons:
  daily (1d), weekly (7d), 2_weeks (14d), monthly (30d),
  3_months (90d), 6_months (180d)

For each commodity:
  1. Loads trained ARIMA, Prophet, XGBoost models
  2. Generates forecasts from each model
  3. Blends using ensemble weights
  4. Computes daily % change vs previous day/week
  5. Saves forecast JSON + appends to master CSV

Run: python pipeline/05_forecast.py
"""

import os, sys, json, warnings
import pandas as pd
import numpy as np
import joblib
from datetime import datetime, timedelta
from loguru import logger

warnings.filterwarnings("ignore")
import logging
logging.getLogger("prophet").setLevel(logging.WARNING)
logging.getLogger("cmdstanpy").setLevel(logging.WARNING)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config.settings import PATHS, COMMODITIES, REAL_SOURCES, SIBLING_SOURCE

logger.remove()
logger.add(sys.stdout,
    format="<green>{time:HH:mm:ss}</green> | <level>{level}</level> | {message}",
    level="INFO")
logger.add(os.path.join(PATHS["logs_dir"], "forecast_{time:YYYY-MM-DD}.log"),
    rotation="1 day", retention="30 days", level="DEBUG")

FEATURES_DIR  = os.path.join(os.path.dirname(PATHS["master"]), "features")
MODELS_DIR    = PATHS["models_dir"]
FORECASTS_DIR = PATHS["forecasts_dir"]
os.makedirs(FORECASTS_DIR, exist_ok=True)

HORIZONS = {
    "daily":    1,
    "weekly":   7,
    "2_weeks":  14,
    "monthly":  30,
    "3_months": 90,
    "6_months": 180,
}

PROPHET_REGRESSORS = [
    "fx_rate_usd_ngn","fuel_cost_index",
    "food_inflation_yoy","shock_active","commodity_season_score",
]

XGB_EXCLUDE = [
    "date","commodity","currency","unit","source","market_type","region",
    "data_source","record_type","notes","is_validated","outlier_flag",
    "outlier_reason","price_raw_ngn_mt","price_ngn_mt","log_price",
    "price_usd_mt","price_real_ngn_mt","fx_rate","rainfall_index",
]


# ─────────────────────────────────────────────────────────────────────────────
# UTILITIES
# ─────────────────────────────────────────────────────────────────────────────

def safe_name(c):
    return c.lower().replace(" ","_").replace("(","").replace(")","")

def get_model_path(mtype, commodity):
    return os.path.join(MODELS_DIR, mtype, f"{safe_name(commodity)}.pkl")

def load_features(commodity):
    path = os.path.join(FEATURES_DIR, f"features_{safe_name(commodity)}.csv")
    return pd.read_csv(path, parse_dates=["date"]).sort_values("date").reset_index(drop=True)

def load_external_future(start_date, n_weeks):
    """Build a future date spine with all external features filled."""
    dates = pd.date_range(start=start_date, periods=n_weeks, freq="W-MON")
    future = pd.DataFrame({"date": dates})

    seasons = pd.read_csv(PATHS["season_calendar"], parse_dates=["date"])
    fx      = pd.read_csv(PATHS["fx_rates"],        parse_dates=["date"])
    fuel    = pd.read_csv(PATHS["fuel_prices"],      parse_dates=["date"])
    inf_    = pd.read_csv(PATHS["inflation"],        parse_dates=["date"])

    # These files end on a fixed date (all four ended 2026-10-12). Merging
    # only the future window and forward-filling inside it left every column
    # empty once the forecast window started after that date, and Prophet
    # then failed for every commodity ("Found NaN in column
    # 'commodity_season_score'") from the 2026-10-12 runs on. Extend each
    # series past its end instead: season flags repeat the same week of the
    # previous year (they're calendar-driven), the others hold their last
    # known value.
    for df_ext, cols, seasonal in [
        (seasons, [c for c in seasons.columns if c != "date"], True),
        (fx,      ["fx_rate_usd_ngn"], False),
        (fuel,    ["fuel_diesel_ngn_litre","fuel_petrol_ngn_litre"], False),
        (inf_,    ["headline_inflation_yoy","food_inflation_yoy"], False),
    ]:
        df_ext["date"] = pd.to_datetime(df_ext["date"])
        df_ext["date"] = df_ext["date"] - pd.to_timedelta(df_ext["date"].dt.dayofweek, unit="D")
        ext = df_ext.drop_duplicates("date", keep="last").set_index("date")[cols].sort_index()
        ext = ext.reindex(ext.index.union(dates))
        if seasonal:
            for d in ext.index[ext.isna().all(axis=1)]:
                prev = d - pd.Timedelta(weeks=52)
                if prev in ext.index:
                    ext.loc[d] = ext.loc[prev]
        ext = ext.ffill()
        future = future.merge(ext.loc[dates].rename_axis("date").reset_index(), on="date", how="left")

    # Forward fill any remaining gaps
    for col in future.columns:
        if col != "date":
            future[col] = future[col].ffill().bfill()

    # Fuel cost index
    d0 = fuel["fuel_diesel_ngn_litre"].dropna().iloc[0] if fuel["fuel_diesel_ngn_litre"].notna().any() else 200.0
    p0 = fuel["fuel_petrol_ngn_litre"].dropna().iloc[0] if fuel["fuel_petrol_ngn_litre"].notna().any() else 165.0
    future["fuel_cost_index"] = (
        0.70 * future["fuel_diesel_ngn_litre"] / d0 +
        0.30 * future["fuel_petrol_ngn_litre"] / p0
    ).round(3)

    # Shock: Middle East war still active April 2026
    future["shock_active"]   = future["date"].apply(lambda d: 1 if d >= pd.Timestamp("2026-03-13") else 0)
    future["shock_severity"] = future["date"].apply(lambda d: 2 if d >= pd.Timestamp("2026-03-13") else 0)

    future["year"]    = future["date"].dt.year
    future["quarter"] = future["date"].dt.quarter

    # Hard fill: replace any remaining NaNs with safe defaults
    safe_defaults = {
        "fx_rate_usd_ngn":       1640.0,
        "fuel_diesel_ngn_litre": 1420.0,
        "fuel_petrol_ngn_litre": 1260.0,
        "fuel_cost_index":       5.5,
        "headline_inflation_yoy":25.6,
        "food_inflation_yoy":    27.5,
        "shock_active":          0,
        "shock_severity":        0,
        "commodity_season_score":0.3,
    }
    for col, default in safe_defaults.items():
        if col in future.columns:
            future[col] = future[col].fillna(default)

    return future


def build_commodity_season_score(future, commodity):
    """Add commodity-specific season score to future dataframe."""
    season_map = {
        "Cashew Nuts":    ["cashew_harvest","season_dry","is_lean_season"],
        "Cocoa":          ["cocoa_main_crop","cocoa_mid_crop","season_rainy"],
        "Sesame":         ["sesame_harvest","season_harvesting","season_planting"],
        "Ginger":         ["ginger_harvest","season_rainy","season_planting"],
        "Hibiscus":       ["hibiscus_harvest","season_harvesting","season_rainy"],
        "Soybeans":       ["soybean_harvest","season_planting","season_harvesting"],
        "Sorghum":        ["sorghum_harvest","season_planting","season_dry"],
        "Maize (white)":  ["maize_harvest","season_planting","is_lean_season"],
        "Maize (yellow)": ["maize_harvest","season_planting","is_lean_season"],
        "Beans (white)":  ["season_harvesting","season_planting","is_lean_season"],
        "Beans (red)":    ["season_harvesting","season_planting","is_lean_season"],
        "Wheat":          ["season_dry","season_planting_early","is_festive_period"],
    }
    cols = season_map.get(commodity, ["season_harvesting","season_planting"])
    avail = [c for c in cols if c in future.columns]
    future["commodity_season_score"] = future[avail].mean(axis=1).round(3) if avail else 0.0
    return future


# ─────────────────────────────────────────────────────────────────────────────
# FORECAST FROM EACH MODEL
# ─────────────────────────────────────────────────────────────────────────────

def forecast_arima(commodity, n_weeks):
    """Generate n_weeks forecast from saved ARIMA model."""
    path = get_model_path("arima", commodity)
    if not os.path.exists(path):
        return None
    try:
        obj = joblib.load(path)
        # Handle both dict-wrapped and bare ARIMA objects
        model = obj["model"] if isinstance(obj, dict) else obj
        preds, conf_int = model.predict(n_periods=n_weeks, return_conf_int=True)
        preds = np.clip(preds, 0, None)
        return {
            "values":   preds.tolist(),
            "lower_ci": np.clip(conf_int[:,0], 0, None).tolist(),
            "upper_ci": conf_int[:,1].tolist(),
        }
    except Exception as e:
        logger.warning(f"  [{commodity}] ARIMA forecast failed: {e}")
        return None


# "live" is the production setting. It used to be set only in the GitHub
# workflow, so a local run silently fell back to the old ML ensemble and
# showed forecasts the website never shows (Cocoa -64% in 6 months, Oct 2026).
CHAMPION_MODE = os.environ.get("FORECAST_CHAMPION_MODE", "live").lower()
SELECTION_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "outputs", "backtest", "model_selection.json")
_selection_cache = None

NOT_KNOWN_YET = {"Interpolated", "Agrolinking_validated"}   # as 13_select_forecaster
RANGE_HORIZONS = (1, 4, 8, 13, 26)   # weeks with a measured error in model_selection.json


def build_champion(commodity, hist_df, start_price, start_date, origin_date, future_df):
    """
    Weekly forecast from the backtest-selected drift method (or None).

    The path starts from the latest REAL price (start_price on start_date) -
    exactly how 13_select_forecaster tested it - and "anchor_price" is that
    path's value on origin_date (the run date), where the published curve
    begins. Horizons and ranges count from origin_date.
    """
    global _selection_cache
    if CHAMPION_MODE == "off":
        return None
    try:
        from pipeline.drift_models import blended_path, range_halfwidth
        if _selection_cache is None:
            with open(SELECTION_PATH) as f:
                _selection_cache = json.load(f)
        sel = _selection_cache.get(commodity)
        if not sel:
            return None
        long_method = sel.get("long_method")
        start_date, origin_date = pd.Timestamp(start_date), pd.Timestamp(origin_date)
        # filled-in and self-validated rows after the real start were drawn from
        # the next real price or from earlier forecasts - not known information
        hist = hist_df
        if "data_source" in hist_df:
            hist = hist_df[~(hist_df["data_source"].isin(NOT_KNOWN_YET) & (hist_df["date"] > start_date))]
        values = blended_path(sel["method"], long_method, hist, start_price, start_date, future_df["date"],
                              commodity=commodity)
        anchor_price = (float(blended_path(sel["method"], long_method, hist, start_price, start_date,
                                           [origin_date], commodity=commodity)[0])
                        if origin_date > start_date else float(start_price))
        label = sel["method"] + (f">{long_method}" if long_method else "")
        weeks = np.maximum((pd.to_datetime(future_df["date"]) - origin_date).dt.days.values / 7.0, 0)
        # Interval half-width from the backtest's measured error at 1/4/8/13/26
        # weeks (interpolated between; below 1 week the 1-week error), times the
        # multipliers in drift_models.range_halfwidth that make it an 80% range
        # (calibrated in scripts/research/forecast_audit.py). The 1-week error
        # used to be guessed as half the 1-month one, and errors were measured
        # as if prices arrived instantly: published 1-week ranges held the
        # real price 39% of the time (Nov 2026).
        # wider when the latest REAL price is old (see drift_models.RANGE_K / DATA_AGE)
        age_weeks = (origin_date - start_date).days / 7.0
        # With fresh data the range starts from the error measured on fresh-data
        # test forecasts: White maize's all-history error includes the 2025 FEWS
        # NET pause (13.7% vs 5.2% fresh), which made its 1-month range +-23%.
        fresh = sel.get("error_fresh_data_pct") or {}

        def typical_fresh(h):
            t = [v["error_fresh_data_pct"][str(h)] for v in _selection_cache.values()
                 if (v.get("error_fresh_data_pct") or {}).get(str(h)) is not None]
            return float(np.median(t)) if t else None

        # Fresh data today but no fresh-data record of its own: White maize's
        # real prices were FEWS NET's, always 6+ weeks late, until AFEX's daily
        # ones (Oct 2026). Its all-history error (24% at 1 week, 2025 FEWS gap
        # included) would make a 1-week range of +-41% on a 1-week-old price,
        # so it takes the typical fresh-data error until its own builds up.
        # (Not a commodity with no measured accuracy at all, e.g. Yellow maize
        # starting from an estimate: that keeps the wider rule below.)
        measured = sel.get("accuracy_4w") is not None
        err = {h: ((fresh.get(str(h)) if fresh.get(str(h)) is not None else (typical_fresh(h) if measured else None))
                   if age_weeks <= 4 else None) for h in RANGE_HORIZONS}
        err = {h: (e if e is not None else
                   (None if sel.get(f"accuracy_{h}w") is None else 100 - sel[f"accuracy_{h}w"]))
               for h, e in err.items()}
        pts = [(h, e) for h, e in err.items() if e is not None]
        if not pts:
            # accuracy not measured yet (Yellow maize: one real price): use the
            # typical error across commodities, not a made-up 5% that made its
            # range look as sure as the best-measured commodity's
            pts = [(h, float(np.median(t))) for h in RANGE_HORIZONS
                   if (t := [100 - v[f"accuracy_{h}w"] for v in _selection_cache.values()
                             if v.get(f"accuracy_{h}w") is not None])]
        if not pts:
            pts = [(4, 10.0)]
        pw, pm = zip(*pts)
        # never narrower further out (Wheat's 26-week score rests on 17 test points)
        pm = np.maximum.accumulate(np.array(pm, dtype=float))
        mape_w = np.interp(weeks, pw, pm)
        mape_w = np.where(weeks < pw[0], pm[0] * np.sqrt(np.maximum(weeks, 1) / pw[0]), mape_w)
        hw = range_halfwidth(mape_w, weeks, max(age_weeks, 0.0))

        # The published daily curve and its range, worked out for every day
        # rather than interpolated between weekly points: the range used to
        # run from zero width today to next Monday's band, so tomorrow's
        # range depended on the weekday (1/7 of the week's band on a Monday,
        # all of it on a Sunday). Under a week ahead the error scales with
        # the square root of time from the 1-week error (review 21 Dec 2026).
        d_days = np.arange(1, MAX_DAILY_DAYS + 1)
        d_dates = [origin_date + pd.Timedelta(days=int(d)) for d in d_days]
        d_vals = np.asarray(blended_path(sel["method"], long_method, hist, start_price, start_date,
                                         d_dates, commodity=commodity), dtype=float)
        d_weeks = d_days / 7.0
        d_mape = np.interp(d_weeks, pw, pm)
        d_mape = np.where(d_weeks < pw[0], pm[0] * np.sqrt(d_weeks / pw[0]), d_mape)
        d_hw = range_halfwidth(d_mape, d_weeks, max(age_weeks, 0.0))
        daily = {"dates": [str(d.date()) for d in d_dates], "values": d_vals.tolist(),
                 "lower_ci": (d_vals * (1 - d_hw)).tolist(), "upper_ci": (d_vals * (1 + d_hw)).tolist()}
        return {"method": label, "values": values.tolist(), "anchor_price": anchor_price,
                "lower_ci": (values * (1 - hw)).tolist(), "upper_ci": (values * (1 + hw)).tolist(),
                "daily": daily,
                "accuracy_4w": sel.get("accuracy_4w"), "n_4w": sel.get("n_4w"),
                "pattern_source": sel.get("pattern_source")}
    except FileNotFoundError:
        logger.debug("  no model_selection.json yet — champion skipped")
        return None
    except Exception as e:
        logger.warning(f"  [{commodity}] champion forecast failed: {e}")
        return None


def forecast_prophet(commodity, future_df, hist_df):
    """Generate forecast from saved Prophet model using future regressors."""
    path = get_model_path("prophet", commodity)
    if not os.path.exists(path):
        return None
    try:
        obj        = joblib.load(path)
        model      = obj["model"]
        regressors = obj.get("regressors", [])

        future_p = future_df[["date"]].rename(columns={"date":"ds"}).copy()
        future_p["ds"] = pd.to_datetime(future_p["ds"])
        for r in regressors:
            if r in future_df.columns:
                future_p[r] = future_df[r].values

        fc    = model.predict(future_p)
        preds = np.clip(fc["yhat"].values, 0, None)
        lower = np.clip(fc["yhat_lower"].values, 0, None)
        upper = fc["yhat_upper"].values
        return {
            "values":   preds.tolist(),
            "lower_ci": lower.tolist(),
            "upper_ci": upper.tolist(),
        }
    except Exception as e:
        logger.warning(f"  [{commodity}] Prophet forecast failed: {e}")
        return None


def forecast_xgboost(commodity, hist_df, future_df, n_weeks):
    """
    Recursive XGBoost forecast.
    Each step: use last known prices as lag features → predict next week.
    Repeat n_weeks times.
    """
    path = get_model_path("xgboost", commodity)
    if not os.path.exists(path):
        return None
    try:
        obj          = joblib.load(path)
        model        = obj["model"]
        scaler       = obj["scaler"]
        feature_cols = obj["features"]

        # Build a rolling window of the last 52 weeks of history
        numeric_types = ["float64","float32","int64","int32","bool","int8","uint8"]
        hist_numeric = hist_df.copy()
        for col in feature_cols:
            if col not in hist_numeric.columns:
                hist_numeric[col] = 0.0

        # We need the last row's features as our starting point
        last_row = hist_numeric[feature_cols].iloc[-1:].copy()
        for col in last_row.columns:
            last_row[col] = last_row[col].fillna(last_row[col].median() if not last_row[col].isna().all() else 0)

        preds         = []
        rolling_prices = list(hist_df["price_ngn_mt"].values[-52:])

        for i in range(n_weeks):
            row = last_row.copy()

            # Update lag features with rolling predictions
            lag_map = {
                "price_lag_1w":  1,  "price_lag_2w":  2,
                "price_lag_4w":  4,  "price_lag_8w":  8,
                "price_lag_12w": 12, "price_lag_26w": 26,
                "price_lag_52w": 52,
            }
            for feat, lag in lag_map.items():
                if feat in row.columns and len(rolling_prices) >= lag:
                    row[feat] = rolling_prices[-lag]

            # Update rolling stats
            rp = np.array(rolling_prices)
            for w, col in [(4,"rolling_mean_4w"),(8,"rolling_mean_8w"),
                           (12,"rolling_mean_12w"),(26,"rolling_mean_26w")]:
                if col in row.columns and len(rp) >= 2:
                    row[col] = rp[-min(w,len(rp)):].mean()
            for w, col in [(4,"rolling_std_4w"),(8,"rolling_std_8w"),
                           (12,"rolling_std_12w"),(26,"rolling_std_26w")]:
                if col in row.columns and len(rp) >= 2:
                    row[col] = rp[-min(w,len(rp)):].std() if len(rp) >= 2 else 0

            # Update external features from future_df
            if i < len(future_df):
                future_row = future_df.iloc[i]
                for ext_col in ["fx_rate_usd_ngn","fuel_cost_index",
                                 "food_inflation_yoy","headline_inflation_yoy",
                                 "shock_active","shock_severity",
                                 "commodity_season_score","year","quarter",
                                 "month_sin","month_cos","week_sin","week_cos",
                                 "season_dry","season_rainy","season_planting",
                                 "season_harvesting","is_lean_season",
                                 "is_ramadan","is_festive_period",
                                 "cashew_harvest","cocoa_main_crop","cocoa_mid_crop",
                                 "sesame_harvest","ginger_harvest","hibiscus_harvest",
                                 "sorghum_harvest","maize_harvest","soybean_harvest"]:
                    if ext_col in row.columns and ext_col in future_row.index:
                        row[ext_col] = future_row[ext_col]

            row_scaled = scaler.transform(row[feature_cols])
            raw_pred = float(np.clip(model.predict(row_scaled)[0], 0, None))
            # Stability cap: limit week-on-week change to ±20% to prevent runaway recursion
            if rolling_prices:
                max_change = 0.20
                prev_p = rolling_prices[-1]
                raw_pred = np.clip(raw_pred,
                    prev_p * (1 - max_change),
                    prev_p * (1 + max_change))
            pred = float(raw_pred)
            preds.append(pred)
            rolling_prices.append(pred)
            if len(rolling_prices) > 52:
                rolling_prices.pop(0)

            # Update lag_1w for next iteration
            if "price_lag_1w" in last_row.columns:
                last_row["price_lag_1w"] = pred

        # Simple confidence interval: ±10% for short horizon, ±20% for long
        ci_pct = np.linspace(0.10, 0.22, n_weeks)
        lower  = [max(0, p * (1 - ci)) for p, ci in zip(preds, ci_pct)]
        upper  = [p * (1 + ci) for p, ci in zip(preds, ci_pct)]

        return {
            "values":   preds,
            "lower_ci": lower,
            "upper_ci": upper,
        }
    except Exception as e:
        logger.warning(f"  [{commodity}] XGBoost forecast failed: {e}")
        return None


# ─────────────────────────────────────────────────────────────────────────────
# ENSEMBLE BLEND
# ─────────────────────────────────────────────────────────────────────────────

def blend_forecasts(model_forecasts, weights, n_weeks):
    """Weighted average of all available model forecasts."""
    available = {m: f for m, f in model_forecasts.items()
                 if f is not None and len(f.get("values",[])) >= n_weeks}

    if not available:
        return None

    # Renormalise weights to available models only
    w_avail = {m: weights.get(m, 1/len(available)) for m in available}
    w_total = sum(w_avail.values())
    if w_total == 0:
        w_avail = {m: 1/len(available) for m in available}
        w_total = 1.0
    w_norm = {m: v/w_total for m, v in w_avail.items()}

    blended = np.zeros(n_weeks)
    lower   = np.zeros(n_weeks)
    upper   = np.zeros(n_weeks)

    for m, fc in available.items():
        w = w_norm[m]
        blended += w * np.array(fc["values"][:n_weeks])
        lower   += w * np.array(fc.get("lower_ci", fc["values"])[:n_weeks])
        upper   += w * np.array(fc.get("upper_ci", fc["values"])[:n_weeks])

    return {
        "values":        np.clip(blended, 0, None).tolist(),
        "lower_ci":      np.clip(lower,   0, None).tolist(),
        "upper_ci":      upper.tolist(),
        "models_used":   list(available.keys()),
        "weights_used":  {m: round(w_norm[m], 3) for m in available},
    }


# ─────────────────────────────────────────────────────────────────────────────
# DAILY-RESOLUTION CURVE
# ─────────────────────────────────────────────────────────────────────────────

MAX_DAILY_DAYS = 182  # covers the 6_months horizon

def build_daily_curve(last_date, last_price, future_dates, series):
    """
    Interpolate a genuine day-by-day price curve from the weekly ensemble.

    Anchor point = (last_date, last_price) — the last REAL observed price.
    Known points = the 26 weekly forecast dates/values.
    We linearly interpolate between these to get a distinct value for
    EVERY calendar day (not just the 6 horizon endpoints), so "daily",
    "weekly", "2_weeks" etc. each land on a genuinely different point
    on the curve instead of collapsing onto the same weekly value.

    Returns dict with "dates" (ISO strings, day 1..MAX_DAILY_DAYS after
    last_date) and "values" (interpolated price for each of those days).
    """
    last_date = pd.Timestamp(last_date)

    x_known = [0] + [(pd.Timestamp(d) - last_date).days for d in future_dates]
    y_known = [last_price] + list(series)

    # Guard against non-increasing x (e.g. bad dates) — np.interp requires
    # a strictly increasing x array.
    cleaned_x, cleaned_y = [x_known[0]], [y_known[0]]
    for x, y in zip(x_known[1:], y_known[1:]):
        if x > cleaned_x[-1]:
            cleaned_x.append(x)
            cleaned_y.append(y)

    day_offsets = list(range(1, MAX_DAILY_DAYS + 1))
    daily_values = np.interp(day_offsets, cleaned_x, cleaned_y)
    daily_dates  = [str((last_date + timedelta(days=d)).date()) for d in day_offsets]

    return {"dates": daily_dates, "values": [round(float(v), 2) for v in daily_values]}


# ─────────────────────────────────────────────────────────────────────────────
# DAILY % CHANGE REPORT
# ─────────────────────────────────────────────────────────────────────────────

def compute_price_changes(commodity, last_price, forecast_values, forecast_dates):
    """
    For each forecast day, compute % change vs previous day.
    Also computes change vs last known price for first forecast point.
    """
    changes = []
    prev = last_price

    for i, (price, date) in enumerate(zip(forecast_values, forecast_dates)):
        if prev and prev > 0:
            pct = (price - prev) / prev * 100
        else:
            pct = 0.0

        direction = "↑" if pct > 0 else ("↓" if pct < 0 else "→")
        changes.append({
            "date":        str(date.date()) if hasattr(date, "date") else str(date),
            "price":       round(price, 2),
            "prev_price":  round(prev, 2),
            "pct_change":  round(pct, 2),
            "direction":   direction,
            "label":       (
                f"{commodity}: ₦{price:,.0f}/MT  "
                f"{direction} {abs(pct):.1f}% vs prev"
            ),
        })
        prev = price

    return changes


# ─────────────────────────────────────────────────────────────────────────────
# DAILY ALERT FORMATTER
# ─────────────────────────────────────────────────────────────────────────────

def generate_daily_alert(all_forecasts, run_date):
    """
    Generate the daily price change report for all commodities.
    This is designed to be turned into a social media post.
    """
    lines = [
        f"📊 AGROLINKING COMMODITY INTELLIGENCE ALERT",
        f"📅 {run_date.strftime('%A, %d %B %Y')}",
        f"{'─' * 45}",
    ]

    for commodity in COMMODITIES:
        if commodity not in all_forecasts:
            continue
        fc = all_forecasts[commodity]
        daily = fc.get("horizons", {}).get("daily", {})
        if not daily or not daily.get("ensemble"):
            continue

        # today's price on the forecast curve (it used to be the "daily"
        # horizon's first point: this week's Tuesday, audit F10), and its
        # change from the latest real price it was built from
        price     = fc.get("last_known_price") or daily["ensemble"]["values"][0]
        last_p    = fc.get("last_real_price") or price
        pct       = (price - last_p) / last_p * 100 if last_p > 0 else 0
        direction = "▲" if pct > 0.5 else ("▼" if pct < -0.5 else "→")

        lines.append(
            f"{direction} {commodity:<18} "
            f"₦{price:>13,.0f}/MT  "
            f"{pct:+.2f}%"
        )

    lines.append(f"{'─' * 45}")
    lines.append(f"Source: Agrolinking Intelligence Platform")
    lines.append(f"Next update: {(run_date + timedelta(days=1)).strftime('%d %b %Y')}")

    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# APPEND FORECASTS TO MASTER CSV
# ─────────────────────────────────────────────────────────────────────────────

def append_to_master(all_forecasts, run_date):
    """
    Append weekly forecast rows to the master CSV.
    Only appends the weekly horizon (one row per commodity per week).
    Skips dates already present in master.
    """
    master = pd.read_csv(PATHS["master"], parse_dates=["date"])
    new_rows = []

    for commodity, fc in all_forecasts.items():
        # Use the raw weekly_series (not horizons["weekly"], which is now
        # 7 daily points) so master keeps its native weekly grain.
        weekly = fc.get("weekly_series", {})
        if not weekly or not weekly.get("values"):
            continue

        dates    = weekly.get("dates", [])
        values   = weekly.get("values", [])

        for date_str, price in zip(dates, values):
            date = pd.Timestamp(date_str)
            # Skip if date already in master for this commodity
            exists = master[
                (master["commodity"] == commodity) &
                (master["date"] == date)
            ]
            if len(exists) > 0:
                continue

            new_rows.append({
                "commodity":          commodity,
                "date":               date,
                "price_ngn_mt":       round(price, 2),
                "currency":           "NGN",
                "unit":               "NGN/MT",
                "source":             "Agrolinking Intelligence Platform",
                "market_type":        "wholesale",
                "region":             "National",
                "fx_rate":            np.nan,
                "rainfall_index":     np.nan,
                "data_quality_score": 0.75,
                "is_validated":       False,
                "notes":              f"Ensemble forecast — {run_date.date()}",
                "data_source":        "Agrolinking_forecast",
                "record_type":        "forecast",
                "outlier_flag":       False,
                "outlier_reason":     "",
                "price_raw_ngn_mt":   round(price, 2),
            })

    if new_rows:
        new_df  = pd.DataFrame(new_rows)
        updated = pd.concat([master, new_df], ignore_index=True)
        updated = updated.sort_values(["commodity","date"]).reset_index(drop=True)
        updated.to_csv(PATHS["master"], index=False)
        logger.info(f"  Master updated: +{len(new_rows)} forecast rows appended")
    else:
        logger.info("  Master: no new rows to append (all dates already present)")

    return len(new_rows)


# ─────────────────────────────────────────────────────────────────────────────
# PER-COMMODITY FORECAST
# ─────────────────────────────────────────────────────────────────────────────

def forecast_commodity(commodity, run_date):
    """Generate full forecast for one commodity across all horizons."""

    hist_df = load_features(commodity)

    # The forecast starts from the latest REAL price (partner, AFEX, FEWS NET
    # or an accepted web price) - the start the accuracy backtest tests - and
    # the published curve begins TODAY (last_date = the run date), with the
    # chosen method carrying the real price forward to it (build_champion).
    # It began on this week's Monday until Dec 2026: on Saturday 12 Dec the
    # "daily" forecast was dated 8 Dec, "1 week" 14 Dec and "1 month" 25 days
    # ahead (audit F1).
    #
    # It used to start from the previous run's "validated" row, which is
    # 06_validate's own next-day forecast: the method's drift then compounded
    # once per RUN, not per day (white maize 450,000 real -> 454,320 -> 454,473
    # -> 454,626 -> 454,779 over four runs, Oct 2026), and only snapped back
    # when it passed 06's 2% correction threshold.
    master_df = pd.read_csv(PATHS["master"], parse_dates=["date"])
    comm_master = master_df[master_df["commodity"] == commodity].sort_values("date")

    real_rows = comm_master[comm_master["data_source"].isin(REAL_SOURCES) & comm_master["price_ngn_mt"].gt(0)]
    real_price = real_date = real_source = None
    if len(real_rows) > 0:
        real_price  = float(real_rows["price_ngn_mt"].iloc[-1])
        real_date   = real_rows["date"].iloc[-1]
        real_source = real_rows["data_source"].iloc[-1]
    # No recent real price of its own: start from the sibling estimate that is
    # newer (02_clean.py; yellow maize = white maize's real price x 1.023),
    # labelled start_from + start_is_estimate. last_real_* stays its own.
    start_from = None
    sib_rows = comm_master[(comm_master["data_source"] == SIBLING_SOURCE) & comm_master["price_ngn_mt"].gt(0)]
    if len(sib_rows) and (real_date is None or sib_rows["date"].iloc[-1] > real_date):
        s = sib_rows.iloc[-1]
        start_from = {"price": round(float(s["price_ngn_mt"]), 2), "date": f"{s['date']:%Y-%m-%d}",
                      "source": SIBLING_SOURCE, "note": str(s["notes"])}
    start_price = start_from["price"] if start_from else real_price
    start_date  = pd.Timestamp(start_from["date"]) if start_from else real_date
    if start_price is not None:
        last_date   = max(start_date, pd.Timestamp(run_date.date()))
        last_price  = start_price         # replaced by the champion's value on last_date below
    elif len(comm_master) > 0:
        # Fall back to any row (carry_forward etc) but never validated forecast
        non_fc = comm_master[comm_master["record_type"] != "forecast"]
        if len(non_fc) > 0:
            last_price = float(non_fc["price_ngn_mt"].iloc[-1])
            last_date  = non_fc["date"].iloc[-1]
        else:
            last_price = float(comm_master["price_ngn_mt"].iloc[-1])
            last_date  = comm_master["date"].iloc[-1]
    else:
        last_price = float(hist_df["price_ngn_mt"].iloc[-1])
        last_date  = hist_df["date"].iloc[-1]

    # Always forecast from the next Monday after today's run date.
    # This ensures forecasts are always future-facing, even if data lags.
    days_ahead = (7 - run_date.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    forecast_start = (run_date + pd.Timedelta(days=days_ahead)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    forecast_start = pd.Timestamp(forecast_start)

    # Weekly points from next Monday, far enough to cover today + 180 days
    # (6 months) whatever the weekday: 26 weeks fell short on a Saturday run.
    N_WEEKS = 27
    future_df = load_external_future(forecast_start, N_WEEKS)
    future_df = build_commodity_season_score(future_df, commodity)

    # Load ensemble weights
    ens_path = get_model_path("ensemble", commodity)
    weights  = joblib.load(ens_path) if os.path.exists(ens_path) else {}

    # Generate forecasts from each model (full 26 weeks)
    model_forecasts = {
        "arima":   forecast_arima(commodity, N_WEEKS),
        "prophet": forecast_prophet(commodity, future_df, hist_df),
        "xgboost": forecast_xgboost(commodity, hist_df, future_df, N_WEEKS),
    }

    n_available = sum(1 for f in model_forecasts.values() if f is not None)
    logger.debug(f"  [{commodity}] {n_available}/3 models generated forecasts")

    # Blend
    ensemble = blend_forecasts(model_forecasts, weights, N_WEEKS)

    # ── Champion forecaster (backtest-selected, see 13_select_forecaster.py) ──
    # The ML ensemble lost to "last price carried forward" in the rolling
    # backtest on real prices, so each commodity gets the forecaster that
    # actually scored best. "shadow" (default) computes it and stores it
    # next to the live ensemble without changing what clients see; "live"
    # replaces the ensemble; "off" skips it. Set FORECAST_CHAMPION_MODE.
    champion = (build_champion(commodity, hist_df, start_price, start_date, last_date, future_df)
                if start_price is not None else None)
    if champion and CHAMPION_MODE == "live":
        last_price = champion["anchor_price"]
    # Live mode publishes the champion only. Without one, don't quietly fall
    # back to the old ML ensemble (it would be published locally, where
    # models/ exists): leave the commodity out, which the quality gate
    # blocks, so the failure is seen (review 21 Dec 2026).
    if CHAMPION_MODE == "live" and not champion:
        logger.error(f"  [{commodity}] no champion forecast in live mode - commodity left out")
        return None
    # The champion needs no trained models, so in live mode a commodity
    # without them (e.g. new Rice types before 04_train has run) still gets one.
    if ensemble is None and not (champion and CHAMPION_MODE == "live"):
        logger.warning(f"  [{commodity}] No forecasts available — skipping")
        return None
    if champion and CHAMPION_MODE == "live":
        base = float(hist_df["price_ngn_mt"].iloc[-1])
        scale = base / last_price if last_price > 0 else 1.0
        ensemble = {
            "values":       [v * scale for v in champion["values"]],
            "lower_ci":     [v * scale for v in champion["lower_ci"]],
            "upper_ci":     [v * scale for v in champion["upper_ci"]],
            "models_used":  [f"champion:{champion['method']}"],
            "weights_used": {f"champion:{champion['method']}": 1.0},
        }

    # ── Rebase model output onto the anchor price ───────────────────────
    # The models trained on hist_df, whose last row (model_base_price /
    # model_base_date) is often now OLDER than last_price/last_date (the
    # validated anchor from 06_validate.py — see the anchor-selection
    # block above). Every value in ensemble["values"] etc. is an ABSOLUTE
    # price built forward from model_base_price, not from last_price.
    # Splicing those absolute values directly onto a newer, different
    # anchor price creates a discontinuity right at the seam (the "daily"
    # horizon jumping wildly away from every later horizon, or vice
    # versa), since the two prices can have diverged for reasons the
    # model never saw (a hard_blend/extreme_blend correction, a real
    # price move between model_base_date and last_date).
    #
    # Fix: treat model output as a TRAJECTORY (% change from its own
    # baseline) and apply that same % trajectory to the real anchor
    # price, instead of treating the model's absolute numbers as
    # continuous with the anchor.
    model_base_price = float(hist_df["price_ngn_mt"].iloc[-1])

    def _rebase(series):
        if not series or not model_base_price or model_base_price <= 0:
            return series
        return [last_price * (v / model_base_price) for v in series]

    # ── Build ONE real daily-resolution curve, anchored on the last known
    #    real price. Every horizon below is sliced directly out of this
    #    curve by actual day-offset, so "daily" and "weekly" can no longer
    #    collapse onto the same point. ──────────────────────────────────
    future_dates = list(future_df["date"])

    if champion and CHAMPION_MODE == "live" and champion.get("daily"):
        # the champion's own day-by-day curve and range (see build_champion)
        cd = champion["daily"]
        daily_curve = {"dates": cd["dates"], "values": [round(v, 2) for v in cd["values"]]}
        daily_lower = {"dates": cd["dates"], "values": [round(v, 2) for v in cd["lower_ci"]]}
        daily_upper = {"dates": cd["dates"], "values": [round(v, 2) for v in cd["upper_ci"]]}
    else:
        daily_curve = build_daily_curve(
            last_date, last_price, future_dates, _rebase(ensemble["values"]))
        daily_lower = build_daily_curve(
            last_date, last_price, future_dates, _rebase(ensemble["lower_ci"]))
        daily_upper = build_daily_curve(
            last_date, last_price, future_dates, _rebase(ensemble["upper_ci"]))

    # Per-model daily curves, for the "which model said what" comparison.
    per_model_daily = {}
    for m, fc in model_forecasts.items():
        if fc is not None and len(fc.get("values", [])) >= len(future_dates):
            per_model_daily[m] = build_daily_curve(
                last_date, last_price, future_dates, _rebase(fc["values"]))

    horizons = {}
    for horizon_name, horizon_days in HORIZONS.items():
        # Slice day 1..horizon_days straight out of the daily curve —
        # each horizon now ends on a distinct, real day-offset value.
        h_dates = daily_curve["dates"][:horizon_days]
        h_vals  = daily_curve["values"][:horizon_days]
        h_lower = daily_lower["values"][:horizon_days]
        h_upper = daily_upper["values"][:horizon_days]

        per_model = {}
        for m, dc in per_model_daily.items():
            per_model[m] = {
                "values":   dc["values"][:horizon_days],
                "end_price": dc["values"][horizon_days - 1] if dc["values"] else None,
            }

        # Price change report — now genuinely day-by-day, not week-by-week
        price_changes = compute_price_changes(
            commodity, last_price, h_vals, h_dates
        )

        horizons[horizon_name] = {
            "n_days":        horizon_days,
            "dates":         h_dates,
            "ensemble": {
                "values":   h_vals,
                "lower_ci": h_lower,
                "upper_ci": h_upper,
                "models_used":  ensemble.get("models_used", []),
                "weights_used": ensemble.get("weights_used", {}),
            },
            "per_model":     per_model,
            "price_changes": price_changes,
            # Summary: last point of horizon (real day-offset endpoint now)
            "forecast_end": {
                "date":  h_dates[-1] if h_dates else None,
                "price": h_vals[-1] if h_vals else None,
                "pct_change_from_today": round(
                    (h_vals[-1] - last_price) / last_price * 100, 2
                ) if h_vals and last_price > 0 else None,
            }
        }

    result = {
        "commodity":         commodity,
        "run_date":          str(run_date.date()),
        "last_known_price":  round(last_price, 2),
        "last_known_date":   str(last_date.date()),
        # the real price the forecast is built from; last_known_* is that price
        # carried forward to this week by the chosen method when it is older
        "last_real_price":   round(real_price, 2) if real_price is not None else None,
        "last_real_date":    str(real_date.date()) if real_date is not None else None,
        "last_real_source":  real_source,
        # true only when the forecast starts from an estimate (start_from),
        # not this commodity's own real price. It used to be true whenever
        # the latest real price was older than today, i.e. every day for every
        # commodity, so everything was labelled an estimate (review 21 Dec 2026).
        "start_is_estimate": bool(start_from),
        # days from the latest real price to today, along the forecast curve
        "carried_forward_days": (int((last_date - real_date).days)
                                 if real_date is not None and last_date > real_date else 0),
        # set when the forecast starts from a sibling estimate, not a real price
        "start_from":        start_from,
        # first forecast day (it was next Monday, the first weekly point)
        "forecast_start":    str((pd.Timestamp(last_date) + pd.Timedelta(days=1)).date()),
        "currency":          "NGN",
        "unit":              "NGN/MT",
        "horizons":          horizons,
        # Raw weekly ensemble kept intact — this is what 06_validate.py
        # cross-references and what append_to_master() uses to keep the
        # master CSV at its native weekly grain. The daily interpolation
        # above is a presentation/reporting layer on top of this, not a
        # replacement for it.
        "weekly_series": {
            "dates":  [str(d.date()) if hasattr(d, "date") else str(d)
                       for d in future_dates],
            # on the published curve's scale (it held the values before
            # _rebase, e.g. Wheat 706,833 vs 721,383 everywhere else)
            "values": [round(v, 2) for v in _rebase(ensemble["values"])],
            "lower_ci": [round(v, 2) for v in _rebase(ensemble["lower_ci"])],
            "upper_ci": [round(v, 2) for v in _rebase(ensemble["upper_ci"])],
        },
        # Full 182-day daily curve — single source of truth for anything
        # that needs true daily resolution (dashboard charts, /history,
        # 07_zonal_forecast.py). No more ad-hoc interpolation downstream.
        "daily_series": daily_curve,
    }
    if champion:
        result["champion"] = {
            "mode":        CHAMPION_MODE,
            "method":      champion["method"],
            "accuracy_4w": champion["accuracy_4w"],
            "n_4w":        champion["n_4w"],
            # where the line's seasonal rises and falls come from: "own" real
            # prices, "eu" import prices, "calendar" (an estimate) or None
            "pattern_source": champion.get("pattern_source"),
            "weekly_series": {
                "dates":    [str(d.date()) for d in future_dates],
                "values":   [round(v, 2) for v in champion["values"]],
                "lower_ci": [round(v, 2) for v in champion["lower_ci"]],
                "upper_ci": [round(v, 2) for v in champion["upper_ci"]],
            },
        }

    return result


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def run_forecasting():
    run_date     = datetime.now()
    date_str     = run_date.strftime("%Y-%m-%d")
    all_forecasts = {}

    logger.info("=" * 60)
    logger.info("STEP 5 — FORECASTING ENGINE")
    logger.info(f"  Run date  : {run_date.strftime('%A, %d %B %Y')}")
    logger.info(f"  Commodities: {len(COMMODITIES)}")
    logger.info(f"  Horizons  : {list(HORIZONS.keys())}")
    logger.info("=" * 60)

    for i, commodity in enumerate(COMMODITIES, 1):
        logger.info(f"\n[{i}/{len(COMMODITIES)}] Forecasting {commodity}...")
        try:
            result = forecast_commodity(commodity, run_date)
            if result:
                all_forecasts[commodity] = result
                # Print summary per horizon
                for h_name, h_data in result["horizons"].items():
                    end = h_data["forecast_end"]
                    pct = end.get("pct_change_from_today",0) or 0
                    dir_symbol = "↑" if pct > 0 else ("↓" if pct < 0 else "→")
                    logger.info(
                        f"  {h_name:<12} → "
                        f"₦{end['price']:>13,.0f}/MT  "
                        f"{dir_symbol} {pct:+.1f}%  "
                        f"({end['date']})"
                    )
                logger.info(f"  ✅ {commodity}")
        except Exception as e:
            logger.error(f"  ❌ {commodity}: {e}")
            import traceback; traceback.print_exc()

    # ── Save forecast JSON ────────────────────────────────────────────────────
    json_path = os.path.join(FORECASTS_DIR, f"forecast_{date_str}.json")
    with open(json_path, "w") as f:
        json.dump(all_forecasts, f, indent=2, default=str)
    logger.info(f"\n  Forecast JSON saved → {json_path}")

    # ── Daily alert ───────────────────────────────────────────────────────────
    alert_text = generate_daily_alert(all_forecasts, run_date)
    alert_path = os.path.join(PATHS["daily_alerts_dir"],
                              f"alert_{date_str}.txt")
    with open(alert_path, "w", encoding="utf-8") as f:
        f.write(alert_text)
    logger.info(f"  Daily alert saved → {alert_path}")

    # ── Print the alert ───────────────────────────────────────────────────────
    logger.info("\n" + "=" * 60)
    logger.info("  DAILY PRICE ALERT")
    logger.info("=" * 60)
    for line in alert_text.split("\n"):
        logger.info(f"  {line}")

    # ── Append to master ──────────────────────────────────────────────────────
    # validate.py (Step 6) appends CORRECTED validated prices to master.
    logger.info("\n  Note: master append handled by 06_validate.py (corrected prices).")
    n_appended = 0

    # ── Final summary table ───────────────────────────────────────────────────
    logger.info("\n" + "=" * 70)
    logger.info("  FORECAST SUMMARY — ALL COMMODITIES")
    logger.info("=" * 70)
    logger.info(
        f"  {'Commodity':<20} {'Today':>14} "
        f"{'1 Week':>14} {'1 Month':>14} "
        f"{'3 Months':>14} {'6 Months':>14}"
    )
    logger.info(f"  {'-'*82}")
    for commodity in COMMODITIES:
        if commodity not in all_forecasts:
            continue
        fc  = all_forecasts[commodity]
        hs  = fc["horizons"]
        def end_price(h):
            return hs.get(h,{}).get("forecast_end",{}).get("price") or 0
        today_p   = end_price("daily")
        week_p    = end_price("weekly")
        month_p   = end_price("monthly")
        three_p   = end_price("3_months")
        six_p     = end_price("6_months")
        logger.info(
            f"  {commodity:<20} "
            f"₦{today_p:>12,.0f}  "
            f"₦{week_p:>12,.0f}  "
            f"₦{month_p:>12,.0f}  "
            f"₦{three_p:>12,.0f}  "
            f"₦{six_p:>12,.0f}"
        )

    logger.info("=" * 70)
    logger.success(
        f"FORECASTING COMPLETE — "
        f"{len(all_forecasts)}/{len(COMMODITIES)} commodities"
    )
    logger.info("=" * 70)

    return all_forecasts


if __name__ == "__main__":
    run_forecasting()