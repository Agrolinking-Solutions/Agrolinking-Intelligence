import sys
"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
Pipeline Step 7: Zonal & State-Level Forecasting

DAILY DRIFT FIX: Uses last_known_date as day-0 anchor.
Each day elapsed since last_known_date moves the price along the forecast curve.
This means day 1 = daily horizon, day 7 = weekly, day 28 = monthly, etc.
"""
import os, sys, json, glob, argparse, warnings
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from loguru import logger

warnings.filterwarnings("ignore")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config.settings import PATHS, COMMODITIES, SIBLING_PRICES
from pipeline.state_factors import load_factors, ESTIMATED

logger.remove()
logger.add(sys.stdout,
    format="<green>{time:HH:mm:ss}</green> | <level>{level}</level> | {message}",
    level="INFO")
try:
    logger.add(os.path.join(PATHS["logs_dir"], "zonal_{time:YYYY-MM-DD}.log"),
               rotation="1 day", retention="30 days", level="DEBUG")
except Exception:
    pass

BASE       = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ZONES_PATH = os.path.join(BASE, "data", "external", "zones_config.json")
VAL_DIR    = os.path.join(BASE, "outputs", "forecasts", "validated")
ZONAL_DIR  = os.path.join(BASE, "outputs", "forecasts", "zonal")
ALERT_DIR  = os.path.join(BASE, "outputs", "daily_alerts")
os.makedirs(ZONAL_DIR, exist_ok=True)
os.makedirs(ALERT_DIR, exist_ok=True)

ZONE_ORDER = ["North West","North Central","North East","South West","South East","South South"]

HORIZON_DAYS = {
    "daily":     1,
    "weekly":    7,
    "2_weeks":  14,
    "monthly":  28,
    "3_months": 91,
    "6_months": 182,
}

# NOTE: this is deliberately NOT the same dict as above. HORIZON_DAYS is
# this file's own internal day-count math, aligned to weekly model cadence
# (4/13/26 weeks). The Postgres forecasts.horizon_days column instead uses
# calendar-month approximations (30/90/180) to match how 06_validate.py and
# scripts/migration/migrate_to_postgres.py already label national forecast
# rows — using HORIZON_DAYS here instead would give the same "monthly"
# label two different horizon_days values depending on whether the row is
# national or zonal, breaking any query that joins/compares across them.
PG_HORIZON_DAYS = {
    # "daily" maps to 0 — see the matching note in 06_validate.py's
    # HORIZON_DAYS_MAP. 0 avoids colliding with the "tomorrow" point below.
    "daily": 0,
    "weekly": 7, "2_weeks": 14,
    "monthly": 30, "3_months": 90, "6_months": 180,
}

# Same daily-resolution extension as 06_validate.py's EXTRA_DAILY_POINTS —
# see that file for the full rationale. Kept in sync manually since this
# file's horizon buckets have the same day-0-indexed shape (dates/values/
# lower_ci/upper_ci) but flatter (no "ensemble" nesting) than the national
# forecast JSON, so the extraction helpers can't be shared as-is.
PG_EXTRA_DAILY_POINTS = [(d, "weekly") for d in (1, 2, 3, 4, 5, 6)] + [(21, "monthly")]

def _zonal_day_offset(cd: dict, run_date: datetime, day_offset: int, bucket: str):
    h_data = cd.get("horizons", {}).get(bucket)
    if not h_data:
        return None
    target = (run_date + timedelta(days=day_offset)).strftime("%Y-%m-%d")
    dates = h_data.get("dates", [])
    if target not in dates:
        return None
    idx = dates.index(target)
    vals = h_data.get("values", [])
    if idx >= len(vals):
        return None
    lo = h_data.get("lower_ci", vals)
    hi = h_data.get("upper_ci", vals)
    return (vals[idx], lo[idx] if idx < len(lo) else None, hi[idx] if idx < len(hi) else None, target)


def _zonal_checkpoint(cd: dict, h_name: str):
    h_data = cd.get("horizons", {}).get(h_name)
    if not h_data:
        return None
    price = h_data.get("end_price")
    vals = h_data.get("values", [])
    if price is None:
        price = vals[-1] if vals else None
    if price is None:
        return None
    lo = h_data.get("lower_ci", vals)
    hi = h_data.get("upper_ci", vals)
    dates = h_data.get("dates", [])
    date_str = dates[-1] if dates else None
    return (price, lo[-1] if lo else None, hi[-1] if hi else None, date_str)


def fmt(n):
    if n is None: return "--"
    if n >= 1_000_000: return f"N{n/1_000_000:.3f}M"
    return f"N{n/1_000:.0f}K"


def get_daily_price(fc_item, run_date):
    """
    Look up today's national price directly from the real daily_series
    now produced by 05_forecast.py (build_daily_curve), instead of
    reconstructing an approximate curve from horizon endpoints.

    Day 0 = last_known_date (last real observed price). daily_series
    holds one genuinely distinct interpolated value per calendar day
    from last_known_date+1 out to +182 days, so days_elapsed maps
    directly onto an index — no more re-interpolating a sparse,
    duplicate-collapsed set of horizon points.
    """
    ref_price = float(fc_item.get("last_known_price", 0))

    last_known_str = fc_item.get("last_known_date", "")
    try:
        day0 = datetime.strptime(last_known_str[:10], "%Y-%m-%d")
        if day0 > run_date:
            logger.debug(f"  last_known_date {last_known_str[:10]} is in future. "
                         f"Capping to 7 days ago.")
            day0 = run_date - timedelta(days=7)
        elif (run_date - day0).days > 730:
            logger.debug(f"  last_known_date {last_known_str[:10]} is stale (>2yr). "
                         f"Using forecast_start as anchor.")
            try:
                day0 = datetime.strptime(
                    fc_item.get("forecast_start", "")[:10], "%Y-%m-%d")
                if day0 > run_date:
                    day0 = run_date - timedelta(days=7)
            except Exception:
                day0 = run_date - timedelta(days=41)
    except Exception:
        day0 = run_date - timedelta(days=7)

    days_elapsed = (run_date - day0).days

    if days_elapsed <= 0:
        return ref_price, f"ref_price (day 0, last_known={last_known_str[:10]})"

    daily = fc_item.get("daily_series", {})
    vals  = daily.get("values", [])

    if not vals:
        # Old forecast file without daily_series (pre-fix) — fall back
        # to ref_price rather than fabricating a drift number.
        return ref_price, "no_daily_series (forecast file predates daily-curve fix)"

    idx = min(days_elapsed - 1, len(vals) - 1)  # daily_series[0] = day 1
    price = vals[idx]
    pct   = round((price - ref_price) / ref_price * 100, 2) if ref_price > 0 else 0
    tag   = "daily_series" if idx == days_elapsed - 1 else "daily_series (clamped, beyond 182d)"
    return price, f"{tag} d{days_elapsed} ({pct:+.2f}% vs ref)"


def h_names_str(d0, d1):
    """Return human-readable horizon range label."""
    rev = {v:k for k,v in HORIZON_DAYS.items()}
    h0 = rev.get(d0, f"d{d0}")
    h1 = rev.get(d1, f"d{d1}")
    return f"{h0}..{h1}"


def load_all():
    # {state: {commodity: (factor, source)}} - measured from WFP market
    # prices where possible, else the estimated table (see state_factors.py)
    diff = load_factors()

    with open(ZONES_PATH) as f:
        zones = json.load(f)

    # Auto-run steps 05+06 if today's validated file doesn't exist yet
    # Uses direct Python import instead of subprocess to avoid path issues
    today_str  = datetime.now().strftime("%Y-%m-%d")
    today_file = os.path.join(VAL_DIR, f"forecast_validated_{today_str}.json")

    if not os.path.exists(today_file):
        logger.info(f"  No validated forecast for {today_str}. Running steps 5+6 directly...")
        pipeline_dir = os.path.dirname(os.path.abspath(__file__))
        base_dir     = os.path.dirname(pipeline_dir)

        # Add pipeline dir to path so imports work
        import sys as _sys
        if pipeline_dir not in _sys.path:
            _sys.path.insert(0, pipeline_dir)
        if base_dir not in _sys.path:
            _sys.path.insert(0, base_dir)

        # Run step 5 - forecast
        try:
            logger.info("  > Running 05_forecast.py...")
            import importlib.util
            spec5 = importlib.util.spec_from_file_location(
                "forecast", os.path.join(pipeline_dir, "05_forecast.py"))
            mod5  = importlib.util.module_from_spec(spec5)
            # Change to base_dir so relative paths resolve correctly
            _orig_dir = os.getcwd()
            os.chdir(base_dir)
            try:
                spec5.loader.exec_module(mod5)
                mod5.run_forecasting()
            finally:
                os.chdir(_orig_dir)
            logger.info("  > 05_forecast.py complete")
        except Exception as e:
            logger.warning(f"  05_forecast.py failed: {e}")

        # Run step 6 - validate
        try:
            logger.info("  > Running 06_validate.py...")
            spec6 = importlib.util.spec_from_file_location(
                "validate", os.path.join(pipeline_dir, "06_validate.py"))
            mod6  = importlib.util.module_from_spec(spec6)
            _orig_dir = os.getcwd()
            os.chdir(base_dir)
            try:
                spec6.loader.exec_module(mod6)
                mod6.run_validation()
            finally:
                os.chdir(_orig_dir)
            logger.info("  > 06_validate.py complete")
        except Exception as e:
            logger.warning(f"  06_validate.py failed: {e}")

    # Load the latest validated file (today's if steps ran successfully)
    files = sorted(glob.glob(os.path.join(VAL_DIR, "forecast_validated_*.json")))
    if not files:
        raise FileNotFoundError(f"No validated forecast in {VAL_DIR}.")

    latest_file = files[-1]
    if today_str not in os.path.basename(latest_file):
        logger.warning(f"  Still using {os.path.basename(latest_file)} - steps 5+6 may have failed")
        logger.warning(f"  Run manually: python pipeline/05_forecast.py && python pipeline/06_validate.py")

    with open(latest_file) as f:
        forecast = json.load(f)

    return diff, zones, forecast, os.path.basename(latest_file)


def previous_published(run_date):
    """
    {commodity: national price} from the newest zonal file dated BEFORE run_date,
    and that file's date - the price the platform showed at its last update.
    """
    import glob, math
    today = run_date.strftime("%Y-%m-%d")
    files = [f for f in sorted(glob.glob(os.path.join(ZONAL_DIR, "zonal_forecast_*.json")))
             if os.path.basename(f)[len("zonal_forecast_"):-5] < today]
    for path in reversed(files):
        try:
            with open(path) as f:
                anchors = json.load(f).get("national_anchors", {})
        except (OSError, ValueError):
            continue
        prices = {c: float(a["price"]) for c, a in anchors.items()
                  if isinstance(a.get("price"), (int, float)) and math.isfinite(a["price"]) and a["price"] > 0}
        if prices:
            return prices, os.path.basename(path)[len("zonal_forecast_"):-5]
    return {}, None


# Why a price moved since the last update. A correction of our own data
# (a web price withdrawn, a provisional month replaced, a method change) is
# not a market move: on 3 Nov 2026 local rice "fell" 23% and white beans 13%
# because fake web prices were withdrawn, and both led "biggest movers".
CHANGE_REVISION = "revision"         # the real price the last figure stood on was corrected or withdrawn
CHANGE_NEW_REAL = "new real price"   # built from a newer real price; the old one still stands
CHANGE_FORECAST = "forecast"         # same real price - the forecast's own day-to-day movement
SAME_PRICE_TOLERANCE = 0.005


def classify_change(prev_basis, today_basis, real_price_at):
    """
    prev_basis / today_basis: (price, "YYYY-MM-DD") of the real price each
    update's figure was built from (05_forecast's last_real_price/date), or None.
    real_price_at: {"YYYY-MM-DD": price} - this commodity's real prices in
    today's master (one row per week).
    Returns (kind, note); (None, None) when there is no earlier basis.
    """
    if not prev_basis or not today_basis or not prev_basis[0]:
        return None, None
    p_price, p_date = prev_basis
    still = real_price_at.get(p_date)
    if still is None or abs(still - p_price) > SAME_PRICE_TOLERANCE * p_price:
        what = "withdrawn" if still is None else f"corrected to N{still:,.0f}"
        return CHANGE_REVISION, (f"Data correction, not a market move: the real price the last "
                                 f"update was built from (N{p_price:,.0f}, week of {p_date}) "
                                 f"has been {what}.")
    t_price, t_date = today_basis
    if t_date > p_date:
        return CHANGE_NEW_REAL, f"New real price for the week of {t_date}."
    return CHANGE_FORECAST, None


def real_price_bases(prev_date):
    """
    ({commodity: (price, date)} the previous update was built from,
     {commodity: {date: price}} real prices in today's master).
    Empty when the previous validated forecast or the master can't be read.
    """
    from config.settings import REAL_SOURCES
    prev = {}
    try:
        with open(os.path.join(VAL_DIR, f"forecast_validated_{prev_date}.json")) as f:
            for c, d in json.load(f).items():
                b = price_basis(d)
                if b:
                    prev[c] = b
    except (OSError, ValueError, TypeError):
        return {}, {}
    try:
        m = pd.read_csv(PATHS["master"], usecols=["commodity", "date", "price_ngn_mt", "data_source"])
    except (OSError, ValueError):
        return {}, {}
    m = m[m["data_source"].isin(REAL_SOURCES) & m["price_ngn_mt"].notna()]
    real = {c: dict(zip(g["date"].astype(str).str[:10], g["price_ngn_mt"].astype(float)))
            for c, g in m.groupby("commodity")}
    # An estimate from a sibling (yellow maize = white maize x 1.023) stands on
    # the sibling's real prices, so it is compared with those, scaled.
    for c, (sib, factor) in SIBLING_PRICES.items():
        if sib in real:
            real[estimate_key(c)] = {d: p * factor for d, p in real[sib].items()}
    return prev, real


def estimate_key(commodity):
    return f"{commodity} (estimate)"


def price_basis(fc_item):
    """
    (price, "YYYY-MM-DD") the published figure stood on: the estimate it
    started from when it started from one (yellow maize from white maize's
    real price), else its latest real price. None if neither is known.

    Yellow maize used to be judged on its own 2023 real price, which never
    changes, so a correction of white maize's AFEX price showed as yellow
    maize's "forecast" move and led /movers at +1.95% (audit 12 Dec 2026, P4).
    """
    start = fc_item.get("start_from") or {}
    if fc_item.get("start_is_estimate") and start.get("price") and start.get("date"):
        return float(start["price"]), str(start["date"])[:10]
    if fc_item.get("last_real_price") and fc_item.get("last_real_date"):
        return float(fc_item["last_real_price"]), str(fc_item["last_real_date"])[:10]
    return None


def is_estimate_basis(fc_item):
    start = fc_item.get("start_from") or {}
    return bool(fc_item.get("start_is_estimate") and start.get("price") and start.get("date"))


def build_zonal_output(forecast, diff, zones, run_date):
    out              = {}
    national_anchors = {}

    logger.info("")
    logger.info("  NATIONAL ANCHORS (interpolated from last_known_date to today):")
    logger.info(f"  {'Commodity':<22} {'Today Price':>14}  {'Day Chg':>8}  {'vs Ref':>8}  Source")
    logger.info("  " + "-" * 80)

    # Day change = today's price vs the price published at the last update.
    # It used to be today vs yesterday on TODAY's forecast curve - the curve's
    # slope, ~0% for every commodity once forecasts start from the real price,
    # and blind to real moves: Yellow maize's AFEX price fell 15% (320K -> 272K)
    # on 23 Oct and showed 0.0% (Oct 2026). The curve is only a fallback when
    # there is no earlier published price.
    yesterday = run_date - timedelta(days=1)
    prev_prices, prev_date = previous_published(run_date)
    if prev_date:
        logger.info(f"  Day change measured against the prices published on {prev_date}")
    prev_bases, real_prices = real_price_bases(prev_date) if prev_date else ({}, {})

    for commodity in COMMODITIES:
        if commodity not in forecast:
            national_anchors[commodity] = {"price": 0, "source": "missing"}
            continue
        fc_item     = forecast[commodity]
        today_price, src  = get_daily_price(fc_item, run_date)
        yest_price = prev_prices.get(commodity) or get_daily_price(fc_item, yesterday)[0]
        ref_price = float(
            fc_item.get("validation",{}).get("reference_price") or
            fc_item.get("validation",{}).get("start_price") or
            fc_item.get("last_known_price", 0)
        )
        pct_vs_ref = round((today_price - ref_price)/ref_price*100, 2) if ref_price > 0 else 0
        # Day change: today vs yesterday from same forecast curve
        day_chg    = round((today_price - yest_price)/yest_price*100, 2) if yest_price > 0 else 0
        today_basis = price_basis(fc_item)
        estimate = is_estimate_basis(fc_item) and estimate_key(commodity) in real_prices
        lookup = real_prices.get(estimate_key(commodity) if estimate else commodity, {})
        change_kind, change_note = (classify_change(prev_bases.get(commodity), today_basis, lookup)
                                    if commodity in prev_prices else (None, None))
        if estimate and change_kind:
            sib = SIBLING_PRICES[commodity][0]
            change_note = {
                CHANGE_REVISION: (f"Data correction, not a market move: this price is an estimate from "
                                  f"{sib}'s real price, which was corrected for the week of "
                                  f"{(prev_bases.get(commodity) or ('', ''))[1]}."),
                CHANGE_NEW_REAL: f"New real {sib} price for the week of {today_basis[1]} (this price is an estimate from it).",
            }.get(change_kind, change_note)

        national_anchors[commodity] = {
            "price":          today_price,
            "yesterday_price": yest_price,
            "change_since":   prev_date if commodity in prev_prices else "forecast curve",
            "ref_price":      ref_price,
            "pct_vs_ref":     pct_vs_ref,
            "day_change":     day_chg,
            # revision / new real price / forecast (see classify_change);
            # 08_intelligence keeps revisions out of the movers
            "change_kind":    change_kind,
            "change_note":    change_note,
            "source":         src,
        }
        logger.info(f"  {commodity:<22} N{today_price:>12,.0f}  {day_chg:>+7.2f}%  "
                    f"{pct_vs_ref:>+6.2f}%  {src[:35]}"
                    + ("  [data correction]" if change_kind == CHANGE_REVISION else ""))

    logger.info("")

    for zone in ZONE_ORDER:
        if zone not in zones: continue
        zone_info = zones[zone]
        out[zone] = {"description": zone_info["description"], "states": {}}

        for state in zone_info["states"]:
            primary    = zone_info.get("state_primary", {}).get(state, [])
            state_data = {}

            for commodity in COMMODITIES:
                if commodity not in forecast: continue
                anchor     = national_anchors[commodity]["price"]
                if anchor <= 0: continue
                # Yesterday's national price from forecast curve (same as national anchor calc)
                yest_national = national_anchors[commodity].get("yesterday_price", anchor)
                factor, factor_source = diff.get(state, {}).get(
                    commodity, (zone_info["zone_default"], ESTIMATED))
                state_price = round(anchor * factor, 2)
                prev_state  = round(yest_national * factor, 2)
                day_chg     = round((state_price-prev_state)/prev_state*100, 2) if prev_state > 0 else 0

                fc_item = forecast[commodity]
                horizons_out = {}
                for h_name, h_days in HORIZON_DAYS.items():
                    h_data   = fc_item.get("horizons",{}).get(h_name,{})
                    if not h_data: continue
                    nat_vals = h_data.get("ensemble",{}).get("values",[])
                    nat_lo   = h_data.get("ensemble",{}).get("lower_ci", nat_vals)
                    nat_hi   = h_data.get("ensemble",{}).get("upper_ci", nat_vals)
                    dates    = h_data.get("dates",[])
                    s_vals   = [round(v*factor,2) for v in nat_vals]
                    s_lo     = [round(v*factor,2) for v in nat_lo]
                    s_hi     = [round(v*factor,2) for v in nat_hi]
                    ep       = s_vals[-1] if s_vals else state_price
                    h_pct    = round((ep-state_price)/state_price*100, 2) if state_price > 0 else 0
                    horizons_out[h_name] = {
                        "dates": dates, "values": s_vals,
                        "lower_ci": s_lo, "upper_ci": s_hi,
                        "end_price": ep, "pct_change": h_pct,
                    }

                state_data[commodity] = {
                    "national_price":  round(anchor, 2),
                    "state_price":     state_price,
                    "price_factor":    round(factor, 3),
                    "factor_source":   factor_source,
                    "day_change_pct":  day_chg,
                    "is_primary":      commodity in primary,
                    "horizons":        horizons_out,
                }

            out[zone]["states"][state] = state_data

    return out, national_anchors


def build_best_market(zonal_out):
    best = {}
    for commodity in COMMODITIES:
        prices = {}
        for zone, zd in zonal_out.items():
            for state, comms in zd["states"].items():
                if commodity in comms:
                    prices[f"{state} ({zone})"] = comms[commodity]["state_price"]
        if not prices: continue
        cheapest = min(prices, key=prices.get)
        dearest  = max(prices, key=prices.get)
        spread   = round((prices[dearest]-prices[cheapest])/prices[cheapest]*100, 1)
        best[commodity] = {
            "best_buy":          cheapest,
            "best_buy_price":    prices[cheapest],
            "highest_price":     dearest,
            "highest_price_val": prices[dearest],
            "national_spread_pct": spread,
            "all_state_prices":  prices,
        }
    return best


def generate_alert(zonal_out, best_market, national_anchors, run_date, zones):
    lines = [
        "================================================",
        "AGROLINKING ZONAL COMMODITY INTELLIGENCE",
        f"Date: {run_date.strftime('%A, %d %B %Y')}",
        f"6 Zones | 12 States | {len(COMMODITIES)} Commodities",
        "================================================",
    ]
    for zone in ZONE_ORDER:
        if zone not in zonal_out: continue
        states = list(zonal_out[zone]["states"].keys())
        lines += ["", f"{zone.upper()} ({' & '.join(states)})",
                  zones[zone]["description"], "",
                  f"  {'Commodity':<20}" + "  ".join(f"{s:<18}" for s in states),
                  "  " + "-" * 60]
        for commodity in COMMODITIES:
            row = f"  {commodity:<20}"
            for state in states:
                cd    = zonal_out[zone]["states"].get(state,{}).get(commodity)
                if not cd: row += f"  {'--':<18}"; continue
                price  = cd["state_price"]
                d_chg  = cd.get("day_change_pct", 0)
                star   = "* " if cd.get("is_primary") else "  "
                chg    = f"({d_chg:+.2f}%)" if abs(d_chg) >= 0.01 else ""
                row   += f"  {star}{fmt(price):<10} {chg:<9}"
            lines.append(row)

    lines += ["", "=" * 58,
              "* = primary commodity  (+/-%) = day-on-day change", "",
              "NATIONAL PRICE CHANGES TODAY:",
              f"  {'Commodity':<22} {'Price':>10}  {'Day Chg':>8}  {'vs Ref':>8}",
              "  " + "-" * 54]
    for commodity in COMMODITIES:
        if commodity not in national_anchors: continue
        na    = national_anchors[commodity]
        price = na["price"]; d_chg = na.get("day_change",0); r_chg = na.get("pct_vs_ref",0)
        lines.append(f"  {commodity:<22} {fmt(price):>10}  {d_chg:>+7.2f}%  {r_chg:>+7.2f}%")

    lines += ["", "BEST SOURCING NATIONALLY:",
              f"  {'Commodity':<22} {'Best State':<15} {'Price':>10}  Spread",
              "  " + "-" * 60]
    for commodity in COMMODITIES:
        if commodity not in best_market: continue
        bm   = best_market[commodity]
        name = bm["best_buy"].split(" (")[0]
        exp  = bm["highest_price"].split(" (")[0]
        lines.append(f"  {commodity:<22} {name:<15} {fmt(bm['best_buy_price']):>10}"
                     f"  {bm['national_spread_pct']:.0f}% vs {exp}")

    lines += ["", "=" * 58, "Source: Agrolinking Intelligence Platform",
              f"Next update: {(run_date+timedelta(days=1)).strftime('%d %b %Y')}"]
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# DUAL-WRITE TO POSTGRES (TimescaleDB) — state-level forecasts
# ─────────────────────────────────────────────────────────────────────────────
# Mirrors write_to_postgres() in 06_validate.py, but for zonal_out instead
# of national validated forecasts. Lives here (not in 06_validate.py) because
# 06_validate.py runs as step 6, before this step generates the state-level
# data at all — there was nothing yet for it to write. Same non-fatal
# contract: if TSDB_URL isn't set, or the DB is briefly unreachable, this
# logs a warning and the pipeline continues — the JSON file (already saved)
# remains the source of truth.
def write_zonal_to_postgres(zonal_out: dict, national_anchors: dict, run_date: datetime):
    db_url = os.environ.get("TSDB_URL")
    if not db_url and not os.environ.get("PGHOST"):
        logger.warning("  [Postgres] TSDB_URL not set — skipping zonal dual-write (JSON write already done)")
        return

    try:
        import psycopg2
        from psycopg2.extras import execute_values
    except ImportError:
        logger.warning("  [Postgres] psycopg2 not installed — skipping zonal dual-write")
        return

    try:
        conn = psycopg2.connect() if os.environ.get("PGHOST") else psycopg2.connect(db_url)
    except Exception as e:
        logger.warning(f"  [Postgres] Could not connect — skipping zonal dual-write this run: {e}")
        return

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT commodity_id, name FROM commodities")
            commodity_map = {name: cid for cid, name in cur.fetchall()}
            cur.execute("SELECT location_id, state FROM locations")
            location_map = {state: lid for lid, state in cur.fetchall()}

        # National anchor rows: /zonal/{commodity} needs today's and
        # yesterday's national price (confirmed NOT derivable from
        # anything already captured). These attach to the same
        # (National, horizon_days=0) row 06_validate.py already writes
        # for the day's model estimate — the UPDATE below only ever
        # touches these two columns, so it can't clobber that row's
        # predicted_price/CI. If 06_validate hasn't run yet this row
        # doesn't exist, so the INSERT path falls back to using the
        # anchor price as predicted_price too (reasonable approximation,
        # gets corrected once 06_validate runs and writes for real).
        national_id = location_map.get("National")
        national_rows = []
        if national_id is not None:
            for commodity, anchor in national_anchors.items():
                cid = commodity_map.get(commodity)
                if cid is None:
                    continue
                price = anchor.get("price")
                yest  = anchor.get("yesterday_price")
                if price is None or not np.isfinite(price) or price <= 0:
                    continue
                if yest is not None and not np.isfinite(yest):
                    yest = None
                national_rows.append((run_date, cid, national_id, 0, float(price), float(price), yest))

        rows = []
        for zone_data in zonal_out.values():
            for state_name, state_data in zone_data.get("states", {}).items():
                loc_id = location_map.get(state_name)
                if loc_id is None:
                    continue
                for commodity_name, cd in state_data.items():
                    cid = commodity_map.get(commodity_name)
                    if cid is None:
                        continue
                    # What /zonal/{commodity} needs beyond the price itself
                    # — already computed per state+commodity in cd, just
                    # never reached Postgres before. Same value repeats
                    # across all 12 horizon_days rows below, same tradeoff
                    # as reference_price on the national side.
                    day_change_pct = cd.get("day_change_pct")
                    if day_change_pct is not None and not np.isfinite(day_change_pct):
                        day_change_pct = None
                    is_primary = bool(cd.get("is_primary", False))
                    # NOT the same number as any horizon checkpoint, including
                    # "daily" — checked against real data, this is the zonal
                    # pipeline's own separately-interpolated current-state
                    # estimate. /zonal/{commodity} reads this field specifically.
                    state_price = cd.get("state_price")
                    if state_price is not None and not np.isfinite(state_price):
                        state_price = None

                    def add_row(h_days, result):
                        if not result:
                            return
                        price, lo, hi, fdate = result
                        if price is None or not np.isfinite(price) or price <= 0:
                            return
                        lo = lo if (lo is not None and np.isfinite(lo)) else None
                        hi = hi if (hi is not None and np.isfinite(hi)) else None
                        rows.append((
                            run_date, cid, loc_id, h_days, float(price), lo, hi, fdate,
                            day_change_pct, is_primary, state_price,
                        ))

                    for h_name, h_days in PG_HORIZON_DAYS.items():
                        add_row(h_days, _zonal_checkpoint(cd, h_name))
                    for day_offset, bucket in PG_EXTRA_DAILY_POINTS:
                        add_row(day_offset, _zonal_day_offset(cd, run_date, day_offset, bucket))

        with conn.cursor() as cur:
            if rows:
                execute_values(
                    cur,
                    """
                    INSERT INTO forecasts
                        (time, commodity_id, location_id, horizon_days, predicted_price, lower_ci, upper_ci,
                         forecast_date, day_change_pct, is_primary, state_price)
                    VALUES %s
                    ON CONFLICT (time, commodity_id, location_id, horizon_days)
                    DO UPDATE SET
                        predicted_price = EXCLUDED.predicted_price,
                        lower_ci        = EXCLUDED.lower_ci,
                        upper_ci        = EXCLUDED.upper_ci,
                        forecast_date   = EXCLUDED.forecast_date,
                        day_change_pct  = EXCLUDED.day_change_pct,
                        is_primary      = EXCLUDED.is_primary,
                        state_price     = EXCLUDED.state_price
                    """,
                    rows,
                )
            if national_rows:
                execute_values(
                    cur,
                    """
                    INSERT INTO forecasts
                        (time, commodity_id, location_id, horizon_days, predicted_price,
                         national_anchor_price, yesterday_price)
                    VALUES %s
                    ON CONFLICT (time, commodity_id, location_id, horizon_days)
                    DO UPDATE SET
                        national_anchor_price = EXCLUDED.national_anchor_price,
                        yesterday_price        = EXCLUDED.yesterday_price
                    """,
                    national_rows,
                )
        conn.commit()
        logger.info(f"  [Postgres] Zonal dual-write OK: {len(rows)} state-level rows, "
                    f"{len(national_rows)} national anchor rows")
    except Exception as e:
        logger.warning(f"  [Postgres] Zonal dual-write failed this run (JSON write already succeeded): {e}")
        conn.rollback()
    finally:
        conn.close()


def run_zonal_forecast(run_date=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", type=str, default=None)
    args, _ = parser.parse_known_args()

    if run_date is None:
        run_date = (datetime.strptime(args.date, "%Y-%m-%d")
                    if args.date else datetime.now())
    date_str = run_date.strftime("%Y-%m-%d")

    logger.info("=" * 65)
    logger.info("STEP 7 — ZONAL & STATE-LEVEL FORECASTING")
    logger.info(f"  Date  : {run_date.strftime('%A, %d %B %Y  %H:%M')}")
    logger.info("  Anchor: DAILY INTERPOLATED (from last_known_date, drifts daily)")
    logger.info("=" * 65)

    diff, zones, forecast, fc_file = load_all()
    logger.info(f"  Source: {fc_file}")

    # Show last_known_date for key commodities so user can verify drift is working
    for c in ["Maize (white)","Hibiscus","Sesame"]:
        if c in forecast:
            lkd = forecast[c].get("last_known_date","?")
            elapsed = (run_date - datetime.strptime(lkd[:10],"%Y-%m-%d")).days if lkd != "?" else "?"
            logger.info(f"  {c}: last_known={lkd[:10]}, days_elapsed={elapsed}")

    zonal_out, national_anchors = build_zonal_output(forecast, diff, zones, run_date)
    best_market = build_best_market(zonal_out)

    # Log primary prices
    logger.info("")
    logger.info(f"  {'Zone':<16} {'State':<12} {'Commodity':<22} {'State Price':>14}  Day Chg")
    logger.info("  " + "-" * 72)
    for zone in ZONE_ORDER:
        if zone not in zonal_out: continue
        for state, comms in zonal_out[zone]["states"].items():
            for comm, cd in comms.items():
                if cd["is_primary"]:
                    d = cd.get("day_change_pct",0)
                    logger.info(f"  {zone:<16} {state:<12} * {comm:<21} "
                                f"N{cd['state_price']:>12,.0f}/MT  {d:>+.2f}%")

    # Save JSON
    json_path = os.path.join(ZONAL_DIR, f"zonal_forecast_{date_str}.json")
    with open(json_path, "w") as f:
        json.dump({
            "run_date":         run_date.isoformat(),
            "source_file":      fc_file,
            "anchor_method":    "interpolated_from_last_known_date",
            "national_anchors": national_anchors,
            "zones":            zonal_out,
            "best_market":      best_market,
        }, f, indent=2, default=str)
    logger.success(f"  Zonal JSON  -> {json_path}")

    write_zonal_to_postgres(zonal_out, national_anchors, run_date)

    alert_txt  = generate_alert(zonal_out, best_market, national_anchors, run_date, zones)
    alert_path = os.path.join(ALERT_DIR, f"alert_zonal_{date_str}.txt")
    with open(alert_path, "w", encoding="utf-8") as f:
        f.write(alert_txt)
    logger.success(f"  Zonal alert -> {alert_path}")

    logger.info("")
    logger.info("=" * 65)
    for line in alert_txt.split("\n"):
        logger.info(f"  {line}")
    logger.info("=" * 65)
    logger.success(f"ZONAL FORECASTING COMPLETE — 6 zones | 12 states | {len(COMMODITIES)} commodities")

    return zonal_out, best_market


if __name__ == "__main__":
    run_zonal_forecast()