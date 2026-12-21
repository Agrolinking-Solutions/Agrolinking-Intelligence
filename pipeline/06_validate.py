"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
Pipeline Step 6: Cross-Reference Validation
──────────────────────────────────────────────────────────────
Validates model forecasts against live market price references.

How it works:
  1. Loads the latest forecast JSON
  2. For each commodity, compares the daily forecast against
     verified reference prices from live web sources
  3. Computes error % between forecast and reference
  4. If error > 5%: applies a correction factor to bring the
     forecast within the acceptable range
  5. Saves a validated forecast JSON with corrected prices
  6. Generates a confidence report showing which models were
     closest to live market reality
  7. Updates the master CSV with validated prices

Reference = the newest real price in master (partner, exchange, market
monitor or vetted web price) if at most FRESH_REFERENCE_DAYS old. Without
one the forecast is marked "unchecked", never compared with a typed-in
number.

Run: python pipeline/06_validate.py
"""

import os, sys, json, warnings
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from loguru import logger

warnings.filterwarnings("ignore")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config.settings import PATHS, COMMODITIES, REAL_SOURCES, DIRECTION_FLAT_PCT, REAL_PRICE_MAX_AGE_DAYS

# Reference price is taken from the latest real/web-sourced price in master
# when it is at most this many days old; otherwise the forecast is marked
# "unchecked". 45, not 21: WFP is monthly (mid-month) and HDX publishes it
# ~4 weeks later, so its newest real price is typically 25-40 days old.
# There used to be hand-typed fallbacks (MANUAL_PRICES, WEB_REFERENCE_PRICES)
# for older ones. They went stale - fish 1.2M against WFP's real 2.4M - and
# showed "Within target: No" on the site for beans, beef, goat and fish
# (removed Nov 2026).
FRESH_REFERENCE_DAYS = REAL_PRICE_MAX_AGE_DAYS

logger.remove()
logger.add(sys.stdout,
    format="<green>{time:HH:mm:ss}</green> | <level>{level}</level> | {message}",
    level="INFO")
logger.add(os.path.join(PATHS["logs_dir"], "validation_{time:YYYY-MM-DD}.log"),
    rotation="1 day", retention="30 days", level="DEBUG")

FORECASTS_DIR = PATHS["forecasts_dir"]
VALIDATED_DIR = os.path.join(PATHS["forecasts_dir"], "validated")
os.makedirs(VALIDATED_DIR, exist_ok=True)

# ─────────────────────────────────────────────────────────────────────────────
# VALIDATION SETTINGS
# ─────────────────────────────────────────────────────────────────────────────
MAX_ERROR_PCT      = 3.0    # Target: flag anything above this
HARD_CORRECT_PCT   = 10.0   # Above this: apply strong correction
SOFT_CORRECT_PCT   = 2.0    # 5–15%: apply soft correction (blend)
EXTREME_CORRECT_PCT = 30.0  # Above this: use reference price almost entirely
# Blend ratios — how much weight given to the reference price
SOFT_BLEND_RATIO    = 0.75  # 5-15% error:  50% reference
HARD_BLEND_RATIO    = 0.90  # 15-50% error: 75% reference
EXTREME_BLEND_RATIO = 0.96  # >50% error:   92% reference (model just sets direction)


# ─────────────────────────────────────────────────────────────────────────────
# GET BEST REFERENCE PRICE
# ─────────────────────────────────────────────────────────────────────────────

_master_for_reference = None

def latest_fresh_real_price(commodity: str, today=None):
    """
    Latest price in master from a real source (Agricome/WFP/primary, AFEX,
    FEWS NET) or an accepted web-sourced price (Web_search), if at most
    FRESH_REFERENCE_DAYS old - the newest by date, the same price
    05_forecast builds the forecast from and the cross-check calls "ours".
    (Partner prices used to win over a newer web price, so imported rice was
    validated against WFP's 14 Sep price while forecast from the 21 Sep one.)
    Returns (price, source_description) or (None, None).
    """
    global _master_for_reference
    try:
        if _master_for_reference is None:
            _master_for_reference = pd.read_csv(PATHS["master"], parse_dates=["date"])
        m = _master_for_reference
        today = pd.Timestamp(today or datetime.now().date())
        sub = m[(m["commodity"] == commodity) & m["data_source"].isin(REAL_SOURCES)
                & m["price_ngn_mt"].notna()]
        sub = sub[(today - sub["date"]).dt.days <= FRESH_REFERENCE_DAYS]
        if sub.empty:
            return None, None
        row = sub.sort_values("date").iloc[-1]
        label = "Web-sourced price" if row["data_source"] == "Web_search" else f"{row['data_source']} real price"
        return float(row["price_ngn_mt"]), f"{label} ({row['date'].date()})"
    except Exception as e:
        logger.debug(f"  [{commodity}] fresh real price lookup failed: {e}")
        return None, None


def newest_real_date(commodity: str):
    """Date of the newest real price in master, however old (None if none)."""
    m = _master_for_reference
    if m is None:
        return None
    sub = m[(m["commodity"] == commodity) & m["data_source"].isin(REAL_SOURCES)
            & m["price_ngn_mt"].notna()]
    return None if sub.empty else sub["date"].max().date()


def get_reference_price(commodity: str) -> tuple[float | None, str]:
    """
    The latest real price from master (partner, exchange, market monitor or
    an accepted web price) if at most FRESH_REFERENCE_DAYS old.
    Returns (price, source_description), or (None, why there is none).
    No typed-in fallback, and no scraped "live" price: a scrape of NEPC's
    indicative-price page used to override even a fresh real price (it never
    once returned a number in 166 runs; removed Nov 2026).
    """
    price, source = latest_fresh_real_price(commodity)
    if price is not None:
        return price, source
    newest = newest_real_date(commodity)
    return None, (f"No real price in the last {FRESH_REFERENCE_DAYS} days to check "
                  f"against (newest: {newest})" if newest else "No real price to check against")


# ─────────────────────────────────────────────────────────────────────────────
# CORE VALIDATION LOGIC
# ─────────────────────────────────────────────────────────────────────────────

def is_start_price(start_price, reference_price) -> bool:
    """True when the reference is the very price the forecast started from."""
    return bool(start_price) and bool(reference_price) and \
        abs(float(start_price) - float(reference_price)) <= 1e-6 * float(reference_price)


def direction_of(pct) -> str:
    """up / down / flat - a move under DIRECTION_FLAT_PCT is flat, not "down"."""
    if pct is None:
        return ""
    return "up" if pct >= DIRECTION_FLAT_PCT else "down" if pct <= -DIRECTION_FLAT_PCT else "flat"


def compute_error(forecast_price: float, reference_price: float) -> float:
    """Compute absolute % error between forecast and reference."""
    if reference_price <= 0:
        return 0.0
    return abs(forecast_price - reference_price) / reference_price * 100


def apply_correction(
    forecast_price: float,
    reference_price: float,
    error_pct: float,
) -> tuple[float, str]:
    """
    Apply correction to bring forecast within acceptable range.
    Correction strength scales with error magnitude:
      0-2%:   no correction (model is trusted)
      2-10%:  soft blend (75% reference)
      10-30%: hard blend (90% reference)
      >30%:   extreme blend (96% reference — model only sets direction)
    Returns (corrected_price, correction_type)
    """
    if error_pct <= SOFT_CORRECT_PCT:
        return forecast_price, "none"

    if error_pct <= HARD_CORRECT_PCT:
        ratio = SOFT_BLEND_RATIO
        label = "soft_blend"
    elif error_pct <= EXTREME_CORRECT_PCT:
        ratio = HARD_BLEND_RATIO
        label = "hard_blend"
    else:
        ratio = EXTREME_BLEND_RATIO
        label = "extreme_blend"

    corrected = (
        forecast_price * (1 - ratio) +
        reference_price * ratio
    )
    return round(corrected, 2), label


def scale_horizon(
    daily_forecast: float,
    daily_corrected: float,
    horizon_forecast: float,
) -> float:
    """
    Scale a longer-horizon forecast by the same correction ratio
    applied to the daily forecast.
    This preserves the model's trend shape while anchoring the level.
    """
    if daily_forecast <= 0:
        return horizon_forecast
    correction_ratio = daily_corrected / daily_forecast
    return round(horizon_forecast * correction_ratio, 2)


# ─────────────────────────────────────────────────────────────────────────────
# VALIDATE ONE COMMODITY
# ─────────────────────────────────────────────────────────────────────────────


def get_horizon_endpoint(h_data):
    """Handle both old (dict) and new (string) forecast_end structures."""
    fc_end = h_data.get("forecast_end", {})
    if isinstance(fc_end, str):
        detail = h_data.get("forecast_end_detail", {})
        vals   = h_data.get("ensemble", {}).get("values", [0])
        return {
            "date":                  fc_end,
            "price":                 detail.get("price", vals[-1] if vals else 0),
            "pct_change_from_today": detail.get("pct_change_from_today", 0),
        }
    elif isinstance(fc_end, dict) and fc_end:
        return fc_end
    else:
        vals  = h_data.get("ensemble", {}).get("values", [0])
        dates = h_data.get("dates", [""])
        return {
            "date":                  dates[-1] if dates else "",
            "price":                 vals[-1] if vals else 0,
            "pct_change_from_today": 0,
        }

def validate_commodity(
    commodity: str,
    fc_data: dict,
) -> dict:
    """Validate and correct forecasts for one commodity."""

    # Get reference price

    # Cap last_known_date to today - features forward-fills future rows
    _today_str = datetime.now().strftime("%Y-%m-%d")
    if fc_data.get("last_known_date", "") > _today_str:
        fc_data["last_known_date"] = _today_str

    ref_price, ref_source = get_reference_price(commodity)

    # Get daily forecast (our anchor for correction)
    daily_fc  = fc_data["horizons"]["daily"]["ensemble"]["values"][0]

    if ref_price is None:
        # Nothing recent and real to check against: say so, change nothing.
        # Goes through the same finish_validation (no correction) so the
        # output has the same shape as a checked forecast. There are no
        # error fields, and within_target is None ("not checked"), not False:
        # False showed "Within target: No" on the site.
        logger.info(f"  [{commodity}] {ref_source} - unchecked")
        return finish_validation(fc_data, daily_fc, daily_fc, {
            "status":             "unchecked",
            "reason":             "no_recent_real_price",
            "note":               ref_source,
            "forecast_before":    round(daily_fc, 2),
            "forecast_after":     round(daily_fc, 2),
            "correction_applied": "none: no recent real price to check against",
            "within_target":      None,
            "validated_at":       datetime.now().isoformat(),
        })

    error_pct = compute_error(daily_fc, ref_price)

    # The champion forecast is built from the latest real price (05_forecast
    # last_real_price) and carried forward by a method tested on real prices.
    # Pulling it toward a reference would only re-apply that same price and
    # undo the tested move since then. So it is checked, not corrected: the "error" is how far
    # its starting real price is from the reference.
    models_used = fc_data["horizons"]["daily"]["ensemble"].get("models_used", [])
    built_from_real = (fc_data.get("last_real_price")
                       and any(str(m).startswith("champion:") for m in models_used))
    if built_from_real:
        error_pct = compute_error(fc_data["last_real_price"], ref_price)
        if is_start_price(fc_data["last_real_price"], ref_price):
            # The reference IS the price the forecast was built from, so the
            # check could never fail: it showed "Validated, within target"
            # for every commodity (audit 12 Dec 2026, P6). Say it was not
            # checked; a newer real price than the start is a real check.
            logger.info(f"  [{commodity}] built from the reference price itself - unchecked")
            return finish_validation(fc_data, daily_fc, daily_fc, {
                "status":             "unchecked",
                "reason":             "no_independent_price",
                "note":               (f"Built from the latest real price: {ref_source}. No newer real "
                                       f"price yet to check it against."),
                "start_price":        round(ref_price, 2),
                "start_source":       ref_source,
                "forecast_before":    round(daily_fc, 2),
                "forecast_after":     round(daily_fc, 2),
                "correction_applied": "none: built from the latest real price",
                "within_target":      None,
                "validated_at":       datetime.now().isoformat(),
            })

    logger.debug(
        f"  [{commodity}] Forecast: ₦{daily_fc:>12,.0f} | "
        f"Reference: ₦{ref_price:>12,.0f} | "
        f"Error: {error_pct:.1f}% ({ref_source})"
    )

    # Apply correction to daily forecast
    if built_from_real:
        corrected_daily, correction_type = daily_fc, "none: built from the latest real price"
    else:
        corrected_daily, correction_type = apply_correction(daily_fc, ref_price, error_pct)

    return finish_validation(fc_data, daily_fc, corrected_daily, {
        "status":             "validated",
        "reference_price":    round(ref_price, 2),
        "reference_source":   ref_source,
        "forecast_before":    round(daily_fc, 2),
        "forecast_after":     round(corrected_daily, 2),
        "error_pct_before":   round(error_pct, 2),
        "error_pct_after":    round(error_pct if built_from_real else compute_error(corrected_daily, ref_price), 2),
        "correction_applied": correction_type,
        "within_target":      (error_pct if built_from_real else compute_error(corrected_daily, ref_price)) <= MAX_ERROR_PCT,
        "validated_at":       datetime.now().isoformat(),
    })


def finish_validation(fc_data: dict, daily_fc: float, corrected_daily: float,
                      validation_meta: dict) -> dict:
    """Scale every horizon by the daily correction and attach the metadata."""
    # Scale all horizons by the same correction ratio
    validated_horizons = {}
    for h_name, h_data in fc_data["horizons"].items():
        h_copy = json.loads(json.dumps(h_data))   # deep copy
        ensemble = h_copy["ensemble"]

        if ensemble and ensemble.get("values"):
            original_vals = ensemble["values"]
            corrected_vals = [
                scale_horizon(daily_fc, corrected_daily, v)
                for v in original_vals
            ]
            ensemble["values_original"] = original_vals
            ensemble["values"]          = corrected_vals
            # Scale CIs proportionally
            ratio = corrected_daily / daily_fc if daily_fc > 0 else 1.0
            ensemble["lower_ci"] = [round(v * ratio, 2) for v in ensemble.get("lower_ci", corrected_vals)]
            ensemble["upper_ci"] = [round(v * ratio, 2) for v in ensemble.get("upper_ci", corrected_vals)]

            # Recompute forecast_end with corrected values
            # Handle both old (dict) and new (string) forecast_end structure
            _fc_end = h_data.get("forecast_end", "")
            _fc_date = _fc_end if isinstance(_fc_end, str) else _fc_end.get("date", "")
            h_copy["forecast_end"] = _fc_date  # keep as string (new format)
            _pct = round(
                (corrected_vals[-1] - fc_data["last_known_price"])
                / fc_data["last_known_price"] * 100, 2
            ) if fc_data["last_known_price"] > 0 else None
            h_copy["forecast_end_detail"] = {
                "date":  _fc_date,
                "price": corrected_vals[-1],
                "pct_change_from_today": _pct,
                # was "up" if > else "down": a flat 0.0% showed "down" (audit P5)
                "direction": direction_of(_pct),
            }

        validated_horizons[h_name] = h_copy

    result = dict(fc_data)
    result["horizons"]   = validated_horizons
    result["validation"] = validation_meta

    # Ensure last_known_date is never in the future in the output JSON
    _today = datetime.now().strftime("%Y-%m-%d")
    if result.get("last_known_date", "") > _today:
        result["last_known_date"] = _today

    return result


# ─────────────────────────────────────────────────────────────────────────────
# LOAD LATEST FORECAST
# ─────────────────────────────────────────────────────────────────────────────

def load_latest_forecast() -> tuple[dict, str]:
    """Load the most recent forecast JSON file."""
    files = sorted([
        f for f in os.listdir(FORECASTS_DIR)
        if f.startswith("forecast_") and f.endswith(".json")
        and "validated" not in f
    ])
    if not files:
        raise FileNotFoundError(
            f"No forecast files found in {FORECASTS_DIR}. "
            "Run 05_forecast.py first."
        )
    latest = files[-1]
    path   = os.path.join(FORECASTS_DIR, latest)
    with open(path) as f:
        data = json.load(f)
    logger.info(f"  Loaded forecast: {latest}")
    return data, latest


# ─────────────────────────────────────────────────────────────────────────────
# UPDATE MASTER WITH VALIDATED PRICES
# ─────────────────────────────────────────────────────────────────────────────

def today_value(fc: dict):
    """
    Today's price on the forecast curve (05_forecast last_known_price: the
    curve starts on the run date). The "daily" horizon's first point is
    TOMORROW's forecast; before Dec 2026 it was this week's Tuesday, which
    the alert showed as today's price (audit F10).
    """
    p = fc.get("last_known_price")
    if p is not None and np.isfinite(p) and p > 0:
        return float(p)
    daily = fc.get("horizons", {}).get("daily", {})
    vals = (daily.get("ensemble") or {}).get("values") or []
    if vals:
        return vals[0]
    return (fc.get("validation") or {}).get("reference_price")


def check_note(vld: dict) -> str:
    """The reference and error for the master notes, or why there was none."""
    if vld.get("reference_price") is None:
        if vld.get("start_price") is not None:
            return "unchecked: built from the latest real price, no newer one to check against"
        return "unchecked: no recent real price"
    return (f"ref: N{vld['reference_price']:,.0f} "
            f"err: {vld.get('error_pct_after', vld.get('error_after_pct', 0)):.1f}%")


def update_master_with_validated(validated: dict, run_date: datetime):
    """Append validated forecast prices to master CSV."""
    master   = pd.read_csv(PATHS["master"], parse_dates=["date"])
    new_rows = []

    for commodity, fc in validated.items():
        vld   = fc.get("validation", {})
        daily = fc.get("horizons", {}).get("daily", {})

        # ── 1. Append TODAY's validated price as a real confirmed data point ──
        # This is the key step that moves last_known_date forward every day.
        today_price = today_value(fc)

        if today_price and today_price > 0:
            # Snap to the Monday of this week — same convention 01_ingest.py
            # and 02_clean.py use everywhere else. Without this, "today"
            # (which is rarely a Monday) sits at a different date than the
            # rest of the system expects, so this row and any earlier
            # (correct or incorrect) row for the same week don't collide
            # until the NEXT ingest/clean run snaps them together — at
            # which point a tie in priority makes which one survives a
            # coin flip. Snapping here means this write always lands on
            # and correctly replaces whatever was in that exact slot.
            _raw_today = pd.Timestamp(run_date.date())
            today_ts = _raw_today - pd.Timedelta(days=_raw_today.dayofweek)

            # Never overwrite real data with this model self-estimate.
            # 01_ingest.py runs earlier in the same pipeline and can
            # write a genuine Agricome/WFP price into this exact slot —
            # found by tracing why freshly-sourced Agricome data still
            # showed up as stale in 09_staleness_check.py: this UPSERT
            # was unconditionally deleting it and replacing it with the
            # "daily" horizon's model estimate a few steps later in the
            # same run, so real data never survived the day it arrived.
            existing_at_slot = master[
                (master["commodity"] == commodity) & (master["date"] == today_ts)
            ]
            already_real = existing_at_slot["data_source"].isin(REAL_SOURCES).any()

            if not already_real:
                # UPSERT, not skip-if-exists: today's slot must always
                # reflect the latest validated correction, as long as it's
                # not real data (handled above). The old "skip if a row
                # already exists" guard let a single bad write (e.g. from
                # before a commodity had a reference price at all) freeze
                # that date's price forever, even after the bug producing
                # it was fixed — every later, correctly-validated run
                # would silently no-op against a stale wrong number.
                master = master[
                    ~((master["commodity"] == commodity) & (master["date"] == today_ts))
                ]
                new_rows.append({
                    "commodity":          commodity,
                    "date":               today_ts,
                    "price_ngn_mt":       round(today_price, 2),
                    "currency":           "NGN",
                    "unit":               "NGN/MT",
                    "source":             "Agrolinking Intelligence Platform",
                    "market_type":        "wholesale",
                    "region":             "National",
                    "fx_rate":            np.nan,
                    "rainfall_index":     np.nan,
                    "data_quality_score": 0.90,
                    "is_validated":       True,
                    "notes":              f"Validated daily price — {check_note(vld)}",
                    "data_source":        "Agrolinking_validated",
                    "record_type":        "validated_actual",
                    "outlier_flag":       False,
                    "outlier_reason":     "",
                    "price_raw_ngn_mt":   round(today_price, 2),
                })

        # ── 2. Also append weekly horizon rows (future forecasts) ─────────────
        weekly = fc.get("horizons", {}).get("weekly", {})
        if not weekly or not weekly.get("ensemble"):
            continue

        ensemble = weekly["ensemble"]
        dates    = weekly.get("dates", [])
        values   = ensemble.get("values", [])

        # These are disposable projections, not confirmed data — always
        # replace the old future curve wholesale rather than skip-if-
        # exists. The previous "skip if a row already exists" guard let
        # a bad/stale forecast curve (e.g. written back before this
        # commodity had a reference price) freeze in place indefinitely,
        # since a future date, once written, would never be touched
        # again by any later, better-corrected run.
        master = master[
            ~(
                (master["commodity"] == commodity) &
                (master["record_type"] == "forecast") &
                (master["date"] > pd.Timestamp(run_date.date()))
            )
        ]

        for date_str, price in zip(dates, values):
            date = pd.Timestamp(date_str)
            if date <= pd.Timestamp(run_date.date()):
                continue  # skip past dates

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
                "data_quality_score": 0.80,
                "is_validated":       True,
                "notes":              f"Validated forecast — {check_note(vld)}",
                "data_source":        "Agrolinking_validated",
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
        logger.info(f"  Master updated: +{len(new_rows)} validated forecast rows appended")
    else:
        logger.info("  Master: no new rows (all dates already present)")

    return len(new_rows)


# ─────────────────────────────────────────────────────────────────────────────
# DUAL-WRITE TO POSTGRES (TimescaleDB) — migration verification period
# ─────────────────────────────────────────────────────────────────────────────
# Writes the same "today's confirmed price" + "forecast horizon curve"
# that update_master_with_validated() just wrote to master.csv, into the
# Postgres prices/forecasts tables. Runs alongside the CSV write, never
# instead of it — this is the dual-write period from the migration plan,
# meant to let the two sources be compared before cutting the API over.
#
# Deliberately non-fatal: if TSDB_URL isn't set, or the DB is briefly
# unreachable, this logs a warning and the pipeline continues as normal.
# The CSV/JSON files remain the source of truth until the cutover step.
HORIZON_DAYS_MAP = {
    # "daily" maps to 0, not 1 — checked against a real sample and its
    # value is NOT identical to today's price in the `prices` table (off
    # by ~0.1%, since this is the model's own day-0 estimate, not the
    # validated reference price). It's real, distinct data, not
    # redundant — a 0.1% difference would have broken the "serve
    # identical data" guarantee for /forecasts/latest's "daily" horizon.
    # 0 instead of 1 avoids colliding with the "tomorrow" daily point.
    "daily": 0,
    "weekly": 7, "2_weeks": 14,
    "monthly": 30, "3_months": 90, "6_months": 180,
}

# Extra daily-resolution points for the downloadable report feature (see
# docs/FIXES_AND_IMPROVEMENTS.md): "today, tomorrow, ... 1 week" as
# individual days, plus a new 3-week (21 day) checkpoint between 2_weeks
# and monthly. Each entry is (day_offset, source_horizon_bucket). No new
# model computation needed: 05_forecast.py already stores a full daily
# trajectory inside every horizon bucket, this just extracts more of what
# was already there. Day 7 is deliberately NOT here — it's already
# covered by the existing "weekly" checkpoint (see the note on
# extract_day_offset about why these two extraction paths can't be
# merged into one).
EXTRA_DAILY_POINTS = [(d, "weekly") for d in (1, 2, 3, 4, 5, 6)] + [(21, "monthly")]

def extract_day_offset(fc_data: dict, run_date: datetime, day_offset: int, bucket: str):
    """
    Value + confidence band for a specific number of days ahead of
    run_date, found by matching the date string within `bucket`'s daily
    arrays. Only safe for day_offset strictly less than the bucket's own
    length — e.g. the "weekly" bucket holds days 0-6 (7 values), so this
    works for day_offset 1-6 but NOT 7 (out of range, always returns
    None). That mismatch is exactly why the existing 6 checkpoints
    (1/7/14/30/90/180) are deliberately NOT rewritten to use this
    function: get_horizon_endpoint()'s "last value in the bucket" is a
    different, already-correct convention for those, not interchangeable
    with "day N counted from today" for the new daily/21-day points.
    """
    h_data = fc_data.get("horizons", {}).get(bucket)
    if not h_data:
        return None
    target = (run_date + timedelta(days=day_offset)).strftime("%Y-%m-%d")
    dates = h_data.get("dates", [])
    if target not in dates:
        return None
    idx = dates.index(target)
    ens = h_data.get("ensemble", {})
    vals = ens.get("values", [])
    if idx >= len(vals):
        return None
    lo = ens.get("lower_ci", vals)
    hi = ens.get("upper_ci", vals)
    return (
        vals[idx],
        lo[idx] if idx < len(lo) else None,
        hi[idx] if idx < len(hi) else None,
        target,
    )


def extract_checkpoint_with_ci(fc_data: dict, h_name: str, h_days: int):
    """
    Same (price, lower_ci, upper_ci, date) shape as extract_day_offset,
    but for the original 6 checkpoints — uses get_horizon_endpoint()'s
    existing, proven "last value in the bucket" convention for price
    (unchanged behaviour from before this daily-points feature), paired
    with that same last index's confidence band and real date string.
    """
    h_data = fc_data.get("horizons", {}).get(h_name)
    if not h_data:
        return None
    endpoint = get_horizon_endpoint(h_data)
    price = endpoint.get("price")
    if price is None:
        return None
    date_str = endpoint.get("date")
    ens = h_data.get("ensemble", {})
    vals = ens.get("values", [])
    lo = ens.get("lower_ci", vals)
    hi = ens.get("upper_ci", vals)
    return (price, lo[-1] if lo else None, hi[-1] if hi else None, date_str)


HISTORY_SYNC_DAYS = 180

def sync_recent_history(cur, commodity_map, national_id, execute_values):
    """
    Make Postgres' National price history for the last HISTORY_SYNC_DAYS an
    exact copy of master.csv (historical + validated_actual rows, as the
    original migrate_to_postgres.py backfill did). Without this, rows that
    master later corrects or drops — redrawn estimates, withdrawn web
    prices, World Bank estimates superseded by WFP — stayed in Postgres and
    /history kept showing them. Runs inside the caller's transaction, so a
    failure rolls back the delete too. Returns the number of rows written.
    """
    master = pd.read_csv(PATHS["master"], parse_dates=["date"])
    start = pd.Timestamp(datetime.now().date()) - pd.Timedelta(days=HISTORY_SYNC_DAYS)
    m = master[(master["date"] >= start)
               & master["record_type"].isin(["historical", "validated_actual"])
               & master["price_ngn_mt"].notna()
               & master["commodity"].isin(list(commodity_map))]
    m = m.drop_duplicates(subset=["date", "commodity", "data_source"], keep="last")
    rows = [(d.to_pydatetime(), commodity_map[c], national_id, float(p), str(s))
            for c, d, p, s in zip(m["commodity"], m["date"], m["price_ngn_mt"], m["data_source"])
            if np.isfinite(p) and p > 0]
    if not rows:
        return 0
    cids = sorted({r[1] for r in rows})
    cur.execute("DELETE FROM prices WHERE location_id = %s AND commodity_id = ANY(%s) AND time >= %s",
                (national_id, cids, start.to_pydatetime()))
    execute_values(cur, """
        INSERT INTO prices (time, commodity_id, location_id, price, source)
        VALUES %s
        ON CONFLICT (time, commodity_id, location_id, source)
        DO UPDATE SET price = EXCLUDED.price
    """, rows)
    return len(rows)


def write_to_postgres(validated: dict, run_date: datetime):
    db_url = os.environ.get("TSDB_URL")
    if not db_url and not os.environ.get("PGHOST"):
        logger.warning("  [Postgres] TSDB_URL not set — skipping dual-write (CSV write already done)")
        return

    try:
        import psycopg2
        from psycopg2.extras import execute_values
    except ImportError:
        logger.warning("  [Postgres] psycopg2 not installed — skipping dual-write")
        return

    try:
        conn = psycopg2.connect() if os.environ.get("PGHOST") else psycopg2.connect(db_url)
    except Exception as e:
        logger.warning(f"  [Postgres] Could not connect — skipping dual-write this run: {e}")
        return

    try:
        with conn.cursor() as cur:
            from pipeline.pg_commodities import ensure_commodities, ensure_forecast_columns
            added = ensure_commodities(cur, COMMODITIES)
            if added:
                logger.info(f"  [Postgres] Added to commodities table: {added}")
            added_cols = ensure_forecast_columns(cur)
            if added_cols:
                logger.info(f"  [Postgres] Added missing forecasts columns: {added_cols}")
        conn.commit()

        with conn.cursor() as cur:
            cur.execute("SELECT commodity_id, name FROM commodities")
            commodity_map = {name: cid for cid, name in cur.fetchall()}
            cur.execute("SELECT location_id FROM locations WHERE state = 'National'")
            row = cur.fetchone()
            if row is None:
                logger.warning("  [Postgres] No 'National' location row — skipping dual-write")
                return
            national_id = row[0]

        today_ts = pd.Timestamp(run_date.date())
        today_ts = today_ts - pd.Timedelta(days=today_ts.dayofweek)  # same Monday-snap as master.csv

        price_rows, forecast_rows = [], []
        for commodity, fc in validated.items():
            cid = commodity_map.get(commodity)
            if cid is None:
                continue

            vld = fc.get("validation", {})
            today_price = today_value(fc)

            if today_price and np.isfinite(today_price) and today_price > 0:
                price_rows.append((
                    today_ts, cid, national_id, float(today_price), "Agrolinking_validated",
                ))

            validated_flag = vld.get("status") == "validated"
            error_pct = vld.get("error_pct_after")
            if error_pct is not None and not np.isfinite(error_pct):
                error_pct = None
            confidence = fc.get("model_confidence")

            # The rest of what /forecasts/latest's "validation" block
            # needs — computed once per commodity per day (validate_commodity
            # runs once, not once per horizon), so the same value repeats
            # across all 12 horizon_days rows below.
            reference_price = vld.get("reference_price")
            if reference_price is not None and not np.isfinite(reference_price):
                reference_price = None
            error_pct_before = vld.get("error_pct_before")
            if error_pct_before is not None and not np.isfinite(error_pct_before):
                error_pct_before = None
            correction_applied = vld.get("correction_applied")
            last_known_price = fc.get("last_known_price")
            if last_known_price is not None and not np.isfinite(last_known_price):
                last_known_price = None
            last_known_date = fc.get("last_known_date")

            def add_row(h_days, price, lo, hi, fdate):
                if price is None or not np.isfinite(price) or price <= 0:
                    return
                lo = lo if (lo is not None and np.isfinite(lo)) else None
                hi = hi if (hi is not None and np.isfinite(hi)) else None
                forecast_rows.append((
                    today_ts, cid, national_id, h_days,
                    float(price), lo, hi, fdate, confidence, validated_flag, error_pct,
                    reference_price, error_pct_before, correction_applied,
                    last_known_price, last_known_date,
                ))

            # Existing checkpoints (1/7/14/30/90/180) — same price as
            # before this feature, now paired with its confidence band.
            for h_name, h_days in HORIZON_DAYS_MAP.items():
                result = extract_checkpoint_with_ci(fc, h_name, h_days)
                if result:
                    add_row(h_days, *result)

            # New daily-resolution points for the downloadable report
            for day_offset, bucket in EXTRA_DAILY_POINTS:
                result = extract_day_offset(fc, run_date, day_offset, bucket)
                if result:
                    add_row(day_offset, *result)

        # Prices + history first, in their own transaction, so a problem with
        # the forecasts table can't roll back today's price and the history
        # correction too (it did on 2026-10-13: a missing forecasts column
        # aborted the whole dual-write).
        with conn.cursor() as cur:
            if price_rows:
                execute_values(
                    cur,
                    """
                    INSERT INTO prices (time, commodity_id, location_id, price, source)
                    VALUES %s
                    ON CONFLICT (time, commodity_id, location_id, source)
                    DO UPDATE SET price = EXCLUDED.price
                    """,
                    price_rows,
                )
            synced = sync_recent_history(cur, commodity_map, national_id, execute_values)
        conn.commit()
        logger.info(f"  [Postgres] Prices OK: {len(price_rows)} today, {synced} history rows re-synced")

        with conn.cursor() as cur:
            if forecast_rows:
                execute_values(
                    cur,
                    """
                    INSERT INTO forecasts
                        (time, commodity_id, location_id, horizon_days,
                         predicted_price, lower_ci, upper_ci, forecast_date,
                         model_confidence, validated, error_pct,
                         reference_price, error_pct_before, correction_applied,
                         last_known_price, last_known_date)
                    VALUES %s
                    ON CONFLICT (time, commodity_id, location_id, horizon_days)
                    DO UPDATE SET
                        predicted_price    = EXCLUDED.predicted_price,
                        lower_ci           = EXCLUDED.lower_ci,
                        upper_ci           = EXCLUDED.upper_ci,
                        forecast_date      = EXCLUDED.forecast_date,
                        model_confidence   = EXCLUDED.model_confidence,
                        validated          = EXCLUDED.validated,
                        error_pct          = EXCLUDED.error_pct,
                        reference_price    = EXCLUDED.reference_price,
                        error_pct_before   = EXCLUDED.error_pct_before,
                        correction_applied = EXCLUDED.correction_applied,
                        last_known_price   = EXCLUDED.last_known_price,
                        last_known_date    = EXCLUDED.last_known_date
                    """,
                    forecast_rows,
                )
        conn.commit()
        logger.info(f"  [Postgres] Dual-write OK: {len(forecast_rows)} forecast rows")
    except Exception as e:
        logger.warning(f"  [Postgres] Dual-write failed this run (CSV write already succeeded): {e}")
        conn.rollback()
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────────────────
# GENERATE VALIDATED DAILY ALERT
# ─────────────────────────────────────────────────────────────────────────────

def generate_validated_alert(validated: dict, run_date: datetime) -> str:
    """
    Generate the daily alert using validated prices.
    Shows:
      - Validated price (built from the latest real price)
      - % change vs reference price (not vs stale last_known_price)
      - Trend direction based on daily vs monthly horizon
    """
    lines = [
        f"AGROLINKING COMMODITY INTELLIGENCE",
        f"Daily Price Alert",
        f"{run_date.strftime('%A, %d %B %Y')}",
        f"Built from the latest real prices: Agricome | WFP | FEWS NET | AFEX | named web sources",
        f"{'=' * 55}",
        f"{'Commodity':<22} {'Price (NGN/MT)':>15} {'vs Ref':>8}  {'Trend':>6}",
        f"{'-' * 55}",
    ]

    for commodity in COMMODITIES:
        if commodity not in validated:
            continue
        fc    = validated[commodity]
        vld   = fc.get("validation", {})
        daily = fc.get("horizons", {}).get("daily", {})
        monthly = fc.get("horizons", {}).get("monthly", {})
        if not daily:
            continue

        # today's price on the validated curve
        price     = today_value(fc)
        if price is None or not np.isfinite(price):
            # Don't publish "NnanK" to subscribers — mark it as missing.
            # The quality gate fails the run on this, so it gets fixed.
            lines.append(f"{commodity:<22} {'n/a':>15} {'':>8}  {'':>6}")
            continue

        # % vs the recent real reference price (last_known_price if unchecked)
        ref_price = (vld.get("reference_price") or vld.get("start_price")
                     or fc.get("last_known_price", price))
        pct_vs_ref = (price - ref_price) / ref_price * 100 if ref_price > 0 else 0

        # Trend: compare daily forecast to monthly forecast direction
        m_vals = monthly.get("ensemble", {}).get("values", []) if monthly else []
        d_price = price
        m_price = m_vals[-1] if m_vals else d_price
        trend_pct = (m_price - d_price) / d_price * 100 if d_price > 0 else 0
        # same threshold as every other up/down/flat label (it was 1.5%, so the
        # alert said "stable" where /forecasts said "up"; review 21 Dec 2026)
        if trend_pct >= DIRECTION_FLAT_PCT:
            trend = "rising"
        elif trend_pct <= -DIRECTION_FLAT_PCT:
            trend = "falling"
        else:
            trend = "stable"

        # Format price
        if price >= 1_000_000:
            price_str = f"N{price/1e6:.3f}M"
        else:
            price_str = f"N{price/1000:.1f}K"

        lines.append(
            f"{commodity:<22} {price_str:>15} "
            f"{pct_vs_ref:>+7.1f}%  {trend:>6}"
        )

    lines += [
        f"{'=' * 55}",
        f"vs Ref = price vs the latest real market price",
        f"Trend  = 30-day forecast direction",
        f"Source: Agrolinking Intelligence Platform",
        f"Next update: {(run_date + timedelta(days=1)).strftime('%d %b %Y')}",
        f"API: pis-api.agrolinking.com",
    ]
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def run_validation() -> dict:
    run_date = datetime.now()
    date_str = run_date.strftime("%Y-%m-%d")

    logger.info("=" * 65)
    logger.info("STEP 6 — CROSS-REFERENCE VALIDATION")
    logger.info(f"  Run date  : {run_date.strftime('%A, %d %B %Y')}")
    logger.info(f"  Target    : <{MAX_ERROR_PCT}% error vs live market prices")
    logger.info("=" * 65)

    # Load latest forecast
    forecast_data, forecast_file = load_latest_forecast()

    logger.info(
        f"\n  Validating {len(forecast_data)} commodities against "
        f"reference prices...\n"
    )
    logger.info(
        f"  {'Commodity':<20} {'Forecast':>14} {'Reference':>14} "
        f"{'Error Before':>13} {'Error After':>12} {'Action':>12}"
    )
    logger.info(f"  {'-' * 85}")

    validated = {}
    results   = []

    for commodity in COMMODITIES:
        if commodity not in forecast_data:
            logger.warning(f"  {commodity:<20} — not in forecast file")
            continue

        fc_data   = forecast_data[commodity]
        validated_fc = validate_commodity(commodity, fc_data)
        validated[commodity] = validated_fc

        v       = validated_fc.get("validation", {})
        action  = v.get("correction_applied", "none")
        fc_p    = v.get("forecast_before", 0)
        if v.get("status") == "unchecked":
            logger.info(f"  {commodity:<20} ₦{fc_p:>12,.0f}  {'unchecked':>14}  {v.get('note', '')}")
            results.append({"commodity": commodity, "forecast_price": fc_p,
                            "reference": None, "error_before": None, "error_after": None,
                            "action": action, "within_target": None})
            continue
        before  = v.get("error_pct_before", 0)
        after   = v.get("error_pct_after", 0)
        ref_p   = v.get("reference_price", 0)
        status  = "✅" if after <= MAX_ERROR_PCT else ("⚠️" if after <= 15 else "❌")

        logger.info(
            f"  {commodity:<20} "
            f"₦{fc_p:>12,.0f}  "
            f"₦{ref_p:>12,.0f}  "
            f"{before:>10.1f}%  "
            f"{after:>10.1f}%  "
            f"{action:>12}  {status}"
        )

        results.append({
            "commodity":      commodity,
            "forecast_price": fc_p,
            "reference":      ref_p,
            "error_before":   before,
            "error_after":    after,
            "action":         action,
            "within_target":  after <= MAX_ERROR_PCT,
        })

    # Summary stats - over the forecasts that had a recent real price to check
    checked = [r for r in results if r["within_target"] is not None]
    within_target = sum(1 for r in checked if r["within_target"])
    avg_err_before = np.mean([r["error_before"] for r in checked]) if checked else 0
    avg_err_after  = np.mean([r["error_after"]  for r in checked]) if checked else 0

    logger.info(f"\n  {'-' * 85}")
    logger.info(f"  Within <3% target : {within_target}/{len(checked)} checked "
                f"({len(results) - len(checked)} unchecked: no recent real price)")
    logger.info(f"  Avg error before  : {avg_err_before:.1f}%")
    logger.info(f"  Avg error after   : {avg_err_after:.1f}%")

    # Save validated forecast JSON
    validated_path = os.path.join(
        VALIDATED_DIR, f"forecast_validated_{date_str}.json"
    )
    with open(validated_path, "w") as f:
        json.dump(validated, f, indent=2, default=str)
    logger.info(f"\n  Validated forecast → {validated_path}")

    # Save validated alert
    alert_text  = generate_validated_alert(validated, run_date)
    alert_path  = os.path.join(
        PATHS["daily_alerts_dir"], f"alert_validated_{date_str}.txt"
    )
    with open(alert_path, "w", encoding="utf-8") as f:
        f.write(alert_text)
    logger.info(f"  Validated alert   → {alert_path}")

    # Print the alert
    logger.info("\n" + "=" * 65)
    logger.info("  VALIDATED DAILY PRICE ALERT")
    logger.info("=" * 65)
    for line in alert_text.split("\n"):
        logger.info(f"  {line}")

    # Update master CSV
    update_master_with_validated(validated, run_date)
    write_to_postgres(validated, run_date)

    # Save validation report
    report = {
        "run_date":         run_date.isoformat(),
        "forecast_file":    forecast_file,
        "commodities":      len(results),
        "checked":          len(checked),
        "within_5pct":      within_target,
        "avg_error_before": round(avg_err_before, 2),
        "avg_error_after":  round(avg_err_after,  2),
        "results":          results,
    }
    report_path = os.path.join(
        PATHS["logs_dir"], f"validation_report_{date_str}.json"
    )
    with open(report_path, "w") as f:
        json.dump(report, f, indent=2)

    logger.info("=" * 65)
    logger.success(
        f"VALIDATION COMPLETE — "
        f"{within_target}/{len(checked)} checked within <3% target | "
        f"avg error {avg_err_after:.1f}%"
    )
    logger.info("=" * 65)

    return validated


if __name__ == "__main__":
    run_validation()