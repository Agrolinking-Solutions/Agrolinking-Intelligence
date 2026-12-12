"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
Live accuracy tracking — how close were the forecasts clients actually saw?

The backtest (13_select_forecaster.py) replays history. This step scores the
REAL published forecasts instead: every saved daily file in
outputs/forecasts/validated/ (what the dashboard and API served that day) is
compared with the real market price that later arrived for the same date.

Each run rebuilds the record from those files, so nothing has to be kept in
sync between runs:

  outputs/backtest/forecast_log.csv     one row per (forecast day, commodity, horizon)
  outputs/backtest/live_accuracy.json   per commodity and horizon: accuracy,
                                        direction hit-rate, how often the real
                                        price fell inside the published range,
                                        number scored - overall and split by
                                        forecasting method

"Real" means Agricome / WFP / Agrolinking_primary prices only (same as the
backtest). A forecast is scored when a real price dated AFTER the forecast day
exists within MATCH_DAYS of its target date; until then it waits.

Run: python pipeline/15_track_accuracy.py
"""

import os, sys, json, glob
from datetime import date

import numpy as np
import pandas as pd
from loguru import logger

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config.settings import PATHS, COMMODITIES, SCORED_SOURCES

logger.remove()
logger.add(sys.stdout,
    format="<green>{time:HH:mm:ss}</green> | <level>{level}</level> | {message}",
    level="INFO")

ROOT          = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VALIDATED_DIR = os.path.join(PATHS["forecasts_dir"], "validated")
OUT_DIR       = os.path.join(ROOT, "outputs", "backtest")
LOG_PATH      = os.path.join(OUT_DIR, "forecast_log.csv")
SUMMARY_PATH  = os.path.join(OUT_DIR, "live_accuracy.json")

REAL_SOURCES = SCORED_SOURCES      # a provisional WFP month waits until WFP completes it
HORIZONS    = {"weekly": "1 week", "monthly": "1 month", "3_months": "3 months", "6_months": "6 months"}
HORIZON_DAYS = {"weekly": 7, "monthly": 30, "3_months": 90, "6_months": 180}
# Real prices are weekly (Agricome) or monthly (WFP, stored on the nearest
# Monday), so allow a few days either side of the target date.
MATCH_DAYS   = 7
MOVE_PCT     = 1.0    # ignore direction when the real price moved less than this
FLAT_PCT     = 0.5    # a forecast moving less than this called "price holds" - no direction


def forecast_method(h_data):
    used = (h_data.get("ensemble") or {}).get("models_used") or []
    if any(str(m).startswith("champion:") for m in used):
        return "champion"
    return "ensemble"


def daily_points(fc):
    """
    {date: (price, lower, upper)} for every day a file's horizons cover, or
    {} for files without a day-by-day curve (weekly points only, before
    late Aug 2026). All horizons are slices of the same curve.
    """
    pts = {}
    horizons = (fc.get("horizons") or {}).values()
    if max((len(h.get("dates") or []) for h in horizons), default=0) < 60:
        return pts     # weekly points (26 for 6 months), not a daily curve
    for h in horizons:
        dates = h.get("dates") or []
        ens = h.get("ensemble") or {}
        vals = ens.get("values") or []
        if len(dates) < 2:
            continue
        lo, hi = ens.get("lower_ci") or [], ens.get("upper_ci") or []
        for i, d in enumerate(dates[:len(vals)]):
            pts.setdefault(str(d)[:10], (vals[i], lo[i] if i < len(lo) else None,
                                         hi[i] if i < len(hi) else None))
    return pts


def scored_point(fc, h_key, made_on, pts):
    """
    (target date, price, lower, upper) of the published forecast for
    made_on + HORIZON_DAYS[h_key], or None.

    Files with a daily curve are scored exactly at the publication date plus
    the horizon. The curve used to start on the Monday of the week, so the
    horizon's end point ("1 week") fell 1-7 days after publication (3.9 on
    average) and "1 month" 24-30 days after: live accuracy scored shorter
    forecasts than the backtest it is compared with (audit F1, Dec 2026).
    Older files hold weekly points only and keep their horizon end point.
    """
    if pts:
        target = str((pd.Timestamp(made_on) + pd.Timedelta(days=HORIZON_DAYS[h_key])).date())
        if target not in pts:
            return None
        return (target,) + tuple(pts[target])
    h = (fc.get("horizons") or {}).get(h_key) or {}
    end = h.get("forecast_end_detail") or h.get("forecast_end")
    if isinstance(end, dict):
        target, price = end.get("date"), end.get("price")
    else:
        vals, dates = (h.get("ensemble") or {}).get("values") or [], h.get("dates") or []
        target, price = (dates[-1], vals[-1]) if vals and dates else (None, None)
    ens = h.get("ensemble") or {}
    return target, price, (ens.get("lower_ci") or [None])[-1], (ens.get("upper_ci") or [None])[-1]


def anchor_of(fc, made_on, pts):
    """The published price on the day the forecast was made (direction is judged from it)."""
    if str(fc.get("last_known_date", ""))[:10] != made_on and made_on in pts:
        return pts[made_on][0]
    return fc.get("last_known_price")


def build_log():
    rows = []
    for f in sorted(glob.glob(os.path.join(VALIDATED_DIR, "forecast_validated_*.json"))):
        made_on = os.path.basename(f)[len("forecast_validated_"):-len(".json")]
        try:
            with open(f) as fh:
                data = json.load(fh)
        except Exception as e:
            logger.warning(f"  skipping unreadable {os.path.basename(f)}: {e}")
            continue
        for commodity, fc in data.items():
            if not isinstance(fc, dict):
                continue
            pts = daily_points(fc)
            anchor = anchor_of(fc, made_on, pts)
            for h_key in HORIZONS:
                h = (fc.get("horizons") or {}).get(h_key) or {}
                point = scored_point(fc, h_key, made_on, pts)
                if not point:
                    continue
                # the published range at the target date
                target, price, lo, hi = point
                if not target or price is None or not np.isfinite(price) or price <= 0:
                    continue
                ranged = (lo is not None and hi is not None and np.isfinite(lo) and np.isfinite(hi)
                          and lo < price < hi)
                rows.append({"made_on": made_on, "commodity": commodity, "horizon": h_key,
                             "target_date": str(target)[:10], "predicted": float(price),
                             "lower": float(lo) if ranged else np.nan,
                             "upper": float(hi) if ranged else np.nan,
                             "anchor_price": float(anchor) if anchor else np.nan,
                             "method": forecast_method(h)})
    return pd.DataFrame(rows)


def attach_actuals(log, real=None):
    """
    Nearest real price within MATCH_DAYS of each forecast's target date,
    dated after the day the forecast was made. Without that rule a 1-week
    forecast made on a Monday was scored against that same Monday's price,
    its own starting point: 113 of the 301 scored 1-week champion forecasts
    in Nov 2026 (91.0% reported vs 88.8% on later prices).
    """
    if real is None:
        master = pd.read_csv(PATHS["master"], parse_dates=["date"])
        real = master[master["data_source"].isin(REAL_SOURCES) & master["price_ngn_mt"].notna()]
    real = (real.groupby(["commodity", "date"], as_index=False)["price_ngn_mt"].mean()
                .rename(columns={"date": "actual_date", "price_ngn_mt": "actual"}))
    log = log.copy()
    log["target_date"] = pd.to_datetime(log["target_date"])
    log["_order"] = range(len(log))
    made = pd.to_datetime(log["made_on"])
    real = real[real["actual_date"] > made.min()]
    pairs = log[["_order", "commodity", "target_date"]].assign(made=made).merge(real, on="commodity")
    pairs["gap"] = (pairs["actual_date"] - pairs["target_date"]).abs()
    pairs = pairs[(pairs["actual_date"] > pairs["made"]) & (pairs["gap"] <= pd.Timedelta(days=MATCH_DAYS))]
    best = pairs.sort_values(["_order", "gap", "actual_date"]).drop_duplicates("_order")
    merged = log.merge(best[["_order", "actual_date", "actual"]], on="_order", how="left")
    return merged.sort_values("_order").drop(columns="_order").reset_index(drop=True)


def summarise(scored):
    def stats(df):
        if df.empty:
            return None
        ape = (df["predicted"] - df["actual"]).abs() / df["actual"] * 100
        move = (df["actual"] - df["anchor_price"]) / df["anchor_price"] * 100
        moved = move.abs() >= MOVE_PCT
        # Direction only counts where the forecast called a move: a "price
        # holds" forecast has no direction, and counting it as a miss put the
        # champion's 1-week direction at 6% (Nov 2026).
        called = ((df["predicted"] - df["anchor_price"]) / df["anchor_price"] * 100).abs() >= FLAT_PCT
        hit = (np.sign(df["predicted"] - df["anchor_price"])
               == np.sign(df["actual"] - df["anchor_price"]))[moved & called]
        # The ranges are meant to hold the real price 8 times in 10
        # (drift_models.range_halfwidth); this checks that on published forecasts.
        r = df[df["lower"].notna()]
        inside = (r["actual"] >= r["lower"]) & (r["actual"] <= r["upper"])
        return {"scored": int(len(df)),
                # Forecasts made on consecutive days share their real price, so
                # "scored" overstates the evidence: 301 one-week forecasts in Nov
                # 2026 rested on 27 real prices. This is the number to judge by.
                "real_prices": int(df[["commodity", "actual_date"]].drop_duplicates().shape[0]),
                "accuracy_pct": round(float(100 - ape.mean()), 1),
                "median_error_pct": round(float(ape.median()), 1),
                "direction_hit_pct": round(float(hit.mean() * 100), 1) if len(hit) else None,
                "direction_scored": int(len(hit)),
                "price_holds_pct": round(float((~called).mean() * 100), 1),
                "in_range_pct": round(float(inside.mean() * 100), 1) if len(r) else None,
                "ranges_scored": int(len(r)),
                "first_forecast": str(df["made_on"].min()), "last_forecast": str(df["made_on"].max())}

    out = {}
    for commodity in COMMODITIES:
        c = scored[scored["commodity"] == commodity]
        out[commodity] = {
            HORIZONS[h]: {"all": stats(c[c["horizon"] == h]),
                          "ensemble": stats(c[(c["horizon"] == h) & (c["method"] == "ensemble")]),
                          "champion": stats(c[(c["horizon"] == h) & (c["method"] == "champion")])}
            for h in HORIZONS
        }
    overall = {HORIZONS[h]: {m: stats(scored[(scored["horizon"] == h) &
                                             ((scored["method"] == m) if m != "all" else True)])
                             for m in ("all", "ensemble", "champion")}
               for h in HORIZONS}
    return out, overall


def run_tracking():
    logger.info("=" * 60)
    logger.info("STEP 15 - LIVE ACCURACY OF PUBLISHED FORECASTS")
    logger.info("=" * 60)
    os.makedirs(OUT_DIR, exist_ok=True)
    log = build_log()
    if log.empty:
        logger.warning("  no saved forecasts found")
        return True
    log = attach_actuals(log)
    # Only genuine forecasts count: some August 2026 files carried target
    # dates in 2023 (the stale-anchor bug), which are not predictions at all.
    log["valid"] = log["target_date"] > pd.to_datetime(log["made_on"])
    log.to_csv(LOG_PATH, index=False)
    scored = log[log["actual"].notna() & log["valid"]]
    per_commodity, overall = summarise(scored)
    with open(SUMMARY_PATH, "w") as f:
        json.dump({"updated": date.today().isoformat(),
                   "what": "Accuracy of forecasts as published (outputs/forecasts/validated), scored "
                           "against the real Agricome/WFP price that later arrived for the target date",
                   "accuracy_definition": "100 minus mean absolute percentage error",
                   "in_range_definition": "share of scored forecasts whose published range held the "
                                          "real price; the ranges aim for 80%",
                   "forecasts_logged": int(len(log)), "forecasts_scored": int(len(scored)),
                   "overall": overall, "by_commodity": per_commodity}, f, indent=2)
    logger.info(f"  {len(log):,} published forecasts logged, {len(scored):,} scored against real prices")
    for h in HORIZONS.values():
        for m in ("ensemble", "champion"):
            s = overall[h][m]
            if s:
                logger.info(f"    {h:<9} {m:<9} accuracy {s['accuracy_pct']}%  direction "
                            f"{s['direction_hit_pct']}%  in range {s['in_range_pct']}%  "
                            f"(n={s['scored']} on {s['real_prices']} real prices)")
    return True


if __name__ == "__main__":
    sys.exit(0 if run_tracking() else 1)
