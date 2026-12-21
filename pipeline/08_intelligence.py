"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
Pipeline Step 8: Intelligence Layer

Computes all derived intelligence metrics from validated forecast
and zonal output. Runs after Step 7 daily.

Outputs: outputs/intelligence/intelligence_YYYY-MM-DD.json

Metrics computed:
  - Price per KG and per unit (Eggs = per crate)
  - Food Price Index (weighted basket, base 2025=100)
  - Volatility Index per commodity + aggregate
  - 30-Day Outlook score (aggregate + per commodity)
  - Model confidence score per commodity + aggregate
  - Biggest riser and faller today
  - Early warning alert status (real prices vs 3-month average, WFP alert thresholds)
  - Shortage/surplus score per commodity per zone (0-100)
  - State price high/low spread per commodity
  - Seasonality score per commodity per month
"""

import os, sys, json, glob
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from loguru import logger

logger.remove()
logger.add(sys.stdout,
    format="<green>{time:HH:mm:ss}</green> | <level>{level}</level> | {message}",
    level="INFO")

# pipeline/ is one level below project root — go up one directory
BASE           = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VAL_DIR        = os.path.join(BASE, "outputs", "forecasts", "validated")
ZONAL_DIR      = os.path.join(BASE, "outputs", "forecasts", "zonal")
INTEL_DIR      = os.path.join(BASE, "outputs", "intelligence")
MASTER_PATH    = os.path.join(BASE, "data", "processed", "agrolinking_master.csv")
SEASON_PATH    = os.path.join(BASE, "data", "external", "season_calendar.csv")
FEATURES_DIR   = os.path.join(BASE, "data", "processed", "features")
os.makedirs(INTEL_DIR, exist_ok=True)

try:
    sys.path.insert(0, BASE)
    from config.settings import COMMODITIES
except Exception:
    COMMODITIES = [
        "Hibiscus","Sesame","Ginger","Cocoa","Soybeans","Cashew Nuts",
        "Sorghum","Beans (white)","Beans (red)","Maize (white)",
        "Maize (yellow)","Wheat","Rice (local)","Rice (foreign)",
        "Meat (beef)","Meat (goat)","Fish (dried)","Eggs",
    ]

# ── Commodity basket weights for Food Price Index ─────────────────────────────
# Based on Nigerian household consumption expenditure share (NBS 2023/2024)
# Weights sum to 1.0 across all 18 commodities
FPI_WEIGHTS = {
    "Maize (white)":   0.12,
    "Maize (yellow)":  0.08,
    "Rice (local)":    0.07,   # the old "Rice" (0.14), now split by type
    "Rice (foreign)":  0.07,
    "Wheat":           0.07,
    "Sorghum":         0.06,
    "Beans (white)":   0.07,
    "Beans (red)":     0.05,
    "Soybeans":        0.04,
    "Ginger":          0.03,
    "Hibiscus":        0.02,
    "Sesame":          0.03,
    "Cocoa":           0.03,
    "Cashew Nuts":     0.02,
    "Meat (beef)":     0.10,
    "Meat (goat)":     0.06,
    "Fish (dried)":    0.05,
    "Eggs":            0.03,
}
# 2025 base prices: built from REAL 2025 prices by build_fpi_base.py into
# data/external/fpi_base_2025.csv (see load_fpi_base). The hand-typed values
# below are only a fallback if that file is missing - they were far off
# (beef 3.2M vs WFP's real 2025 average 5.86M, cocoa 4.8M vs 11.9M).
FPI_BASE_PATH = os.path.join(BASE, "data", "external", "fpi_base_2025.csv")
FPI_BASE_2025_FALLBACK = {
    "Maize (white)":   285_000,
    "Maize (yellow)":  310_000,
    "Wheat":           580_000,
    "Sorghum":         320_000,
    "Beans (white)":   650_000,
    "Beans (red)":     730_000,
    "Soybeans":        580_000,
    "Ginger":          9_500_000,
    "Hibiscus":        1_900_000,
    "Sesame":          1_300_000,
    "Cocoa":           4_800_000,
    "Cashew Nuts":     1_600_000,
    "Meat (beef)":     3_200_000,
    "Meat (goat)":     3_400_000,
    "Fish (dried)":    2_100_000,
    "Eggs":            5_500,
}


def load_fpi_base():
    """{commodity: 2025 base price} from fpi_base_2025.csv, else the fallback."""
    try:
        b = pd.read_csv(FPI_BASE_PATH)
        return {r.commodity: float(r.base_price_ngn_mt) for r in b.itertuples()}
    except Exception:
        logger.warning("  fpi_base_2025.csv missing - using the old hand-typed base prices")
        return dict(FPI_BASE_2025_FALLBACK)


FPI_BASE_2025 = load_fpi_base()

# ── Alert thresholds (as WFP market alerts) ─────────────────────────────────────────────
ALPS_THRESHOLDS = {
    "Severe": 25,   # price > 25% above 3-month average
    "High":   15,   # price > 15% above 3-month average
    "Watch":   5,   # price > 5%  above 3-month average
}

# ── Freight cost assumptions (NGN per kg per 100km) ──────────────────────────
# An estimate, shared with the export view - see config/settings.py
from config.settings import (FREIGHT_NGN_PER_KG_PER_100KM, FREIGHT_LABEL, REAL_SOURCES,
                             DIRECTION_FLAT_PCT, HARVEST_MONTHS, LEAN_MONTHS, RETAIL_ONLY)
# Road distances between states: the same table /routes serves
from pipeline.routes_table import road_distance

# A real price older than this is not "current" for alerts and scores
# (as 06_validate FRESH_REFERENCE_DAYS and data_status).
REAL_PRICE_MAX_AGE_DAYS = 45


def direction_of(pct):
    """up / down / flat - under DIRECTION_FLAT_PCT either way is flat (audit P5)."""
    if pct is None:
        return ""
    return "up" if pct >= DIRECTION_FLAT_PCT else "down" if pct <= -DIRECTION_FLAT_PCT else "flat"


def real_rows(master):
    """Real prices only: partner, exchange, market-monitor and accepted web prices.
    Not our forecasts, validated self-estimates, interpolations or sibling estimates."""
    if master is None or master.empty:
        return pd.DataFrame(columns=["commodity", "date", "price_ngn_mt"])
    m = master[master["data_source"].isin(REAL_SOURCES) & master["price_ngn_mt"].notna()
               & (master["price_ngn_mt"] > 0)]
    return m[["commodity", "date", "price_ngn_mt", "data_source"]].sort_values("date")


def latest_real(real, commodity, run_date):
    """(price, date, source) of the newest real price on or before run_date, or None."""
    sub = real[(real["commodity"] == commodity) & (real["date"] <= pd.Timestamp(run_date))]
    if sub.empty:
        return None
    r = sub.iloc[-1]
    return float(r["price_ngn_mt"]), r["date"], r["data_source"]


# ── Helpers ───────────────────────────────────────────────────────────────────

def load_latest(directory, pattern):
    files = sorted(glob.glob(os.path.join(directory, pattern)))
    if not files:
        return None, None
    with open(files[-1]) as f:
        return json.load(f), os.path.basename(files[-1])


def price_per_unit(commodity, price_ngn_mt):
    """Convert NGN/MT to NGN/kg or NGN/crate depending on commodity."""
    if commodity == "Eggs":
        # Eggs: price_ngn_mt field actually stores NGN/crate in our system
        return round(price_ngn_mt, 0), "NGN/crate"
    else:
        return round(price_ngn_mt / 1000, 2), "NGN/kg"


def compute_food_price_index(national_anchors):
    """Compute weighted Food Price Index. Base 2025 = 100."""
    weighted_ratio = 0.0
    total_weight   = 0.0
    breakdown      = {}

    for commodity, weight in FPI_WEIGHTS.items():
        current_price = national_anchors.get(commodity, {}).get("price", 0)
        base_price    = FPI_BASE_2025.get(commodity, 0)
        if current_price > 0 and base_price > 0:
            ratio = current_price / base_price
            weighted_ratio += ratio * weight
            total_weight   += weight
            breakdown[commodity] = {
                "weight":        weight,
                "base_price":    base_price,
                "current_price": current_price,
                "price_ratio":   round(ratio, 4),
                "contribution":  round(ratio * weight, 4),
            }

    if total_weight > 0:
        fpi = round((weighted_ratio / total_weight) * 100, 1)
    else:
        fpi = 100.0

    return fpi, breakdown


def label_fpi_breakdown(breakdown, validated, run_date):
    """
    Flag, in place, what each basket price really is (audit 12 Dec 2026, P11):
    a shop (retail) price, an estimate, or built on a real price more than
    REAL_PRICE_MAX_AGE_DAYS old. Returns a one-line note for the index.
    """
    shop, estimates, old = [], [], []
    for commodity, item in breakdown.items():
        fc = (validated or {}).get(commodity, {})
        item["price_type"] = "shop (retail)" if commodity in RETAIL_ONLY else "wholesale"
        # start_from is set only when the start price is an estimate (yellow maize
        # from white maize); forecast files before 21 Dec 2026 also set
        # start_is_estimate whenever the start date was after the last real price.
        item["is_estimate"] = bool(fc.get("start_from"))
        real_date = str(fc.get("last_real_date") or "")[:10] or None
        item["real_price_date"] = real_date
        age = (pd.Timestamp(run_date) - pd.Timestamp(real_date)).days if real_date else None
        item["real_price_old"] = age is None or age > REAL_PRICE_MAX_AGE_DAYS
        if item["price_type"] != "wholesale":
            shop.append(commodity)
        if item["is_estimate"]:
            estimates.append(commodity)
        elif item["real_price_old"]:
            old.append(commodity)
    parts = []
    if shop:
        parts.append(f"shop prices (no wholesale source yet): {', '.join(shop)}")
    if estimates:
        parts.append(f"estimates: {', '.join(estimates)}")
    if old:
        parts.append(f"real price over {REAL_PRICE_MAX_AGE_DAYS} days old: {', '.join(old)}")
    return "Mostly wholesale prices. Includes " + "; ".join(parts) + "." if parts else "All wholesale real prices."


def compute_volatility(run_date, window_days=30, master=None):
    """
    Compute 30-day rolling price volatility per commodity from REAL prices in
    the master (coefficient of variation, %). It used to include our forecast
    and model rows, so beef, goat, fish and eggs showed the smoothness of the
    forecast curve, not the market (audit 12 Dec 2026, P7). A commodity with
    fewer than 3 real prices in the window (monthly WFP series) gets None.
    """
    try:
        if master is None:
            master = pd.read_csv(MASTER_PATH, parse_dates=["date"])
        real = real_rows(master)
        cutoff = run_date - timedelta(days=window_days)
        recent = real[(real["date"] >= cutoff) & (real["date"] <= pd.Timestamp(run_date))]

        volatility = {}
        for commodity in COMMODITIES:
            sub = recent[recent["commodity"] == commodity]["price_ngn_mt"].dropna()
            if len(sub) >= 3:
                cv = (sub.std() / sub.mean() * 100) if sub.mean() > 0 else 0
                volatility[commodity] = round(cv, 2)
            else:
                volatility[commodity] = None

        # Aggregate volatility index = weighted average of commodity CVs
        valid = [(COMMODITIES.index(c) if c in COMMODITIES else 0,
                  FPI_WEIGHTS.get(c, 0.05), v)
                 for c, v in volatility.items() if v is not None]
        if valid:
            total_w = sum(w for _, w, _ in valid)
            agg_vol = sum(w * v for _, w, v in valid) / total_w if total_w > 0 else 0
        else:
            agg_vol = 0

        # Leading commodity (highest volatility)
        if volatility:
            leader = max((c for c in volatility if volatility[c] is not None),
                         key=lambda c: volatility[c] or 0, default=None)
        else:
            leader = None

        return round(agg_vol, 1), leader, volatility

    except Exception as e:
        logger.warning(f"  Volatility computation failed: {e}")
        return 0.0, None, {}


def compute_30day_outlook(validated_forecast):
    """
    Aggregate 30-day outlook from monthly horizon forecasts.
    Returns overall % change + per commodity.
    """
    outlooks  = {}
    total_pct = 0.0
    count     = 0

    for commodity in COMMODITIES:
        fc = validated_forecast.get(commodity, {})
        monthly = fc.get("horizons", {}).get("monthly", {})
        detail  = monthly.get("forecast_end_detail", {})
        pct     = detail.get("pct_change_from_today")
        if pct is None:
            vals = monthly.get("ensemble", {}).get("values", [])
            lkp  = fc.get("last_known_price", 0)
            if vals and lkp > 0:
                pct = round((vals[-1] - lkp) / lkp * 100, 2)

        if pct is not None:
            # Cap at realistic 30-day movement limits for Nigerian commodities
            # Grains: max +/-15% in 30 days
            # Export crops: max +/-25% in 30 days
            # Livestock: max +/-10% in 30 days
            GRAIN_CAPS    = ["Maize (white)","Maize (yellow)","Sorghum","Wheat","Rice (local)","Rice (foreign)",
                             "Beans (white)","Beans (red)","Soybeans"]
            LIVESTOCK     = ["Meat (beef)","Meat (goat)","Fish (dried)","Eggs"]
            if commodity in GRAIN_CAPS:
                max_move = 15.0
            elif commodity in LIVESTOCK:
                max_move = 10.0
            else:
                max_move = 25.0

            pct_capped = max(-max_move, min(max_move, float(pct)))

            outlooks[commodity] = {
                "pct_change_30d": round(pct_capped, 2),
                "direction":      direction_of(pct_capped),
                "signal":         "bullish" if pct_capped > 3 else
                                  "bearish" if pct_capped < -3 else "neutral",
                "model_raw_pct":  round(float(pct), 2),
                "capped":         abs(float(pct)) > max_move,
            }
            total_pct += pct_capped
            count += 1

    avg_outlook = round(total_pct / count, 2) if count > 0 else 0.0
    return avg_outlook, outlooks


def compute_confidence_scores(run_date):
    """
    Model confidence per commodity = the forecast method's measured 1-month
    accuracy on real prices (100 - mean abs % error, rolling backtest in
    13_select_forecaster.py), capped at 99.

    It used to be 100 - error_after_pct, the gap to the reference price AFTER
    06_validate had blended the forecast toward that reference - about 99%
    by construction, so it said nothing about forecast quality. That
    validation gap is still reported as error_after_pct.
    """
    try:
        with open(os.path.join(BASE, "outputs", "backtest", "model_selection.json")) as f:
            selection = json.load(f)
    except Exception:
        selection = {}
    # Load latest validated forecast
    val_files = sorted(glob.glob(os.path.join(VAL_DIR, "forecast_validated_*.json")))
    if not val_files:
        logger.warning("  No validated forecast found for confidence scores")
        return 0, {}

    with open(val_files[-1]) as f:
        validated = json.load(f)

    scores = {}
    for commodity, fc_data in validated.items():
        vld = fc_data.get("validation", {})
        # Try multiple field names for error_after
        err = (vld.get("error_after_pct") or
               vld.get("error_pct_after") or
               vld.get("error_after") or 0)
        err = float(err) if err else 0
        within = vld.get("within_target", False)

        # Only include commodities with real validation data
        if err == 0 and not within and not vld:
            continue

        acc = (selection.get(commodity) or {}).get("accuracy_4w")
        if acc is None:
            continue    # no measured accuracy - don't invent a confidence
        score = round(max(0, min(99, float(acc))), 1)
        scores[commodity] = {
            "confidence_pct":  score,
            "measured_as":     "1-month forecast accuracy on real prices (backtest)",
            "method":          (selection.get(commodity) or {}).get("method"),
            "error_after_pct": round(err, 2),
            "within_target":   within,
            "grade":           "A" if score >= 95 else
                               "B" if score >= 90 else
                               "C" if score >= 80 else "D",
        }

    avg_confidence = round(
        sum(v["confidence_pct"] for v in scores.values()) / len(scores), 1
    ) if scores else 0

    return avg_confidence, scores


def compute_alert_status(national_anchors, validated_forecast, run_date, master=None):
    """
    Early warning: the latest REAL price against the average of the real
    prices in the last 3 months. Thresholds as WFP's market alerts use
    (Watch >5%, High >15%, Severe >25% above the average), but this is a
    simple comparison with the 3-month average, not WFP's ALPS method.

    It used to compare our published price with an average that included our
    own forecast and model rows, which pulled the average toward today's
    price: white maize read +19.4% where real prices alone give about +23%
    (audit 12 Dec 2026, P7). A commodity with no real price in the last
    REAL_PRICE_MAX_AGE_DAYS days, or fewer than 3 real prices in 3 months,
    is listed in not_assessed instead of being given a level.
    """
    try:
        if master is None:
            master = pd.read_csv(MASTER_PATH, parse_dates=["date"])
        real = real_rows(master)
    except Exception:
        real = real_rows(None)
    cutoff = pd.Timestamp(run_date - timedelta(days=90))

    alerts, not_assessed = {}, {}
    for commodity in COMMODITIES:
        latest = latest_real(real, commodity, run_date)
        if latest is None:
            not_assessed[commodity] = "no real price"
            continue
        current, cur_date, cur_source = latest
        age = (pd.Timestamp(run_date) - cur_date).days
        if age > REAL_PRICE_MAX_AGE_DAYS:
            not_assessed[commodity] = f"latest real price is {age} days old ({cur_date.date()})"
            continue
        sub = real[(real["commodity"] == commodity) & (real["date"] >= cutoff)
                   & (real["date"] <= pd.Timestamp(run_date))]["price_ngn_mt"]
        if len(sub) < 3:
            not_assessed[commodity] = f"only {len(sub)} real price(s) in the last 3 months"
            continue
        avg_3m = float(sub.mean())
        pct_above = (current - avg_3m) / avg_3m * 100

        if pct_above >= ALPS_THRESHOLDS["Severe"]:
            level = "Severe"
            color = "#FF0000"
        elif pct_above >= ALPS_THRESHOLDS["High"]:
            level = "High"
            color = "#FF8C00"
        elif pct_above >= ALPS_THRESHOLDS["Watch"]:
            level = "Watch"
            color = "#FFD700"
        elif pct_above <= -ALPS_THRESHOLDS["Watch"]:
            level = "Below Average"
            color = "#2196F3"
        else:
            level = "Normal"
            color = "#4CAF50"

        alerts[commodity] = {
            "alert_level":          level,
            "color":                color,
            "current_price":        round(current, 2),
            "current_price_date":   str(cur_date.date()),
            "current_price_source": cur_source,
            "avg_3m_price":         round(avg_3m, 0),
            "real_prices_in_3m":    int(len(sub)),
            "pct_vs_avg_3m":        round(pct_above, 2),
            "threshold_used":       "latest real price vs its 3-month average (WFP alert thresholds)",
        }

    # Summary - "below average" is its own count, not "normal" (audit P12)
    def count(level):
        return sum(1 for a in alerts.values() if a["alert_level"] == level)
    return alerts, {
        "severe":        count("Severe"),
        "high":          count("High"),
        "watch":         count("Watch"),
        "normal":        count("Normal"),
        "below_average": count("Below Average"),
        "not_assessed":  len(not_assessed),
    }, not_assessed


def season_signal(commodity, month):
    """
    (score, why) from the Agrolinking crop calendar (config HARVEST_MONTHS):
    80 in a main-harvest month, 20 in the lean months before the harvest,
    50 otherwise or for commodities with no crop season here (livestock,
    imported rice, wheat).

    It used to read season_calendar.csv for a "commodity" column the file
    doesn't have, so the season part was stuck at 50 for every commodity.
    """
    months = HARVEST_MONTHS.get(commodity)
    if not months:
        return 50.0, "no crop season used for this commodity"
    if month in months:
        return 80.0, "main harvest month"
    if month in LEAN_MONTHS:
        return 20.0, "lean months before the harvest"
    return 50.0, "between harvest and lean season"


def compute_shortage_surplus_scores(zonal_data, national_anchors, run_date, master=None):
    """
    Shortage/surplus score per commodity (0-100), from REAL prices.
    0   = severe shortage  (price well above its 3-month average, rising, lean season)
    50  = balanced
    100 = strong surplus   (price well below its average, falling, harvest)

    Components:
      40% price signal  50 - (latest real / 3-month real average - 1) x 200
      30% season        crop calendar (season_signal)
      30% trend         50 - (4-week change in real prices, %) x 5

    The old price signal compared today's price with the reference price it
    was built from (ratio ~1) using 100 - (ratio - 1) x 200, which gives 100,
    not 50, at "no change"; with the season stuck at 50, 17 of 18 commodities
    read "Surplus", even white maize at +19% (audit 12 Dec 2026, P1).
    Commodities without a recent real price are in not_scored.
    """
    try:
        if master is None:
            master = pd.read_csv(MASTER_PATH, parse_dates=["date"])
        real = real_rows(master)
    except Exception:
        real = real_rows(None)
    today = pd.Timestamp(run_date)
    cutoff = pd.Timestamp(run_date - timedelta(days=90))

    scores, not_scored = {}, {}
    for commodity in COMMODITIES:
        latest = latest_real(real, commodity, run_date)
        if latest is None:
            not_scored[commodity] = "no real price"
            continue
        current, cur_date, _ = latest
        age = (today - cur_date).days
        if age > REAL_PRICE_MAX_AGE_DAYS:
            not_scored[commodity] = f"latest real price is {age} days old ({cur_date.date()})"
            continue
        sub = real[(real["commodity"] == commodity) & (real["date"] <= today)]
        recent = sub[sub["date"] >= cutoff]["price_ngn_mt"]
        avg_3m = float(recent.mean()) if len(recent) else current

        # Price signal: above the 3-month average = tighter (lower score)
        price_ratio = current / avg_3m if avg_3m > 0 else 1.0
        price_score = max(0.0, min(100.0, 50 - (price_ratio - 1) * 200))

        season_score, season_why = season_signal(commodity, run_date.month)

        # Trend: change since the newest real price at least 4 weeks older
        earlier = sub[sub["date"] <= cur_date - pd.Timedelta(days=28)]
        trend_pct = None
        if not earlier.empty and (cur_date - earlier["date"].iloc[-1]).days <= 70:
            then = float(earlier["price_ngn_mt"].iloc[-1])
            trend_pct = (current / then - 1) * 100 if then > 0 else None
        trend_score = 50.0 if trend_pct is None else max(0.0, min(100.0, 50 - trend_pct * 5))

        composite = round(price_score * 0.40 + season_score * 0.30 + trend_score * 0.30, 1)
        if composite >= 65:
            label = "Surplus"
        elif composite >= 45:
            label = "Balanced"
        elif composite >= 30:
            label = "Tight"
        else:
            label = "Shortage"

        scores[commodity] = {
            "score":            composite,
            "label":            label,
            "price_signal":     round(price_score, 1),
            "season_signal":    round(season_score, 1),
            "trend_signal":     round(trend_score, 1),
            "latest_real_price": round(current, 2),
            "latest_real_date": str(cur_date.date()),
            "pct_vs_avg_3m":    round((price_ratio - 1) * 100, 2),
            "trend_4w_pct":     None if trend_pct is None else round(trend_pct, 2),
            "season_note":      season_why,
        }

    return scores, not_scored


def compute_seasonality_profile():
    """
    Seasonality score per commodity per month (1-12): the same smooth seasonal
    pattern the forecast line uses (pipeline/drift_models.seasonal_pattern:
    the commodity's own real prices, else EU import prices from Nigeria, else
    the crop calendar, an estimate), rescaled so the cheapest month is 100
    and the dearest 0. Returns (profiles, meta); meta says where each pattern
    comes from and how large the usual swing is. Wheat has no pattern.

    It used to read a "commodity" column that season_calendar.csv has never
    had, so it was always empty and /seasonality served a hand-typed table
    that contradicted the forecasts (review 21 Dec 2026).
    """
    from pipeline.drift_models import seasonal_pattern, season_curve, PATTERN_SOURCE_WORDS
    mid_months = pd.to_datetime([f"2025-{m:02d}-15" for m in range(1, 13)])
    profile, meta = {}, {}
    for comm in COMMODITIES:
        path = os.path.join(FEATURES_DIR, "features_" + comm.lower().replace(" ", "_")
                            .replace("(", "").replace(")", "") + ".csv")
        try:
            df = pd.read_csv(path, parse_dates=["date"]).sort_values("date")
            df = df[[c for c in ("date", "price_ngn_mt", "data_source") if c in df.columns]]
            coef, source = seasonal_pattern(df, comm)
        except Exception as e:
            logger.warning(f"  Seasonality profile failed for {comm}: {e}")
            continue
        if coef is None:
            continue
        curve = season_curve(coef, mid_months)
        lo, hi = float(curve.min()), float(curve.max())
        if hi - lo < 1e-9:
            continue
        profile[comm] = {m: round(100 * (hi - v) / (hi - lo), 1) for m, v in zip(range(1, 13), curve)}
        meta[comm] = {
            "source": source,
            "source_text": PATTERN_SOURCE_WORDS.get(source, source),
            "is_estimate": source == "calendar",
            "usual_swing_pct": round((np.exp(hi - lo) - 1) * 100, 1),
            "cheapest_month": int(np.argmin(curve)) + 1,
            "dearest_month": int(np.argmax(curve)) + 1,
        }
    return profile, meta


def state_prices_of(zonal_data, commodity):
    """{state: (price, measured)} - measured False when the state's gap to the
    national price is a guessed default (factor_source "estimated")."""
    out = {}
    for zone, zone_data in zonal_data.get("zones", {}).items():
        for state, state_data in zone_data.get("states", {}).items():
            d = state_data.get(commodity, {})
            p = d.get("state_price", 0)
            if p and p > 0:
                out[state] = (p, d.get("factor_source", "estimated") != "estimated")
    return out


def compute_arbitrage(zonal_data, national_anchors):
    """
    Net margin per kg after freight, between the cheapest and dearest state
    whose price gap to the national price is MEASURED.
    Arbitrage = (destination price - source price) - freight(road km between them).

    Fixed 12 Dec 2026 (audit P2): the distance was the difference of two
    distances from Kano (Kogi to Borno = 100 km; /routes says 1,140), and
    82% of state prices are guessed zone gaps, so 17 of 18 trades showed as
    "viable", 14 of them on guesses. Eggs (priced per crate) were divided as
    if per tonne. Now: road distance from the /routes table, measured state
    gaps only, eggs left out. Returns (arbitrage, not_computed).
    """
    arbitrage, not_computed = {}, {}
    for commodity in COMMODITIES:
        if commodity == "Eggs":
            not_computed[commodity] = "priced per crate - no per-kg freight basis"
            continue
        all_states = state_prices_of(zonal_data, commodity)
        state_prices = {s: p for s, (p, measured) in all_states.items() if measured}
        if len(state_prices) < 2:
            not_computed[commodity] = (f"{len(state_prices)} state(s) with a measured price gap "
                                       f"({len(all_states) - len(state_prices)} estimated) - need 2")
            continue

        best_source = min(state_prices, key=state_prices.get)
        best_dest   = max(state_prices, key=state_prices.get)
        if best_source == best_dest:
            not_computed[commodity] = "all measured states at the same price"
            continue
        gross_arb   = (state_prices[best_dest] - state_prices[best_source]) / 1000  # per kg

        distance, distance_method = road_distance(best_source, best_dest)
        if distance is None:
            not_computed[commodity] = f"no road distance for {best_source} to {best_dest}"
            continue
        freight_per_kg = FREIGHT_NGN_PER_KG_PER_100KM * distance / 100

        net_arb = gross_arb - freight_per_kg
        spread_pct = round((state_prices[best_dest] - state_prices[best_source])
                           / state_prices[best_source] * 100, 1)

        arbitrage[commodity] = {
            "source_state":         best_source,
            "source_price_ngn_mt":  state_prices[best_source],
            "source_price_ngn_kg":  round(state_prices[best_source] / 1000, 2),
            "destination_state":    best_dest,
            "dest_price_ngn_mt":    state_prices[best_dest],
            "dest_price_ngn_kg":    round(state_prices[best_dest] / 1000, 2),
            "gross_arbitrage_ngn_kg": round(gross_arb, 2),
            "distance_km":          distance,
            "distance_method":      distance_method,
            "freight_cost_ngn_kg":  round(freight_per_kg, 2),
            "freight_rate":         FREIGHT_LABEL,
            "net_arbitrage_ngn_kg": round(net_arb, 2),
            "spread_pct":           spread_pct,
            "viable":               net_arb > 0,
            "states_compared":      len(state_prices),
            "price_gaps":           "measured",
        }

    return arbitrage, not_computed


def compute_state_spread(zonal_data):
    """
    State price high vs low spread % per commodity, across all 12 states, with
    which prices rest on a guessed state gap (audit P8: 177 of 216 do; beef,
    goat, fish and eggs all showed the same 33% from two zone defaults).
    measured_spread_pct is the spread across measured states only (None if
    fewer than 2).
    """
    spreads = {}
    for commodity in COMMODITIES:
        all_states = state_prices_of(zonal_data, commodity)
        prices = {s: p for s, (p, _) in all_states.items()}
        if len(prices) >= 2:
            hi_state = max(prices, key=prices.get)
            lo_state = min(prices, key=prices.get)
            hi, lo = prices[hi_state], prices[lo_state]
            measured = {s: p for s, (p, m) in all_states.items() if m}
            m_spread = (round((max(measured.values()) - min(measured.values()))
                              / min(measured.values()) * 100, 1) if len(measured) >= 2 else None)
            spreads[commodity] = {
                "high_state":          hi_state,
                "high_price":          hi,
                "high_is_estimate":    not all_states[hi_state][1],
                "low_state":           lo_state,
                "low_price":           lo,
                "low_is_estimate":     not all_states[lo_state][1],
                "spread_pct":          round((hi - lo) / lo * 100, 1),
                "states_measured":     len(measured),
                "states_estimated":    len(prices) - len(measured),
                "measured_spread_pct": m_spread,
            }
    return spreads


def compute_price_per_unit(national_anchors):
    """Add NGN/kg and unit-specific pricing to national anchors."""
    result = {}
    for commodity, anchor in national_anchors.items():
        price_mt = anchor.get("price", 0)
        per_unit, unit_label = price_per_unit(commodity, price_mt)
        result[commodity] = {
            **anchor,
            "price_ngn_kg":    round(price_mt / 1000, 2) if commodity != "Eggs" else None,
            "price_per_unit":  per_unit,
            "unit_label":      unit_label,
        }
    return result


# ── Main ──────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# DUAL-WRITE TO POSTGRES (TimescaleDB) — intelligence metrics
# ─────────────────────────────────────────────────────────────────────────────
# Mirrors write_to_postgres() in 06_validate.py and write_zonal_to_postgres()
# in 07_zonal_forecast.py, for this step's output instead. Splits into
# per-commodity rows (intelligence_metrics: volatility, arbitrage) and one
# basket-wide row per day (market_index: FPI, outlook, confidence) — same
# split as scripts/migration/migrate_to_postgres.py's migrate_intelligence(),
# which backfilled the history this keeps current. Non-fatal: if TSDB_URL
# isn't set, or the DB is briefly unreachable, this logs a warning and the
# pipeline continues — the JSON file (already saved) remains the source of truth.
def write_intelligence_to_postgres(output: dict, run_date: datetime):
    db_url = os.environ.get("TSDB_URL")
    if not db_url and not os.environ.get("PGHOST"):
        logger.warning("  [Postgres] TSDB_URL not set — skipping intelligence dual-write (JSON write already done)")
        return

    try:
        import psycopg2
        from psycopg2.extras import execute_values
    except ImportError:
        logger.warning("  [Postgres] psycopg2 not installed — skipping intelligence dual-write")
        return

    try:
        conn = psycopg2.connect() if os.environ.get("PGHOST") else psycopg2.connect(db_url)
    except Exception as e:
        logger.warning(f"  [Postgres] Could not connect — skipping intelligence dual-write this run: {e}")
        return

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT commodity_id, name FROM commodities")
            commodity_map = {name: cid for cid, name in cur.fetchall()}

        def finite_or_none(v):
            # NUMERIC columns silently accept 'NaN' as a valid Postgres
            # value instead of rejecting it — an unguarded NaN wouldn't
            # error here, it would just corrupt the row.
            return v if isinstance(v, (int, float)) and np.isfinite(v) else None

        fpi     = output.get("food_price_index", {})
        vol     = output.get("volatility_index", {})
        outlook = output.get("outlook_30d", {})
        conf    = output.get("model_confidence", {})
        index_row = (
            run_date,
            finite_or_none(fpi.get("value")), finite_or_none(fpi.get("mom_change")),
            finite_or_none(vol.get("value")),
            finite_or_none(outlook.get("avg_pct_change")),
            finite_or_none(conf.get("avg_pct")),
        )

        vol_per_commodity = vol.get("per_commodity", {})
        arbitrage = output.get("arbitrage", {})
        metric_rows = []
        for commodity_name in set(vol_per_commodity) | set(arbitrage):
            cid = commodity_map.get(commodity_name)
            if cid is None:
                continue
            vol_pct = finite_or_none(vol_per_commodity.get(commodity_name))
            net_arb = finite_or_none(arbitrage.get(commodity_name, {}).get("net_arbitrage_ngn_kg"))
            viable  = (net_arb > 0) if net_arb is not None else None
            metric_rows.append((run_date, cid, vol_pct, net_arb, viable))

        with conn.cursor() as cur:
            execute_values(
                cur,
                """
                INSERT INTO market_index
                    (time, fpi, fpi_mom_change, volatility_index, outlook_30d_pct, model_confidence_pct)
                VALUES %s
                ON CONFLICT (time) DO UPDATE SET
                    fpi                  = EXCLUDED.fpi,
                    fpi_mom_change       = EXCLUDED.fpi_mom_change,
                    volatility_index     = EXCLUDED.volatility_index,
                    outlook_30d_pct      = EXCLUDED.outlook_30d_pct,
                    model_confidence_pct = EXCLUDED.model_confidence_pct
                """,
                [index_row],
            )
            if metric_rows:
                execute_values(
                    cur,
                    """
                    INSERT INTO intelligence_metrics
                        (time, commodity_id, volatility_pct, net_arbitrage_ngn_kg, arbitrage_viable)
                    VALUES %s
                    ON CONFLICT (time, commodity_id) DO UPDATE SET
                        volatility_pct       = EXCLUDED.volatility_pct,
                        net_arbitrage_ngn_kg = EXCLUDED.net_arbitrage_ngn_kg,
                        arbitrage_viable     = EXCLUDED.arbitrage_viable
                    """,
                    metric_rows,
                )
        conn.commit()
        logger.info(f"  [Postgres] Intelligence dual-write OK: 1 market_index row, {len(metric_rows)} intelligence_metrics rows")
    except Exception as e:
        logger.warning(f"  [Postgres] Intelligence dual-write failed this run (JSON write already succeeded): {e}")
        conn.rollback()
    finally:
        conn.close()


def run_intelligence():
    run_date = datetime.now()
    date_str = run_date.strftime("%Y-%m-%d")

    logger.info("=" * 65)
    logger.info("STEP 8 — INTELLIGENCE LAYER")
    logger.info(f"  Date: {run_date.strftime('%A, %d %B %Y')}")
    logger.info("=" * 65)

    # Load validated forecast and zonal output
    validated, vf = load_latest(VAL_DIR, "forecast_validated_*.json")
    zonal,     zf = load_latest(ZONAL_DIR, "zonal_forecast_*.json")

    if not validated:
        logger.error("  No validated forecast found. Run steps 5-7 first.")
        return {}
    if not zonal:
        logger.warning("  No zonal forecast found. Some metrics will be incomplete.")
        zonal = {}

    logger.info(f"  Validated: {vf}")
    logger.info(f"  Zonal:     {zf}")

    national_anchors = zonal.get("national_anchors", {})
    try:
        master = pd.read_csv(MASTER_PATH, parse_dates=["date"])
    except Exception as e:
        logger.warning(f"  Could not read the master: {e}")
        master = None

    # ── 1. Price per unit ────────────────────────────────────────────────────
    logger.info("  Computing price per unit...")
    prices_with_units = compute_price_per_unit(national_anchors)

    # ── 2. Food Price Index ──────────────────────────────────────────────────
    logger.info("  Computing Food Price Index...")
    fpi, fpi_breakdown = compute_food_price_index(national_anchors)
    fpi_flags = label_fpi_breakdown(fpi_breakdown, validated, run_date)
    logger.info(f"    FPI: {fpi} (base 2025=100)")

    # MoM change: the same basket priced 30 days ago FROM TODAY'S DATA. It
    # used to read last month's saved intelligence file, which was built on
    # older (partly estimated) prices, so every data correction showed up as
    # "inflation" (+17.4 MoM on 16 Oct 2026, mostly the switch to real WFP
    # livestock and FEWS NET prices).
    fpi_30d_ago = None
    try:
        hist = master[(master["record_type"] != "forecast") & master["price_ngn_mt"].notna()
                      & (master["date"] <= pd.Timestamp(run_date - timedelta(days=30)))]
        then = hist.sort_values("date").groupby("commodity")["price_ngn_mt"].last()
        anchors_then = {c: {"price": float(then[c])} for c in national_anchors if c in then.index}
        if anchors_then:
            fpi_30d_ago, _ = compute_food_price_index(anchors_then)
    except Exception as e:
        logger.warning(f"    Could not price the basket 30 days ago: {e}")

    fpi_mom_change = round(fpi - fpi_30d_ago, 1) if fpi_30d_ago else None
    fpi_mom_pct = round((fpi / fpi_30d_ago - 1) * 100, 1) if fpi_30d_ago else None

    # ── 3. Volatility Index ──────────────────────────────────────────────────
    logger.info("  Computing volatility index...")
    vol_index, vol_leader, vol_per_commodity = compute_volatility(run_date, master=master)
    logger.info(f"    Volatility Index: {vol_index} | Leader: {vol_leader}")

    # ── 4. 30-Day Outlook ────────────────────────────────────────────────────
    logger.info("  Computing 30-day outlook...")
    outlook_avg, outlook_per_commodity = compute_30day_outlook(validated)
    logger.info(f"    30-Day Outlook: {outlook_avg:+.2f}%")

    # ── 5. Model Confidence ──────────────────────────────────────────────────
    logger.info("  Computing model confidence scores...")
    avg_confidence, confidence_per_commodity = compute_confidence_scores(run_date)
    logger.info(f"    Avg Confidence: {avg_confidence}%")

    # ── 6. Biggest riser / faller ────────────────────────────────────────────
    logger.info("  Computing biggest riser/faller...")
    # Only a move of MIN_MOVE_PCT or more counts. Smaller day changes are the
    # forecast's own daily drift between real prices (beef +0.03% a day), not
    # a market move; showing it as "biggest riser" misled readers (Oct 2026).
    MIN_MOVE_PCT = 0.5
    # Corrections of our own data (07_zonal_forecast classify_change) are not
    # market moves: withdrawn web prices made local rice the "biggest faller"
    # at -23% on 3 Nov 2026.
    valid_anchors = {c: v for c, v in national_anchors.items()
                     if v.get("day_change") is not None and v.get("change_kind") != "revision"}

    def mover(name):
        return {"commodity": name,
                "price_ngn_mt":   valid_anchors[name]["price"],
                # Eggs are priced per crate: no per-kg figure (review 21 Dec 2026)
                "price_ngn_kg":   (None if name == "Eggs" else round(valid_anchors[name]["price"] / 1000, 2)),
                "day_change_pct": valid_anchors[name]["day_change"],
                "change_since":   valid_anchors[name].get("change_since")}

    none = {"commodity": None, "price_ngn_mt": None, "price_ngn_kg": None, "day_change_pct": 0,
            "note": f"No price moved by {MIN_MOVE_PCT}% or more since the last update"}
    riser = faller = {}
    if valid_anchors:
        riser_name = max(valid_anchors, key=lambda c: valid_anchors[c]["day_change"])
        faller_name= min(valid_anchors, key=lambda c: valid_anchors[c]["day_change"])
        riser = mover(riser_name) if valid_anchors[riser_name]["day_change"] >= MIN_MOVE_PCT else dict(none)
        faller = mover(faller_name) if valid_anchors[faller_name]["day_change"] <= -MIN_MOVE_PCT else dict(none)

    logger.info(f"    Riser: {riser.get('commodity')} {riser.get('day_change_pct',0):+.2f}%")
    logger.info(f"    Faller: {faller.get('commodity')} {faller.get('day_change_pct',0):+.2f}%")

    # ── 7. Early warning alerts ──────────────────────────────────────────────
    logger.info("  Computing early warning alerts...")
    alerts, alert_summary, alerts_not_assessed = compute_alert_status(national_anchors, validated,
                                                                      run_date, master=master)
    logger.info(f"    Alerts: {alert_summary}")

    # ── 8. Shortage/surplus scores ───────────────────────────────────────────
    logger.info("  Computing shortage/surplus scores...")
    shortage_scores, shortage_not_scored = compute_shortage_surplus_scores(zonal, national_anchors,
                                                                           run_date, master=master)

    # ── 9. Seasonality profile ───────────────────────────────────────────────
    logger.info("  Computing seasonality profiles...")
    seasonality, seasonality_meta = compute_seasonality_profile()

    # ── 10. State spread ─────────────────────────────────────────────────────
    logger.info("  Computing state price spreads...")
    state_spreads = compute_state_spread(zonal)

    # ── 11. Arbitrage ────────────────────────────────────────────────────────
    logger.info("  Computing net arbitrage per kg...")
    arbitrage, arbitrage_not_computed = compute_arbitrage(zonal, national_anchors)

    # ── Assemble output ───────────────────────────────────────────────────────
    output = {
        "run_date":      date_str,
        "generated_at":  run_date.isoformat(),
        "source_validated": vf,
        "source_zonal":     zf,

        "food_price_index": {
            "value":          fpi,
            "base":           "2025=100",
            "mom_change":     fpi_mom_change,        # index points vs 30 days ago, same data
            "mom_change_pct": fpi_mom_pct,
            "interpretation": "above average" if fpi > 105 else
                              "below average" if fpi < 95 else "normal",
            "breakdown":      fpi_breakdown,
            # What the basket really holds (audit P11): shop prices, estimates
            # and old real prices are flagged per commodity in the breakdown.
            "basket_note":    fpi_flags,
            "weights_note":   ("Weights set by hand, guided by household spending shares "
                               "(NBS 2023/24); not NBS's own weights."),
        },

        "volatility_index": {
            "value":           vol_index,
            "leading_commodity": vol_leader,
            "interpretation":  "high" if vol_index > 15 else
                               "moderate" if vol_index > 8 else "low",
            "per_commodity":   vol_per_commodity,
            "basis":           ("Real prices only, last 30 days; null = fewer than 3 real prices "
                                "in the window (monthly WFP series)"),
        },

        "outlook_30d": {
            "avg_pct_change": outlook_avg,
            "direction":      direction_of(outlook_avg),
            "signal":         "bullish" if outlook_avg > 3 else
                              "bearish" if outlook_avg < -3 else "neutral",
            "per_commodity":  outlook_per_commodity,
        },

        "model_confidence": {
            "avg_pct":       avg_confidence,
            "interpretation": "high" if avg_confidence >= 90 else
                              "moderate" if avg_confidence >= 75 else "low",
            "per_commodity":  confidence_per_commodity,
        },

        "market_movers": {
            "biggest_riser":  riser,
            "biggest_faller": faller,
        },

        "early_warning_alerts": {
            "summary":      alert_summary,
            "thresholds":   ALPS_THRESHOLDS,
            "per_commodity": alerts,
            "not_assessed": alerts_not_assessed,
            "basis":        ("Latest real price vs the average of real prices in the last 3 months. "
                             "Thresholds as WFP market alerts; not WFP's ALPS method."),
        },

        "shortage_surplus": {
            "per_commodity": shortage_scores,
            "not_scored":    shortage_not_scored,
            "scoring_note":  "0=severe shortage, 50=balanced, 100=strong surplus",
            "methodology":   ("Real prices only. Price 40%: 50 - (latest real / 3-month average - 1) x 200. "
                              "Season 30%: crop calendar, 80 harvest / 20 lean / 50 otherwise. "
                              "Trend 30%: 50 - (4-week real price change %) x 5. Each clamped 0-100."),
        },

        "seasonality_profiles": seasonality,
        "seasonality_sources":  seasonality_meta,

        "state_spreads":   state_spreads,

        "arbitrage":       arbitrage,
        "arbitrage_not_computed": arbitrage_not_computed,
        "arbitrage_basis": ("Cheapest and dearest state with a MEASURED price gap to the national price; "
                            "road distance as /routes; freight " + FREIGHT_LABEL),

        "prices_with_units": prices_with_units,
    }

    # Save
    out_path = os.path.join(INTEL_DIR, f"intelligence_{date_str}.json")
    with open(out_path, "w") as f:
        json.dump(output, f, indent=2, default=str)

    logger.success(f"  Intelligence saved -> {out_path}")

    write_intelligence_to_postgres(output, run_date)

    logger.info("")
    logger.info("  SUMMARY:")
    logger.info(f"    Food Price Index:    {fpi} (base 2025=100)"
                + (f", {fpi_mom_change:+.1f} MoM" if fpi_mom_change else ""))
    logger.info(f"    Volatility Index:    {vol_index} (leader: {vol_leader})")
    logger.info(f"    30-Day Outlook:      {outlook_avg:+.2f}%")
    logger.info(f"    Model Confidence:    {avg_confidence}%")
    logger.info(f"    Biggest Riser:       {riser.get('commodity')} "
                f"{riser.get('day_change_pct',0):+.2f}%")
    logger.info(f"    Biggest Faller:      {faller.get('commodity')} "
                f"{faller.get('day_change_pct',0):+.2f}%")
    logger.info(f"    Alerts - Severe:{alert_summary['severe']} "
                f"High:{alert_summary['high']} Watch:{alert_summary['watch']}")
    logger.success("STEP 8 COMPLETE")

    return output


if __name__ == "__main__":
    run_intelligence()